"""The viewer's side of project actions: an action's page, starting a run, and its progress.

``server.py`` routes ``/actions/<name>/`` and ``POST /api/action`` here. Everything an action runs
is in ``actions.py``; this module draws the form, checks a request against the settings, and keeps
the output of a run in progress for the page to read.

Why: docs/design/viewer.md#actions-a-projects-own-scripts-started-from-the-viewer
"""

from __future__ import annotations

import secrets
import threading
from datetime import datetime, timezone
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from .actions import (
    KINDS,
    MAX_LINES,
    RUNNING_FILE,
    Action,
    ActionInput,
    ActionRecord,
    _folder,
    arguments,
    command_words,
    last_action_runs,
    run_action,
    still_running,
)
from .assets import escape as _e
from .assets import page, page_data
from .project import Project
from .project_settings import SETTINGS_FILE, ProjectError

__all__ = ["ActionRefused", "action_page", "action_progress", "actions_section", "outside_holds", "start_action"]


class ActionRefused(Exception):
    """A request about an action the server answers with ``status`` and the message."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class _Server(Protocol):
    """The parts of the server's state an action uses."""

    lock: threading.Lock
    action_progress: dict[str, dict[str, Any]]
    approved: dict[str, _Approval]

    def hold(self, keys: Any, by: str) -> str | None: ...

    def release(self, by: str) -> None: ...


@dataclass(frozen=True)
class _Approval:
    """A preview that ended well: its id, the inputs as the page sent them, and the command and the words
    the inputs gave. A change to either asks for a new preview."""

    id: str
    inputs: Mapping[str, Any]
    words: tuple[tuple[str, ...], tuple[str, ...]]


# ---------------------------------------------------------------------------
# The home page's list and an action's page
# ---------------------------------------------------------------------------


def _when(text: str | None) -> str:
    return text[:16].replace("T", " ") if text else ""


def _latest(project: Project, name: str) -> ActionRecord | None:
    saved = last_action_runs(project.runs_folder, name)
    return max(saved.values(), key=lambda record: _moment(record.started), default=None)


def _moment(text: str) -> datetime:
    """A saved time as a moment, so two times taken either side of a clock change still compare right."""
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)
    return moment if moment.tzinfo else moment.astimezone()


def actions_section(project: Project | None) -> str:
    """The home page's list of actions, with each one's latest run. Nothing when there are none."""
    if project is None or not project.actions:
        return ""
    rows = []
    for name, action in project.actions.items():
        last = _latest(project, name)
        note = f'<p class="note">{_e(action.problem)}</p>' if action.problem else ""
        outcome = last.outcome if last else "never"
        said = f"{last.outcome} ({'preview' if last.kind == 'preview' else 'real run'})" if last else "never run"
        rows.append(
            "<tr>"
            f'<td><a href="/actions/{_e(name)}/">{_e(action.title)}</a><code>{_e(name)}</code>{note}</td>'
            f"<td>{_e(_when(last.started if last else None))}</td>"
            f'<td class="outcome {_e(outcome)}"><span class="tag {_e(outcome)}">{_e(said)}</span></td>'
            "</tr>"
        )
    return (
        '<h2 class="actions">Actions</h2><p class="hint">An action runs one of this project\'s own scripts, with '
        "the checks it makes before and after. Open one to fill in its form, preview it and run it.</p>"
        '<div class="card"><table class="pipelines actions"><thead><tr><th>Action</th><th>Last run</th>'
        f"<th>Outcome</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        '<h2 class="chains">Pipelines</h2>'
    )


def _field(entry: ActionInput) -> str:
    """One labelled field of the form. Its ``data-input`` is the input's name."""
    ident = f"input-{entry.name}"
    default = "" if entry.default is None else entry.default
    common = f'id="{_e(ident)}" name="{_e(entry.name)}" data-input="{_e(entry.name)}"'
    if entry.type == "switch":
        checked = " checked" if default is True else ""
        control = f'<input type="checkbox" {common}{checked}>'
    elif entry.type == "choice":
        blank = '<option value=""></option>' if entry.optional or default == "" else ""
        options = "".join(
            f'<option value="{_e(one)}"{" selected" if one == default else ""}>{_e(one)}</option>' for one in entry.choices
        )
        control = f"<select {common}>{blank}{options}</select>"
    else:
        kind = "date" if entry.type == "date" else "text"
        hint = {
            "folder": "a folder, from the project folder",
            "number": "a number",
        }.get(entry.type, "")
        placeholder = f' placeholder="{_e(hint)}"' if hint else ""
        mode = ' inputmode="decimal"' if entry.type == "number" else ""
        control = f'<input type="{kind}" {common} value="{_e(default)}"{placeholder}{mode}>'
    optional = '<span class="optional">optional</span>' if entry.optional and entry.type != "switch" else ""
    help_line = f'<p class="help">{_e(entry.help)}</p>' if entry.help else ""
    return (
        f'<div class="field"><label for="{_e(ident)}">{_e(entry.name.replace("_", " "))}{optional}</label>'
        f"{control}{help_line}</div>"
    )


def action_page(project: Project, action: Action) -> str:
    """The page for one action: its form, its Preview and Run buttons, and room for its output."""
    settings = project.settings_path.name if project.settings_path else SETTINGS_FILE
    chainline = ""
    if action.chain is not None:
        chainline = (
            f'<p class="hint">It runs the chain <a href="/{_e(action.chain)}/">{_e(action.chain)}</a>. '
            "The chain's page shows how each of its pipelines did in the latest run.</p>"
        )
    problem = f'<pre class="message">{_e(action.problem)}</pre>' if action.problem else ""
    fields = "".join(_field(entry) for entry in action.inputs) or '<p class="noinputs">This action takes no inputs.</p>'
    buttons = ""
    if action.preview is not None:
        buttons += '<button type="button" class="btn primary" data-act="preview">Preview</button>'
    buttons += '<button type="button" class="btn" data-act="real">Run&hellip;</button>'
    if action.preview is not None:
        hint = (
            "Preview runs the command with "
            f"<code>{_e(' '.join(action.preview))}</code> added, which only shows what it would do. Run opens once "
            "a preview with the same inputs has ended well, and asks you to type the action's name."
        )
    else:
        hint = "Run asks you to type the action's name, then runs the command for real."
    shown = " ".join(action.command) if action.command else "nothing"
    return page(
        "action",
        scripts=("runbar", "action"),
        title=_e(action.title),
        name=_e(action.name),
        settings=_e(settings),
        command=_e(shown),
        chainline=chainline,
        problem=problem,
        fields=fields,
        buttons=buttons,
        hint=hint,
        pagedata=page_data(
            {
                "action": action.name,
                "title": action.title,
                "preview": action.preview is not None,
                "chain": action.chain,
                "runs": action.problem is None,
            }
        ),
    )


# ---------------------------------------------------------------------------
# Starting a run and following it
# ---------------------------------------------------------------------------


def _holder(name: str) -> str:
    return f"action '{name}'"


def outside_holds(project: Project) -> dict[str, str]:
    """What real runs started by an earlier viewer, and still running, would hold: ``"pipeline:<name>"``
    and ``"chain:<name>"``, each with who holds it. The server's own holds cover its own runs."""
    found: dict[str, str] = {}
    for action in project.actions.values():
        if action.problem or action.chain is None:
            continue
        earlier = still_running(project.runs_folder, action.name)
        if earlier is not None and earlier["kind"] == "real":
            for key in _held_keys(project, action, "real")[1:]:
                found[key] = f"action '{action.name}', started by an earlier viewer"
    return found


def _held_keys(project: Project, action: Action, kind: str) -> list[str]:
    """What a run holds: always the action; for a real run, also its chain and the chain's pipelines."""
    keys = [f"action:{action.name}"]
    if kind == "real" and action.chain is not None:
        keys.append(f"chain:{action.chain}")
        from ..chains.chain_file import ChainError, read_chain_file

        try:
            keys += [f"pipeline:{member.name}" for member in read_chain_file(project.chains[action.chain]).members]
        except (ChainError, KeyError):
            pass
    return keys


def start_action(state: _Server, project: Project, body: Mapping[str, Any]) -> None:
    """Check a request to run an action and start it on a thread of its own. Raises ActionRefused."""
    name = body.get("action")
    action = project.actions.get(name) if isinstance(name, str) else None
    if action is None:
        raise ActionRefused(404, f"no action {name!r} in this project")
    if action.problem:
        raise ActionRefused(409, action.problem)
    kind = body.get("kind")
    if kind not in KINDS:
        raise ActionRefused(400, "kind must be 'preview' or 'real'")
    inputs = body.get("inputs", {})
    if not isinstance(inputs, Mapping) or not all(isinstance(v, str | bool) for v in inputs.values()):
        raise ActionRefused(400, "inputs must be an object of names and values")
    try:
        words = command_words(action, kind, inputs)
        given = arguments(action, inputs)
    except ProjectError as refusal:
        raise ActionRefused(400, str(refusal)) from refusal
    if kind == "real":
        if body.get("confirm") != action.name:
            raise ActionRefused(400, f"type the action name, {action.name}, to confirm a real run")
        if action.preview is not None:
            with state.lock:
                approval = state.approved.get(action.name)
            if approval is None or body.get("preview") != approval.id or approval.words != (action.command, given):
                raise ActionRefused(
                    409,
                    f"Preview '{action.title}' with these inputs first, and check what it prints. "
                    "Run opens when the preview ends well.",
                )
    by = _holder(action.name)
    refused = state.hold(_held_keys(project, action, kind), by)
    if refused is not None:
        raise ActionRefused(409, refused)
    try:
        earlier = still_running(project.runs_folder, action.name)
    except Exception:
        state.release(by)
        raise
    if earlier is not None:
        state.release(by)
        marker = _folder(project.runs_folder, action.name) / RUNNING_FILE
        raise ActionRefused(
            409,
            f"A {'preview' if earlier['kind'] == 'preview' else 'real run'} of '{action.title}' started at "
            f"{_when(earlier.get('started'))} by an earlier viewer is still running. Wait for it to end. If you are "
            f"sure nothing of it is still running, delete {marker} and try again.",
        )
    with state.lock:
        # One preview, one real run: a real run uses up the preview it was confirmed from, and a new
        # preview replaces whatever was approved before.
        state.approved.pop(action.name, None)
        state.action_progress[action.name] = {
            "state": "running",
            "kind": kind,
            "lines": [],
            "dropped": 0,
            "started": None,
            "finished": None,
            "exit_code": None,
            "message": None,
            "inputs": dict(inputs),
        }
    try:
        threading.Thread(
            target=_work,
            args=(state, project, action, kind, words, given, dict(inputs)),
            name=f"etl-action-{action.name}",
            daemon=True,
        ).start()
    except BaseException:
        with state.lock:
            state.action_progress[action.name].update(state="failed", message="the viewer could not start the run")
        state.release(by)
        raise


def _work(
    state: _Server,
    project: Project,
    action: Action,
    kind: str,
    words: tuple[str, ...],
    given: tuple[str, ...],
    inputs: dict[str, Any],
) -> None:
    def line(text: str) -> None:
        with state.lock:
            now = state.action_progress[action.name]
            now["lines"].append(text)
            if len(now["lines"]) > MAX_LINES:
                del now["lines"][0]
                now["dropped"] += 1

    try:
        record = run_action(project.root, project.runs_folder, action, kind, words, on_line=line)
        with state.lock:
            state.action_progress[action.name].update(
                state=record.outcome,
                started=record.started,
                finished=record.finished,
                exit_code=record.exit_code,
                message=record.message,
            )
            if kind == "preview" and record.outcome == "finished":
                state.approved[action.name] = _Approval(secrets.token_urlsafe(12), inputs, (action.command, given))
    except ProjectError as refusal:
        with state.lock:
            state.action_progress[action.name].update(state="refused", message=str(refusal))
    except Exception as error:  # noqa: BLE001 -- a run must never be left showing as running
        with state.lock:
            state.action_progress[action.name].update(state="failed", message=f"the viewer could not finish the run: {error}")
    finally:
        state.release(_holder(action.name))


def action_progress(state: _Server, project: Project, action: Action, since: int) -> dict[str, Any]:
    """The run in progress, or the last one this viewer ran, or the last one saved, from line ``since`` on.

    ``first`` is the number of the first line given and ``next`` the number after the last, counted
    from the run's first line, so the page asks only for what it has not shown.
    """
    with state.lock:
        now = state.action_progress.get(action.name)
        now = None if now is None else {**now, "lines": list(now["lines"])}
        approval = state.approved.get(action.name)
    earlier = still_running(project.runs_folder, action.name) if now is None else None
    if earlier is not None:
        now = {"state": "running", "kind": earlier["kind"], "lines": list(earlier["lines"]),
               "dropped": earlier["dropped"], "started": earlier.get("started"), "finished": None, "exit_code": None,
               "message": "This run was started by an earlier viewer. It is still running."}
    if now is None:
        last = _latest(project, action.name)
        if last is None:
            now = {"state": "idle", "kind": None, "lines": [], "dropped": 0, "started": None, "finished": None,
                   "exit_code": None, "message": None}
        else:
            now = {"state": last.outcome, "kind": last.kind, "lines": list(last.lines), "dropped": last.dropped,
                   "started": last.started, "finished": last.finished, "exit_code": last.exit_code,
                   "message": last.message, "saved": True}
    dropped = now.pop("dropped")
    lines = now.pop("lines")
    now.pop("inputs", None)
    first = max(since, dropped)
    shown = lines[first - dropped :]
    return {
        **now,
        "saved": now.get("saved", False),
        "first": first,
        "lines": shown,
        "next": dropped + len(lines),
        "approved": {"id": approval.id, "inputs": dict(approval.inputs)} if approval is not None else None,
    }
