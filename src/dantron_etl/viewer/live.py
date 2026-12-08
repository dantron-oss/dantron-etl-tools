"""Live progress: what a run of a pipeline or a chain is doing now, in a small file the viewer reads.

Each run writes one file while it goes, in ``.live`` in the folder its runs are saved in on this
computer: beside the chain locks, and in the project's local work folder when the runs are kept in
storage. It holds names, states, step ids, row counts, times and the process id. Never a row's
values, a message, a setting or an environment value. The viewer reads it each time the page asks, so a run
started from the command line, or from a viewer that has since closed, shows on the page too.

The file is written whole, to a temporary file first and then moved into place, so a reader never
sees half of it. It is written at most about ten times a second, and the last state always. A
file that cannot be written never stops the run: a warning is logged once.

When the run ends the file is marked with how it ended and where the run was saved, and stays a
while so the page can say so. A file whose run says it is still going, but whose process has gone
from this computer, is shown as stopped without finishing.

Why: docs/design/viewer.md#live-progress
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import socket
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..storage import is_remote
from ..trace import StepEvent

__all__ = [
    "KEEP_ENDED",
    "LIVE_FOLDER",
    "MIN_GAP",
    "ChainLive",
    "LiveFile",
    "PipelineLive",
    "chain_view",
    "live_folder",
    "new_live_id",
    "pipeline_view",
    "read_live",
]

#: The folder in the runs folder that holds the live files. A pipeline's name never starts with a dot.
LIVE_FOLDER = ".live"
#: The shape of a live file. A reader skips a file of another shape.
FORMAT = 1
#: The least time between two writes of one file, in seconds: about ten writes a second at most.
MIN_GAP = 0.1
#: How long the file of a run that has ended is kept, in seconds, so the page can say how it ended.
KEEP_ENDED = 3600.0
#: What a run can be doing. Every state but RUNNING means it has ended.
RUNNING, FINISHED, FAILED, REFUSED, STOPPED = "running", "finished", "failed", "refused", "stopped"
#: What a pipeline of a chain can be doing in the chain's run.
WAITING, SKIPPED, NOT_IN_RUN = "waiting", "skipped", "not in this run"

_log = logging.getLogger(__name__)


def live_folder(runs_folder: Path | str) -> Path:
    """Where a project's live files are: ``<runs folder>/.live``, given the project's ``runs_folder``,
    which is always on this computer."""
    return Path(runs_folder) / LIVE_FOLDER


def new_live_id() -> str:
    """A name for one run's live file, unique on this computer: the moment, then a random part."""
    return f"{datetime.now().strftime('%Y%m%dT%H%M%S%f')}-{secrets.token_hex(3)}"


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _path(runs_folder: Path | str, what: str, name: str, live_id: str) -> Path:
    return live_folder(runs_folder) / f"{what}.{name}.{live_id}.json"


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _replace(source: Path, target: Path, tries: int = 5) -> None:
    """Move ``source`` over ``target``. On Windows a reader holding ``target`` open makes this fail for
    a moment, so it is tried again a few times before giving up."""
    for left in range(tries, 0, -1):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if left == 1:
                raise
            time.sleep(0.01)


def _write(path: Path, data: Mapping[str, Any]) -> None:
    """Write ``data`` to ``path`` whole: to a temporary file beside it first, then moved into place.

    The file is for its owner only, as everything a run keeps is.
    """
    from .runs import _OWNER_ONLY_FILE, _make_folder, _owner_only

    _make_folder(path.parent)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        handle = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, _OWNER_ONLY_FILE)
        with os.fdopen(handle, "wb") as out:
            out.write(json.dumps(data, separators=(",", ":")).encode("utf8"))
        _owner_only(temporary, _OWNER_ONLY_FILE)
        _replace(temporary, path)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)


class LiveFile:
    """One run's live file. ``put`` hands it the whole state; it is written at most once every
    ``gap`` seconds, and a state held back is written once the gap has passed. ``put(..., final=True)``
    writes at once and ends the file: nothing is written after it.

    A write that fails is logged once and never raised.
    """

    def __init__(self, path: Path, *, gap: float | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.path = path
        self.gap = MIN_GAP if gap is None else gap
        self.clock = clock
        #: How many times the file was written. Read by the tests.
        self.writes = 0
        self._lock = threading.Lock()
        self._data: Mapping[str, Any] | None = None
        self._dirty = False
        self._last = float("-inf")
        self._timer: threading.Timer | None = None
        self._closed = False
        self._warned = False

    def put(self, data: Mapping[str, Any], *, final: bool = False) -> None:
        with self._lock:
            if self._closed:
                return
            self._data, self._dirty = data, True
            wait = self._last + self.gap - self.clock()
            if final or wait <= 0:
                self._flush()
            elif self._timer is None:
                self._timer = threading.Timer(wait, self._later)
                self._timer.daemon = True
                self._timer.start()
            if final:
                self._closed = True
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None

    def _later(self) -> None:
        with self._lock:
            self._timer = None
            if self._closed or not self._dirty:
                return
            # A state may have been written at once since this timer started: wait out the rest of
            # the gap from that write instead of writing again inside it.
            wait = self._last + self.gap - self.clock()
            if wait > 0:
                self._timer = threading.Timer(wait, self._later)
                self._timer.daemon = True
                self._timer.start()
            else:
                self._flush()

    def _flush(self) -> None:
        """Write what is held. Called with the lock held."""
        assert self._data is not None
        self._last = self.clock()
        try:
            _write(self.path, self._data)
        except OSError as error:
            if not self._warned:
                self._warned = True
                _log.warning("the run's live progress could not be written to %s: %s", self.path, error)
            return
        self._dirty = False
        self.writes += 1


def _host() -> str:
    return socket.gethostname()


def _clear_ended(runs_folder: Path | str, what: str, name: str) -> None:
    """Remove the files of earlier runs of ``name`` that have ended. A file whose run still goes stays."""
    for path in live_folder(runs_folder).glob(f"{what}.{name}.*.json"):
        data = _load(path)
        if data is None or data.get("state") != RUNNING:
            with contextlib.suppress(OSError):
                path.unlink()


def _sink_safely(follow: Callable[[], None]) -> None:
    """Run ``follow``, logging rather than raising: live progress never stops a run."""
    try:
        follow()
    except Exception as error:  # noqa: BLE001 -- live progress must never stop a run
        _log.warning("the run's live progress could not be followed: %s", error)


class PipelineLive:
    """Follows one pipeline's run and keeps its live file up to date. Hand it to the runner as a sink.

    ``order`` is every step the run will run, in the order it runs them, so the step running now is
    the first one that has not ended.
    """

    def __init__(
        self,
        runs_folder: Path | str,
        name: str,
        kind: str,
        order: Sequence[str],
        *,
        chain: str | None = None,
        live_id: str | None = None,
        gap: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.live_id = live_id or new_live_id()
        with contextlib.suppress(OSError):
            _clear_ended(runs_folder, "pipeline", name)
        self.file = LiveFile(_path(runs_folder, "pipeline", name, self.live_id), gap=gap, clock=clock)
        self._order = tuple(order)
        self._steps: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {
            "format": FORMAT,
            "what": "pipeline",
            "pipeline": name,
            "kind": kind,
            "chain": chain,
            "id": self.live_id,
            "pid": os.getpid(),
            "host": _host(),
            "state": RUNNING,
            "started": _now(),
            "updated": _now(),
            "ended": None,
            "order": list(self._order),
            "running_step": self._order[0] if self._order else None,
            "running_since": _now(),
            "steps": self._steps,
            "failed_step": None,
            "saved_to": None,
        }
        self._put()

    def _put(self, final: bool = False) -> None:
        self._data["updated"] = _now()
        snapshot = {**self._data, "steps": [dict(one) for one in self._steps]}
        self.file.put(snapshot, final=final)

    def __call__(self, event: StepEvent) -> None:
        _sink_safely(lambda: self._step(event))

    def _step(self, event: StepEvent) -> None:
        failed = event.level == "error" and event.error is not None
        outputs: dict[str, int] = {}
        for shape in event.outputs:
            outputs[shape.port.port] = outputs.get(shape.port.port, 0) + int(shape.rows)
        with self._lock:
            self._steps.append(
                {
                    "step": event.step_id,
                    "tool": event.tool,
                    "state": FAILED if failed else FINISHED,
                    "rows_in": sum(int(shape.rows) for shape in event.inputs) if event.inputs else None,
                    "rows_out": outputs,
                    "ms": round(event.duration_ms, 1),
                    "cached": bool(event.cached),
                }
            )
            ended = {one["step"] for one in self._steps}
            following = next((step for step in self._order if step not in ended), None)
            self._data["running_step"] = None if failed else following
            self._data["running_since"] = _now()
            if failed:
                self._data["failed_step"] = event.step_id
            self._put()

    def end(self, state: str, *, failed_step: str | None = None, saved_to: str | None = None) -> None:
        """Mark the run ended, with how it ended and where it was saved. Always written."""

        def ending() -> None:
            with self._lock:
                self._data.update(state=state, ended=_now(), running_step=None, running_since=None, saved_to=saved_to)
                if failed_step is not None:
                    self._data["failed_step"] = failed_step
                self._put(final=True)

        _sink_safely(ending)


class ChainLive:
    """Follows one chain's run and keeps its live file up to date: each pipeline's state and times.

    Each pipeline of the chain writes its own file as it runs; ``started`` records its name, so a
    reader finds the step it is on.
    """

    def __init__(
        self,
        runs_folder: Path | str,
        name: str,
        title: str,
        order: Sequence[str],
        covered: Iterable[str],
        max_parallel: int,
        *,
        gap: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        with contextlib.suppress(OSError):
            _clear_ended(runs_folder, "chain", name)
        self.live_id = new_live_id()
        self.file = LiveFile(_path(runs_folder, "chain", name, self.live_id), gap=gap, clock=clock)
        inside = set(covered)
        self._lock = threading.Lock()
        self._members = {
            one: {
                "pipeline": one,
                "state": WAITING if one in inside else NOT_IN_RUN,
                "started": None,
                "finished": None,
                "live": None,
                "after_failed": None,
                "failed_step": None,
                "steps_ran": None,
                "steps_total": None,
            }
            for one in order
        }
        self._data: dict[str, Any] = {
            "format": FORMAT,
            "what": "chain",
            "chain": name,
            "title": title,
            "id": self.live_id,
            "pid": os.getpid(),
            "host": _host(),
            "state": RUNNING,
            "started": _now(),
            "updated": _now(),
            "ended": None,
            "max_parallel": max_parallel,
            "saved_to": None,
        }
        self._put()

    def _put(self, final: bool = False) -> None:
        self._data["updated"] = _now()
        snapshot = {**self._data, "members": [dict(one) for one in self._members.values()]}
        self.file.put(snapshot, final=final)

    def started(self, member: str, live_id: str) -> None:
        """``member`` has started, writing its own live file named ``live_id``."""

        def change() -> None:
            with self._lock:
                self._members[member].update(state=RUNNING, started=_now(), live=live_id)
                self._put()

        _sink_safely(change)

    def ended(
        self,
        member: str,
        state: str,
        *,
        after_failed: str | None = None,
        failed_step: str | None = None,
        steps_ran: int | None = None,
        steps_total: int | None = None,
    ) -> None:
        """``member`` has ended: finished, failed, or skipped because ``after_failed`` did not finish."""

        def change() -> None:
            with self._lock:
                self._members[member].update(
                    state=state, finished=_now() if state != SKIPPED else None, after_failed=after_failed,
                    failed_step=failed_step, steps_ran=steps_ran, steps_total=steps_total,
                )
                self._put()

        _sink_safely(change)

    def end(self, state: str, *, saved_to: str | None = None) -> None:
        """Mark the chain's run ended, with how it ended and where it was saved. Always written."""

        def ending() -> None:
            with self._lock:
                for member in self._members.values():
                    if member["state"] in (WAITING, RUNNING):
                        member["state"] = SKIPPED if member["state"] == WAITING else STOPPED
                self._data.update(state=state, ended=_now(), saved_to=saved_to)
                self._put(final=True)

        _sink_safely(ending)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _load(path: Path) -> dict[str, Any] | None:
    """A live file's state, or None when it is gone, half there or not a live file."""
    for _ in range(3):
        try:
            data = json.loads(path.read_bytes())
        except FileNotFoundError:
            return None
        except PermissionError:
            time.sleep(0.01)  # being replaced, on Windows: look again
            continue
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("format") == FORMAT else None
    return None


def _moment(text: Any) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.astimezone()


def _seconds_since(text: Any, now: datetime) -> float | None:
    moment = _moment(text)
    return None if moment is None else max(0.0, (now - moment).total_seconds())


def _gone(data: Mapping[str, Any]) -> bool:
    """Whether a file says its run is going, while its process is not running on this computer."""
    from ..chains.run_lock import process_alive

    pid = data.get("pid")
    return (
        data.get("state") == RUNNING
        and data.get("host") == _host()
        and isinstance(pid, int)
        and process_alive(pid) is False
    )


def _judged(path: Path, data: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """The file's state as it stands: a run whose process has gone is marked stopped, in the file too,
    and the file of a run that ended long ago is removed."""
    if _gone(data):
        data = {**data, "state": STOPPED, "ended": _now(), "running_step": None, "running_since": None}
        if data.get("what") == "chain":
            data["members"] = [
                {**one, "state": STOPPED if one.get("state") == RUNNING else SKIPPED if one.get("state") == WAITING else one.get("state")}
                for one in data.get("members") or ()
            ]
        with contextlib.suppress(OSError):
            _write(path, data)
    if data.get("state") != RUNNING:
        age = _seconds_since(data.get("ended") or data.get("updated"), now)
        if age is None or age > KEEP_ENDED:
            with contextlib.suppress(OSError):
                path.unlink()
            return None
    return data


def read_live(runs_folder: Path | str, what: str, name: str, live_id: str | None = None) -> dict[str, Any] | None:
    """The live state of ``what`` (``"pipeline"`` or ``"chain"``) ``name``: of the run named ``live_id``,
    or else of the latest run still going, or else of the latest that ended. None when there is none.

    A chain's state holds, for each of its pipelines running now, that pipeline's own state under
    ``progress``.
    """
    now = datetime.now(timezone.utc)
    folder = live_folder(runs_folder)
    pattern = f"{what}.{name}.{live_id}.json" if live_id else f"{what}.{name}.*.json"
    found = []
    for path in folder.glob(pattern):
        data = _load(path)
        if data is None or data.get("what") != what:
            continue
        judged = _judged(path, data, now)
        if judged is not None:
            found.append(judged)
    if not found:
        return None
    going = [one for one in found if one.get("state") == RUNNING]
    best = max(going or found, key=lambda one: str(one.get("started") or ""))
    if what == "chain":
        best["members"] = [
            {**one, "progress": read_live(runs_folder, "pipeline", one["pipeline"], one["live"]) if one.get("live") else None}
            for one in best.get("members") or ()
        ]
    return best


# ---------------------------------------------------------------------------
# As the page shows it
# ---------------------------------------------------------------------------


def _count(number: int) -> str:
    return f"{number:,}"


def counts_text(step: Mapping[str, Any]) -> str:
    """A finished step's rows in and out, in words: ``1,200 in, 1,150 out``. Counts only, never values."""
    parts = []
    if step.get("rows_in") is not None:
        parts.append(f"{_count(step['rows_in'])} in")
    out = step.get("rows_out") or {}
    if len(out) == 1:
        parts.append(f"{_count(next(iter(out.values())))} out")
    elif out:
        parts.append("out " + ", ".join(f"{port} {_count(rows)}" for port, rows in out.items()))
    return ", ".join(parts)


def took(seconds: float | None) -> str:
    """A length of time in words: ``42 s``, ``1 min 4 s``, ``2 h 5 min``."""
    if seconds is None:
        return ""
    whole = int(seconds)
    if whole < 60:
        return f"{whole} s"
    if whole < 3600:
        return f"{whole // 60} min {whole % 60} s"
    return f"{whole // 3600} h {whole % 3600 // 60} min"


def _clock(text: Any) -> str:
    moment = _moment(text)
    return moment.strftime("%H:%M:%S") if moment is not None else ""


def _open_link(name: str, state: str, saved_to: str | None, runs_folder: Path | None) -> str | None:
    """The viewer's own address for a pipeline's saved run, when it can open it."""
    if not saved_to:
        return None
    if is_remote(saved_to):
        return f"/{name}/"
    if runs_folder is not None:
        slot = "good" if state == FINISHED else "failed"
        try:
            if Path(saved_to).resolve() == (runs_folder / (name if slot == "good" else f"{name}.failed")).resolve():
                return f"/{name}/{slot}/"
        except OSError:
            return None
    return None


def _view_command(saved_to: str | None) -> str | None:
    """The command that opens a run kept in storage, for a reader without this viewer."""
    if not saved_to or not is_remote(saved_to):
        return None
    from ..cli import COMMAND

    return f"{COMMAND} view --run {saved_to}"


def pipeline_view(data: Mapping[str, Any] | None, runs_folder: Path | None = None) -> dict[str, Any] | None:
    """A pipeline's live state as the page shows it: one line, each step's state and counts, and the link.

    Each step is ``finished``, ``failed``, ``running`` or ``waiting``.
    """
    if data is None:
        return None
    now = datetime.now(timezone.utc)
    name = str(data.get("pipeline"))
    state = str(data.get("state"))
    order = [str(one) for one in data.get("order") or ()]
    ended = {str(one["step"]): one for one in data.get("steps") or () if isinstance(one, Mapping)}
    running_step = data.get("running_step") if state == RUNNING else None
    steps = []
    for step in order:
        if step in ended:
            one = ended[step]
            steps.append({"step": step, "state": one.get("state", FINISHED), "counts": counts_text(one)})
        elif step == running_step:
            steps.append({"step": step, "state": RUNNING, "counts": ""})
        else:
            steps.append({"step": step, "state": WAITING, "counts": ""})
    done = sum(1 for one in steps if one["state"] == FINISHED)
    total = len(order)
    elapsed = _seconds_since(data.get("started"), now) if state == RUNNING else None
    kind = "real run" if data.get("kind") == "real" else "preview"
    chain = f" in chain {data['chain']}" if data.get("chain") else ""
    saved_to = data.get("saved_to")
    if state == RUNNING:
        at = f"step {done + 1} of {total}: {running_step}" if running_step else f"all {total} steps done, saving the run"
        line = f"Running a {kind}{chain} for {took(elapsed)}: {at}."
    elif state == STOPPED:
        line = (
            f"The {kind}{chain} started at {_clock(data.get('started'))} stopped without finishing: its process is "
            f"no longer running. {done} of {total} steps had finished."
        )
    elif state == FAILED and data.get("failed_step"):
        line = f"The {kind}{chain} failed at step {data['failed_step']}, at {_clock(data.get('ended'))}."
    else:
        how = "was refused" if state == REFUSED else state
        line = f"The {kind}{chain} {how} at {_clock(data.get('ended'))}: {done} of {total} steps ran."
    return {
        "pipeline": name,
        "state": state,
        "kind": data.get("kind"),
        "chain": data.get("chain"),
        "line": line,
        "at": done + 1 if running_step else None,
        "done": done,
        "total": total,
        "running_step": running_step,
        "failed_step": data.get("failed_step"),
        "elapsed": elapsed,
        "started": data.get("started"),
        "ended": data.get("ended"),
        "steps": steps,
        "saved_to": saved_to,
        "open": _open_link(name, state, saved_to, runs_folder),
        "view_command": _view_command(saved_to),
    }


def _member_label(member: Mapping[str, Any], now: datetime) -> str:
    state = member.get("state")
    if state == RUNNING:
        label = f"running {took(_seconds_since(member.get('started'), now))}"
        progress = member.get("progress")
        if isinstance(progress, Mapping) and progress.get("state") == RUNNING:
            view = pipeline_view(progress)
            assert view is not None
            label += f", step {view['at']} of {view['total']}" if view["at"] else ", saving"
        return label
    if state == SKIPPED and member.get("after_failed"):
        return f"skipped: {member['after_failed']} did not finish"
    if state == FAILED and member.get("failed_step"):
        return f"failed at step {member['failed_step']}"
    if state == FINISHED and member.get("steps_total") is not None:
        return f"finished, {member.get('steps_ran')} of {member['steps_total']} steps"
    if state == STOPPED:
        return "stopped without finishing"
    return str(state)


def chain_view(data: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """A chain's live state as the page shows it: one line, and each pipeline's state and label.

    A pipeline running now also carries its own steps, as :func:`pipeline_view` gives them.
    """
    if data is None:
        return None
    now = datetime.now(timezone.utc)
    state = str(data.get("state"))
    members = []
    for member in data.get("members") or ():
        progress = member.get("progress")
        shown = pipeline_view(progress) if member.get("state") == RUNNING and isinstance(progress, Mapping) else None
        members.append(
            {
                "pipeline": member.get("pipeline"),
                "state": member.get("state"),
                "label": _member_label(member, now),
                "elapsed": _seconds_since(member.get("started"), now) if member.get("state") == RUNNING else None,
                "started": member.get("started"),
                "finished": member.get("finished"),
                "line": shown["line"] if shown else None,
                "steps": shown["steps"] if shown else [],
            }
        )
    covered = [one for one in members if one["state"] != NOT_IN_RUN]
    finished = sum(1 for one in covered if one["state"] == FINISHED)
    going = [str(one["pipeline"]) for one in members if one["state"] == RUNNING]
    if state == RUNNING:
        elapsed = took(_seconds_since(data.get("started"), now))
        now_running = f" Running now: {', '.join(going)}." if going else ""
        line = f"The chain has been running for {elapsed}: {finished} of {len(covered)} pipelines finished.{now_running}"
    elif state == STOPPED:
        line = (
            f"The chain's run started at {_clock(data.get('started'))} stopped without finishing: its process is no "
            f"longer running. {finished} of {len(covered)} pipelines had finished."
        )
    else:
        line = f"The chain's run {state} at {_clock(data.get('ended'))}: {finished} of {len(covered)} pipelines finished."
    return {
        "chain": data.get("chain"),
        "state": state,
        "line": line,
        "started": data.get("started"),
        "ended": data.get("ended"),
        "members": members,
        "saved_to": data.get("saved_to"),
    }
