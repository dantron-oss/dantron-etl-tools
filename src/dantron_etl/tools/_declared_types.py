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

#: A date and time written with no 'format': a date, then 'T' or a space and hours and minutes,
#: then seconds, then a fraction of a second. Each later part is optional.
_DATETIME_TEXT: Final[str] = r"^([0-9]{4})-([0-9]{2})-([0-9]{2})(?:[T ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]+))?)?)?$"
#: A time of day written with no 'format': hours and minutes, then seconds, then a fraction.
_TIME_TEXT: Final[str] = r"^([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]+))?)?$"

#: The forms a Datetime or Time reads in when no 'format' is given, as the help and refusals say them.
DEFAULT_FORMS: Final[str] = (
    "a Datetime as 2026-11-30, 2026-11-30 14:05, 2026-11-30T14:05:09 or 2026-11-30T14:05:09.5 (a bare "
    "date is its midnight); a Time as 14:05, 14:05:09 or 14:05:09.5. No time zone: '2026-11-30T14:05Z' "
    "and '+02:00' are refused"
)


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
    if declared_type in ("Datetime", "Time") and entry.get("format") is None:
        text = pl.Series(name, values, dtype=pl.String)
        read = read_temporal_text(text, declared_type)
        failed = text.is_not_null() & read.is_null()
        if failed.any():
            raise DataError(
                f"{tool} could not convert column {name!r} to declared type {declared_type!r}: with no 'format', "
                f"it reads {DEFAULT_FORMS}. Correct the {source}, or give the column a 'format'",
                offending=pl.DataFrame({name: text.filter(failed)}),
                total=len(values),
            )
        return read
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


def read_temporal_text(text: pl.Series, declared_type: str) -> pl.Series:
    """Text read as a 'Datetime' or a 'Time' in the forms written with no format; null where it does not read.

    A Datetime is 2026-11-30, read as its midnight, or that date then 'T' or one space and 14:05,
    14:05:09 or 14:05:09.5. A Time is 14:05, 14:05:09 or 14:05:09.5. Every part has two digits, the
    year four. A fraction is cut to six digits, which is all the column holds. A time zone, an hour
    past 23, a minute or second past 59, and a day the month does not have do not read. read_csv,
    read_json, get_api and cast_columns all read text through here, so they read the same text the
    same way.
    """
    pattern = _DATETIME_TEXT if declared_type == "Datetime" else _TIME_TEXT
    fields = ("year", "month", "day", "hour", "minute", "second", "fraction") if declared_type == "Datetime" else (
        "hour", "minute", "second", "fraction"
    )
    parts = pl.DataFrame({"text": text}).select(
        pl.col("text").str.extract_groups(pattern).struct.rename_fields(list(fields)).struct.unnest()
    )
    number = {name: pl.col(name).cast(pl.Int64).fill_null(0) for name in ("hour", "minute", "second")}
    micro = pl.concat_str(pl.col("fraction"), pl.lit("000000")).str.slice(0, 6).cast(pl.Int64).fill_null(0)
    in_range = (number["hour"] <= 23) & (number["minute"] <= 59) & (number["second"] <= 59)
    if declared_type == "Datetime":
        day = pl.concat_str(pl.col("year"), pl.col("month"), pl.col("day"), separator="-").str.to_date("%Y-%m-%d", strict=False)
        whole = day.cast(pl.Datetime("us")) + pl.duration(
            hours=number["hour"], minutes=number["minute"], seconds=number["second"], microseconds=micro
        )
        value = pl.when(in_range & (pl.col("year") != "0000")).then(whole)
        dtype: pl.DataType = pl.Datetime("us")
    else:
        nanoseconds = ((number["hour"] * 60 + number["minute"]) * 60 + number["second"]) * 1_000_000_000 + micro * 1_000
        # Cast after the when: an older polars casts every row first, and 24:00 is past the end of a day.
        value = pl.when(in_range & pl.col("hour").is_not_null()).then(nanoseconds)
        dtype = pl.Time
    return parts.select(value.cast(dtype).alias(text.name)).to_series()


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
