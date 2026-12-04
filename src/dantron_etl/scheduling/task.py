"""One pipeline run for real as a scheduler's task, saved, and told in a few lines of markdown.

:func:`run_alone` runs a pipeline on its own, the way ``run <pipeline> --write --yes`` does.
:func:`run_task` runs a pipeline alone or as part of a chain, and also says how it went: the
outcome, each writer and the rows it was given, any refusal, and the line that opens the saved run
in the viewer. A scheduler shows that text, for example as a Prefect artifact. Nothing here
reshapes data or imports a scheduler.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ..chains.plan import ChainPlan, open_project
from ..chains.running import FINISHED, REFUSED, chain_date, prepare_member
from ..errors import ToolError, name_choices
from ..expr import ExpressionError, moment_now
from ..spec import Pipeline
from ..trace import StepEvent
from ..viewer.project import PipelineEntry, Project, ProjectError, load_entry, today_in
from ..viewer.runs import RunRecord, Write, execute, writes, writes_digest

__all__ = ["VIEW_COMMAND", "AloneRun", "TaskRun", "run_alone", "run_date", "run_task"]

PACKAGE = __package__.split(".")[0]
#: The command that opens a saved run in the viewer; the run's folder or address follows it.
VIEW_COMMAND = f"{PACKAGE.replace('_', '-')} view --run"
#: Characters a saved run's place may hold without quotes on a command line.
_PLAIN = re.compile(r"[A-Za-z0-9_./:\\@+=,~-]+")


@dataclass(frozen=True)
class AloneRun:
    """One pipeline, loaded on its own, ready to run for real. ``spec`` is None when it did not load."""

    project: Project
    entry: PipelineEntry
    spec: Pipeline | None
    as_of: date | None
    as_of_zone: str | None
    run_started: datetime

    def run(self, sink: Callable[[StepEvent], None] | None = None) -> RunRecord:
        """Run the pipeline for real and save the run. A pipeline that did not load is saved as refused."""
        digest = writes_digest(writes(self.spec, self.project.root)) if self.spec is not None else ""
        return execute(
            self.project, self.entry, "real", sink=sink, confirm_digest=digest, as_of=self.as_of,
            as_of_zone=self.as_of_zone, run_started=self.run_started,
        )


def prepare_alone(
    where: Project | Path | str,
    pipeline: str,
    *,
    as_of: date | None = None,
    run_started: datetime | None = None,
) -> AloneRun:
    """Find one of the project's pipelines and load it, ready to run on its own. Refuses an unknown name."""
    project = open_project(where)
    entry = project.pipelines.get(pipeline)
    if entry is None:
        chains = f" Its chains: {', '.join(project.chains)}." if project.chains else ""
        raise ProjectError(
            f"There is no pipeline {pipeline!r} in the project at {project.root}; "
            f"{name_choices(pipeline, project.pipelines, 'pipelines')}.{chains}"
        )
    import yaml

    moment = run_started if run_started is not None else moment_now()
    day, zone = (as_of, None) if as_of is not None else today_in(project)
    try:
        spec: Pipeline | None = load_entry(project, entry, None, day, moment)
    except (ToolError, ExpressionError, yaml.YAMLError, OSError):
        spec = None  # the run is refused, and saved as refused, by execute's own load
    return AloneRun(project, entry, spec, day, zone, moment)


def run_alone(
    where: Project | Path | str,
    pipeline: str,
    *,
    logger: Any = None,
    as_of: date | None = None,
    run_started: datetime | None = None,
) -> RunRecord:
    """Run one of the project's pipelines for real, on its own, and save the run. Returns its record.

    The same run as ``run <pipeline> --write --yes``: every step runs and every writer writes. It is
    for a scheduler, so nothing asks to confirm. ``logger`` receives each step's message (anything with
    ``info``, ``warning`` and ``error``). ``as_of`` is the date today() gives; left out, today in the
    project's time_zone. ``run_started`` is the moment run_started() gives; left out, the clock now.
    """
    from ..runner import logging_sink

    prepared = prepare_alone(where, pipeline, as_of=as_of, run_started=run_started)
    return prepared.run(logging_sink(logger) if logger is not None else None)


def run_date(plan: ChainPlan, as_of: date | None = None) -> date | None:
    """The one date every today() in a chain's run gives, read once before anything runs.

    None when no pipeline, derived value or check of the chain calls today(). ``as_of`` gives the date;
    left out, it is today in the project's time_zone. Refused with a ChainError when something calls
    today() and the project states no time zone, or when the chain's ``as_of`` parameter is another date.
    A scheduler reads it once in its flow and passes it to every task, so a run across midnight has one date.
    """
    return chain_date(plan.project, plan, plan.order, as_of)[0]


# ---------------------------------------------------------------------------
# A task's run, told
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRun:
    """How one pipeline's run went, as a scheduler's task reports it."""

    pipeline: str
    #: The chain it ran in, or None when it ran on its own.
    chain: str | None
    #: 'finished', 'failed' or 'refused'.
    outcome: str
    #: One sentence: the pipeline, how it ended, and why when it did not finish.
    headline: str
    #: The whole report, as markdown.
    summary: str
    #: A name for the report that stays the same from run to run: lowercase letters, digits and dashes.
    artifact_key: str
    #: The saved run's record. None when the run was refused before it started, so nothing was saved.
    record: RunRecord | None = None
    #: Where the run is saved: its folder, or its address in storage. None when nothing was saved.
    saved_to: str | None = None
    #: What each writer writes, as a real run lists it.
    writes: tuple[Write, ...] = field(default=())

    @property
    def finished(self) -> bool:
        return self.outcome == FINISHED

    @property
    def view_command(self) -> str | None:
        """The command that opens the saved run in the viewer, or None when nothing was saved."""
        return None if self.saved_to is None else f"{VIEW_COMMAND} {_quoted(self.saved_to)}"


def run_task(
    where: Project | Path | str,
    pipeline: str,
    *,
    chain: str | None = None,
    parameters: Mapping[str, Any] | None = None,
    logger: Any = None,
    as_of: date | None = None,
    run_started: datetime | None = None,
) -> TaskRun:
    """Run one pipeline for real, save the run, and say how it went. Never raises for a failed run.

    With ``chain``, the pipeline runs as part of that chain, with ``parameters``, exactly as
    :func:`~.chains.run_member` runs it. Without, it runs on its own, as :func:`run_alone` does.
    ``logger`` receives each step's message. ``as_of`` and ``run_started`` are as for those two.

    A run that fails, or is refused before it starts, comes back with that outcome and the reason, so
    the task can show the report first and then fail. Check :attr:`TaskRun.finished`.
    """
    from ..runner import logging_sink

    if chain is None and parameters:
        raise ProjectError(
            f"parameters were given for {pipeline}, but parameters are a chain's: name the chain it runs in, "
            f"or leave them out."
        )
    events: list[StepEvent] = []
    log = logging_sink(logger) if logger is not None else None

    def sink(event: StepEvent) -> None:
        events.append(event)
        if log is not None:
            log(event)

    try:
        if chain is not None:
            prepared: Any = prepare_member(where, chain, pipeline, parameters, as_of=as_of, run_started=run_started)
        else:
            prepared = prepare_alone(where, pipeline, as_of=as_of, run_started=run_started)
        record = prepared.run(sink)
    except ProjectError as refusal:  # a ChainError is one too
        if logger is not None:
            logger.error(str(refusal))
        return _told(pipeline, chain, REFUSED, str(refusal), None, (), events, root=None, given={})
    found = writes(prepared.spec, prepared.project.root) if prepared.spec is not None else ()
    given = getattr(prepared, "given", {})
    return _told(pipeline, chain, record.outcome, record.message, record, found, events, prepared.project.root, given)


def _told(
    pipeline: str,
    chain: str | None,
    outcome: str,
    message: str | None,
    record: RunRecord | None,
    found: Sequence[Write],
    events: Sequence[StepEvent],
    root: Path | None,
    given: Mapping[str, Any],
) -> TaskRun:
    """The report of one run, as a TaskRun."""
    saved = None
    if record is not None:
        # Where the run is saved: a folder here, or an address in storage when the project keeps runs there.
        saved = getattr(record, "saved_to", None) or str(record.directory)
    headline = _headline(pipeline, outcome, message, record)
    lines = [f"### {pipeline}: {outcome}", ""]
    about = [f"Chain **{chain}**." if chain else "Run on its own."]
    if record is not None:
        about.append(f"{record.steps_ran} of {record.steps_total} steps ran. Started {record.started}.")
    lines += [" ".join(about), ""]
    if given:
        values = ", ".join(f"{key} = {value}" for key, value in given.items())
        lines += [f"Values: {_cell(values)}", ""]
    if record is not None and record.failed_step:
        lines += [f"Stopped at step **{record.failed_step}**.", ""]
    if message:
        lines += ["```", message.replace("```", "'''"), "```", ""]
    if found:
        lines += _writer_table(found, events, root)
    elif record is not None:
        lines += ["It writes nothing.", ""]
    if saved is None:
        lines += ["Nothing was saved: the run was refused before it started."]
    else:
        lines += [
            f"The run is saved in `{saved}`. To open it in the viewer:",
            "",
            "```",
            f"{VIEW_COMMAND} {_quoted(saved)}",
            "```",
        ]
    key = re.sub(r"[^a-z0-9-]+", "-", f"{chain}-{pipeline}".lower() if chain else pipeline.lower()).strip("-")
    return TaskRun(
        pipeline=pipeline,
        chain=chain,
        outcome=outcome,
        headline=headline,
        summary="\n".join(lines) + "\n",
        artifact_key=key or "run",
        record=record,
        saved_to=saved,
        writes=tuple(found),
    )


def _headline(pipeline: str, outcome: str, message: str | None, record: RunRecord | None) -> str:
    if outcome == FINISHED and record is not None:
        return f"{pipeline} finished: {record.steps_ran} of {record.steps_total} steps ran."
    if record is not None and record.failed_step:
        return f"{pipeline} failed at step {record.failed_step}: {message}"
    if outcome == REFUSED:
        return f"{pipeline} was refused: {message}"
    return f"{pipeline} {outcome}: {message}"


def _writer_table(found: Sequence[Write], events: Sequence[StepEvent], root: Path | None) -> list[str]:
    """One row per file, table or address a writer writes, with the rows it was given in this run."""
    by_step = {event.step_id: event for event in events}
    lines = ["| step | tool | writes | rows given |", "|---|---|---|---|"]
    for one in found:
        event = by_step.get(one.step)
        if event is None:
            rows = "did not run"
        elif len(event.inputs) == 1:
            rows = f"{event.inputs[0].rows:,}"
        else:
            rows = ", ".join(f"{shape.port.port}: {shape.rows:,}" for shape in event.inputs) or "none"
        target = "its settings" if one.kind == "other" else f"{one.kind} {_relative(one.target, root)}"
        lines.append(f"| {_cell(one.step)} | {_cell(one.tool)} | {_cell(target)} | {_cell(rows)} |")
    return [*lines, ""]


def _relative(target: str, root: Path | None) -> str:
    """A file below the project folder as a path from it; anything else as it is."""
    if root is None or "://" in target:
        return target
    try:
        return Path(target).relative_to(root).as_posix()
    except ValueError:
        return target


def _cell(text: str) -> str:
    """Text that sits in one markdown table cell: no line break, and a '|' that does not end the cell."""
    return " ".join(str(text).split()).replace("|", "\\|")


def _quoted(place: str) -> str:
    """A folder or address as one word on a command line."""
    return place if _PLAIN.fullmatch(place) else '"' + place.replace('"', '\\"') + '"'
