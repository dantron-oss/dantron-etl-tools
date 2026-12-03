"""Reading a chain file: the pipelines it runs, what each runs after, and its parameters.

Everything here reads the file alone. Whether the pipelines exist, and whether the order agrees with
the files and tables they pass on, is checked in ``plan.py``.

Why: docs/design/chains.md
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from ..tools._storage import is_remote
from ..viewer.project import ChainEntry, ProjectError
from ..viewer.project_settings import read_yaml
from ..viewer.project_settings import refuse_unknown as _refuse_unknown

__all__ = [
    "CHAIN_KEYS",
    "CHECK_KEYS",
    "DEFAULT_MAX_PARALLEL",
    "FROM_KEYS",
    "MEMBER_KEYS",
    "ChainError",
    "ChainFile",
    "Check",
    "Derived",
    "FromPipeline",
    "Member",
    "parse_chain",
    "read_chain_file",
    "read_value",
    "run_order",
    "value_for",
]

#: The keys a chain file may have at its top.
CHAIN_KEYS = ("title", "parameters", "derived", "checks", "from_pipelines", "max_parallel", "pipelines")
#: The keys each entry under ``pipelines`` may have.
MEMBER_KEYS = ("name", "after", "why")
#: The keys each value under ``from_pipelines`` has. Every one is needed.
FROM_KEYS = ("pipeline", "file", "column", "example")
#: The keys each entry under ``checks`` has. Both are needed.
CHECK_KEYS = ("check", "message")
#: The files a value can be taken from, by their ending.
FROM_ENDINGS = (".csv", ".parquet", ".json")
#: How many pipelines run at the same moment when the chain file does not say.
DEFAULT_MAX_PARALLEL = 2

_EXAMPLE = "pipelines:\n  - name: load_sources\n  - name: clean_loans\n    after: [load_sources]"


class ChainError(ProjectError):
    """A chain that cannot run as written. The message says what to change."""


@dataclass(frozen=True)
class Member:
    """One pipeline in a chain, and the pipelines it runs after."""

    name: str
    after: tuple[str, ...]
    why: str | None = None


@dataclass(frozen=True)
class Derived:
    """A value worked out from the chain's parameters by one expression, such as ``month_end([period])``."""

    name: str
    expression: str
    #: The names its brackets read, in the order written: parameters, taken values, derived values above it.
    reads: tuple[str, ...]
    #: Whether it calls today(), which gives the chain's one date.
    dated: bool = False
    #: Whether it calls run_started(), which gives the moment the chain's run started.
    clocked: bool = False


@dataclass(frozen=True)
class Check:
    """A test of the chain's values that must be true before anything runs, with the author's message when it is not."""

    name: str
    expression: str
    message: str
    #: The names its brackets read, in the order written: parameters, taken values and derived values.
    reads: tuple[str, ...]
    #: Whether it calls today(), which gives the chain's one date.
    dated: bool = False
    #: Whether it calls run_started(), which gives the moment the chain's run started.
    clocked: bool = False


@dataclass(frozen=True)
class FromPipeline:
    """A value taken from the one-row file a pipeline of the chain writes, once that pipeline has finished."""

    name: str
    pipeline: str
    file: str
    column: str
    #: The value the chain is loaded and checked with before the pipeline has run. It fixes the kind.
    example: Any

    def described(self) -> str:
        return f"taken from {self.file}, column {self.column}, after {self.pipeline}"


@dataclass(frozen=True)
class ChainFile:
    """A chain file as written, checked on its own."""

    name: str
    path: Path
    title: str
    parameters: Mapping[str, Any]
    max_parallel: int
    members: tuple[Member, ...]
    #: Values worked out from the parameters, in file order.
    derived: Mapping[str, Derived] = field(default_factory=lambda: MappingProxyType({}))
    #: Values taken from a pipeline's one-row result, by name.
    from_pipelines: Mapping[str, FromPipeline] = field(default_factory=lambda: MappingProxyType({}))
    #: Tests of the values, each worked out as soon as the values it reads are known, in file order.
    checks: Mapping[str, Check] = field(default_factory=lambda: MappingProxyType({}))

    def member(self, name: str) -> Member:
        return next(member for member in self.members if member.name == name)

    def reads_all(self, names: Collection[str]) -> frozenset[str]:
        """``names``, with every name a derived value among them reads, however far back."""
        found = set(names)
        for derived in reversed(tuple(self.derived.values())):
            if derived.name in found:
                found.update(derived.reads)
        return frozenset(found)

    def dated_values(self) -> tuple[str, ...]:
        """The derived values that call today(), in file order. Working them out needs the chain's date."""
        return tuple(name for name, derived in self.derived.items() if derived.dated)

    def dated_checks(self) -> tuple[str, ...]:
        """The checks that call today(), in file order. Working them out needs the chain's date too."""
        return tuple(name for name, check in self.checks.items() if check.dated)

    def reads_run_started(self, name: str) -> bool:
        """Whether the value or check ``name`` is worked out from run_started(), itself or through a derived value it reads.

        Such a value is different in every run, so a chain's digest covers its expression, not its value.
        """
        if name in self.checks:
            check = self.checks[name]
            return check.clocked or any(self.reads_run_started(one) for one in check.reads if one in self.derived)
        return any(self.derived[one].clocked for one in self.reads_all([name]) if one in self.derived)

    def read_by(self, name: str) -> tuple[str, ...]:
        """The derived values, then the checks, whose own brackets read ``name``, in file order."""
        return tuple(
            one.name for one in (*self.derived.values(), *self.checks.values()) if name in one.reads
        )

    def bases(self, name: str) -> tuple[str, ...]:
        """The parameters and taken values a derived value reads, however far back, in file order."""
        found = self.reads_all([name])
        return tuple(key for key in (*self.parameters, *self.from_pipelines) if key in found)


def refuse_unknown(found: Mapping[Any, Any], allowed: tuple[str, ...], where: str) -> None:
    """Refuse a key that is not one of ``allowed``, as a ChainError."""
    try:
        _refuse_unknown(found, allowed, where)
    except ProjectError as error:
        raise ChainError(str(error)) from None


def read_chain_file(entry: ChainEntry) -> ChainFile:
    """Read and check the chain file a project found."""
    if entry.problem:
        raise ChainError(entry.problem)
    try:
        document = read_yaml(entry.path)
    except ProjectError as error:
        raise ChainError(str(error)) from None
    return parse_chain(document, entry.name, entry.path)


def parse_chain(document: Any, name: str, path: Path) -> ChainFile:
    """Check a chain document on its own and return it. Refuses the first problem, by name."""
    where = f"the chain file {path.name}"
    if not isinstance(document, Mapping):
        raise ChainError(f"{where} holds {type(document).__name__}, not a chain. Write it as:\n{_EXAMPLE}")
    refuse_unknown(document, CHAIN_KEYS, where)
    title = document.get("title", name)
    if not isinstance(title, str) or not title.strip():
        raise ChainError(f"'title' in {where} is {title!r}. Write a short name for the chain.")
    members = _members(document.get("pipelines"), where)
    _check_after(members, where)
    run_order(members, where)  # refuses a loop
    parameters = _parameters(document.get("parameters"), where)
    taken = _from_pipelines(document.get("from_pipelines"), parameters, members, where)
    derived = _derived(document.get("derived"), parameters, taken, where)
    return ChainFile(
        name=name,
        path=path,
        title=title,
        parameters=MappingProxyType(parameters),
        max_parallel=_max_parallel(document.get("max_parallel", DEFAULT_MAX_PARALLEL), where),
        members=members,
        derived=MappingProxyType(derived),
        from_pipelines=MappingProxyType(taken),
        checks=MappingProxyType(_checks(document.get("checks"), parameters, taken, derived, where)),
    )


def _members(value: Any, where: str) -> tuple[Member, ...]:
    if not isinstance(value, list) or not value:
        raise ChainError(
            f"'pipelines' in {where} is {value!r}. List the pipelines the chain runs, for example:\n{_EXAMPLE}"
        )
    members: list[Member] = []
    for at, item in enumerate(value, start=1):
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, Mapping):
            raise ChainError(
                f"Entry {at} under 'pipelines' in {where} is {item!r}. Write '- name: <pipeline>', "
                f"with 'after: [...]' when it runs after others."
            )
        refuse_unknown(item, MEMBER_KEYS, f"entry {at} under 'pipelines' in {where}")
        member_name = item.get("name")
        if not isinstance(member_name, str) or not member_name:
            raise ChainError(f"Entry {at} under 'pipelines' in {where} has no 'name'. Name the pipeline it runs.")
        after = item.get("after", [])
        if isinstance(after, str):
            after = [after]
        if not isinstance(after, list) or not all(isinstance(one, str) and one for one in after):
            raise ChainError(
                f"'after' for {member_name} in {where} is {after!r}. List pipeline names, for example "
                f"'after: [load_sources]'."
            )
        why = item.get("why")
        if why is not None and not isinstance(why, str):
            raise ChainError(f"'why' for {member_name} in {where} is {why!r}. Write a sentence.")
        members.append(Member(member_name, tuple(dict.fromkeys(after)), why))
    return tuple(members)


def _check_after(members: Sequence[Member], where: str) -> None:
    seen: set[str] = set()
    for member in members:
        if member.name in seen:
            raise ChainError(f"{member.name} is listed twice in {where}. A chain runs each pipeline once.")
        seen.add(member.name)
    for member in members:
        for before in member.after:
            if before == member.name:
                raise ChainError(f"{member.name} is set to run after itself in {where}. Take it out of its 'after'.")
            if before not in seen:
                raise ChainError(
                    f"{member.name} runs after {before} in {where}, but {before} is not in this chain. "
                    f"Add '- name: {before}' to the chain, or take it out of {member.name}'s 'after'."
                )


def run_order(members: Sequence[Member], where: str) -> tuple[str, ...]:
    """Every pipeline after all the ones it runs after. Ties keep the order of the file.

    Refuses a loop, naming the pipelines caught in it.
    """
    left = {member.name: set(member.after) for member in members}
    order: list[str] = []
    while left:
        ready = [member.name for member in members if member.name in left and not left[member.name]]
        if not ready:
            stuck = ", ".join(member.name for member in members if member.name in left)
            raise ChainError(
                f"The pipelines in {where} wait for each other in a loop, so none of these can start: "
                f"{stuck}. Take one of them out of another's 'after'."
            )
        name = ready[0]
        order.append(name)
        del left[name]
        for waiting in left.values():
            waiting.discard(name)
    return tuple(order)


def _parameters(value: Any, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ChainError(
            f"'parameters' in {where} is {value!r}. Write one 'name: default value' line per parameter, "
            f"for example\nparameters:\n  week: \"2026-W47\""
        )
    found: dict[str, Any] = {}
    for key, default in value.items():
        _check_name(key, "The parameter", where)
        if _kind(default) is None:
            raise ChainError(
                f"The parameter {key} in {where} has the default {default!r}. Give it a value: text, a whole "
                f"number, a number, true or false, a date, or a list of those."
            )
        found[key] = default
    return found


def _check_name(key: Any, what: str, where: str, after: str = "") -> None:
    """Refuse a name a pipeline could not use as ``${rules.name}``."""
    if not isinstance(key, str) or not key or "}" in key:
        raise ChainError(f"{what} {key!r} in {where}{after} is not a name a pipeline can use as ${{rules.name}}.")


_FROM_SHAPE = (
    "from_pipelines:\n  as_at:\n    pipeline: find_as_at\n    file: out/as_at.csv\n    column: as_at\n"
    "    example: 2026-03-14"
)


def _from_pipelines(
    value: Any, parameters: Mapping[str, Any], members: Sequence[Member], where: str
) -> dict[str, FromPipeline]:
    """The values taken from a pipeline's one-row result, each checked on its own."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ChainError(f"'from_pipelines' in {where} is {value!r}. Write one entry per value, for example\n{_FROM_SHAPE}")
    names = [member.name for member in members]
    found: dict[str, FromPipeline] = {}
    for key, item in value.items():
        _check_name(key, "The value", where)
        at = f"the value {key} under 'from_pipelines' in {where}"
        if key in parameters:
            raise ChainError(
                f"{key} is both a parameter and a value under 'from_pipelines' in {where}. A value comes from one "
                f"place: rename one of them."
            )
        if not isinstance(item, Mapping):
            raise ChainError(f"The value {key} under 'from_pipelines' in {where} is {item!r}. Write it as, for example\n{_FROM_SHAPE}")
        refuse_unknown(item, FROM_KEYS, at)
        missing = [field for field in FROM_KEYS if field not in item]
        if missing:
            raise ChainError(
                f"The value {key} under 'from_pipelines' in {where} has no {', '.join(repr(one) for one in missing)}. "
                f"It needs all of {', '.join(FROM_KEYS)}, for example\n{_FROM_SHAPE}"
            )
        pipeline, file, column, example = (item[field] for field in FROM_KEYS)
        if pipeline not in names:
            raise ChainError(
                f"'pipeline' for {at} is {pipeline!r}, which is not a pipeline of this chain. Name the pipeline "
                f"that writes the file: {', '.join(names)}."
            )
        if not isinstance(file, str) or not file.strip():
            raise ChainError(f"'file' for {at} is {file!r}. Name the file {pipeline} writes, such as out/{key}.csv.")
        if "*" in file or is_remote(file) or not file.lower().endswith(FROM_ENDINGS):
            raise ChainError(
                f"'file' for {at} is {file!r}. Name one file in the project folder that {pipeline} writes, ending "
                f"in {', '.join(FROM_ENDINGS)}: not a pattern, and not an address in storage."
            )
        if not isinstance(column, str) or not column:
            raise ChainError(f"'column' for {at} is {column!r}. Name the column of {file} that holds the value.")
        if _kind(example) in (None, "list"):
            raise ChainError(
                f"'example' for {at} is {example!r}. Give one value of the kind {file} holds: text, a whole number, "
                f"a number, true or false, a date, or a date and time. The chain is checked with it before "
                f"{pipeline} has run."
            )
        found[key] = FromPipeline(key, pipeline, file, column, example)
    return found


def _derived(
    value: Any, parameters: Mapping[str, Any], taken: Mapping[str, FromPipeline], where: str
) -> dict[str, Derived]:
    """The derived values, each checked on its own: one expression reading only names above it."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ChainError(
            f"'derived' in {where} is {value!r}. Write one 'name: expression' line per value, for example\n"
            f"derived:\n  period_end: month_end([period])"
        )
    names = list(value)
    found: dict[str, Derived] = {}
    for key, expression in value.items():
        _check_name(key, "The derived value", where, f", {expression},")
        if key in parameters or key in taken:
            other = "a parameter" if key in parameters else "a value under 'from_pipelines'"
            raise ChainError(
                f"{key} is both {other} and a derived value, {expression}, in {where}. A value comes from one "
                f"place: rename one of them."
            )
        if isinstance(expression, list):
            raise ChainError(
                f"The derived value {key} in {where} was read as a list, because it starts with '['. Put the "
                f"expression in quotes: {key}: '[...] ...'."
            )
        if not isinstance(expression, str) or not expression.strip():
            raise ChainError(
                f"The derived value {key} in {where} is {expression!r}. Write one expression, such as "
                f"month_end([period])."
            )
        shown = f"The derived value {key} in {where}, {expression},"
        written, dated, clocked = _read_expression(expression, shown)
        usable = [
            *(one for one, default in parameters.items() if _kind(default) != "list"),
            *taken,
            *found,
        ]
        may = f"It may read: {', '.join(usable) or 'no value yet'}."
        for one in written:
            if one in usable:
                continue
            if one in parameters:
                raise ChainError(
                    f"{shown} reads [{one}], which is a list. A derived value is worked out from single values. {may}"
                )
            if one in names:
                raise ChainError(
                    f"{shown} reads [{one}], which is a derived value further down. A derived value reads only "
                    f"the values above it: move {key} below {one}. {may}"
                )
            raise ChainError(f"{shown} reads [{one}], which is not a parameter or a value of the chain. {may}")
        found[key] = Derived(key, expression, written, dated=dated, clocked=clocked)
    return found


def _read_expression(expression: str, shown: str) -> tuple[tuple[str, ...], bool, bool]:
    """The names an expression reads, in the order written, and whether it calls today() and run_started()."""
    from ..expr import ExpressionError, calls_run_started, calls_today, references

    try:
        reads = references(expression)
        dated = calls_today(expression)
        clocked = calls_run_started(expression)
    except ExpressionError as error:
        raise ChainError(f"{shown} is not an expression the library can read: {error}") from None
    return tuple(sorted(reads, key=lambda one: (expression.find(f"[{one}]"), one))), dated, clocked


_CHECK_SHAPE = (
    "checks:\n  quarter_end:\n    check: \"mod(month([period_end]), 3) = 0\"\n"
    "    message: \"The period must be the last month of a quarter.\""
)


def _checks(
    value: Any,
    parameters: Mapping[str, Any],
    taken: Mapping[str, FromPipeline],
    derived: Mapping[str, Derived],
    where: str,
) -> dict[str, Check]:
    """The checks, each read on its own: an expression that may read every single value, and a message.

    A check comes after every derived value, wherever it is written in the file.
    Why: docs/design/chains.md#checks-are-not-derived-values
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ChainError(f"'checks' in {where} is {value!r}. Write one entry per check, for example\n{_CHECK_SHAPE}")
    usable = [*(one for one, default in parameters.items() if _kind(default) != "list"), *taken, *derived]
    may = f"It may read: {', '.join(usable) or 'no value: the chain has none'}."
    found: dict[str, Check] = {}
    for key, item in value.items():
        _check_name(key, "The check", where)
        at = f"the check {key} under 'checks' in {where}"
        if key in parameters or key in taken or key in derived:
            other = (
                "a parameter" if key in parameters
                else "a value under 'from_pipelines'" if key in taken
                else "a derived value"
            )
            raise ChainError(
                f"{key} is both {other} and a check in {where}. A name means one thing: rename the check."
            )
        if not isinstance(item, Mapping):
            raise ChainError(f"The check {key} in {where} is {item!r}. Write it as, for example\n{_CHECK_SHAPE}")
        refuse_unknown(item, CHECK_KEYS, at)
        for part in CHECK_KEYS:
            written = item.get(part)
            if isinstance(written, list):
                raise ChainError(
                    f"'{part}' for {at} was read as a list, because it starts with '['. Put it in quotes: "
                    f"{part}: '[...] ...'."
                )
            if not isinstance(written, str) or not written.strip():
                what = "an expression that gives true or false, such as [period_end] > [period_start]" if part == "check" else (
                    "the sentence to show when the check fails"
                )
                raise ChainError(f"'{part}' for {at} is {written!r}. Write {what}.")
        expression, message = item["check"], item["message"]
        shown = f"The check {key} in {where}, {expression},"
        reads, dated, clocked = _read_expression(expression, shown)
        for one in reads:
            if one in usable:
                continue
            if one in parameters:
                raise ChainError(f"{shown} reads [{one}], which is a list. A check reads single values. {may}")
            raise ChainError(f"{shown} reads [{one}], which is not a parameter or a value of the chain. {may}")
        found[key] = Check(key, expression, message.strip(), reads, dated=dated, clocked=clocked)
    return found


def _max_parallel(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ChainError(
            f"'max_parallel' in {where} is {value!r}. Write how many pipelines may run at the same moment: "
            f"a whole number, 1 or more. Leave it out for {DEFAULT_MAX_PARALLEL}."
        )
    return value


# ---------------------------------------------------------------------------
# Parameter values
# ---------------------------------------------------------------------------

_KIND_WORDS = {
    "text": "text",
    "whole number": "a whole number",
    "number": "a number",
    "true or false": "true or false",
    "date": "a date, written 2026-11-30",
    "date and time": "a date and time, written 2026-11-30 09:00:00",
    "list": "a list, written A;B or [A, B]",
}


def _kind(value: Any) -> str | None:
    """The kind of a parameter value, in plain words, or None for a value a parameter cannot hold."""
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, int):
        return "whole number"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, datetime):
        return "date and time"
    if isinstance(value, date):
        return "date"
    if isinstance(value, list) and all(_kind(item) not in (None, "list") for item in value):
        return "list"
    return None


def value_for(name: str, default: Any, given: Any, where: str) -> Any:
    """The value ``given`` for a parameter, as the same kind as its default, or a refusal.

    Text from a command line or a scheduler's form is read the way YAML reads it, so ``2026-11-30``
    becomes a date where the default is a date. Where the default is text, the text is kept as typed.
    """
    wanted = _kind(default)
    value = given
    if isinstance(given, str) and wanted == "list":
        value = _listed(name, default, given, where)
    elif isinstance(given, str) and wanted in ("whole number", "number"):
        value = _number(given)
    elif isinstance(given, str) and wanted not in (None, "text"):
        value = read_value(given)
    if wanted == "number" and _kind(value) == "whole number":
        value = float(value)
    if _kind(value) != wanted:
        raise ChainError(
            f"The parameter {name} in {where} is {_KIND_WORDS[wanted or 'text']} (its default is {default!r}), "
            f"and the value given, {given!r}, is not. Give {_KIND_WORDS[wanted or 'text']}."
        )
    return value


def _listed(name: str, default: list[Any], given: str, where: str) -> list[Any]:
    """A list written as values between semicolons, ``A;B``. Blank text is the empty list.

    Each value is read as the kind the default's values are, so ``2026-11-30;2026-12-31`` gives dates
    where the default holds dates. With an empty default, or one mixing kinds, each value stays text.
    A blank value between two semicolons is refused: it is more likely a slip than a value.
    """
    if not given.strip():
        return []
    if given.lstrip().startswith("["):
        pieces = _bracketed(name, given, where)
    else:
        pieces = [piece.strip() for piece in given.split(";")]
    if "" in pieces:
        raise ChainError(
            f"The parameter {name} in {where} was given {given!r}, which has a blank value between "
            f"semicolons. Write the values as A;B, with nothing blank, or write nothing for no values."
        )
    kinds = {_kind(item) for item in default}
    if len(kinds) != 1 or kinds == {"text"}:
        return pieces
    (kind,) = kinds
    listed = []
    for piece in pieces:
        try:
            listed.append(value_for(name, default[0], piece, where))
        except ChainError:
            raise ChainError(
                f"The parameter {name} in {where} is a list of values that are each {_KIND_WORDS[kind or 'text']} "
                f"(its default is {default!r}), and {piece!r} in the value given, {given!r}, is not. Give "
                f"{_KIND_WORDS[kind or 'text']} for each value."
            ) from None
    return listed


_WHOLE: Final[re.Pattern[str]] = re.compile(r"[-+]?\d+")
_DECIMAL: Final[re.Pattern[str]] = re.compile(r"[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?")


def _bracketed(name: str, given: str, where: str) -> list[str]:
    """A list written ``[A, B]``, each value kept as the text typed, to be read as the default's kind."""
    import yaml

    try:
        found = yaml.load(given, Loader=yaml.BaseLoader)
    except yaml.YAMLError:
        found = None
    if not isinstance(found, list) or not all(isinstance(item, str) for item in found):
        raise ChainError(
            f"The parameter {name} in {where} was given {given!r}, which is not a list of values. Write A;B, or [A, B]."
        )
    return [item.strip() for item in found]


def _number(text: str) -> Any:
    """A number typed as plain digits, read in base 10. Anything else is left as text, to be refused.

    YAML would read ``0100`` as the octal 64, ``1:30`` as 90 and ``0x10`` as 16.
    """
    written = text.strip()
    if _WHOLE.fullmatch(written):
        return int(written, 10)
    if _DECIMAL.fullmatch(written):
        return float(written)
    return text


def read_value(text: str) -> Any:
    """Text read as one YAML value. Text YAML cannot read stays text."""
    import yaml

    from ..loader import yaml_loader

    try:
        return yaml.load(text, Loader=yaml_loader())
    except (yaml.YAMLError, ValueError):
        return text
