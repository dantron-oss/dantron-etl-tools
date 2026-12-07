"""Running a chain: each pipeline for real, in order, side by side where the order allows.

Each pipeline runs in a process of its own, so the memory it held is given back when it ends and a
pipeline the system stops cannot take the others with it. At most ``max_parallel`` run at a time.
A pipeline that fails stops every pipeline that waits for it; the others carry on. Each pipeline's
run is saved as it is when run alone, and the chain's run is saved beside them: in the runs folder,
or, when the project keeps its runs in storage, uploaded there as one file.

Why: docs/design/chains.md#running-a-chain
"""

from __future__ import annotations

import json
import multiprocessing
import os
import secrets
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import FIRST_COMPLETED, Executor, Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ..expr import moment_now, utc_instant, wall_time
from ..loader import AS_OF_RULE
from ..spec import Pipeline
from ..trace import StepEvent
from ..viewer.project import (
    SETTINGS_FILE,
    PipelineEntry,
    Project,
    ProjectError,
    combine_rules,
    load_project,
    own_rules,
    read_entry,
    today_in,
)
from ..viewer.messages import Message, from_plain, to_plain
from ..errors import ConfigError
from ..viewer import run_store
from ..viewer import live as live_progress
from ..viewer.runs import RunRecord, _make_folder, _now, _owner_only, execute, writes, writes_digest
from .chain_file import ChainError, read_chain_file
from .plan import ChainPlan, load_chain, open_project, plan_chain
from .values import chain_values, take_value
from .run_lock import lock_path, take_lock

__all__ = [
    "CHAIN_RUNS_SUFFIX",
    "ChainRun",
    "MemberResult",
    "MemberRun",
    "chain_runs",
    "prepare_member",
    "run_chain",
    "run_member",
]

#: A chain's runs are saved in ``<runs folder>/<chain><suffix>/``. A pipeline name has no dot, so this
#: folder can never be a pipeline's.
CHAIN_RUNS_SUFFIX = ".chain"

#: What became of one pipeline in a chain's run. A chain's run that stops because a value from a pipeline could
#: not be taken, or the plan with it was refused, ends as REFUSED.
FINISHED, FAILED, REFUSED, NOT_STARTED, NOT_IN_RUN = "finished", "failed", "refused", "not started", "not in this run"
_STOPPED_THE_CHAIN = (FAILED, REFUSED, NOT_STARTED)


@dataclass(frozen=True)
class MemberResult:
    """What one pipeline did in a chain's run."""

    pipeline: str
    outcome: str
    started: str | None = None
    finished: str | None = None
    steps_ran: int = 0
    steps_total: int = 0
    failed_step: str | None = None
    message: str | None = None
    #: Where its run was saved: its folder, while that run is still the one kept there, or, in storage,
    #: its folder's address, which the command's ``view --run`` opens.
    directory: str | None = None
    #: What its show_message steps showed, when it finished. Not saved with the chain's run: the
    #: lines are kept in the pipeline's own run.
    messages: tuple[Message, ...] = ()


@dataclass(frozen=True)
class ChainRun:
    """A chain's run: how it ended, the values it used, and what each pipeline did."""

    chain: str
    title: str
    outcome: str
    started: str
    finished: str
    values: Mapping[str, Any]
    covered: tuple[str, ...]
    members: tuple[MemberResult, ...]
    saved: Path
    #: The date today() gave in every pipeline, and the zone it was read in, when a pipeline calls it.
    as_of: Mapping[str, Any] | None = None
    #: Every derived value, as the pipelines that ran last were given it.
    derived: Mapping[str, Any] = field(default_factory=dict)
    #: Each value from a pipeline: the value, where it came from, and whether it was taken, given or neither.
    taken: Mapping[str, Any] = field(default_factory=dict)
    #: Why the chain stopped, when a value could not be taken or the plan with it was refused.
    message: str | None = None
    #: The moment the chain's run started, which run_started() gave in every pipeline and derived value:
    #: local wall-clock time, as ISO 8601 text with no zone.
    run_started: str | None = None
    #: The same moment in UTC, which run_started_utc() gave. None when its UTC offset was not known.
    run_started_utc: str | None = None
    #: Where the chain's run is kept: ``saved`` as text, or, in storage, the address it was uploaded to.
    saved_to: str = ""

    def member(self, name: str) -> MemberResult:
        return next(result for result in self.members if result.pipeline == name)


def run_chain(
    where: Project | Path | str,
    name: str,
    *,
    confirm_digest: str,
    parameters: Mapping[str, Any] | None = None,
    start_from: str | Collection[str] | None = None,
    until: str | Collection[str] | None = None,
    report: Callable[[str], None] | None = None,
    executor: Callable[[int], Executor] | None = None,
    echo_steps: bool = True,
    as_of: date | None = None,
    as_of_zone: str | None = None,
) -> ChainRun:
    """Run a chain for real and save the run. Returns how each pipeline did.

    ``confirm_digest`` must equal the digest of the plan that was shown (``load_chain(...).digest``);
    if any pipeline, the chain file or a value changed since, the run is refused with a
    :class:`ChainError` before anything runs. ``parameters``, ``start_from`` and ``until`` are as for
    :func:`load_chain` and :meth:`ChainPlan.select`. ``report`` is called with one line each time a
    pipeline starts or ends. ``executor`` makes the pool the pipelines run in, given how many may run
    at once; by default each runs in a new process. ``echo_steps`` prints each step's line as it ends.

    ``as_of`` is the date today() gives. Left out, today's date is read once, in the project's
    time_zone, before any pipeline starts, and every pipeline gets that one date. When the chain has an
    ``as_of`` parameter, the two must be the same date. ``as_of_zone`` names the zone ``as_of`` was read
    in, when it was read from the clock rather than given, so the saved run says so.

    The moment run_started() gives is read once, here, before anything is planned: every derived
    value and every pipeline get that one moment, and the chain's run records it.

    Only one real run of a chain with the same values goes at a time. A second is refused with
    :class:`~.run_lock.ChainAlreadyRunning`, naming who holds the lock and since when.
    """
    project = load_project(open_project(where).root)
    moment = moment_now()
    plan = load_chain(project, name, parameters, as_of=as_of, as_of_zone=as_of_zone, run_started=moment)
    if confirm_digest != plan.digest:
        raise ChainError(
            f"What chain '{name}' runs or writes has changed since it was shown, or it was never shown. "
            f"Look at the plan again and confirm that. Nothing was run."
        )
    covered = plan.select(start_from, until)
    day, zone = chain_date(project, plan, covered, as_of, as_of_zone)
    say = report or (lambda line: None)
    make = executor or _process_pool
    # One real run per chain and values at a time; taken before the first pipeline starts.
    folder = plan.project.runs_folder / f"{plan.name}{CHAIN_RUNS_SUFFIX}"
    _make_folder(folder)
    lock = take_lock(lock_path(folder, name, plan.values), name, say)
    try:
        # Why: docs/design/viewer.md#live-progress
        live = live_progress.ChainLive(project.runs_folder, name, plan.title, plan.order, covered, plan.max_parallel)
        try:
            run = _run_members(project, plan, name, covered, day, zone, say, make, echo_steps, moment, live)
        except BaseException as error:
            live.end(live_progress.FAILED if isinstance(error, Exception) else live_progress.STOPPED)
            raise
        live.end(run.outcome, saved_to=run.saved_to)
        return run
    finally:
        lock.release()


def _run_members(
    project: Project,
    plan: ChainPlan,
    name: str,
    covered: tuple[str, ...],
    day: date | None,
    zone: str | None,
    say: Callable[[str], None],
    make: Callable[[int], Executor],
    echo_steps: bool,
    moment: datetime,
    live: live_progress.ChainLive,
) -> ChainRun:
    """Run the covered pipelines, each once those it runs after have finished, and save the chain's run.

    When a pipeline that a value is taken from finishes, the value is read here, between pipelines, and
    the chain is planned and checked again with it before another pipeline starts. A refusal then
    stops the chain: nothing more starts, and what is running is let finish.
    """
    started = _now()
    results: dict[str, MemberResult] = {}
    running: dict[Future[dict[str, Any]], str] = {}
    taken: dict[str, Any] = {}
    stop: str | None = None
    pool = make(plan.max_parallel)
    try:
        while True:
            for member in covered:
                if member in results or member in running.values():
                    continue
                failed_before = [one for one in plan.after(member) if results.get(one, _OK).outcome in _STOPPED_THE_CHAIN]
                if failed_before:
                    results[member] = MemberResult(
                        member, NOT_STARTED, message=f"not started, because {failed_before[0]} did not finish"
                    )
                    say(f"Not started: {member}, because {failed_before[0]} did not finish.")
                    live.ended(member, live_progress.SKIPPED, after_failed=failed_before[0])
            for member in covered:
                if stop is not None or len(running) >= plan.max_parallel:
                    break
                if member in results or member in running.values():
                    continue
                if all(one not in covered or results.get(one, _WAITING).outcome == FINISHED for one in plan.after(member)):
                    say(f"Starting {member}.")
                    member_live = live_progress.new_live_id()
                    job = (
                        str(project.root),
                        name,
                        member,
                        dict(plan.members[member].given),
                        plan.members[member].digest,
                        echo_steps,
                        day.isoformat() if day is not None else None,
                        zone,
                        moment.isoformat(),
                        member_live,
                    )
                    live.started(member, member_live)
                    try:
                        running[pool.submit(_run_one, *job)] = member
                    except BrokenProcessPool:
                        pool.shutdown(wait=False, cancel_futures=True)
                        pool = make(plan.max_parallel)
                        running[pool.submit(_run_one, *job)] = member
            if not running:
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                member = running.pop(future)
                results[member] = _result(member, future)
                say(_ended(results[member]))
                _live_ended(live, results[member])
                if stop is None and results[member].outcome == FINISHED:
                    try:
                        plan = _take(project, plan, member, taken, say)
                    except ChainError as refusal:
                        stop = str(refusal)
                        say(f"Stopped: {stop}")
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        for future, member in running.items():
            results[member] = MemberResult(member, FAILED, message="stopped: the chain's run was interrupted")
        try:
            _save(plan, covered, results, started, "stopped", day, zone, taken, moment=moment)
        except ChainError:
            pass  # the chain's run is kept on this computer; what stopped the run is the error to raise
        raise
    pool.shutdown(wait=True)
    if stop is not None:
        for member in covered:
            if member not in results:
                results[member] = MemberResult(member, NOT_STARTED, message="not started: the chain stopped first, as its run says")
        return _save(plan, covered, results, started, REFUSED, day, zone, taken, stop, moment=moment)
    outcome = FINISHED if all(results[member].outcome == FINISHED for member in covered) else FAILED
    return _save(plan, covered, results, started, outcome, day, zone, taken, moment=moment)


def _take(
    project: Project, plan: ChainPlan, member: str, taken: dict[str, Any], say: Callable[[str], None]
) -> ChainPlan:
    """Take each value read from ``member``'s file, and plan the chain again with them. Refused by ChainError.

    The pipelines still to run are loaded again with the value taken, and the whole check runs again
    over the plan as it now stands: a value can change a path, and so a hand-off.
    """
    rules = [rule for rule in plan.chain.from_pipelines.values() if rule.pipeline == member]
    if not rules:
        return plan
    for rule in rules:
        taken[rule.name] = take_value(project.root, rule)
        say(f"Took {rule.name} = {taken[rule.name]} from {rule.file}, column {rule.column}.")
    return plan_chain(
        project, plan.chain, plan.asked, taken,
        as_of=plan.as_of, as_of_zone=plan.as_of_zone, run_started=plan.run_started,
    )


def chain_date(
    project: Project, plan: ChainPlan, covered: Collection[str], as_of: date | None, as_of_zone: str | None = None
) -> tuple[date | None, str | None]:
    """The one date every today() in the chain gives, and the zone it was read in, before anything runs.

    None when no pipeline run, no derived value and no check calls today(). Refused when one does and
    there is no date, or when the chain's ``as_of`` parameter holds another date. A derived value or
    check calling today() was worked out with the date the plan read, so that date is the one given to
    every pipeline.
    Why: docs/design/expressions.md#today
    """
    callers = [
        f"{member} calls today() at step {plan.members[member].dated[0]}" for member in covered if plan.members[member].dated
    ]
    callers += [
        f"The derived value {name}, {plan.chain.derived[name].expression}, calls today()"
        for name in plan.chain.dated_values()
    ]
    callers += [
        f"The check {name}, {plan.chain.checks[name].expression}, calls today()" for name in plan.chain.dated_checks()
    ]
    if not callers:
        return None, None
    if plan.as_of is not None:
        day, zone = plan.as_of, plan.as_of_zone
    else:
        day, zone = (as_of, as_of_zone) if as_of is not None else today_in(project)
    if day is None:
        raise ChainError(
            f"{callers[0]}, and the project states no time zone to read today's date in. "
            f"Add a line such as 'time_zone: America/New_York' to {SETTINGS_FILE}, or give the date with --as-of "
            f"2026-11-30. Nothing was run."
        )
    named = plan.values.get(AS_OF_RULE)
    if named is not None:
        _same_date(day, named, callers[0])
    return day, zone


def _same_date(day: date, named: Any, who: str) -> None:
    """Refuse an ``as_of`` parameter that is not the date today() gives."""
    if isinstance(named, str):
        try:
            named = date.fromisoformat(named)
        except ValueError:
            pass
    if not isinstance(named, date) or isinstance(named, datetime) or named != day:
        raise ChainError(
            f"{who}, which gives {day.isoformat()}, and the chain's parameter {AS_OF_RULE} is {named!s}. The two must "
            f"be the same date. Run with --as-of {named!s}, or set {AS_OF_RULE} to {day.isoformat()}. Nothing was run."
        )


_OK = MemberResult("", FINISHED)
_WAITING = MemberResult("", "waiting")


def _process_pool(size: int) -> Executor:
    """A pool that runs each pipeline in a new process, started afresh rather than copied."""
    return ProcessPoolExecutor(max_workers=size, mp_context=multiprocessing.get_context("spawn"), max_tasks_per_child=1)


def _run_one(
    root: str,
    chain: str,
    member: str,
    given: dict[str, Any],
    digest: str,
    echo: bool,
    as_of: str | None = None,
    zone: str | None = None,
    run_started: str | None = None,
    live_id: str | None = None,
) -> dict[str, Any]:
    """Run one pipeline of a chain for real. Runs in a worker: takes and returns plain values only.

    ``live_id`` names the pipeline's live progress file, so the chain's own file can point at it.
    """
    project = load_project(Path(root))
    entry = project.pipelines[member]
    sink = _echo(member) if echo else None
    day = date.fromisoformat(as_of) if as_of is not None else None
    moment = datetime.fromisoformat(run_started) if run_started is not None else None
    try:
        record = execute(
            project, entry, "real", sink=sink, confirm_digest=digest, given=given, chain=chain, as_of=day,
            as_of_zone=zone, run_started=moment, live_id=live_id,
        )
    except ProjectError as refusal:
        return {"outcome": REFUSED, "message": str(refusal)}
    return _record_fields(record)


def _echo(member: str) -> Callable[[StepEvent], None]:
    def show(event: StepEvent) -> None:
        rows = ", ".join(f"{shape.port.port}: {shape.rows} rows" for shape in event.outputs) or "no rows out"
        if len(event.outputs) == 1:
            rows = f"{event.outputs[0].rows} rows out"
        print(f"  [{member}] {event.step_id} ({event.tool}): {rows}, {event.duration_ms:.0f} ms", flush=True)

    return show


def _record_fields(record: RunRecord) -> dict[str, Any]:
    return {
        "outcome": record.outcome,
        "started": record.started,
        "finished": record.finished,
        "steps_ran": record.steps_ran,
        "steps_total": record.steps_total,
        "failed_step": record.failed_step,
        "message": record.message,
        "directory": record.saved_to or str(record.directory),
        "messages": to_plain(record.messages),
    }


def _result(member: str, future: Future[dict[str, Any]]) -> MemberResult:
    try:
        fields = future.result()
    except BrokenProcessPool:
        return MemberResult(
            member,
            FAILED,
            message="the process running it stopped without a word. The usual cause is that the computer ran "
            "out of memory: lower max_parallel in the chain file.",
        )
    except Exception as error:  # noqa: BLE001 -- any failure of one pipeline is recorded, never raised
        return MemberResult(member, FAILED, message=f"{type(error).__name__}: {error}")
    return MemberResult(member, **{**fields, "messages": from_plain(fields.get("messages"))})


def _live_ended(live: live_progress.ChainLive, result: MemberResult) -> None:
    """Tell the chain's live progress how one pipeline ended. A refused pipeline did not run: it failed."""
    state = live_progress.FINISHED if result.outcome == FINISHED else live_progress.FAILED
    live.ended(
        result.pipeline, state, failed_step=result.failed_step, steps_ran=result.steps_ran,
        steps_total=result.steps_total,
    )


def _ended(result: MemberResult) -> str:
    if result.outcome == FINISHED:
        return f"Finished: {result.pipeline}, {result.steps_ran} of {result.steps_total} steps."
    if result.outcome == FAILED and result.failed_step:
        return f"Failed: {result.pipeline} stopped at step {result.failed_step}: {result.message}"
    return f"{result.outcome.capitalize()}: {result.pipeline}: {result.message}"


# ---------------------------------------------------------------------------
# One pipeline of a chain, run by a scheduler
# ---------------------------------------------------------------------------


def run_member(
    where: Project | Path | str,
    chain: str,
    pipeline: str,
    parameters: Mapping[str, Any] | None = None,
    *,
    logger: Any = None,
    as_of: date | None = None,
    run_started: datetime | None = None,
) -> RunRecord:
    """Run one pipeline of a chain for real with the chain's parameter values, and save the run.

    For a scheduler that runs each pipeline as a task of its own. Check the whole chain with
    :func:`load_chain` first: this runs the one pipeline and checks only that it is in the chain and
    that the values fit. ``logger`` receives each step's message (anything with ``info``, ``warning``
    and ``error``). Returns the run's record; its ``outcome`` is ``"finished"`` when it worked.

    ``as_of`` is the date today() gives; left out, today in the project's time_zone. A scheduler running
    a chain's pipelines as separate tasks should read the date once and pass it to every task, so a
    chain running across midnight still has one date.

    ``run_started`` is the moment run_started() gives, in the pipeline and in the chain's derived
    values; left out, the clock now. Read it once and pass it to every task, as the date, so every
    pipeline of the chain's run sees one moment. Read it with its UTC offset,
    ``datetime.now().astimezone().replace(microsecond=0)``, so run_started_utc() can be given too.
    """
    from ..runner import logging_sink

    prepared = prepare_member(where, chain, pipeline, parameters, as_of=as_of, run_started=run_started)
    return prepared.run(logging_sink(logger) if logger is not None else None)


@dataclass(frozen=True)
class MemberRun:
    """One pipeline of a chain, checked and loaded with the chain's values, ready to run for real."""

    project: Project
    entry: PipelineEntry
    #: The pipeline as loaded with the chain's values: what its writers will write is read from it.
    spec: Pipeline
    chain: str
    given: Mapping[str, Any]
    as_of: date | None
    as_of_zone: str | None
    run_started: datetime

    def run(self, sink: Callable[[StepEvent], None] | None = None) -> RunRecord:
        """Run the pipeline for real and save the run, as :func:`run_member` does. ``sink`` sees each step's event."""
        return execute(
            self.project, self.entry, "real", sink=sink, confirm_digest=writes_digest(writes(self.spec, self.project.root)),
            given=self.given, chain=self.chain, as_of=self.as_of, as_of_zone=self.as_of_zone, run_started=self.run_started,
        )


def prepare_member(
    where: Project | Path | str,
    chain: str,
    pipeline: str,
    parameters: Mapping[str, Any] | None = None,
    *,
    as_of: date | None = None,
    run_started: datetime | None = None,
) -> MemberRun:
    """Check one pipeline of a chain and load it with the chain's values, without running it.

    The same checks and refusals as :func:`run_member`, which is this followed by :meth:`MemberRun.run`.
    For a scheduler that wants the loaded pipeline too, for example to say what each writer wrote.
    """
    project = open_project(where)
    if chain not in project.chains:
        raise ChainError(f"There is no chain {chain!r} in the project at {project.root}.")
    chain_file = read_chain_file(project.chains[chain])
    if pipeline not in {member.name for member in chain_file.members}:
        raise ChainError(f"{pipeline!r} is not a pipeline of chain '{chain}'.")
    shown = f"chain '{chain}'"
    moment = run_started if run_started is not None else moment_now()
    day, zone = (as_of, None) if as_of is not None else today_in(project)
    values = chain_values(chain_file, parameters, shown, as_of=day, run_started=moment)
    entry = project.pipelines.get(pipeline)
    if entry is None:
        raise ChainError(f"Chain '{chain}' runs {pipeline!r}, which is not a pipeline in the project at {project.root}.")
    uses = chain_file.reads_all(entry.rules_needed)
    for rule in chain_file.from_pipelines.values():
        if rule.pipeline == pipeline and rule.name in values.asked:
            raise ChainError(
                f"A value was given for {rule.name}, but {pipeline} is the pipeline it is {rule.described()}. "
                f"Leave {rule.name} out when running {pipeline}. Nothing was run."
            )
        if rule.pipeline == pipeline and rule.name in uses:
            raise ChainError(f"{pipeline} uses {rule.name}, which is {rule.described()}. Nothing was run.")
        if rule.name in uses and rule.name not in values.asked:
            raise ChainError(
                f"{pipeline} uses {rule.name}, which is {rule.described()}. Run on its own, {pipeline} is not "
                f"given a value from a file an earlier run left: give {rule.name} with the parameters, for "
                f"example the value read from {rule.file} once {rule.pipeline} has finished. Nothing was run."
            )
    given = {key: value for key, value in values.every().items() if key in entry.rules_needed}
    spec = read_entry(project, entry, combine_rules(entry, own_rules(project, entry), given))
    dated = [f"{pipeline} calls today() at step {step}" for step in spec.today_steps()[:1]]
    dated += [
        f"The derived value {name}, {chain_file.derived[name].expression}, calls today()"
        for name in chain_file.dated_values()
    ]
    dated += [
        f"The check {name}, {chain_file.checks[name].expression}, calls today()" for name in chain_file.dated_checks()
    ]
    if dated and day is not None and values.parameters.get(AS_OF_RULE) is not None:
        _same_date(day, values.parameters[AS_OF_RULE], dated[0])
    return MemberRun(project, entry, spec, chain, given, day, zone, moment)


# ---------------------------------------------------------------------------
# Saving a chain's run
# ---------------------------------------------------------------------------


def _utc_text(moment: datetime | None) -> str | None:
    """The moment in UTC as ISO 8601 text, or None when there is no moment or its UTC offset is unknown."""
    instant = utc_instant(moment) if moment is not None else None
    return instant.isoformat() if instant is not None else None


def _save(
    plan: ChainPlan,
    covered: tuple[str, ...],
    results: Mapping[str, MemberResult],
    started: str,
    outcome: str,
    day: date | None = None,
    zone: str | None = None,
    taken: Mapping[str, Any] | None = None,
    message: str | None = None,
    *,
    moment: datetime | None = None,
) -> ChainRun:
    stopped = MemberResult("", NOT_STARTED, message="not started: the chain's run stopped first")
    members = tuple(
        results.get(name) or (MemberResult(name, NOT_STARTED, message=stopped.message) if name in covered else MemberResult(name, NOT_IN_RUN))
        for name in plan.order
    )
    folder = plan.project.runs_folder / f"{plan.name}{CHAIN_RUNS_SUFFIX}"
    _make_folder(folder)
    stamp = datetime.now().strftime("%Y-%m-%dT%H-%M-%S-%f")
    target = folder / f"{stamp}-{secrets.token_hex(3)}.json"
    run = ChainRun(
        chain=plan.name,
        title=plan.title,
        outcome=outcome,
        started=started,
        finished=_now(),
        values=json.loads(json.dumps(dict(plan.values), default=str)),
        covered=covered,
        members=members,
        saved=target,
        as_of={"date": day.isoformat(), "time_zone": zone, "given": zone is None} if day is not None else None,
        derived=_plain(plan.derived),
        taken=_plain({name: _taken_record(plan, name, taken or {}) for name in plan.chain.from_pipelines}),
        message=message,
        run_started=wall_time(moment).isoformat() if moment is not None else None,
        run_started_utc=_utc_text(moment),
    )
    data = {key: value for key, value in asdict(run).items() if key not in ("saved", "saved_to")}
    data["members"] = [{key: value for key, value in member.items() if key != "messages"} for member in data["members"]]
    incoming = folder / f".{target.name}.incoming"
    incoming.write_text(json.dumps(data, indent=2), encoding="utf8")
    _owner_only(incoming, 0o600)
    os.replace(incoming, target)
    store = plan.project.runs_store
    if store is None:
        return replace(run, saved_to=str(target))
    # One object is stored whole or not at all, so the chain's run needs no complete.json of its own.
    # Why: docs/design/run-storage.md#a-chains-run
    address = run_store.chain_run_address(store, folder.name, target.name)
    try:
        run_store.upload_file(address, plan.project.runs_storage, target)
    except ConfigError as refusal:
        raise ChainError(
            f"Chain '{plan.name}' ran, and its run was saved on this computer but could not be uploaded to "
            f"'{address}': {refusal}. The chain's run is still at {target}."
        ) from refusal
    target.unlink(missing_ok=True)
    return replace(run, saved_to=address)


def _plain(values: Mapping[str, Any]) -> dict[str, Any]:
    """Values as JSON holds them: a date as 2026-11-30."""
    return json.loads(json.dumps(dict(values), default=str))


def _taken_record(plan: ChainPlan, name: str, taken: Mapping[str, Any]) -> dict[str, Any]:
    """What became of one value from a pipeline in a chain's run."""
    rule = plan.chain.from_pipelines[name]
    if name in taken:
        how, value = "taken", taken[name]
    elif name in plan.asked:
        how, value = "given", plan.taken[name]
    else:
        how, value = "not taken", None
    return {"value": value, "how": how, "pipeline": rule.pipeline, "file": rule.file, "column": rule.column}


def chain_runs(project: Project, name: str, *, limit: int | None = None) -> tuple[ChainRun, ...]:
    """A chain's saved runs, the latest first, at most ``limit`` of them. A file that does not read back is skipped.

    When the project keeps its runs in storage, they are read from there.
    """
    if project.runs_store is not None:
        found = []
        for address, data in run_store.stored_chain_runs(project.runs_store, project.runs_storage, f"{name}{CHAIN_RUNS_SUFFIX}"):
            run = _chain_run(dict(data), Path(run_store.file_name(address)), address)
            if run is not None:
                found.append(run)
                if limit is not None and len(found) >= limit:
                    break
        return tuple(found)
    folder = project.runs_folder / f"{name}{CHAIN_RUNS_SUFFIX}"
    if not folder.is_dir():
        return ()
    runs: list[ChainRun] = []
    for path in sorted(folder.glob("*.json"), reverse=True):
        if limit is not None and len(runs) >= limit:
            break
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except (OSError, ValueError):
            continue
        run = _chain_run(data, path, str(path))
        if run is not None:
            runs.append(run)
    return tuple(runs)


def _chain_run(data: dict[str, Any], saved: Path, saved_to: str) -> ChainRun | None:
    """A chain's run as saved, or None when it does not read back."""
    try:
        members = tuple(MemberResult(**member) for member in data.pop("members"))
        covered = tuple(data.pop("covered"))
        return ChainRun(**data, covered=covered, members=members, saved=saved, saved_to=saved_to)
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
