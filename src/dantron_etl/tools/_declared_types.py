"""Turning text into the type a flow's 'column_types' names, shared by the readers that take it.

A reader collects each column's values as text, with null for a blank. A column the flow lists in
'column_types' is converted here; a value that will not convert stops the run, naming the column and
the value. It never becomes a silent null.
"""

import datetime as dt
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, DataError
from ..column_types import (
    DATE_DEFAULT_FORMAT,
    DATETIME_DEFAULT_FORMAT,
    DECLARED_DTYPE,
    EXACT_DIGITS,
    EXACT_TYPE,
    TEMPORAL_TYPES,
    TIME_DEFAULT_FORMAT,
    check_places,
    exact_from_text,
)

_INT_LITERAL: Final[re.Pattern[str]] = re.compile(r"[-+]?\d+")
_FLOAT_LITERAL: Final[re.Pattern[str]] = re.compile(r"[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?")
_FRACTION: Final[re.Pattern[str]] = re.compile(r"\.\d+$")


def validate_column_types(tool: str, column_types: Sequence[Mapping[str, Any]]) -> None:
    """Refuse two rulings for one column, or a format on a type no format says anything about."""
    seen: set[str] = set()
    for index, entry in enumerate(column_types):
        column = entry["column"]
        declared_type = entry["type"]
        check_places(declared_type, entry.get("places"), f"column_types[{index}].places")
        fmt = entry.get("format")
        if column in seen:
            raise ConfigError(f"{tool} declares column_types for column {column!r} more than once")
        seen.add(column)
        if fmt is not None and declared_type not in TEMPORAL_TYPES:
            raise ConfigError(
                f"{tool} refuses a format on column {column!r}: format only constrains "
                f"{', '.join(sorted(TEMPORAL_TYPES))}, not {declared_type!r}"
            )


def declared_series(
    tool: str, name: str, values: list[str | None], entry: Mapping[str, Any], *, source: str = "file"
) -> pl.Series:
    """``values`` converted to the type ``entry`` declares, or a refusal naming what would not convert.

    ``source`` is what the values came from, as the refusal names it: 'file' or 'response'.
    """
    declared_type = entry["type"]
    if declared_type == EXACT_TYPE:
        return _exact_series(tool, name, values, entry["places"], source)
    convert = _converter(declared_type, entry.get("format"))

    converted: list[Any] = []
    failures: list[str] = []
    for raw in values:
        if raw is None:
            converted.append(None)
            continue
        try:
            converted.append(convert(raw))
        except ValueError:
            failures.append(raw)

    if failures:
        raise DataError(
            f"{tool} could not convert column {name!r} to declared type {declared_type!r}",
            offending=pl.DataFrame({name: failures}),
            total=len(values),
        )

    return pl.Series(name, converted, dtype=DECLARED_DTYPE[declared_type])


def _exact_series(tool: str, name: str, values: list[str | None], places: int, source: str) -> pl.Series:
    """``values`` read as exact decimals with ``places``, or a refusal naming the ones that do not fit."""
    text = pl.Series(name, values, dtype=pl.String)
    converted = exact_from_text(text, places)
    if converted.misfits.any():
        raise DataError(
            f"{tool} could not convert column {name!r} to declared type 'Decimal' with {places} places: a "
            f"value converts when written as plain digits, with an optional point and minus sign, such as "
            f"-12.50, with at most {places} places and at most {EXACT_DIGITS - places} digits before the "
            f"point. Correct the {source}, or declare the column String to keep the text as written",
            offending=pl.DataFrame({name: text.filter(converted.misfits)}),
            total=len(values),
        )
    return converted.values


def _converter(declared_type: str, fmt: str | None) -> Callable[[str], Any]:
    if declared_type == "String":
        return lambda text: text
    if declared_type == "Int64":
        return _parse_int
    if declared_type == "Float64":
        return _parse_float
    if declared_type == "Boolean":
        return _parse_boolean
    if declared_type == "Date":
        resolved = fmt or DATE_DEFAULT_FORMAT
        return lambda text: dt.datetime.strptime(text, resolved).date()
    if declared_type == "Datetime":
        resolved = fmt or DATETIME_DEFAULT_FORMAT
        return lambda text: dt.datetime.strptime(_truncate_fraction(text, resolved), resolved)
    if declared_type == "Time":
        resolved = fmt or TIME_DEFAULT_FORMAT
        return lambda text: dt.datetime.strptime(_truncate_fraction(text, resolved), resolved).time()
    raise AssertionError(f"unreachable declared type {declared_type!r}")  # pragma: no cover


def _truncate_fraction(text: str, fmt: str) -> str:
    """`text` with fractional seconds cut to six digits, which is all a Python datetime holds."""
    if "%f" not in fmt:
        return text
    match = _FRACTION.search(text)
    if match is None:
        return text
    return text[: match.start()] + match.group(0)[:7]


def _parse_int(text: str) -> int:
    if not _INT_LITERAL.fullmatch(text):
        raise ValueError(f"{text!r} is not a whole number")
    return int(text)


def _parse_float(text: str) -> float:
    if not _FLOAT_LITERAL.fullmatch(text):
        raise ValueError(f"{text!r} is not a number")
    return float(text)


def _parse_boolean(text: str) -> bool:
    if text == "true":
        return True
    if text == "false":
        return False
    raise ValueError(f"{text!r} is not a boolean literal")
