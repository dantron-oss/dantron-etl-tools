"""A chain's values for one run: its parameters, the values taken from its pipelines, and those worked out.

:func:`chain_values` is the one place a chain's values are worked out. Loading a chain and running one
of its pipelines on its own both call it, so the two can never give a pipeline different values.

- A **parameter** is the default in the chain file, or the value given for this run.
- A value **from a pipeline** (``from_pipelines``) is its ``example`` until that pipeline has run; then
  it is read from the one-row file the pipeline wrote (:func:`take_value`). It can also be given for a
  run that does not run that pipeline.
- A **derived** value is one expression of the library's expression language, worked out on a one-row
  frame of the values above it. It cannot be given: give the values it reads. Its ``today()`` gives the
  chain's one date, and its ``run_started()`` the moment the chain's run started, as every pipeline's do.
- A **check** is one expression that must give true, worked out on the same kind of one-row frame as
  soon as every value it reads is known, so it can stop a wrong parameter before a derived value fails. When it gives false the chain is refused with the check's own message.

Why: docs/design/chains.md#values-worked-out-from-the-parameters
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

import polars as pl

from .chain_file import _KIND_WORDS, ChainError, ChainFile, Check, Derived, FromPipeline, _kind, value_for

__all__ = ["ChainValues", "chain_values", "take_value"]


@dataclass(frozen=True)
class ChainValues:
    """Every value of a chain for one run, by where it comes from."""

    #: Every parameter: its default, or the value given for this run.
    parameters: Mapping[str, Any]
    #: Every value from a pipeline: its example, the value given for this run, or the value taken.
    taken: Mapping[str, Any]
    #: Every derived value, worked out in file order.
    derived: Mapping[str, Any]
    #: The values given for this run, as given.
    asked: Mapping[str, Any]

    def every(self) -> dict[str, Any]:
        """All of them by name, as a pipeline's ``${rules.name}`` reads them."""
        return {**self.parameters, **self.taken, **self.derived}


def chain_values(
    chain: ChainFile,
    asked: Mapping[str, Any] | None,
    shown: str,
    taken: Mapping[str, Any] | None = None,
    *,
    as_of: date | None = None,
    run_started: datetime | None = None,
    checked: bool = True,
) -> ChainValues:
    """The chain's values for one run, or a :class:`ChainError` naming what to change.

    ``asked`` gives values for this run, as text or as values: parameters, and values from a pipeline
    that this run does not run. ``taken`` holds values already read from a pipeline's file in this run.
    A value given for a derived value, or for a name the chain does not have, is refused.

    ``as_of`` is the chain's date, which today() gives in a derived value. A derived value that calls
    today() is refused without one. ``run_started`` is the moment run_started() gives; left out, the
    clock is read once here.

    Each check is worked out as soon as every value it reads is known: one reading only parameters and
    taken values before any derived value, the rest after the last derived value they read, in file
    order among those ready together. The first that is not true is refused with its message. ``checked`` False leaves the checks out: only for values worked out at a stand-in moment.
    """
    asked = dict(asked or {})
    for key in asked:
        if key in chain.derived:
            derived = chain.derived[key]
            bases = chain.bases(key)
            give = " and ".join(bases) if bases else "nothing: it is the same whatever the run"
            raise ChainError(
                f"A value was given for {key}, which {shown} works out from {derived.expression}. Give "
                f"{give} instead."
            )
        if key not in chain.parameters and key not in chain.from_pipelines:
            known = ", ".join([*chain.parameters, *chain.from_pipelines]) or "none"
            raise ChainError(f"A value was given for {key!r}, which is not a parameter of {shown}. Its parameters: {known}.")
    parameters = {
        key: value_for(key, default, asked[key], shown) if key in asked else default
        for key, default in chain.parameters.items()
    }
    found: dict[str, Any] = {}
    for key, rule in chain.from_pipelines.items():
        if taken is not None and key in taken:
            found[key] = taken[key]
        elif key in asked:
            found[key] = value_for(key, rule.example, asked[key], shown)
        else:
            found[key] = rule.example
    from ..expr import moment_now

    moment = run_started if run_started is not None else moment_now()
    # A check after a value was taken runs between pipelines: some have run, and the rest do not start.
    stopped = "No other pipeline starts." if taken else "Nothing was run."
    waiting = list(chain.checks.values()) if checked else []
    derived: dict[str, Any] = {}

    def check_ready() -> None:
        # A check runs as soon as every value it reads is known, so it can guard a derived value it does not
        # read: a parameter written wrongly is refused with the author's message, not the derived value's error.
        known = {**parameters, **found, **derived}
        for check in [one for one in waiting if all(name in known for name in one.reads)]:
            waiting.remove(check)
            _check(check, known, shown, as_of, moment, stopped)

    check_ready()
    for one in chain.derived.values():
        derived[one.name] = _work_out(one, {**parameters, **found, **derived}, shown, as_of, moment)
        check_ready()
    return ChainValues(
        parameters=MappingProxyType(parameters),
        taken=MappingProxyType(found),
        derived=MappingProxyType(derived),
        asked=MappingProxyType(asked),
    )


# ---------------------------------------------------------------------------
# A derived value
# ---------------------------------------------------------------------------

_KINDS = "text, a whole number, a number, true or false, a date, or a date and time"


def _column(name: str, value: Any) -> pl.Series:
    """One value as a one-row column of the type a frame read from a file would give it."""
    if isinstance(value, bool):
        return pl.Series(name, [value], dtype=pl.Boolean)
    if isinstance(value, int):
        return pl.Series(name, [value], dtype=pl.Int64)
    if isinstance(value, float):
        return pl.Series(name, [float(value)], dtype=pl.Float64)
    if isinstance(value, str):
        return pl.Series(name, [value], dtype=pl.String)
    if isinstance(value, datetime):
        return pl.Series(name, [value])
    if isinstance(value, date):
        return pl.Series(name, [value], dtype=pl.Date)
    raise ChainError(f"{name} holds {value!r}, which a derived value cannot read.")  # refused when the file is read


def _evaluate(
    name: str,
    expression: str,
    reads: tuple[str, ...],
    dated: bool,
    said: str,
    known: Mapping[str, Any],
    as_of: date | None,
    moment: datetime,
) -> tuple[Any, pl.DataType]:
    """One expression worked out on a one-row frame of the values it reads: its value and its type.

    Its today() gives ``as_of`` and its run_started() gives ``moment``, the chain's date and moment.
    Shared by derived values and checks. Why: docs/design/chains.md#the-chains-clock
    """
    from ..expr import MAX_COMPILED_PARTS, ExpressionError, ExpressionTooLarge, compile_expr, run_date, run_moment
    from ..viewer.project import SETTINGS_FILE

    if dated and as_of is None:
        raise ChainError(
            f"{said} calls today(), and the project states no time zone to read today's date in. Add a line such "
            f"as 'time_zone: America/New_York' to {SETTINGS_FILE}, or give the date with --as-of 2026-11-30. "
            f"Nothing was run."
        )
    frame = pl.DataFrame([_column(one, known[one]) for one in reads])
    read = _read(reads, known)
    try:
        with run_date(as_of) if as_of is not None else nullcontext(), run_moment(moment):
            result = frame.select(compile_expr(expression, frame.schema).alias(name))
    except ExpressionTooLarge:
        # A check reads derived values too, so the same advice fits both: a derived value of its own, above it.
        raise ChainError(
            f"{said} works out to more than {MAX_COMPILED_PARTS:,} parts for the engine, too many to work out "
            f"safely. Split it: work out part of it as another derived value above {name}, and read "
            f"that value here by its name in brackets."
        ) from None
    except ExpressionError as error:
        raise ChainError(f"{said} cannot be worked out from {read}: {error}") from None
    except pl.exceptions.PolarsError as error:
        raise ChainError(f"{said} cannot be worked out from {read}: {type(error).__name__}: {error}") from None
    if result.height != 1:
        raise ChainError(f"{said} gives {result.height} values, not one. Write an expression that gives one value.")
    return result.item(), result.schema[name]


def _read(reads: tuple[str, ...], known: Mapping[str, Any]) -> str:
    """The values an expression read, as ``name = value``, for a refusal."""
    return ", ".join(f"{one} = {known[one]!r}" for one in reads) or "no values"


def _work_out(derived: Derived, known: Mapping[str, Any], shown: str, as_of: date | None, moment: datetime) -> Any:
    """One derived value, worked out on a one-row frame of the values it reads.

    Its today() gives ``as_of`` and its run_started() gives ``moment``, the chain's date and moment.
    Why: docs/design/chains.md#the-chains-clock
    """
    said = f"The derived value {derived.name} in {shown}, {derived.expression},"
    value, dtype = _evaluate(
        derived.name, derived.expression, derived.reads, derived.dated, said, known, as_of, moment
    )
    read = _read(derived.reads, known)
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        raise ChainError(
            f"{said} gives no value from {read}. Text a function cannot read, such as a date written another way, "
            f"gives none. Check those values, or the expression."
        )
    if not (dtype.is_integer() or dtype.is_float() or dtype in (pl.String, pl.Boolean, pl.Date, pl.Datetime)):
        raise ChainError(
            f"{said} gives {value!r}, of the type {dtype}, from {read}. A chain's value is {_KINDS}. Change the "
            f"expression to give one of those."
        )
    return value


def _check(
    check: Check, known: Mapping[str, Any], shown: str, as_of: date | None, moment: datetime, stopped: str
) -> None:
    """Refuse the chain unless ``check`` gives true, with the author's message and the values it read.

    ``stopped`` says what the refusal means for the run: nothing was run, or no other pipeline starts.
    """
    said = f"The check {check.name} in {shown}, {check.expression},"
    value, dtype = _evaluate(check.name, check.expression, check.reads, check.dated, said, known, as_of, moment)
    read = _plain(check.reads, known)
    if value is None:
        raise ChainError(
            f"{said} gives no value from {read}, so it cannot say true or false. Check those values, or the "
            f"expression. {stopped}"
        )
    if dtype != pl.Boolean:
        raise ChainError(
            f"{said} gives {value!r}, of the type {dtype}, from {read}. A check gives true or false: write a "
            f"comparison, such as [period_end] > [period_start]. {stopped}"
        )
    if value is not True:
        raise ChainError(
            f"The check {check.name} in {shown} failed: {check.message}\n"
            f"{check.expression} is false for {read}. {stopped}"
        )


def _plain(reads: tuple[str, ...], known: Mapping[str, Any]) -> str:
    """The values a check read, as ``name = value``: text in quotes, a date as 2026-03-31."""
    def shown(value: Any) -> str:
        if isinstance(value, str):
            return repr(value)
        if isinstance(value, datetime):
            return value.isoformat(sep=" ")
        if isinstance(value, date):
            return value.isoformat()
        return str(value).lower() if isinstance(value, bool) else str(value)

    return ", ".join(f"{one} = {shown(known[one])}" for one in reads) or "no values"


# ---------------------------------------------------------------------------
# A value taken from a pipeline's result
# ---------------------------------------------------------------------------


def take_value(root: Path, rule: FromPipeline) -> Any:
    """The value in ``rule.column`` of the one-row file ``rule.file``, as the kind of ``rule.example``.

    A CSV file is read as text, and the text is read as the example's kind the way ``--set`` reads it.
    So is text in a JSON file, which has no dates. A value in a Parquet file must already be that kind.
    Refused, naming the file and the pipeline: a file that is missing or cannot be read, no row or more
    than one, the column missing, or a value that is blank or of another kind.
    """
    path = Path(rule.file) if Path(rule.file).is_absolute() else Path(root) / rule.file
    said = f"{rule.name} is {rule.described()}, but"
    if not path.is_file():
        raise ChainError(f"{said} {rule.pipeline} finished without writing {rule.file}.")
    count, row, columns = _rows(path, said, rule)
    if count != 1:
        raise ChainError(
            f"{said} {rule.file} has {count} rows. It must have exactly one, so the value is not a guess. "
            f"Change {rule.pipeline} so it writes one row."
        )
    if rule.column not in columns:
        raise ChainError(
            f"{said} {rule.file} has no column {rule.column}. Its columns: {', '.join(columns) or 'none'}."
        )
    value = row.get(rule.column)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ChainError(f"{said} {rule.column} in {rule.file} is blank. {rule.pipeline} must write a value there.")
    wanted = _kind(rule.example)
    kind = "number" if wanted == "number" and _kind(value) == "whole number" else _kind(value)
    if isinstance(value, str) and path.suffix.lower() != ".parquet":
        try:
            return value_for(rule.name, rule.example, value, rule.file)
        except ChainError:
            kind = None
    elif kind == wanted:
        return float(value) if wanted == "number" else value
    raise ChainError(
        f"{said} {rule.column} in {rule.file} holds {value!r}, which is not {_KIND_WORDS[wanted or 'text']} like "
        f"the example, {rule.example!r}. Change {rule.pipeline}, or the example."
    )


def _rows(path: Path, said: str, rule: FromPipeline) -> tuple[int, dict[str, Any], list[str]]:
    """How many rows a .csv, .parquet or .json file has, its first row, and its column names."""
    ending = path.suffix.lower()
    try:
        if ending == ".json":
            data = json.loads(path.read_text(encoding="utf8"))
            if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
                raise ChainError(f"{said} {rule.file} is not a list of records, [{{\"{rule.column}\": ...}}].")
            columns = list(dict.fromkeys(key for row in data for key in row))
            return len(data), (data[0] if data else {}), columns
        if ending == ".parquet":
            frame = pl.read_parquet(path)
        else:
            frame = pl.read_csv(path, infer_schema=False)
    except ChainError:
        raise
    except (OSError, ValueError, pl.exceptions.PolarsError) as error:
        raise ChainError(f"{said} {rule.file} could not be read: {error}") from None
    return frame.height, (frame.row(0, named=True) if frame.height else {}), frame.columns
