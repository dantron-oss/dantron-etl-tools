"""Running a chain from its page in the viewer: the parameter form, the plan, the run and its progress.

The page sends each parameter value as text. The values are checked by the same code as ``--set``
on the command line, so a bad value is refused by name before anything runs. A real run calls the
same :func:`run_chain` the command calls: the same records are saved, the same number of pipelines
run at once, and a failure stops the same pipelines.

A chain that a project action names is not run from here. The action's script makes checks before
and after the chain that the chain alone does not, so the page sends the reader to the action.

Why: docs/design/chains.md#the-chains-page-draws-the-chain-and-runs-it
"""

from __future__ import annotations

import threading
from pathlib import Path
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from ..chains import ChainError, ChainPlan, load_chain, run_chain
from ..chains.chain_file import _kind, read_chain_file
from ..chains.running import chain_date
from .actions import Action
from .assets import escape as _e
from .live import RUNNING, chain_view, read_live
from .project import Project, ProjectError

__all__ = [
    "PARAMETER_PREFIX",
    "ChainRefused",
    "Field",
    "action_for",
    "action_sentence",
    "asked_values",
    "chain_plan",
    "fields",
    "progress",
    "running",
    "start_chain",
    "text_of",
]

#: A query key ``set.week=2026-W48`` gives the parameter ``week`` the value ``2026-W48``.
PARAMETER_PREFIX = "set."
#: What a chain's run from the page can be doing. Idle: not run since the viewer started.
STATES = ("idle", "running", "finished", "failed", "refused", "stopped")
_SAID = "which makes its own checks before and after the chain. Start it there."


class ChainRefused(Exception):
    """A request about a chain that cannot be answered as asked. ``status`` is the HTTP status."""

    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.extra = extra


# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Field:
    """One parameter as the form shows it: its name, its default as text, and the kind of field."""

    name: str
    default: str
    #: ``date``, ``checkbox``, ``list`` or ``text``.
    kind: str


def text_of(value: Any) -> str:
    """A parameter value as the form and ``--set`` write it: true, 2026-11-30, A;B."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        return ";".join(text_of(item) for item in value)
    return str(value)


def fields(project: Project, name: str) -> tuple[Field, ...] | None:
    """The form's fields, from the chain file alone, so they show even when the chain is refused.

    None when the chain file itself cannot be read.
    """
    try:
        chain = read_chain_file(project.chains[name])
    except ChainError:
        return None
    kinds = {"date": "date", "true or false": "checkbox", "list": "list"}
    return tuple(
        Field(key, text_of(default), kinds.get(_kind(default) or "", "text")) for key, default in chain.parameters.items()
    )


def action_for(project: Project, name: str) -> Action | None:
    """The first project action that starts chain ``name``, or None when no action names it."""
    return next((action for action in project.actions.values() if action.chain == name), None)


def action_sentence(action: Action, *, link: bool) -> str:
    """Why a chain an action names has no real run here. With ``link``, as HTML with a link to the action."""
    if link:
        shown = f'<a href="/actions/{_e(action.name)}/">{_e(action.title)}</a>'
        return f"This chain is started by the action {shown}, {_e(_SAID)}"
    return f"This chain is started by the action {action.title}, {_SAID}"


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------


def asked_values(query: Mapping[str, list[str]]) -> dict[str, str]:
    """The parameter values a query gives, as text: ``set.week=2026-W48`` is ``{"week": "2026-W48"}``."""
    return {key[len(PARAMETER_PREFIX) :]: values[0] for key, values in query.items() if key.startswith(PARAMETER_PREFIX)}


def chain_plan(project: Project, name: str, parameters: Mapping[str, str]) -> dict[str, Any]:
    """What a real run of the chain with these values would do. Runs nothing.

    Loading the chain loads its pipelines, which may run project code.
    """
    try:
        plan = load_chain(project, name, parameters)
        plan.check_taken(plan.order)  # a run from the page runs the whole chain
    except ProjectError as refusal:
        return {
            "chain": name, "title": project.chains[name].title, "values": {}, "asked": sorted(parameters),
            "derived": [], "taken": [], "checks": [], "order": [], "max_parallel": None, "members": [], "today": None,
            "digest": None, "problem": str(refusal),
        }
    shown = _shown(plan)
    try:
        day, zone = chain_date(project, plan, plan.order, None)
    except ProjectError as refusal:
        return {**shown, "digest": None, "problem": str(refusal)}
    today = {"date": day.isoformat(), "time_zone": zone} if day is not None else None
    return {**shown, "today": today}


def _from_root(plan: ChainPlan, write: Any) -> str:
    """A file a write names, from the project folder when it is inside it, as the action's output shows it.

    A part of the name worked out from run_started() is marked as set when the run starts.
    """
    target = plan.shown(str(write.target))
    if write.kind != "file":
        return target
    try:
        return Path(target).relative_to(plan.project.root).as_posix()
    except ValueError:
        return target


def _shown(plan: ChainPlan) -> dict[str, Any]:
    members = [
        {
            "pipeline": one,
            "title": member.title,
            "after": list(member.after),
            "writes": [
                {
                    "step": w.step, "tool": w.tool, "kind": w.kind,
                    "target": _from_root(plan, w), "detail": plan.shown(w.detail),
                }
                for w in member.write_list
            ],
        }
        for one, member in plan.members.items()
    ]
    return {
        "chain": plan.name,
        "title": plan.title,
        "values": {key: text_of(value) for key, value in plan.values.items()},
        "asked": list(plan.asked),
        "derived": [
            {
                "name": key,
                # A value from run_started() is not known until the run starts: never the moment of the plan.
                "value": None if plan.set_when_run_starts(key) else text_of(value),
                "set_when_run_starts": plan.set_when_run_starts(key),
                "expression": plan.chain.derived[key].expression,
                # The pipelines that name it themselves, and the derived values and checks that read it.
                "used_by": list(plan.named_by(key)),
                "read_by": list(plan.chain.read_by(key)),
            }
            for key, value in plan.derived.items()
        ],
        "checks": [
            {
                "name": key,
                "expression": one.expression,
                "message": one.message,
                "said": plan.check_said(key),
                "set_when_run_starts": plan.chain.reads_run_started(key),
            }
            for key, one in plan.chain.checks.items()
        ],
        "taken": [
            {"name": key, "example": text_of(value), "from": plan.chain.from_pipelines[key].described()}
            for key, value in plan.taken.items()
        ],
        "order": list(plan.order),
        "max_parallel": plan.max_parallel,
        "members": members,
        "today": None,
        "digest": plan.digest,
        "problem": None,
    }


# ---------------------------------------------------------------------------
# A real run, and its progress
# ---------------------------------------------------------------------------


def running(state: Any, name: str) -> bool:
    """Whether a run of chain ``name`` started from the page is going now."""
    with state.lock:
        return state.chain_progress.get(name, {}).get("state") == "running"


def live_state(project: Project, name: str) -> dict[str, Any] | None:
    """What the latest run of chain ``name`` is doing, or how it ended, wherever it was started (live.py)."""
    return chain_view(read_live(project.runs_folder, "chain", name))


def progress(state: Any, name: str, since_text: str, project: Project | None = None) -> dict[str, Any]:
    """A chain's run as the page polls it: its state, the lines from ``since`` on, and where to ask next.

    Under ``live``, each pipeline's state and the step it is on, read from the run's live file. A run
    started elsewhere, such as from the command line, counts as running while its live file says so.
    """
    try:
        since = int(since_text or "0")
    except ValueError:
        raise ChainRefused(400, f"since must be a whole number; got {since_text!r}") from None
    if since < 0:
        raise ChainRefused(400, f"since must be 0 or more; got {since}")
    live = live_state(project, name) if project is not None else None
    with state.lock:
        found = state.chain_progress.get(name)
        if found is None:
            answer: dict[str, Any] = {"state": "idle", "lines": [], "next": 0, "message": None}
        else:
            lines = list(found["lines"])
            answer = {"state": found["state"], "lines": lines[since:], "next": len(lines), "message": found["message"]}
    if live is not None and answer["state"] == "running" and live["state"] != RUNNING:
        live = None  # the viewer's own run has not written its file yet: an earlier run's is not this one
    answer["live"] = live
    if live is not None and answer["state"] != "running" and (live["state"] == RUNNING or answer["state"] == "idle"):
        answer.update(state=live["state"], lines=[], next=since, message=None)
    return answer


def start_chain(state: Any, project: Project, body: Mapping[str, Any]) -> None:
    """Check a request to run a chain for real and start it on a thread of its own, or refuse it.

    Every refusal comes before anything runs: an unknown chain, a chain an action starts, values that
    are not text, the wrong name typed, a plan that changed since it was shown, a today() the chain
    cannot give one date for, or a chain or pipeline already running.
    """
    name = body.get("chain")
    if not isinstance(name, str) or name not in project.chains:
        raise ChainRefused(404, f"no chain {name!r} in this project")
    action = action_for(project, name)
    if action is not None:
        raise ChainRefused(409, action_sentence(action, link=False), action=f"/actions/{action.name}/")
    parameters = body.get("parameters", {})
    if not isinstance(parameters, Mapping):
        raise ChainRefused(400, "parameters must be an object of parameter names and values written as text")
    for key, value in parameters.items():
        if not isinstance(value, str):
            raise ChainRefused(400, f"the value for parameter {key!r} must be sent as text; got {value!r}")
    if body.get("confirm") != name:
        raise ChainRefused(400, f"type the chain's name, {name}, to confirm a real run")
    digest = body.get("digest")
    if not isinstance(digest, str):
        raise ChainRefused(400, "a real run needs the digest of the plan that was confirmed")
    plan = chain_plan(project, name, parameters)
    if plan["problem"] is not None:
        raise ChainRefused(409, plan["problem"], plan=plan)
    # The date today() gives is part of what was confirmed: a run confirmed just before midnight must not
    # run on the next day's date. The run is handed the date shown. Checked before the digest: a derived
    # value calling today() changes the digest at midnight too, and the date is what to say.
    shown_today = (plan["today"] or {}).get("date")
    if body.get("today") != shown_today:
        raise ChainRefused(
            409, f"The date today() gives is now {shown_today}, not the date that was shown. Look again.", plan=plan
        )
    if digest != plan["digest"]:
        raise ChainRefused(409, "what this chain runs or writes has changed since it was shown. Look again.", plan=plan)
    as_of = (date.fromisoformat(shown_today), plan["today"]["time_zone"]) if shown_today else (None, None)
    by = f"chain '{name}'"
    refused = state.hold([f"chain:{name}", *(f"pipeline:{one}" for one in plan["order"])], by)
    if refused is not None:
        raise ChainRefused(409, refused)
    record: dict[str, Any] = {"state": "running", "lines": [], "message": None}
    with state.lock:
        state.chain_progress[name] = record
    try:
        threading.Thread(
            target=_work, args=(state, project, name, dict(parameters), digest, record, by, as_of),
            name=f"etl-chain-{name}", daemon=True,
        ).start()
    except BaseException:
        state.release(by)
        with state.lock:
            record.update(state="failed", message="the viewer could not start the chain's run")
        raise


def _work(
    state: Any,
    project: Project,
    name: str,
    parameters: dict[str, str],
    digest: str,
    record: dict[str, Any],
    by: str,
    as_of: tuple[date | None, str | None] = (None, None),
) -> None:
    """Run the chain as the command does, feeding each line to the page. Never leaves it showing as running."""

    def say(line: str) -> None:
        with state.lock:
            record["lines"].append(line)

    ended: dict[str, Any] = {"state": "stopped", "message": "the chain's run stopped before it ended"}
    try:
        run = run_chain(
            project, name, confirm_digest=digest, parameters=parameters, report=say, echo_steps=False,
            as_of=as_of[0], as_of_zone=as_of[1],
        )
        unfinished = [f"{m.pipeline} ({m.outcome})" for m in run.members if m.pipeline in run.covered and m.outcome != "finished"]
        ended = {
            "state": run.outcome,
            "message": f"These did not finish: {', '.join(unfinished)}." if unfinished else None,
        }
    except ProjectError as refusal:
        ended = {"state": "refused", "message": str(refusal)}
    except Exception as error:  # noqa: BLE001 -- a run must never be left showing as running
        ended = {"state": "failed", "message": f"the viewer could not finish the chain's run: {error}"}
    finally:
        # Let go first: once the page sees the run end, starting it again must not be refused.
        state.release(by)
        with state.lock:
            record.update(ended)
