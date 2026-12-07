"""The project viewer: a local web server for one project's pipelines and their saved runs.

It lists the pipelines, shows each one's last run, and starts a preview or a real run from a
button. The project is read from disk again on every request, so a new pipeline file shows up on
the next reload.

It answers only this machine. A request whose ``Host`` is not a loopback name is refused, a run
needs the token the server put in the page, and a pipeline or run name is looked up in what was
found on disk. A name is never joined onto a path.

It also shows a file a step names: its facts, its first rows, and its place in this machine's file
manager. The page names the pipeline, the step and the setting; the server looks the path up.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import socket
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import asdict, replace
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..cli import VIEWER_APP
from ..errors import ToolError
from ..expr import ExpressionError
from ..focus import FocusError, FocusSpec
from ..preview import FILTER_PREFIX, PAGE_NAME, PortStore, PreviewError
from ..tools._archives import archive_of
from ..trace import StepEvent
from .action_web import ActionRefused, action_page, action_progress, actions_section, outside_holds, start_action
from .assets import escape as _e
from .assets import page, page_data
from .env_file import EnvFileRead
from .environment import Needed, environment_panel, pipeline_needs
from .files import FileRefused, NamedFile, facts, named_file, named_files, preview
from .focus_rows import focus_match
from .live import RUNNING, pipeline_view, read_live
from .project import ROWS_NOT_SAVED, PipelineEntry, Project, ProjectError, load_entry, load_project, pipeline_rules
from .reveal import Opened, Target, has_file_manager, open_location, this_machine
from .runs import (
    ENTITIES_FILE,
    KINDS,
    RunRecord,
    execute,
    latest,
    open_run,
    preview_plan,
    project_runs,
    run_files,
    run_folder,
    writes,
    writes_digest,
)

__all__ = ["MAX_BODY", "ViewerServer", "start_run_server", "start_server"]

#: Fetches one of a stored run's files into its folder here and says whether the run has it; None for a run here.
Fetch = Callable[[str], bool] | None

#: The largest request body a POST may send. A run request is a few short fields.
MAX_BODY = 64 * 1024

LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
SLOTS = ("good", "failed")
SLOT_APIS = frozenset({"ports", "rows", "csv", "panel", "entities"})
DONE = ("finished", "failed", "refused")
DEFAULT_ENTITY_LIMIT = 50
MAX_ENTITY_LIMIT = 500
EMPTY_TOKEN = '<meta name="run-token" content="">'
FILE_APIS = frozenset({"file", "file-preview"})
OPEN_LOCATION = "/api/open-location"

#: Shows a file in this machine's file manager. Tests hand the server a fake.
Reveal = Callable[[Target], Opened]
EMPTY_RUNBAR = '<div class="runbar"></div>'


class ViewerServer:
    """A running viewer. ``url`` is where to open it; ``shutdown()`` stops it and frees the port."""

    def __init__(self, httpd: ThreadingHTTPServer, thread: threading.Thread, token: str, host: str) -> None:
        self._httpd = httpd
        self._thread = thread
        self.token = token
        self.host = host

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def url(self) -> str:
        shown = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{shown}:{self.port}/"

    def shutdown(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def start_server(
    project: Project,
    *,
    host: str = "127.0.0.1",
    port: int = 8899,
    reveal: Reveal | None = None,
    env_file: EnvFileRead | None = None,
) -> ViewerServer:
    """Serve ``project`` on ``host``:``port`` from a background thread and return at once.

    Port 0 lets the system pick a free port; ``ViewerServer.port`` says which. ``reveal`` shows a file
    in the file manager; left out, it is this machine's, and the page offers "Open location" only when
    this machine has a file manager to open. ``env_file`` is what the command read from the project's
    env file before it started the server: the pages name the variables it set, never a value.
    """
    opens = True if reveal is not None else has_file_manager(this_machine())
    state = _State(project.root, secrets.token_urlsafe(32), _is_loopback(host), reveal or open_location, opens)
    state.env_file = env_file

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        daemon_threads = True

    httpd = Server((host, port), _handler(state))
    thread = threading.Thread(target=httpd.serve_forever, name="etl-viewer", daemon=True)
    thread.start()
    return ViewerServer(httpd, thread, state.token, host)


def _is_loopback(host: str) -> bool:
    if host in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _hostname(value: str | None) -> str | None:
    """The host part of a ``Host`` header or an origin, lower case, or None when it does not parse."""
    if not value:
        return None
    try:
        parts = urlsplit(value if "//" in value else f"//{value}")
        parts.port  # noqa: B018 -- refuses a port that is not a number
    except ValueError:
        return None
    return parts.hostname


# ---------------------------------------------------------------------------
# Runs in progress
# ---------------------------------------------------------------------------


def _progress(state: str, kind: str | None, total: int) -> dict[str, Any]:
    """A pipeline's progress before any step has ended."""
    return {"state": state, "kind": kind, "events": [], "total": total, "failed_step": None, "message": None}


class _State:
    """What the server holds between requests: the project root, the token, and runs in progress."""

    def __init__(self, root: Path, token: str, loopback: bool, reveal: Reveal, opens: bool = True) -> None:
        self.root = root
        self.token = token
        self.loopback = loopback
        self.reveal = reveal
        self.opens = opens
        self.lock = threading.Lock()
        self.progress: dict[str, dict[str, Any]] = {}
        #: What a chain's run or an action holds while it runs, so nothing else starts the same work:
        #: ``"chain:<name>"``, ``"pipeline:<name>"`` and ``"action:<name>"``, each with who holds it.
        self.held: dict[str, str] = {}
        #: Each chain's run started from its page since the server started: its state and its lines.
        #: See chain_web.py.
        self.chain_progress: dict[str, dict[str, Any]] = {}
        #: Each action's run in progress or last run since the server started, and the preview that
        #: lets a real run start. See action_web.py.
        self.action_progress: dict[str, dict[str, Any]] = {}
        self.approved: dict[str, Any] = {}
        #: What the command read from the project's env file when it started: names only.
        self.env_file: EnvFileRead | None = None

    def environment(self, needed: Needed) -> str:
        """The list of variables ``needed`` names, each set or not set, for beside the run buttons."""
        found = self.env_file
        return environment_panel(needed, found.from_file if found else (), found.shown if found else None)

    def project(self) -> Project:
        return load_project(self.root)

    def running(self, name: str) -> bool:
        with self.lock:
            return self.progress.get(name, {}).get("state") == "running"

    def snapshot(self, name: str, steps: int) -> dict[str, Any]:
        """A copy of a pipeline's progress. A pipeline not run since the server started is idle."""
        with self.lock:
            found = self.progress.get(name)
            if found is None:
                return _progress("idle", None, steps)
            return {**found, "events": list(found["events"])}

    def claim(self, name: str, kind: str, steps: int) -> str | None:
        """Mark pipeline ``name`` as running, or say why it cannot start. Done before a run is answered 202."""
        with self.lock:
            if self.progress.get(name, {}).get("state") == "running":
                return f"pipeline '{name}' is already running"
            holder = self.held.get(f"pipeline:{name}")
            if holder is not None:
                return f"pipeline '{name}' is being run by {holder}. Wait for it to end."
            self.progress[name] = _progress("running", kind, steps)
            return None

    def hold(self, keys: Collection[str], by: str) -> str | None:
        """Hold every one of ``keys`` for ``by``, or none of them and say why. ``keys`` are
        ``"chain:<name>"``, ``"pipeline:<name>"`` and ``"action:<name>"``; ``by`` says who holds them,
        such as ``"chain 'weekly_report'"``. A pipeline running on its own blocks holding it."""
        with self.lock:
            for key in keys:
                holder = self.held.get(key)
                if holder is not None:
                    kind, _, name = key.partition(":")
                    if holder == f"{kind} '{name}'":
                        return f"{kind} '{name}' is already running. Wait for it to end."
                    return f"{kind} '{name}' is being run by {holder}. Wait for it to end."
                kind, _, name = key.partition(":")
                if kind == "pipeline" and self.progress.get(name, {}).get("state") == "running":
                    return f"pipeline '{name}' is running on its own. Wait for it to end."
            for key in keys:
                self.held[key] = by
            return None

    def release(self, by: str) -> None:
        """Let go of everything ``by`` holds."""
        with self.lock:
            for key in [key for key, holder in self.held.items() if holder == by]:
                del self.held[key]

    def update(self, name: str, **changes: Any) -> None:
        with self.lock:
            self.progress[name].update(changes)

    def add_event(self, name: str, event: StepEvent) -> None:
        shown = {
            "step": event.step_id,
            "tool": event.tool,
            "level": event.level,
            "rows_out": sum(shape.rows for shape in event.outputs),
            "ms": round(event.duration_ms, 1),
        }
        with self.lock:
            self.progress[name]["events"].append(shown)


def _run_in_background(state: _State, project: Project, entry: PipelineEntry, kind: str, digest: str | None) -> None:
    """Run one pipeline on a thread of its own, feeding its progress as each step ends."""
    name = entry.name

    def work() -> None:
        try:
            if kind == "preview":
                state.update(name, total=_preview_total(project, entry))
            record = execute(
                project, entry, kind, sink=lambda event: state.add_event(name, event), confirm_digest=digest
            )
            state.update(name, state=record.outcome, failed_step=record.failed_step, message=record.message)
        except ProjectError as refusal:
            state.update(name, state="refused", message=str(refusal))
        except Exception as error:  # noqa: BLE001 -- a run must never be left showing as running
            state.update(name, state="failed", message=f"the viewer could not finish the run: {error}")

    threading.Thread(target=work, name=f"etl-run-{name}", daemon=True).start()


def _pipeline_progress(state: _State, project: Project, entry: PipelineEntry) -> dict[str, Any]:
    """A pipeline's run as the page polls it: the viewer's own run, and under ``live`` what its latest
    run is doing, wherever that run was started (live.py).

    A run started elsewhere, such as from the command line, counts as running here while its live file
    says it is, so the page follows it, and when it ends the page is told how.
    """
    found = state.snapshot(entry.name, entry.steps)
    data = read_live(project.runs_folder, "pipeline", entry.name)
    view = pipeline_view(data, project.runs_folder)
    if view is not None and found["state"] == "running" and view["state"] != RUNNING:
        view = None  # the viewer's own run has not written its file yet: an earlier run's is not this one
    found["live"] = view
    if data is None or view is None or found["state"] == "running":
        return found
    if view["state"] == RUNNING or found["state"] == "idle":
        events = [
            {
                "step": one["step"],
                "tool": one.get("tool"),
                "level": "error" if one.get("state") == "failed" else "info",
                "rows_out": sum((one.get("rows_out") or {}).values()),
                "ms": one.get("ms"),
            }
            for one in data.get("steps") or ()
        ]
        found.update(
            state=view["state"], kind=view["kind"], total=view["total"], events=events,
            failed_step=view["failed_step"], message=None,
        )
    return found


def _preview_total(project: Project, entry: PipelineEntry) -> int:
    """How many steps a preview runs, or every step when the pipeline does not load."""
    try:
        return len(preview_plan(load_entry(project, entry)).runs)
    except Exception:  # noqa: BLE001 -- the run itself reports why it does not load
        return entry.steps


# ---------------------------------------------------------------------------
# Plain data for the JSON answers
# ---------------------------------------------------------------------------


def _plan(project: Project, entry: PipelineEntry, opens: bool = True) -> dict[str, Any]:
    """What a preview runs and what a real run writes. Loading the pipeline may run project code."""
    import yaml

    try:
        spec = load_entry(project, entry)
    except (ToolError, ExpressionError, yaml.YAMLError, OSError) as refusal:
        return {"steps": entry.steps, "preview": None, "writes": [], "digest": None, "problem": str(refusal)}
    plan = preview_plan(spec)
    found = writes(spec, project.root)
    # A file write is named by its step's 'path'. Its facts go beside it, outside the digest: a file
    # appearing or changing is not a change to what the run writes.
    files = [one for one in named_files(spec, run_folder(project)) if one.setting == "path"]
    shown = [
        {
            **asdict(one),
            "files": [
                facts(named, project.root, opens=opens)
                for named in files
                if named.step == one.step and one.kind == "file"
            ],
        }
        for one in found
    ]
    return {
        "steps": len(spec.steps),
        "preview": {"runs": list(plan.runs), "held_back": list(plan.held_back)},
        "writes": shown,
        "digest": writes_digest(found),
        "problem": None,
    }


def _last(good: RunRecord | None, failed: RunRecord | None) -> dict[str, Any] | None:
    last = latest(good, failed)
    if last is None:
        return None
    return {
        "kind": last.kind,
        "outcome": last.outcome,
        "started": last.started,
        "finished": last.finished,
        "failed_step": last.failed_step,
        "message": last.message,
        "steps_ran": last.steps_ran,
        "held_back": list(last.held_back),
        "previous_good": good.started if good is not None and last is failed else None,
    }


def _listing(state: _State, project: Project) -> dict[str, Any]:
    pipelines = []
    for name, entry in project.pipelines.items():
        pipelines.append(
            {
                "name": name,
                "title": entry.title,
                "steps": entry.steps,
                "problem": entry.problem,
                "rules_needed": list(entry.rules_needed),
                "rules_source": entry.rules_source,
                "last": _last(*project_runs(project, name)),
                "running": state.running(name),
            }
        )
    return {"project": str(project.root), "pipelines": pipelines, "problems": list(project.problems)}


def _entities(directory: Path, query: Mapping[str, list[str]], fetch: Fetch = None) -> dict[str, Any]:
    """Search a run's saved entity list: a case-insensitive substring, at most ``limit`` values back."""
    asked = _one(query, "q").casefold()
    limit = _whole(query, "limit", DEFAULT_ENTITY_LIMIT)
    if not 1 <= limit <= MAX_ENTITY_LIMIT:
        raise PreviewError(f"limit must be between 1 and {MAX_ENTITY_LIMIT}; got {limit}")
    saved = directory / ENTITIES_FILE
    if fetch is not None:
        fetch(ENTITIES_FILE)
    if not saved.is_file():
        return {"label": None, "total": 0, "matched": 0, "values": [], "reason": "this run follows no entity"}
    listed = json.loads(saved.read_text(encoding="utf8"))
    values = [str(value) for value in listed.get("values") or []]
    matched = [value for value in values if asked in value.casefold()]
    found = {"label": listed.get("label"), "total": len(values), "matched": len(matched), "values": matched[:limit]}
    if listed.get("reason"):
        found["reason"] = listed["reason"]
    return found


def _narrowing(
    store: PortStore, name: str, focus: FocusSpec | None, query: Mapping[str, list[str]]
) -> tuple[str, dict[str, Any], str | None]:
    """What a request asks of a port: its name, the narrowings to hand the store, and why one entity
    could not be followed, when it could not.

    ``focus`` is the one the run was saved with, so a later change to the settings does not change it.
    """
    port = _one(query, "port")
    filters = {key[len(FILTER_PREFIX) :]: values[0] for key, values in query.items() if key.startswith(FILTER_PREFIX)}
    level = _one(query, "level") or None
    focus_value = query.get("focus")
    match = None
    no_grain = None
    if focus_value is not None:
        if focus is None:
            raise PreviewError(f"this run of pipeline '{name}' follows no entity, so its rows cannot be narrowed to one")
        how, found = focus_match(store, focus, port, focus_value[0])
        if how == "match":
            match = found
        else:
            no_grain = found
    return port, {"filters": filters, "level": level, "match": match}, no_grain


def _rows(store: PortStore, name: str, focus: FocusSpec | None, query: Mapping[str, list[str]]) -> dict[str, Any]:
    """One window of a saved port, narrowed by the column filters, a level and one entity."""
    port, narrowing, no_grain = _narrowing(store, name, focus, query)
    window = store.window(
        port, offset=_whole(query, "offset", 0), limit=_whole(query, "limit", 100), **narrowing
    )
    return {
        "columns": list(window.columns),
        "dtypes": list(window.dtypes),
        "rows": [list(row) for row in window.rows],
        "total": window.total,
        "matched": window.matched,
        "offset": window.offset,
        "status": list(window.status) if window.status is not None else None,
        "no_grain": no_grain,
    }


def _csv(store: PortStore, name: str, focus: FocusSpec | None, query: Mapping[str, list[str]]) -> tuple[bytes, str]:
    """Every row of a saved port left by the same narrowing as the rows on the page, as CSV, and a file name.

    The whole port, not the window on screen: a reader downloads to look further than the page shows.
    """
    port, narrowing, _ = _narrowing(store, name, focus, query)
    body = store.csv(port, **narrowing)
    # The port's name made safe for a file name: step and port names are identifiers, but the name is
    # still the reader's text, and a header is no place for a quote or a line break.
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{name}-{port}").strip("._") or "rows"
    return body, f"{stem}.csv"


#: What a run's page asks of it: (status, body, content type, headers).
Answer = tuple[int, bytes, str, Mapping[str, str]]


def _as_json(status: int, payload: Any) -> Answer:
    return status, json.dumps(payload, default=str).encode("utf8"), "application/json; charset=utf-8", {}


def _run_api(what: str, record: RunRecord, focus: FocusSpec | None, query: Mapping[str, list[str]], fetch: Fetch) -> Answer:
    """One of a saved run's answers: its ports, a window of rows, the rows as CSV, a step's panel, its entities.

    ``focus`` is the one to follow when the run was saved with none of its own. ``fetch`` fetches the run's
    files from storage as they are asked for.
    """
    directory = record.directory
    name = record.pipeline
    if what == "entities" and not record.rows_saved:
        return _as_json(200, {"label": None, "total": 0, "matched": 0, "values": [], "reason": ROWS_NOT_SAVED})
    if what in ("rows", "csv") and not record.rows_saved:
        raise _Refused(409, ROWS_NOT_SAVED)
    if what == "entities":
        return _as_json(200, _entities(directory, query, fetch))
    try:
        store = PortStore(directory, fetch)
    except PreviewError as missing:
        raise _Refused(404, str(missing)) from missing
    if what == "ports":
        return _as_json(200, {"ports": store.ports()})
    if what in ("rows", "csv"):
        follow = record.focus if record.kind != "unknown" else focus
        if what == "rows":
            return _as_json(200, _rows(store, name, follow, query))
        body, filename = _csv(store, name, follow, query)
        return 200, body, "text/csv; charset=utf-8", {"Content-Disposition": f'attachment; filename="{filename}"'}
    return 200, store.panel(_one(query, "step")).encode("utf-8"), "text/html; charset=utf-8", {}


def _saved_page(record: RunRecord, fetch: Fetch) -> str | None:
    """The run's saved page, fetched first when it is kept in storage, or None when it has none."""
    if fetch is not None and not fetch(PAGE_NAME):
        return None
    saved = record.directory / PAGE_NAME
    return saved.read_text(encoding="utf-8") if saved.is_file() else None


def _stored_line(record: RunRecord | None) -> str:
    """The line a page of a run kept in storage carries, saying where it is kept. Nothing for a run here."""
    from ..storage import is_remote

    if record is None or not is_remote(record.saved_to):
        return ""
    return f'<p class="banner kept stored">This run is kept in <code>{_e(record.saved_to)}</code>.</p>'


def _one(query: Mapping[str, list[str]], key: str) -> str:
    return (query.get(key) or [""])[0]


def _whole(query: Mapping[str, list[str]], key: str, default: int) -> int:
    text = _one(query, key)
    if not text:
        return default
    try:
        return int(text)
    except ValueError as bad:
        raise PreviewError(f"{key} must be a whole number; got {text!r}") from bad


# ---------------------------------------------------------------------------
# A file a step names
# ---------------------------------------------------------------------------


def _named(project: Project, entry: PipelineEntry, step: Any, setting: Any) -> NamedFile:
    """The file ``step`` names in ``setting``, looked up in the pipeline loaded as a run loads it.

    Loading may run project code (a rules loader), so every caller has checked the run token.
    """
    import yaml

    if not isinstance(step, str) or not isinstance(setting, str) or not step or not setting:
        raise _Refused(404, "name the step and the setting that holds the file")
    try:
        spec = load_entry(project, entry)
    except (ToolError, ExpressionError, yaml.YAMLError, OSError) as refusal:
        raise _Refused(409, str(refusal)) from refusal
    try:
        return named_file(spec, run_folder(project), step, setting)
    except FileRefused as refusal:
        raise _Refused(404, str(refusal)) from refusal


def _target(named: NamedFile) -> Target:
    """Where the file really is, through any link, and whether it and its folder are there."""
    if named.path is None:
        raise _Refused(409, "the viewer cannot work out where this file is, so it cannot show it")
    # A file inside a zip archive is shown as the archive: a file manager opens the archive, not a path into it.
    real = os.path.realpath(archive_of(named.path))
    return Target(real, os.path.exists(real), os.path.isdir(os.path.dirname(real)))


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


def _when(started: str | None) -> str:
    return started[:16].replace("T", " ") if started else ""


def _outcome(last: Mapping[str, Any] | None) -> str:
    if last is None:
        return "never run"
    if last["outcome"] == "failed":
        return f"failed at step {last['failed_step']}"
    return str(last["outcome"])


def _progress_line(name: str, running: bool, then: str | None = None) -> str:
    after = f' data-then="{_e(then)}"' if then else ""
    return (
        f'<span class="progress" data-progress="{_e(name)}" data-running="{1 if running else 0}"{after}></span>'
    )


def _chains(project: Project | None) -> str:
    """The home page's list of chains, with each one's latest run. Nothing when there are none."""
    from ..chains import chain_runs

    if project is None or not project.chains:
        return ""
    rows = []
    for name, entry in project.chains.items():
        runs = chain_runs(project, name, limit=1)
        last = runs[0] if runs else None
        note = f'<p class="note">{_e(entry.problem)}</p>' if entry.problem else ""
        outcome = last.outcome if last else "never"
        rows.append(
            "<tr>"
            f'<td><a href="/{_e(name)}/">{_e(entry.title)}</a><code>{_e(name)}</code>{note}</td>'
            f"<td>{_e(_when(last.started if last else None))}</td>"
            f'<td class="outcome {_e(outcome)}"><span class="tag {_e(outcome)}">{_e(outcome if last else "never run")}</span></td>'
            "</tr>"
        )
    return (
        '<h2 class="chains">Chains</h2><p class="hint">A chain runs several pipelines in order. Open one to see '
        'its pipelines as a graph.</p><div class="card"><table class="pipelines"><thead><tr><th>Chain</th>'
        f"<th>Last run</th><th>Outcome</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


def _home(state: _State) -> str:
    project: Project | None = None
    try:
        project = state.project()
        listed = _listing(state, project)
        problems = list(project.problems)
    except ToolError as refusal:
        listed = {"project": str(state.root), "pipelines": [], "problems": []}
        problems = [str(refusal)]
    rows = []
    for item in listed["pipelines"]:
        name, last = item["name"], item["last"]
        note = f'<p class="note">{_e(item["problem"])}</p>' if item["problem"] else ""
        if last and last["previous_good"]:
            note += (
                f'<p class="note">The last good run, from {_e(_when(last["previous_good"]))}, is kept. '
                f'<a href="/{_e(name)}/good/">Open it</a></p>'
            )
        kind = f'<span class="tag">{_e(last["kind"])}</span>' if last and last["kind"] else ""
        rows.append(
            "<tr>"
            f'<td><a href="/{_e(name)}/">{_e(item["title"])}</a><code>{_e(name)}</code>{note}</td>'
            f'<td class="num">{item["steps"]}</td>'
            f"<td>{_e(_when(last['started'] if last else None))}</td>"
            f'<td class="outcome {_e(last["outcome"] if last else "never")}">'
            f'<span class="tag {_e(last["outcome"] if last else "never")}">{_e(_outcome(last))}</span></td>'
            f"<td>{kind}</td>"
            f'<td><button type="button" data-run="preview" data-pipeline="{_e(name)}">Run preview</button>'
            f"{_progress_line(name, item['running'])}</td>"
            "</tr>"
        )
    table = "".join(rows) or '<tr><td colspan="6">No pipelines found.</td></tr>'
    problem_list = (
        '<section class="problems"><h2>Problems</h2><ul>'
        + "".join(f"<li>{_e(problem)}</li>" for problem in problems)
        + "</ul></section>"
        if problems
        else ""
    )
    return page(
        "home",
        scripts=("files", "runbar"),
        root=_e(listed["project"]),
        rows=table,
        chains=_chains(project),
        actions=actions_section(project),
        problems=problem_list,
        environment=_from_env_file(state.env_file),
        pagedata=page_data({"project": listed["project"], "pipelines": [p["name"] for p in listed["pipelines"]]}),
    )


def _from_env_file(found: EnvFileRead | None) -> str:
    """The home page's line naming the variables the env file set, and those the environment kept. Never a value."""
    if found is None:
        return ""
    names = ", ".join(found.from_file) or "none"
    kept = (
        f" Already set, so the environment's value is used: {', '.join(found.kept)}."
        if found.kept
        else ""
    )
    return f'<p class="root envfile">From <code>{_e(found.shown)}</code>: {_e(names)}.{_e(kept)}</p>'


def _has_page_or_kept(good: RunRecord | None, failed: RunRecord | None, project: Project | None = None) -> bool:
    """Whether ``/<name>/`` moves to a slot: some run has a page, or a bad attempt kept a good run."""
    if good is not None and failed is not None:
        return True
    only = good or failed
    if only is None:
        return False
    fetch = run_files(only, project.runs_storage) if project is not None else None
    return fetch(PAGE_NAME) if fetch is not None else (only.directory / PAGE_NAME).is_file()


def _live_box(name: str, view: Mapping[str, Any] | None) -> str:
    """Where a pipeline's live progress shows: what its latest run is doing or how it ended, each step
    that has ended with its rows in and out, and a link to the saved run. live.js keeps it up to date."""
    if view is None:
        return f'<div class="live" data-live="{_e(name)}" hidden><p class="liveline"></p><ol class="livesteps"></ol></div>'
    items = "".join(
        f'<li class="live-{_e(one["state"])}" data-step="{_e(one["step"])}">{_e(one["step"])}'
        f'{": " + _e(one["counts"]) if one["counts"] else ""}{" (running)" if one["state"] == RUNNING else ""}</li>'
        for one in view["steps"]
        if one["state"] != "waiting"
    )
    ended = view["state"] != RUNNING
    link = f' <a class="liveopen" href="{_e(view["open"])}">Open the saved run</a>' if ended and view["open"] else ""
    command = f' <code class="livecmd">{_e(view["view_command"])}</code>' if ended and view["view_command"] else ""
    failed = f' data-failed-step="{_e(view["failed_step"])}"' if view["failed_step"] else ""
    return (
        f'<div class="live" data-live="{_e(name)}" data-state="{_e(view["state"])}"{failed}>'
        f'<p class="liveline">{_e(view["line"])}{link}{command}</p><ol class="livesteps">{items}</ol></div>'
    )


def _runbar(
    name: str,
    running: bool,
    kept: RunRecord | None = None,
    stored: str = "",
    environment: str = "",
    live: Mapping[str, Any] | None = None,
) -> str:
    """The run buttons and the progress line, with a link to the last good run when it was kept, and the
    live progress of the latest run.

    ``environment`` is the list of variables the steps read, each set or not, shown under the buttons.
    """
    kept_line = (
        f'<p class="banner kept">The last good run, from {_e(_when(kept.started))}, is kept. '
        f'<a href="/{_e(name)}/good/">Open the last good run</a></p>'
        if kept is not None
        else ""
    )
    return (
        f'<div class="runbar" data-pipeline="{_e(name)}">'
        f'<button type="button" class="real" data-run="real" data-pipeline="{_e(name)}">Real run&hellip;</button>'
        f'<button type="button" data-run="preview" data-pipeline="{_e(name)}">Run preview</button>'
        f"{_progress_line(name, running, f'/{name}/')}"
        f'<ol class="steps" data-steps="{_e(name)}"></ol>{environment}{kept_line}{stored}{_live_box(name, live)}</div>'
    )


def _pipeline_page(
    project: Project,
    entry: PipelineEntry,
    record: RunRecord | None,
    running: bool,
    kept: RunRecord | None = None,
    environment: str = "",
    live: Mapping[str, Any] | None = None,
) -> str:
    """The page for a pipeline with no run page to show: never run, refused, or saved without one."""
    if record is None:
        happened = "This pipeline has not been run yet."
    elif record.outcome == "refused":
        happened = "The last run was refused before any step ran."
    else:
        happened = "A run was saved, but without a page to show."
    told = [text for text in (entry.problem, record.message if record else None) if text]
    if entry.rules_needed and entry.rules_source is None and entry.problem is None:
        try:
            pipeline_rules(project, entry)
        except ProjectError as hint:
            if str(hint) not in told:
                told.append(str(hint))
    messages = "".join(f'<pre class="message">{_e(text)}</pre>' for text in told)
    last = None
    if record is not None:
        last = {"kind": record.kind, "outcome": record.outcome, "started": record.started, "message": record.message}
    data = {"pipeline": entry.name, "title": entry.title, "last": last}
    return page(
        "pipeline",
        scripts=("files", "live", "runbar"),
        name=_e(entry.name),
        title=_e(entry.title),
        happened=_e(happened),
        messages=messages,
        runbar=_runbar(entry.name, running, kept, environment=environment, live=live),
        pagedata=page_data(data),
    )


def _served(markup: str, token: str, runbar: str | None = None) -> bytes:
    """A page on its way out: the run token filled in, and the run bar when the page has room for one."""
    markup = markup.replace(EMPTY_TOKEN, f'<meta name="run-token" content="{_e(token)}">', 1)
    if runbar is not None:
        markup = markup.replace(EMPTY_RUNBAR, runbar, 1)
    return markup.encode("utf-8")


@cache
def _catalog_page() -> bytes:
    from ..catalog import catalog
    from .catalog_page import build_page

    return build_page(catalog()).encode("utf-8")


# ---------------------------------------------------------------------------
# The request handler
# ---------------------------------------------------------------------------


class _Refused(Exception):
    def __init__(self, status: int, message: str, headers: Mapping[str, str] | None = None, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.headers = dict(headers or {})
        self.payload = {"error": message, **extra}


def _handler(state: _State) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_: Any) -> None:
            """Quiet: a line per request is noise for one reader."""

        def end_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            super().end_headers()

        # -- answers ---------------------------------------------------------------------------

        def _send(self, status: int, body: bytes, kind: str, headers: Mapping[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: Any, headers: Mapping[str, str] | None = None) -> None:
            body = json.dumps(payload, default=str).encode("utf8")
            self._send(status, body, "application/json; charset=utf-8", headers)

        def _html(self, body: bytes) -> None:
            self._send(200, body, "text/html; charset=utf-8")

        def _require_token(self) -> None:
            sent = self.headers.get("X-Run-Token", "")
            if not secrets.compare_digest(sent.encode("utf8"), state.token.encode("utf8")):
                raise _Refused(403, "this request does not carry the viewer's run token; reload the page")

        def _redirect(self, to: str, status: int = 301) -> None:
            self.send_response(status)
            self.send_header("Location", to)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _guarded(self, answer: Callable[[], None]) -> None:
            host = _hostname(self.headers.get("Host"))
            if state.loopback and host not in LOOPBACK_NAMES:
                self._json(403, {"error": "this viewer answers only this computer, at 127.0.0.1 or localhost"})
                return
            try:
                answer()
            except _Refused as refusal:
                self._json(refusal.status, refusal.payload, refusal.headers)
            except (PreviewError, FocusError) as refusal:
                self._json(400, {"error": str(refusal)})
            except ToolError as refusal:
                self._json(500, {"error": str(refusal)})
            except Exception as error:  # noqa: BLE001 -- a sentence beats a dropped connection
                self._json(500, {"error": f"the viewer could not answer: {error}"})

        def do_GET(self) -> None:  # noqa: N802 -- the name the base class dispatches on
            self._guarded(self._get)

        def do_POST(self) -> None:  # noqa: N802
            self._guarded(self._post)

        # -- GET -------------------------------------------------------------------------------

        def _get(self) -> None:
            parts = urlsplit(self.path)
            path, query = parts.path, parse_qs(parts.query)
            if path == "/":
                self._html(_served(_home(state), state.token))
            elif path == "/api/pipelines":
                self._json(200, _listing(state, state.project()))
            elif path == "/api/whoami":
                self._json(200, {"app": VIEWER_APP, "project": str(state.root)})
            elif path == "/actions" or path.startswith("/actions/"):
                self._action_route(path.split("/")[2:], query)
            elif path == "/catalog/":
                self._html(_catalog_page())
            elif path == "/catalog":
                self._redirect("/catalog/")
            elif path == OPEN_LOCATION:
                raise _Refused(405, "opening a file's location is an action: send it as a POST", {"Allow": "POST"})
            elif not path.startswith("/"):
                raise _Refused(404, "no such page")
            else:
                self._pipeline_route(path.split("/")[1:], query)

        def _pipeline_route(self, segments: list[str], query: Mapping[str, list[str]]) -> None:
            project = state.project()
            name, rest = segments[0], segments[1:]
            if name in project.chains:
                self._chain_route(project, name, rest)
                return
            entry = project.pipelines.get(name)
            if entry is None:
                raise _Refused(404, f"no pipeline {name!r} in this project")
            if not rest:
                self._redirect(f"/{name}/")
                return
            if rest == ["api", "plan"]:
                self._require_token()
                self._json(200, _plan(project, entry, state.opens))
                return
            if rest == ["api", "progress"]:
                self._json(200, _pipeline_progress(state, project, entry))
                return
            if len(rest) == 2 and rest[0] == "api" and rest[1] in FILE_APIS:
                self._require_token()
                self._file_api(rest[1], project, entry, query)
                return
            slot = None
            if rest[0] in SLOTS:
                slot, rest = rest[0], rest[1:]
                if not rest:
                    self._redirect(f"/{name}/{slot}/")
                    return
            good, failed = project_runs(project, name)
            record = {"good": good, "failed": failed, None: latest(good, failed)}[slot]
            if rest == [""] and slot is None and _has_page_or_kept(good, failed, project):
                # A page's api/ requests are relative, so serving it from its slot keeps them on its run.
                self._redirect(f"/{name}/{'failed' if record is failed else 'good'}/", 303)
            elif rest == [""]:
                self._run_page(project, entry, record, slot, good if record is failed else None)
            elif len(rest) == 2 and rest[0] == "api" and rest[1] in SLOT_APIS:
                if record is None:
                    raise _Refused(404, f"pipeline '{name}' has no saved run here")
                self._slot_api(rest[1], record, entry, query)
            else:
                raise _Refused(404, f"no page {'/'.join(segments)!r}")

        def _chain_route(self, project: Project, name: str, rest: list[str]) -> None:
            """A chain's page, the plan its form asks for, and how a run started there is going.

            The plan loads the chain's pipelines, which may run project code, so it needs the run
            token, and so does the progress. A run itself is a POST to /api/run-chain.
            """
            from .chain_page import chain_page
            from .chain_web import ChainRefused, asked_values, chain_plan, progress, running

            # Blank values are kept: a blank list parameter is the empty list.
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            if not rest:
                self._redirect(f"/{name}/")
            elif rest == [""]:
                found = state.env_file
                shown = chain_page(
                    project, name, running(state, name), found.from_file if found else (), found.shown if found else None
                )
                self._html(_served(shown, state.token))
            elif rest == ["api", "plan"]:
                self._require_token()
                self._json(200, chain_plan(project, name, asked_values(query)))
            elif rest == ["api", "progress"]:
                self._require_token()
                try:
                    self._json(200, progress(state, name, _one(query, "since"), project))
                except ChainRefused as refusal:
                    raise _Refused(refusal.status, str(refusal), **refusal.extra) from refusal
            else:
                raise _Refused(404, f"no page {'/'.join([name, *rest])!r}")

        def _run_page(
            self,
            project: Project,
            entry: PipelineEntry,
            record: RunRecord | None,
            slot: str | None,
            kept: RunRecord | None,
        ) -> None:
            """A run's saved page with the run bar in it, or the pipeline's page when there is none to show."""
            if record is None and slot is not None:
                raise _Refused(404, f"pipeline '{entry.name}' has no {slot} run saved")
            live = _pipeline_progress(state, project, entry)["live"]
            running = state.running(entry.name) or (live is not None and live["state"] == RUNNING)
            saved = _saved_page(record, run_files(record, project.runs_storage)) if record is not None else None
            environment = state.environment(pipeline_needs(entry))
            if saved is None:
                self._html(_served(_pipeline_page(project, entry, record, running, kept, environment, live), state.token))
                return
            runbar = _runbar(entry.name, running, kept, _stored_line(record), environment, live)
            self._html(_served(saved, state.token, runbar))

        def _file_api(self, what: str, project: Project, entry: PipelineEntry, query: Mapping[str, list[str]]) -> None:
            """A file's facts, or its first rows. The query names a step and a setting, never a path."""
            named = _named(project, entry, _one(query, "step"), _one(query, "setting"))
            if what == "file":
                self._json(200, facts(named, project.root, opens=state.opens))
                return
            sheet = query.get("sheet")
            try:
                self._json(200, preview(named, sheet[0] if sheet else None))
            except FileRefused as refusal:
                raise _Refused(404, str(refusal)) from refusal

        def _slot_api(self, what: str, record: RunRecord, entry: PipelineEntry, query: Mapping[str, list[str]]) -> None:
            fetch = run_files(record, state.project().runs_storage)
            self._send(*_run_api(what, replace(record, pipeline=entry.name), entry.focus, query, fetch))

        # -- POST ------------------------------------------------------------------------------

        def _post(self) -> None:
            actions = {
                "/api/run": self._start,
                "/api/run-chain": self._start_chain,
                "/api/action": self._start_action,
                OPEN_LOCATION: self._open,
            }
            act = actions.get(urlsplit(self.path).path)
            if act is None:
                raise _Refused(404, f"this viewer takes a POST only for {' and '.join(actions)}")
            origin = self.headers.get("Origin")
            if origin is not None:
                allowed = set(LOOPBACK_NAMES)
                if not state.loopback:
                    allowed.add(_hostname(self.headers.get("Host")) or "")
                if _hostname(origin) not in allowed:
                    raise _Refused(403, "this viewer acts only on requests from its own pages")
            self._require_token()
            body = self._body()
            act(body)

        def _body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError as missing:
                self.close_connection = True
                raise _Refused(411, "send the request's length") from missing
            if not 0 <= length <= MAX_BODY:
                self.close_connection = True
                raise _Refused(413, f"a run request is at most {MAX_BODY} bytes")
            try:
                body = json.loads(self.rfile.read(length))
            except (ValueError, UnicodeDecodeError) as bad:
                raise _Refused(400, "the request is not JSON") from bad
            if not isinstance(body, dict):
                raise _Refused(400, "the request must be a JSON object")
            return body

        def _start(self, body: Mapping[str, Any]) -> None:
            project = state.project()
            name = body.get("pipeline")
            entry = project.pipelines.get(name) if isinstance(name, str) else None
            if entry is None:
                raise _Refused(404, f"no pipeline {name!r} in this project")
            kind = body.get("kind")
            if kind not in KINDS:
                raise _Refused(400, "kind must be 'preview' or 'real'")
            if state.running(entry.name):
                raise _Refused(409, f"pipeline '{entry.name}' is already running")
            digest = None
            if kind == "real":
                digest = body.get("digest")
                if body.get("confirm") != entry.name:
                    raise _Refused(400, f"type the pipeline name, {entry.name}, to confirm a real run")
                if not isinstance(digest, str):
                    raise _Refused(400, "a real run needs the digest of the writes that were confirmed")
                plan = _plan(project, entry, state.opens)
                if plan["problem"] is not None:
                    raise _Refused(409, plan["problem"], plan=plan)
                if digest != plan["digest"]:
                    raise _Refused(
                        409, "what this pipeline writes has changed since it was shown. Look again.", plan=plan
                    )
            holder = outside_holds(project).get(f"pipeline:{entry.name}")
            if holder is not None:
                raise _Refused(409, f"pipeline '{entry.name}' is being run by {holder}. Wait for it to end.")
            refused = state.claim(entry.name, kind, entry.steps)
            if refused is not None:
                raise _Refused(409, refused)
            _run_in_background(state, project, entry, kind, digest)
            self._json(202, {"started": True})

        def _start_chain(self, body: Mapping[str, Any]) -> None:
            """Start a chain's real run from its page. chain_web.py checks the request."""
            from .chain_web import ChainRefused, start_chain

            try:
                start_chain(state, state.project(), body)
            except ChainRefused as refusal:
                raise _Refused(refusal.status, str(refusal), **refusal.extra) from refusal
            self._json(202, {"started": True})

        def _start_action(self, body: Mapping[str, Any]) -> None:
            """Start a project action's preview or real run. action_web.py checks the request."""
            try:
                start_action(state, state.project(), body)
            except ActionRefused as refusal:
                raise _Refused(refusal.status, str(refusal)) from refusal
            self._json(202, {"started": True})

        def _action_route(self, segments: list[str], query: Mapping[str, list[str]]) -> None:
            """An action's page, ``/actions/<name>/``, and its progress, ``/actions/<name>/api/progress``."""
            project = state.project()
            if not segments or segments == [""]:
                self._redirect("/")
                return
            name, rest = segments[0], segments[1:]
            action = project.actions.get(name)
            if action is None:
                raise _Refused(404, f"no action {name!r} in this project")
            if not rest:
                self._redirect(f"/actions/{name}/")
            elif rest == [""]:
                self._html(_served(action_page(project, action), state.token))
            elif rest == ["api", "progress"]:
                # What a script prints can name things a page elsewhere must not read, so it needs the token.
                self._require_token()
                self._json(200, action_progress(state, project, action, _whole(query, "since", 0)))
            else:
                raise _Refused(404, f"no page {'/'.join(['actions', *segments])!r}")

        def _open(self, body: Mapping[str, Any]) -> None:
            """Show a file a step names in this machine's file manager, and say what was done."""
            project = state.project()
            name = body.get("pipeline")
            entry = project.pipelines.get(name) if isinstance(name, str) else None
            if entry is None:
                raise _Refused(404, f"no pipeline {name!r} in this project")
            target = _target(_named(project, entry, body.get("step"), body.get("setting")))
            opened = state.reveal(target)
            self._json(
                200,
                {
                    "opened": opened.opened,
                    "message": opened.message,
                    "path": target.path,
                    "command": list(opened.command or ()),
                },
            )

    return Handler


# ---------------------------------------------------------------------------
# One saved run, wherever it is kept: the command's `view --run`
# ---------------------------------------------------------------------------


def _one_run_page(record: RunRecord, fetch: Fetch) -> bytes:
    """The run's own page with the line saying where it is kept, or a short page when it was saved without one."""
    stored = f'<p class="banner kept stored">This run is kept in <code>{_e(record.saved_to)}</code>.</p>'
    saved = _saved_page(record, fetch)
    if saved is not None:
        return _served(saved, "", f'<div class="runbar">{stored}</div>')
    if record.outcome == "refused":
        happened = "This run was refused before any step ran."
    else:
        happened = "This run was saved without a page to show."
    told = f'<pre class="message">{_e(record.message)}</pre>' if record.message else ""
    data = {"pipeline": record.pipeline, "title": record.pipeline, "last": None}
    markup = page(
        "pipeline", scripts=(), name=_e(record.pipeline), title=_e(record.pipeline), happened=_e(happened),
        messages=told, runbar=stored, pagedata=page_data(data),
    )
    return markup.encode("utf-8")


def _one_run_handler(record: RunRecord, fetch: Fetch, loopback: bool) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_: Any) -> None:
            """Quiet: a line per request is noise for one reader."""

        def end_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            super().end_headers()

        def _send(self, status: int, body: bytes, kind: str, headers: Mapping[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 -- the name the base class dispatches on
            if loopback and _hostname(self.headers.get("Host")) not in LOOPBACK_NAMES:
                self._send(*_as_json(403, {"error": "this viewer answers only this computer, at 127.0.0.1 or localhost"}))
                return
            try:
                self._send(*self._answer())
            except _Refused as refusal:
                status, body, kind, _ = _as_json(refusal.status, refusal.payload)
                self._send(status, body, kind, refusal.headers)
            except (PreviewError, FocusError) as refusal:
                self._send(*_as_json(400, {"error": str(refusal)}))
            except ToolError as refusal:
                self._send(*_as_json(500, {"error": str(refusal)}))
            except Exception as error:  # noqa: BLE001 -- a sentence beats a dropped connection
                self._send(*_as_json(500, {"error": f"the viewer could not answer: {error}"}))

        def _answer(self) -> Answer:
            parts = urlsplit(self.path)
            path, query = parts.path, parse_qs(parts.query)
            if path in ("/", "/index.html"):
                return 200, _one_run_page(record, fetch), "text/html; charset=utf-8", {}
            if path == "/api/whoami":
                return _as_json(200, {"app": VIEWER_APP, "run": record.saved_to})
            what = path[len("/api/"):] if path.startswith("/api/") else ""
            if what in SLOT_APIS:
                return _run_api(what, record, None, query, fetch)
            raise _Refused(
                404,
                f"no page {path!r}: this viewer shows the one run kept in {record.saved_to}. Open the project's "
                f"viewer to run pipelines or look at the files a step names.",
            )

    return Handler


def start_run_server(
    where: str, *, settings: Mapping[str, Any] | None = None, host: str = "127.0.0.1", port: int = 0
) -> ViewerServer:
    """Serve one saved run, read only, from a background thread, and return at once.

    ``where`` is the run's own folder on this computer, or its folder's address in storage, as a save
    reports it in ``saved_to``. ``settings`` are the storage's sign-in settings, such as a project's
    runs_storage. Refused with a ProjectError, before anything listens, when no saved run is there.
    A run in storage is opened from its complete.json; each other file is fetched when the page asks.
    """
    record = open_run(where, settings)
    try:
        fetch = run_files(record, settings)
    except ToolError as refusal:
        raise ProjectError(str(refusal)) from refusal

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        daemon_threads = True

    httpd = Server((host, port), _one_run_handler(record, fetch, _is_loopback(host)))
    thread = threading.Thread(target=httpd.serve_forever, name="etl-run-viewer", daemon=True)
    thread.start()
    return ViewerServer(httpd, thread, "", host)
