"""A chain worked out before it runs: its pipelines loaded, its order checked against what they pass on.

:func:`load_chain` reads the chain file, loads every pipeline in it with the chain's parameter
values, and refuses the chain when the order it states disagrees with the files and tables the
pipelines read and write. Nothing runs and nothing is written.

Why: docs/design/chains.md
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..errors import ToolError, name_choices
from ..expr import ExpressionError, moment_now
from ..spec import Pipeline
from ..viewer.project import (
    PipelineEntry,
    Project,
    combine_rules,
    find_project,
    own_rules,
    read_entry,
    today_in,
)
from ..viewer.runs import Write, writes, writes_digest
from .chain_file import _KIND_WORDS, ChainError, ChainFile, _kind, read_chain_file, run_order
from .handoffs import Target, Touch, _file, touches
from .values import chain_values

__all__ = ["SET_WHEN_RUN_STARTS", "ChainPlan", "Handoff", "MemberPlan", "load_chain", "open_project", "plan_chain"]

#: What a plan shows for a value from run_started(), and for the part of a name worked out from one.
SET_WHEN_RUN_STARTS = "set when the run starts"
_MARK = f"<{SET_WHEN_RUN_STARTS}>"


@dataclass(frozen=True)
class Handoff:
    """One file or table one pipeline in the chain writes and a later one reads."""

    target: Target
    writer: str
    writer_step: str
    reader: str
    reader_step: str


@dataclass(frozen=True)
class MemberPlan:
    """One pipeline of a chain, loaded with the values the chain gives it."""

    name: str
    title: str
    after: tuple[str, ...]
    why: str | None
    steps: int
    #: The chain's parameter values this pipeline uses, by name.
    given: Mapping[str, Any]
    #: The pipeline's own value of each parameter the chain replaces, by name.
    replaced: Mapping[str, Any]
    reads: tuple[Touch, ...]
    writes: tuple[Touch, ...]
    #: What a real run writes, as the viewer and the run command list it, and its digest.
    write_list: tuple[Write, ...]
    digest: str
    #: The steps that call today(), which takes the chain's one date.
    dated: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChainPlan:
    """A checked chain: its pipelines in run order, their hand-offs, and what it reads and writes."""

    project: Project
    name: str
    title: str
    path: Path
    max_parallel: int
    #: Every parameter's value for this run: the default, or the value given.
    values: Mapping[str, Any]
    #: The values given for this run, as given. Running the chain again with them gives this plan.
    asked: Mapping[str, Any]
    members: Mapping[str, MemberPlan]
    order: tuple[str, ...]
    handoffs: tuple[Handoff, ...]
    #: Files and tables a pipeline reads that no pipeline in the chain writes, with who reads each.
    outside: tuple[tuple[Target, tuple[str, ...]], ...]
    #: Files and tables a pipeline writes that no pipeline in the chain reads, with who writes each.
    results: tuple[tuple[Target, str], ...]
    digest: str
    #: The chain file as read, with its derived values and the values it takes from pipelines.
    chain: ChainFile
    #: Every derived value for this run, worked out in file order.
    derived: Mapping[str, Any]
    #: Every value taken from a pipeline: its example, the value given for this run, or the value taken.
    taken: Mapping[str, Any]
    #: The chain's date, when a derived value calls today(): the date given, or today in the project's
    #: time zone, read once when the chain was planned. None otherwise.
    as_of: date | None = None
    #: The zone ``as_of`` was read in; None when it was given.
    as_of_zone: str | None = None
    #: The moment every run_started() in the chain gives. For a plan only shown, the moment it was planned.
    run_started: datetime | None = None
    #: Each file, table or detail a pipeline reads or writes whose name is worked out from run_started(),
    #: as a person is shown it: that part marked as set when the run starts. See :meth:`shown`.
    marked: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def set_when_run_starts(self, key: str) -> bool:
        """Whether the value ``key`` is worked out from run_started(), so it is not known until the run starts."""
        return key in self.chain.derived and self.chain.reads_run_started(key)

    def shown(self, text: str) -> str:
        """A file, table or detail of this plan as a person is shown it before the run.

        A part worked out from run_started() is shown as ``<set when the run starts>``, never as the
        moment the plan was made: the run reads the clock again when it starts.
        Why: docs/design/chains.md#the-plan-never-shows-a-moment
        """
        return self.marked.get(text, text)

    def uses(self, name: str) -> frozenset[str]:
        """Every chain value pipeline ``name`` reads, directly or through a derived value."""
        return self.chain.reads_all(self.members[name].given)

    def users(self, key: str) -> tuple[str, ...]:
        """The pipelines that read the value ``key``, directly or through a derived value, in run order."""
        return tuple(name for name in self.order if key in self.uses(name))

    def named_by(self, key: str) -> tuple[str, ...]:
        """The pipelines that write ``${rules.<key>}`` themselves, in run order. Not through a derived value."""
        return tuple(name for name in self.order if key in self.members[name].given)

    def used_by_text(self, key: str) -> str:
        """Who uses the value ``key``, as the plan and the chain's page say it.

        A parameter or a taken value: every pipeline it reaches, directly or through a derived value.
        A derived value: the pipelines that name it themselves, then the derived values and checks that
        read it. So a helper such as ``month_start`` says "read by period_end", not every pipeline.
        """
        if key not in self.chain.derived:
            return f"used by {', '.join(self.users(key))}"
        parts = []
        if self.named_by(key):
            parts.append(f"used by {', '.join(self.named_by(key))}")
        if self.chain.read_by(key):
            parts.append(f"read by {', '.join(self.chain.read_by(key))}")
        return "; ".join(parts)

    def check_said(self, name: str) -> str:
        """What the plan says of the check ``name``: it passes, and when it is checked again.

        A failed check never reaches a plan: it refuses the chain. A check that reads run_started() is
        checked again when the run starts, with the run's own moment.
        Why: docs/design/chains.md#the-plan-never-shows-a-moment
        """
        waiting = [
            one for one in self.chain.reads_all(self.chain.checks[name].reads)
            if one in self.chain.from_pipelines and one not in self.asked
        ]
        said = f"passes with the example of {', '.join(sorted(waiting))}" if waiting else "passes"
        if waiting:
            said += "; checked again once it is taken"
        if self.chain.reads_run_started(name):
            said += "; checked again when the run starts"
        return said

    def after(self, name: str) -> tuple[str, ...]:
        """The pipelines ``name`` runs after, as the chain file lists them."""
        return self.members[name].after

    def before_all(self, name: str) -> frozenset[str]:
        """Every pipeline that must finish before ``name`` starts, however far back."""
        return _before_all(self.members, name)

    def after_all(self, name: str) -> frozenset[str]:
        """Every pipeline that waits for ``name``, however far on."""
        return frozenset(other for other in self.order if name in self.before_all(other))

    def handoffs_between(self, writer: str, reader: str) -> tuple[Handoff, ...]:
        return tuple(one for one in self.handoffs if one.writer == writer and one.reader == reader)

    def handoff_lines(self) -> tuple[tuple[str, str, str], ...]:
        """Each hand-off as a person is shown it, (writer, file or table, reader), once, in the order found.

        One read can meet several files a pipeline writes, such as a folder another pipeline fills; each
        is a hand-off, but they read the same to a person, so the same line is shown once.
        """
        lines = ((one.writer, self.shown(one.target.shown), one.reader) for one in self.handoffs)
        return tuple(dict.fromkeys(lines))

    def select(
        self, start_from: str | Collection[str] | None = None, until: str | Collection[str] | None = None
    ) -> tuple[str, ...]:
        """The pipelines a run covers, in run order.

        ``start_from`` runs those pipelines and every one after them. ``until`` runs those and every
        one before them. Given both, the run covers what lies between. Neither: the whole chain.
        """
        chosen = set(self.order)
        if start_from is not None:
            names = self._names(start_from, "--from")
            chosen &= set(names).union(*(self.after_all(name) for name in names))
        if until is not None:
            names = self._names(until, "--until")
            chosen &= set(names).union(*(self.before_all(name) for name in names))
        if not chosen:
            raise ChainError(
                f"No pipeline of chain '{self.name}' comes after {start_from} and before {until}, so there is "
                f"nothing to run."
            )
        covered = tuple(name for name in self.order if name in chosen)
        self.check_taken(covered)
        return covered

    def check_taken(self, covered: Collection[str]) -> None:
        """Refuse a run whose values from a pipeline cannot be taken in it, before anything runs.

        A value is taken from the file its pipeline writes, once that pipeline has finished in this run.
        So it may not be given for a run that runs that pipeline. And a run that does not run it, but
        runs a pipeline using the value, must be given it: a file an earlier run left is never read.
        """
        for rule in self.chain.from_pipelines.values():
            users = [one for one in self.order if one in covered and rule.name in self.uses(one)]
            if rule.pipeline in covered and rule.name in self.asked:
                raise ChainError(
                    f"A value was given for {rule.name}, but this run runs {rule.pipeline}, and {rule.name} is "
                    f"{rule.described()}. Leave {rule.name} out, or start the run after {rule.pipeline}. "
                    f"Nothing was run."
                )
            if rule.pipeline not in covered and users and rule.name not in self.asked:
                raise ChainError(
                    f"This run runs {', '.join(users)}, which use{'s' if len(users) == 1 else ''} "
                    f"${{rules.{rule.name}}}, but not {rule.pipeline}, so {rule.name} cannot be "
                    f"{rule.described()}. A file an earlier run left behind is never read. Give the value for "
                    f"this run, {_KIND_WORDS[_kind(rule.example) or 'text']}: --set {rule.name}=<value>. "
                    f"Nothing was run."
                )

    def _names(self, asked: str | Collection[str], option: str) -> tuple[str, ...]:
        names = (asked,) if isinstance(asked, str) else tuple(asked)
        if not names:
            raise ChainError(f"{option} names no pipeline. Name one of the chain's pipelines.")
        for name in names:
            if name not in self.members:
                raise ChainError(
                    f"{option} names {name!r}, which is not in chain '{self.name}'; "
                    f"{name_choices(name, self.order, 'its pipelines')}"
                )
        return names


def open_project(where: Project | Path | str) -> Project:
    """The project itself, or the project holding the folder or file ``where``."""
    return where if isinstance(where, Project) else find_project(Path(where))


def load_chain(
    where: Project | Path | str,
    name: str,
    parameters: Mapping[str, Any] | None = None,
    *,
    as_of: date | None = None,
    as_of_zone: str | None = None,
    run_started: datetime | None = None,
) -> ChainPlan:
    """Read a chain, load its pipelines with its parameter values, and check its order.

    ``where`` is the project, or any folder or file inside it. ``parameters`` changes parameter
    values for this run; a value given as text is read as the same kind as the default. Refused with
    a :class:`ChainError` naming what to change: an unknown chain, pipeline or parameter, a pipeline
    that does not load, a parameter no pipeline uses, and every way the order disagrees with what the
    pipelines read and write. This may run project code, the way loading one pipeline does.

    ``as_of`` is the date today() gives in a derived value; left out, today in the project's time zone.
    ``as_of_zone`` names the zone it was read in, when it was. ``run_started`` is the moment
    run_started() gives; left out, the clock now.
    """
    project = open_project(where)
    if name not in project.chains:
        raise ChainError(f"There is no chain {name!r} in the project at {project.root}; {name_choices(name, project.chains, 'chains')}")
    return plan_chain(
        project, read_chain_file(project.chains[name]), parameters,
        as_of=as_of, as_of_zone=as_of_zone, run_started=run_started,
    )


def plan_chain(
    project: Project,
    chain: ChainFile,
    parameters: Mapping[str, Any] | None,
    taken: Mapping[str, Any] | None = None,
    *,
    as_of: date | None = None,
    as_of_zone: str | None = None,
    run_started: datetime | None = None,
) -> ChainPlan:
    """A chain file already read, worked out as :func:`load_chain` does.

    ``taken`` holds values already read from a pipeline's file in this run: a chain's run plans again
    with them, and the whole check runs again over the plan as it then stands. ``as_of``,
    ``as_of_zone`` and ``run_started`` are as for :func:`load_chain`.
    """
    shown = f"chain '{chain.name}'"
    moment = run_started if run_started is not None else moment_now()
    dated = bool(chain.dated_values() or chain.dated_checks())
    if dated and as_of is None:
        # Read once here, so every derived value and every pipeline get the same date.
        as_of, as_of_zone = today_in(project)
    values = chain_values(chain, parameters, shown, taken, as_of=as_of, run_started=moment)
    entries = _entries(project, chain)
    _check_used(chain, entries, shown)
    every = values.every()
    order = run_order(chain.members, shown)
    members = {one: _member(project, chain, entries[one], every) for one in order}
    handoffs, outside, results = _check(chain, members, project.root)
    steady = _steady_members(project, chain, entries, members, parameters, taken, as_of, _STEADY_MOMENT)
    other = _steady_members(project, chain, entries, members, parameters, taken, as_of, _OTHER_MOMENT)
    return ChainPlan(
        project=project,
        name=chain.name,
        title=chain.title,
        path=chain.path,
        max_parallel=chain.max_parallel,
        values=values.parameters,
        asked=values.asked,
        members=MappingProxyType(members),
        order=tuple(members),
        handoffs=handoffs,
        outside=outside,
        results=results,
        digest=_digest(chain, members, {name: one.digest for name, one in steady.items()}),
        chain=chain,
        derived=values.derived,
        taken=values.taken,
        as_of=as_of if dated else None,
        as_of_zone=as_of_zone if dated else None,
        run_started=moment,
        marked=MappingProxyType(_marked(members, steady, other)),
    )


def _check_used(chain: ChainFile, entries: Mapping[str, PipelineEntry], shown: str) -> None:
    """Refuse a value no pipeline uses, so a misspelt name cannot quietly do nothing.

    A value a derived value reads counts as used when a pipeline uses that derived value. A value only
    a check reads does not count: a check tests values the pipelines use.
    """
    used = chain.reads_all({key for entry in entries.values() for key in entry.rules_needed})
    for names, what, key in (
        (chain.derived, "derived value", "derived"),
        (chain.from_pipelines, "value", "from_pipelines"),
        (chain.parameters, "parameter", "parameters"),
    ):
        unused = [one for one in names if one not in used]
        if unused:
            plural = "s" if len(unused) > 1 else ""
            through = "" if key == "derived" else " or a derived value reads it"
            checked = [one for one in unused if any(by in chain.checks for by in chain.read_by(one))]
            only = (
                f" A check reading {checked[0]} does not make it used: a check tests values the pipelines use."
                if checked else ""
            )
            raise ChainError(
                f"No pipeline in {shown} uses the {what}{plural} {', '.join(unused)}. A pipeline uses one by "
                f"writing ${{rules.{unused[0]}}}{through}. Remove it from '{key}' or check its spelling.{only}"
            )


def _entries(project: Project, chain: ChainFile) -> dict[str, PipelineEntry]:
    found: dict[str, PipelineEntry] = {}
    for member in chain.members:
        entry = project.pipelines.get(member.name)
        if entry is None:
            raise ChainError(
                f"Chain '{chain.name}' runs {member.name!r}, which is not a pipeline in the project; "
                f"{name_choices(member.name, project.pipelines, 'pipelines')}"
            )
        if entry.problem:
            raise ChainError(f"Chain '{chain.name}' runs {member.name}, which cannot be read: {entry.problem}")
        found[member.name] = entry
    return found


def _member(project: Project, chain: ChainFile, entry: PipelineEntry, values: Mapping[str, Any]) -> MemberPlan:
    import yaml

    member = chain.member(entry.name)
    given = {key: value for key, value in values.items() if key in entry.rules_needed}
    try:
        own = own_rules(project, entry)
        spec: Pipeline = read_entry(project, entry, combine_rules(entry, own, given))
    except (ToolError, ExpressionError, yaml.YAMLError, OSError) as refusal:
        raise ChainError(f"Chain '{chain.name}' runs {entry.name}, which does not load: {refusal}") from refusal
    reads, written, unknown = touches(spec, project.root)
    if unknown:
        raise ChainError(
            f"Chain '{chain.name}' cannot tell what {entry.name} reads or writes at step "
            f"{', '.join(unknown)}, so it cannot check the order. This is a gap in the library: report it."
        )
    found = writes(spec, project.root)
    return MemberPlan(
        name=entry.name,
        title=entry.title,
        after=member.after,
        why=member.why,
        steps=len(spec.steps),
        given=MappingProxyType(given),
        replaced=MappingProxyType({key: own[key] for key in given if key in own and own[key] != given[key]}),
        reads=reads,
        writes=written,
        write_list=found,
        digest=writes_digest(found),
        dated=spec.today_steps(),
    )


def _check(
    chain: ChainFile, members: Mapping[str, MemberPlan], root: Path
) -> tuple[tuple[Handoff, ...], tuple[tuple[Target, tuple[str, ...]], ...], tuple[tuple[Target, str], ...]]:
    """Every hand-off, or a refusal listing each way the order disagrees with the reads and writes."""
    shown = f"chain '{chain.name}'"
    before = {name: _before_all(members, name) for name in members}
    problems: list[str] = _check_taken(chain, members, before, root)

    written: list[tuple[str, Touch]] = [(name, touch) for name, plan in members.items() for touch in plan.writes]
    for at, (name, touch) in enumerate(written):
        for other, other_touch in written[at + 1 :]:
            if other != name and touch.target.matches(other_touch.target):
                problems.append(
                    f"{name} (step {touch.step}) and {other} (step {other_touch.step}) both write "
                    f"{touch.target.shown}. Only one pipeline in a chain may write a file or table; otherwise "
                    f"which version is kept depends on which finishes last."
                )

    handoffs: list[Handoff] = []
    outside: dict[Target, list[str]] = {}
    for reader, plan in members.items():
        for read in plan.reads:
            writers = [(name, touch) for name, touch in written if name != reader and touch.target.matches(read.target)]
            if not writers and not any(touch.target.matches(read.target) for touch in plan.writes):
                outside.setdefault(read.target, [])
                if reader not in outside[read.target]:
                    outside[read.target].append(reader)
            for writer, touch in writers:
                if writer in before[reader]:
                    handoffs.append(Handoff(read.target, writer, touch.step, reader, read.step))
                elif reader in before[writer]:
                    problems.append(
                        f"{reader} reads {read.target.shown} (step {read.step}), which {writer} writes, but "
                        f"{writer} runs after {reader}, so {reader} would read what an earlier run left there. "
                        f"Reverse the order: {reader} must run after {writer}."
                    )
                else:
                    problems.append(
                        f"{reader} reads {read.target.shown} (step {read.step}), which {writer} writes, but "
                        f"{reader} does not run after {writer}. They could run at the same time, and {reader} "
                        f"would read what an earlier run left there. Add {writer} to {reader}'s 'after'."
                    )
    if problems:
        lines = "\n".join(f"- {problem}" for problem in dict.fromkeys(problems))
        raise ChainError(
            f"The order of {shown} does not match what its pipelines read and write. Nothing was run.\n{lines}"
        )

    # A read of any file, from patterns given in rows, would leave no result at all; it is left out here.
    read_targets = [touch.target for plan in members.values() for touch in plan.reads if not touch.target.anywhere]
    results = tuple(
        (touch.target, name)
        for name, touch in written
        if not any(touch.target.matches(target) for target in read_targets)
    )
    return tuple(handoffs), tuple((target, tuple(names)) for target, names in outside.items()), results


def _check_taken(
    chain: ChainFile, members: Mapping[str, MemberPlan], before: Mapping[str, frozenset[str]], root: Path
) -> list[str]:
    """Check each value taken from a pipeline against what that pipeline writes and who uses the value.

    Refuses a file the pipeline does not write, and a pipeline using a value taken from its own result.
    Returns, as problems with the order, each pipeline using the value that does not run after it.
    """
    problems: list[str] = []
    for rule in chain.from_pipelines.values():
        writer = members[rule.pipeline]
        target = _file(rule.file, root)
        if not any(touch.target.matches(target) for touch in writer.writes):
            written = ", ".join(dict.fromkeys(touch.target.shown for touch in writer.writes)) or "nothing"
            raise ChainError(
                f"{rule.name} is taken from {rule.file}, but {rule.pipeline} does not write {rule.file}. It "
                f"writes: {written}. Name one of those in 'file' for {rule.name} under 'from_pipelines'."
            )
        for name, plan in members.items():
            uses = chain.reads_all(plan.given)
            if rule.name not in uses:
                continue
            via = [one for one in plan.given if one in chain.derived and rule.name in chain.reads_all([one])]
            through = f" through ${{rules.{via[0]}}}" if rule.name not in plan.given and via else ""
            if name == rule.pipeline:
                raise ChainError(
                    f"{name} uses {rule.name}{through}, which is {rule.described()}: a value {name} has not "
                    f"written yet when it starts. Take ${{rules.{rule.name}}} out of {name}, or take {rule.name} "
                    f"from another pipeline."
                )
            if rule.pipeline in before[name]:
                continue
            if name in before[rule.pipeline]:
                problems.append(
                    f"{name} uses {rule.name}{through}, which is {rule.described()}, but {rule.pipeline} runs after "
                    f"{name}. Reverse the order: {name} must run after {rule.pipeline}."
                )
            else:
                problems.append(
                    f"{name} uses {rule.name}{through}, which is {rule.described()}, but {name} does not run "
                    f"after {rule.pipeline}, so it could start before the value is taken. Add {rule.pipeline} to "
                    f"{name}'s 'after'."
                )
    return problems


def _before_all(members: Mapping[str, MemberPlan], name: str) -> frozenset[str]:
    found: set[str] = set()
    waiting = list(members[name].after)
    while waiting:
        one = waiting.pop()
        if one not in found:
            found.add(one)
            waiting.extend(members[one].after)
    return frozenset(found)


#: The moment a chain's digest is worked out with, for what a pipeline writes from a value read from
#: run_started(). Never given to a run. In UTC, so run_started_utc() has an instant to give too.
_STEADY_MOMENT = datetime(2000, 1, 1, tzinfo=timezone.utc)
#: A second stand-in moment, different from the first in every part: year, month, day, hour, minute,
#: second, weekday and week. A plan compares the names worked out at both with the real ones to find
#: the parts that change with the moment. Never given to a run.
_OTHER_MOMENT = datetime(2011, 6, 15, 23, 59, 59, tzinfo=timezone.utc)


def _steady_members(
    project: Project,
    chain: ChainFile,
    entries: Mapping[str, PipelineEntry],
    members: Mapping[str, MemberPlan],
    parameters: Mapping[str, Any] | None,
    taken: Mapping[str, Any] | None,
    as_of: date | None,
    moment: datetime,
) -> dict[str, MemberPlan]:
    """Each pipeline given a value from run_started(), loaded again with the stand-in ``moment``.

    A value from run_started() differs in every run, and so can a path a pipeline writes, such as a
    folder named for the moment. The chain's digest uses these, so a plan shown and then run still
    matches. Why: docs/design/chains.md#the-chains-clock
    """
    clocked = [name for name, plan in members.items() if any(chain.reads_run_started(key) for key in plan.given)]
    if not clocked:
        return {}
    # The checks were worked out with the real moment; a stand-in moment is never checked.
    steady = chain_values(
        chain, parameters, f"chain '{chain.name}'", taken, as_of=as_of, run_started=moment, checked=False
    )
    every = steady.every()
    return {name: _member(project, chain, entries[name], every) for name in clocked}


def _texts(plan: MemberPlan) -> list[str]:
    """Every text a plan shows of what one pipeline reads and writes, in a fixed order."""
    return [
        *(one.target for one in plan.write_list),
        *(one.detail for one in plan.write_list),
        *(touch.target.shown for touch in (*plan.reads, *plan.writes)),
    ]


def _marked(
    members: Mapping[str, MemberPlan], steady: Mapping[str, MemberPlan], other: Mapping[str, MemberPlan]
) -> dict[str, str]:
    """Each text of a pipeline given a value from run_started() that changes with the moment, marked.

    The texts worked out with the real moment and with two stand-in moments are compared. A text
    that differs is shown with each changing part replaced by ``<set when the run starts>``.
    Why: docs/design/chains.md#the-plan-never-shows-a-moment
    """
    found: dict[str, str] = {}
    for name, one in steady.items():
        real, first, second = _texts(members[name]), _texts(one), _texts(other[name])
        if not len(real) == len(first) == len(second):
            # The pipeline reads or writes a different number of things with another moment: mark each whole.
            found.update({text: _MARK for text in real if text not in first or text not in second})
            continue
        for texts in zip(real, first, second, strict=True):
            if len(set(texts)) > 1:
                found[texts[0]] = _mark(texts)
    return found


_PIECE = re.compile(r"[0-9A-Za-z]+|[^0-9A-Za-z]+")
_WORD = re.compile(r"[0-9A-Za-z]+")


def _mark(texts: Sequence[str]) -> str:
    """The first of ``texts`` with each part that is not the same in all of them shown as the mark.

    Each text is split into words (letters and digits) and what lies between them. When the texts
    split alike, a word that differs is marked, and marks next to each other, apart from a folder
    break, are shown as one. Otherwise everything from the first difference to the last is marked,
    widened to whole words.
    """
    pieces = [_PIECE.findall(text) for text in texts]
    alike = len({len(one) for one in pieces}) == 1 and all(
        all(bool(_WORD.fullmatch(piece)) == bool(_WORD.fullmatch(one[at])) for one in pieces[1:])
        and (bool(_WORD.fullmatch(piece)) or all(one[at] == piece for one in pieces[1:]))
        for at, piece in enumerate(pieces[0])
    )
    if alike:
        shown: list[str] = []
        for at, piece in enumerate(pieces[0]):
            if _WORD.fullmatch(piece) and any(one[at] != piece for one in pieces[1:]):
                if len(shown) >= 2 and shown[-2] == _MARK and not any(mark in shown[-1] for mark in "/\\"):
                    shown.pop()  # the two marks are one name, such as 20261202_133646: show one
                else:
                    shown.append(_MARK)
            else:
                shown.append(piece)
        return "".join(shown)
    first = texts[0]
    start = 0
    while all(len(text) > start and text[start] == first[start] for text in texts):
        start += 1
    end = 0
    while all(len(text) - end > start and text[-1 - end] == first[-1 - end] for text in texts):
        end += 1
    stop = len(first) - end
    while start > 0 and _WORD.fullmatch(first[start - 1]):
        start -= 1
    while stop < len(first) and _WORD.fullmatch(first[stop]):
        stop += 1
    return first[:start] + _MARK + first[stop:]


def _digest(chain: ChainFile, members: Mapping[str, MemberPlan], steady: Mapping[str, str]) -> str:
    """A fingerprint of what a real run of the chain does: its order, each pipeline's writes and values.

    A value read from run_started() is covered by its expressions, not its value, and what a pipeline
    given one writes by ``steady``: so the digest of a plan shown matches the plan run a moment later.
    The checks are covered by their text, so a changed check needs a new confirmation.
    """
    rows = []
    for name, plan in members.items():
        given = {
            key: _expressions(chain, key) if chain.reads_run_started(key) else str(value)
            for key, value in plan.given.items()
        }
        rows.append([name, list(plan.after), steady.get(name, plan.digest), given])
    if chain.checks:
        rows.append(["checks", [[one.name, one.expression, one.message] for one in chain.checks.values()]])
    text = json.dumps(rows, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def _expressions(chain: ChainFile, key: str) -> str:
    """The expression of the derived value ``key``, and of every derived value it reads, however far back."""
    read = chain.reads_all([key])
    return json.dumps({name: one.expression for name, one in chain.derived.items() if name in read}, sort_keys=True)
