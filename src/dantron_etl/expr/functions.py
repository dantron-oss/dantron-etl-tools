"""Every function the language has, each defined once.

One entry per function says which arguments it takes, what it gives back, how its column is built,
and what it is for. The whitelist, the arity check and the result types are all read from this
table. To add a function, add one entry and the function that builds its column.
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal

import polars as pl

from .arguments import (
    LARGEST_COUNT,
    PLACEHOLDER_NAME,
    REWRITE_REASON,
    SEPARATOR_REASON,
    Characters,
    Choice,
    DateFormat,
    Namespace,
    Param,
    TIME_PARTS,
    Pattern,
    PlaceholderName,
    QuotedText,
    TextFormat,
    TimeZone,
    Value,
    WholeNumber,
    date_parts,
    probe_pattern,
)
from . import exact
from .dates import MAX_YEAR, MIN_YEAR, count_between, date_or_null, days_in_month
from .errors import Refusal
from .families import Family
from .formatting import rounded_half_away, written_as_text
from .today import RUN_STARTED, RUN_STARTED_UTC, TODAY, date_for_today, instant_for_run_started_utc, moment_for_run_started


@dataclass(frozen=True)
class NoAnswer:
    """The rows a function has no answer for. The step stops on them instead of writing a null.

    `when` is given what the builder is given and is true on such a row. `problem` says what is wrong:
    {0}, {1} ... stand for the arguments as the author wrote them, and {found} for the values found
    in argument number `shows`. `remedy` says what to do. `written`, where set, is the range a number
    written in the file as that argument must lie in: outside it, no row could have an answer, so it
    is refused when the file loads. `shown`, where set, gives the values {found} quotes instead of
    argument `shows`; it is given what `when` is given.
    """

    when: Callable[..., pl.Expr]
    problem: str
    shows: int
    remedy: str
    written: tuple[int, int] | None = None
    shown: Callable[..., pl.Expr] | None = None


@dataclass(frozen=True)
class Function:
    """Everything about one function: its arguments, its result, its builder, its summary and example.

    `params` lists the arguments in order. The last `optional` of them may be left out, and the builder
    is then given fewer. A `variadic` function has one entry that every argument must meet, and needs at
    least two. `repeats`, where set, makes the last `repeats` arguments a group that may be written
    again and again, at least once: fill()'s name and value. `result` is the family returned ("common": the
    family the arguments agree on). `result_dtype` is the exact type where known ("subject": the first
    argument's; "common": worked out from all; a function: given the first argument's type, then each
    argument written in the file, it gives the answer's). `to_polars` builds the column from a polars expression
    per value argument and the Python value per literal argument. `typed` passes the first argument's
    dtype as `dtype=` (None without a schema): round() and format_number() need it, and every function
    that meets a typeless null (pl.Null) with it, to answer null instead of an engine error. `no_answer`
    names the rows the function has no answer for; a tool stops the step on them. `check_written` is
    given every argument as written in the file (None for one worked out per row) and refuses, with a
    Refusal, a combination no row could use.
    """

    name: str
    params: tuple[Param, ...]
    result: Family | Literal["common"]
    to_polars: Callable[..., pl.Expr]
    summary: str
    example: str
    variadic: bool = False
    optional: int = 0
    result_dtype: (
        pl.DataType | Literal["subject", "common"] | Callable[..., pl.DataType | None] | None
    ) = None
    typed: bool = False
    no_answer: NoAnswer | None = None
    #: How the value arguments meet each other, beyond sharing a family. "compared": tested for
    #: equality, so a timestamp against a date is refused as '=' refuses it. "ordered": put in order,
    #: so timestamps on different clocks are refused. "arithmetic": worked out as the operators work,
    #: so an unsigned whole number is widened to Int64.
    meets: Literal["compared", "ordered", "arithmetic"] | None = None
    #: The argument that divides: a zero there stops the step, as a '/' by zero does.
    divides_by: int | None = None
    #: How the function works when one of its values is an exact decimal: given each value and its
    #: type, it gives the exact answer. None means the function treats an exact value as any other.
    on_exact: Callable[..., exact.Exact] | None = None
    repeats: int = 0
    check_written: Callable[..., None] | None = None


def _today() -> pl.Expr:
    """The run's date, the same on every row and in every step. Why: docs/design/expressions.md#today"""
    return pl.lit(date_for_today(), dtype=pl.Date)


def _run_started() -> pl.Expr:
    """The moment the run started, the same on every row and in every step. Why: docs/design/expressions.md#run_started"""
    return pl.lit(moment_for_run_started(), dtype=pl.Datetime("us"))


def _run_started_utc() -> pl.Expr:
    """The moment the run started as a UTC instant, the same on every row and in every step.

    Why: docs/design/expressions.md#run_started_utc
    """
    return pl.lit(instant_for_run_started_utc(), dtype=pl.Datetime("us", "UTC"))


def _coalesce(*parts: pl.Expr) -> pl.Expr:
    return pl.coalesce(list(parts))


def _concat(*parts: pl.Expr) -> pl.Expr:
    """Join the pieces; null if any piece is null. Why: docs/design/expressions.md#the-function-table"""
    return pl.concat_str(list(parts), separator="", ignore_nulls=False)


# Significant digits a decimal is read to before round() decides whether it is a half.
_READ_DIGITS: Final[dict[pl.DataType, int]] = {pl.Float64(): 15, pl.Float32(): 6}


def _round(subject: pl.Expr, digits: int, *, dtype: pl.DataType | None = None) -> pl.Expr:
    """A number rounded to `digits` places, halves away from zero, like a spreadsheet's ROUND.

    A Float64 is read to 15 significant digits (Float32: 6), so 1.005 rounds to 1.01 as written, though
    its binary value is just below the half. Whole numbers come back as they are; an exact Decimal is
    rounded on its own digits; null, NaN and infinity pass through. Without a schema, the choice is made
    per batch. Why: docs/design/expressions.md#rounding-like-a-spreadsheet-15-significant-digits
    """
    if dtype is None:
        return subject.map_batches(lambda series: _rounded_series(series, digits), is_elementwise=True)
    return _rounded(subject, digits, dtype)


def _rounded(subject: pl.Expr, digits: int, dtype: pl.DataType) -> pl.Expr:
    if isinstance(dtype, pl.Decimal):
        # Reached only without a schema; with one, the compiler uses exact.round_to and checks the rows.
        return exact.round_to((subject, dtype), digits).expr
    read = _READ_DIGITS.get(dtype)
    if read is None:
        if dtype.is_integer() or dtype == pl.Null:
            return subject  # a whole number, or a null: nothing to round
        return subject.round(digits)  # not a number: the engine refuses it, as it always did
    value = subject.cast(pl.Float64)
    magnitude = value.abs().log10().floor()
    half_a_unit = pl.lit(0.5) * pl.lit(10.0).pow(magnitude - (read - 1))
    nudged = (value + value.sign() * half_a_unit).round(digits, mode="half_away_from_zero")
    within_reading = (magnitude + digits) <= (read - 2)
    return pl.when(within_reading).then(nudged).otherwise(value).cast(dtype)


def _rounded_series(series: pl.Series, digits: int) -> pl.Series:
    """round() on a column whose type was not known when the expression was built."""
    return series.to_frame("value").select(_rounded(pl.col("value"), digits, series.dtype)).to_series().alias(series.name)


def _abs(subject: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    # A typeless null has nothing to take the sign off, and stays a typeless null, as in round().
    return subject if dtype == pl.Null else subject.abs()


def _without_negative_zero(value: pl.Expr) -> pl.Expr:
    """-0.0 as 0.0, every other value as it is: a minus sign on a zero reads as a negative figure in a written file."""
    return pl.when(value == 0).then(value.abs()).otherwise(value)


def _floor(subject: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    # A whole number comes back as it is; a Decimal keeps its places; a null of no type stays null.
    return subject if dtype == pl.Null else _without_negative_zero(subject.floor())


def _ceil(subject: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    return subject if dtype == pl.Null else _without_negative_zero(subject.ceil())


def _sign(subject: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    return subject if dtype == pl.Null else _without_negative_zero(subject.sign())


def _mod(dividend: pl.Expr, divisor: pl.Expr) -> pl.Expr:
    """The remainder with the sign of the dividend, as SQL's MOD: mod(-7, 3) is -1.

    The engine's own % takes the divisor's sign (-7 % 3 is 2), so the remainder is worked out on the
    two sizes and given the dividend's sign, which is exact for numbers with a fraction too. The one
    value whose size does not fit its own type, the most negative whole number, makes abs() wrap
    round to a negative; there the engine's remainder is moved to the dividend's sign instead.
    """
    on_sizes = dividend.sign() * (dividend.abs() % divisor.abs())
    floored = dividend % divisor
    moved = pl.when((floored != 0) & ((floored < 0) != (dividend < 0))).then(floored - divisor).otherwise(floored)
    too_large = (dividend.abs() < 0) | (divisor.abs() < 0)
    return _without_negative_zero(pl.when(too_large).then(moved).otherwise(on_sizes))


def _least(*parts: pl.Expr, dtype: pl.DataType | None = None) -> pl.Expr:
    # Nulls are skipped, as PostgreSQL's LEAST skips them; only all nulls give null.
    if dtype is None or not dtype.is_float():
        return pl.min_horizontal(list(parts))
    # Not-a-number is larger than every number, so it is the least only when nothing else is there.
    numbers = pl.min_horizontal([part.cast(dtype).fill_nan(None) for part in parts])
    lone = numbers.is_null() & _any_not_a_number(parts, dtype)
    return pl.when(lone).then(_NOT_A_NUMBER).otherwise(numbers).cast(dtype)


def _greatest(*parts: pl.Expr, dtype: pl.DataType | None = None) -> pl.Expr:
    if dtype is None or not dtype.is_float():
        return pl.max_horizontal(list(parts))
    numbers = pl.max_horizontal([part.cast(dtype).fill_nan(None) for part in parts])
    return pl.when(_any_not_a_number(parts, dtype)).then(_NOT_A_NUMBER).otherwise(numbers).cast(dtype)


# least() and greatest() place not-a-number themselves, above every number as PostgreSQL orders it.
# The engine's own answer differs between its versions and with the order of the arguments.
_NOT_A_NUMBER: Final[pl.Expr] = pl.lit(float("nan"))


def _any_not_a_number(parts: tuple[pl.Expr, ...], dtype: pl.DataType) -> pl.Expr:
    return pl.any_horizontal([part.cast(dtype).is_nan().fill_null(False) for part in parts])


def _nullif(subject: pl.Expr, other: pl.Expr) -> pl.Expr:
    return pl.when(subject == other).then(None).otherwise(subject)


# year(), month() and the rest give Int32, so month([d]) * 100 cannot wrap round. A typeless null
# gives a null of that type: the table promises a whole number, and the answer keeps the promise.
def _year(subject: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    return subject.cast(pl.Int32) if dtype == pl.Null else subject.dt.year()


def _month(subject: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    return subject.cast(pl.Int32) if dtype == pl.Null else subject.dt.month().cast(pl.Int32)


def _day(subject: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    return subject.cast(pl.Int32) if dtype == pl.Null else subject.dt.day().cast(pl.Int32)


def _quarter(subject: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    return subject.cast(pl.Int32) if dtype == pl.Null else subject.dt.quarter().cast(pl.Int32)


def _day_of_week(subject: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    # The engine counts as ISO does: Monday is 1, Sunday is 7.
    return subject.cast(pl.Int32) if dtype == pl.Null else subject.dt.weekday().cast(pl.Int32)


# The engine counts a move of days in nanoseconds, and a move longer than this wraps round to a wrong date.
_MOST_DAYS: Final[int] = 106_751


def _add_days(subject: pl.Expr, count: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    """Move a date by a count of days, built as add_months() builds its offset ('3d').

    A day is a calendar day, so a timestamp keeps its time of day when the clocks change.
    """
    if dtype == pl.Null:
        return subject
    offset = pl.concat_str([count.cast(pl.String), pl.lit("d")], ignore_nulls=False)
    return subject.dt.offset_by(offset)


def _too_many_days(subject: pl.Expr, count: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    # A null date moves nowhere, so no count is too large for it.
    outside = ~count.is_between(-_MOST_DAYS, _MOST_DAYS)
    return subject.is_not_null() & _past_nanoseconds(subject, count, "d", outside, dtype)


def _month_start(subject: pl.Expr) -> pl.Expr:
    return subject.cast(pl.Date).dt.month_start()


def _parse_date(text: pl.Expr, format_: str) -> pl.Expr:
    """Text read as a date in the format; null where it does not match or names no date in the years 1 to 9999."""
    parsed = text.str.strptime(pl.Date, format_, strict=False, exact=True)
    return pl.when(parsed.dt.year().is_between(MIN_YEAR, MAX_YEAR)).then(parsed)


def _unreadable(text: pl.Expr, format_: str) -> pl.Expr:
    return text.is_not_null() & _parse_date(text, format_).is_null()


def _format_date(subject: pl.Expr, format_: str, *, dtype: pl.DataType | None = None) -> pl.Expr:
    """A date or timestamp written as text in the format; null stays null.

    A timestamp in a time zone is written in its own zone, as year() reads it. Month and day names are
    English on every computer: the engine writes them itself and never reads the language settings.
    """
    if dtype == pl.Null:
        return subject.cast(pl.String)
    if dtype is not None and not isinstance(dtype, (pl.Date, pl.Datetime)):
        raise Refusal(f"format_date() writes a date or a timestamp as text, but its first argument holds {dtype}")
    times = sorted({f"'%{part}'" for part in date_parts(format_) if part in TIME_PARTS})
    if dtype == pl.Date and times:
        raise Refusal(
            f"format_date() was given the format '{format_}', which writes a time of day ({', '.join(times)}), but its "
            f"first argument holds dates, and a date has no time. Leave the time out, or give it a timestamp"
        )
    return subject.dt.strftime(format_)


def _add_months(subject: pl.Expr, count: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    """Move a date by a count of months, clamped to the end of a short month (31 Jan + 1 = 28 Feb).

    The count may come from a column, so it is built into polars' offset text ('3mo'). A null on either
    side gives null; a typeless null date stays typeless, since the answer takes the date's type.
    """
    if dtype == pl.Null:
        return subject
    offset = pl.concat_str([count.cast(pl.String), pl.lit("mo")], ignore_nulls=False)
    return subject.dt.offset_by(offset)


# The engine's calendar, measured on polars 1.38.1: from January of the year -262143 to December of
# 262142, counted as year * 12 + month - 1. A date moved past either end made the engine panic.
_FIRST_MONTH: Final[int] = -262_143 * 12
_LAST_MONTH: Final[int] = 262_142 * 12 + 11

# A timestamp kept to the nanosecond holds 1677 to 2262; moved past that, the engine wraps round.
# The limits in microseconds, the unit the check moves such a timestamp in.
_NANOSECOND_REACH: Final[tuple[int, int]] = (-(2**63) // 1000 + 1, (2**63 - 1) // 1000)


def _months_out_of_reach(subject: pl.Expr, count: pl.Expr, *, dtype: pl.DataType | None = None) -> pl.Expr:
    """True where add_months() would take a date past what the engine can hold. Worked out without moving it."""
    if dtype == pl.Null:
        return pl.lit(False)
    # In Float64, so no count is large enough to wrap round in the sum.
    month = subject.dt.year().cast(pl.Float64) * 12 + subject.dt.month().cast(pl.Float64) - 1 + count.cast(pl.Float64)
    outside = ~month.is_between(_FIRST_MONTH, _LAST_MONTH)
    return subject.is_not_null() & _past_nanoseconds(subject, count, "mo", outside, dtype)


def _past_nanoseconds(subject: pl.Expr, count: pl.Expr, unit: str, outside: pl.Expr, dtype: pl.DataType | None) -> pl.Expr:
    """``outside``, and for a timestamp kept to the nanosecond, also where the move lands past 1677 to 2262.

    The move is made in microseconds, which hold it, and only for the counts not already outside.
    """
    if not (isinstance(dtype, pl.Datetime) and dtype.time_unit == "ns"):
        return outside
    within = pl.when(outside).then(0).otherwise(count)
    offset = pl.concat_str([within.cast(pl.String), pl.lit(unit)], ignore_nulls=False)
    moved = subject.dt.cast_time_unit("us").dt.offset_by(offset).dt.epoch("us")
    return outside | ~moved.is_between(*_NANOSECOND_REACH)


# from_epoch(): how many microseconds one of each unit is, and the moments it may give, which are
# the years parse_date() reads: 1 January of the year 1 to the end of 9999, in UTC.
_EPOCH_UNITS: Final[dict[str, int]] = {"s": 1_000_000, "ms": 1_000, "us": 1}
_EPOCH: Final[datetime] = datetime(1970, 1, 1)
_FIRST_MOMENT: Final[int] = (datetime(MIN_YEAR, 1, 1) - _EPOCH) // timedelta(microseconds=1)
_LAST_MOMENT: Final[int] = (datetime(MAX_YEAR, 12, 31, 23, 59, 59, 999_999) - _EPOCH) // timedelta(microseconds=1)


def _epoch_count(value: pl.Expr, unit: str) -> pl.Expr:
    """The count as an Int64 where it lands in the years 1 to 9999, and null everywhere else.

    Checked before it is multiplied, so no count is large enough to wrap round.
    """
    per = _EPOCH_UNITS[unit]
    count = value.cast(pl.Int64, strict=False)  # a UInt64 too large for Int64 becomes null, and is outside
    return pl.when(count.is_between(-(-_FIRST_MOMENT // per), _LAST_MOMENT // per)).then(count)


def _from_epoch(value: pl.Expr, unit: str, *, dtype: pl.DataType | None = None) -> pl.Expr:
    """A count of seconds, milliseconds or microseconds since 1970-01-01 UTC, as a moment in UTC.

    A count outside the years 1 to 9999 gives null here, and the step stops on it (see _epoch_outside).
    """
    if dtype is not None and dtype != pl.Null and not dtype.is_integer():
        raise Refusal(
            f"from_epoch() reads a whole number, a count of seconds, milliseconds or microseconds since 1970, "
            f"but its first argument holds {dtype}"
        )
    moment = _epoch_count(value, unit) * _EPOCH_UNITS[unit]
    return moment.cast(pl.Datetime("us")).dt.replace_time_zone("UTC")


def _epoch_outside(value: pl.Expr, unit: str, *, dtype: pl.DataType | None = None) -> pl.Expr:
    return value.is_not_null() & _epoch_count(value, unit).is_null()


def _local_time(
    moment: pl.Expr, zone: str, written_in: str | None = None, *, dtype: pl.DataType | None = None
) -> pl.Expr:
    """The wall-clock time a moment shows in a zone, as a timestamp with no zone. Null stays null.

    A moment with a zone is moved to `zone` and the zone is then dropped. A timestamp with no zone
    is first read as written in `written_in`. Why the answer has no zone: a report shows a local
    time, and a spreadsheet cell cannot hold a zone.
    """
    if dtype == pl.Null:
        return moment.cast(pl.Datetime("us"))
    if dtype is not None:
        _check_moment(dtype, written_in)
    if written_in is not None:
        moment = _read_in_zone(moment, written_in)
    return moment.dt.convert_time_zone(zone).dt.replace_time_zone(None)


def _check_moment(dtype: pl.DataType, written_in: str | None) -> None:
    """Refuse a first argument local_time() cannot read as a moment, by its type alone."""
    if dtype == pl.Date:
        raise Refusal(
            "local_time() gives the time of day a moment shows on a clock, but its first argument holds Date, "
            "and a date has no time of day. Give it a timestamp"
        )
    if not isinstance(dtype, pl.Datetime):
        raise Refusal(f"local_time() reads a timestamp, but its first argument holds {dtype}")
    if dtype.time_zone is not None and written_in is not None:
        raise Refusal(
            f"local_time() was told the times were written in {written_in!r}, but its first argument is a "
            f"timestamp in time zone {dtype.time_zone!r}, which already says which moment each one is. Take "
            f"out the third argument"
        )
    if dtype.time_zone is None and written_in is None:
        raise Refusal(
            "local_time() reads a moment, but its first argument is a timestamp with no time zone, so which "
            "moment each time stands for is not known. Say the zone its times were written in as a third "
            "argument, as in local_time([paid_at], 'America/New_York', 'UTC')"
        )


def _read_in_zone(moment: pl.Expr, zone: str) -> pl.Expr:
    """Wall-clock times read as written in `zone`. A time the clocks skip, or show twice, gives null."""
    return moment.dt.replace_time_zone(zone, ambiguous="null", non_existent="null")


def _clock_change(
    moment: pl.Expr, zone: str, written_in: str | None = None, *, dtype: pl.DataType | None = None
) -> pl.Expr:
    if written_in is None or dtype == pl.Null:
        return pl.lit(False)
    return moment.is_not_null() & _read_in_zone(moment, written_in).is_null()


def _local_dtype(dtype: pl.DataType | None, *written: str) -> pl.DataType | None:
    """local_time()'s answer: a timestamp with no zone, in its moment's time unit."""
    if isinstance(dtype, pl.Datetime):
        return pl.Datetime(dtype.time_unit)
    return pl.Datetime("us") if dtype == pl.Null else None


def _with_zone(moment: pl.Expr, zone: str, *, dtype: pl.DataType | None = None) -> pl.Expr:
    """Wall-clock times read as written in `zone`, as the same moments in that zone. Null stays null.

    A time the zone's clocks skip, or show twice, gives null here, and the step stops on it (see
    _zone_unclear).
    """
    if dtype == pl.Null:
        return moment.cast(pl.Datetime("us")).dt.replace_time_zone(zone)
    if dtype is not None:
        _check_plain_moment(dtype, zone)
    return _read_in_zone(moment, zone)


def _check_plain_moment(dtype: pl.DataType, zone: str) -> None:
    """Refuse a first argument with_zone() cannot read as a wall-clock time, by its type alone."""
    if dtype == pl.Date:
        raise Refusal(
            "with_zone() reads a timestamp, but its first argument holds Date, and a date has no time of day. "
            "Read it as a Datetime first with the cast_columns tool"
        )
    if not isinstance(dtype, pl.Datetime):
        raise Refusal(f"with_zone() reads a timestamp with no time zone, but its first argument holds {dtype}")
    if dtype.time_zone is not None:
        raise Refusal(
            f"with_zone() says which zone a timestamp's times were written in, but its first argument is a "
            f"timestamp in time zone {dtype.time_zone!r}, which already says so. To show it on another zone's "
            f"clock, use local_time(..., {zone!r})"
        )


def _zone_unclear(moment: pl.Expr, zone: str, *, dtype: pl.DataType | None = None) -> pl.Expr:
    if dtype == pl.Null:
        return pl.lit(False)
    return moment.is_not_null() & _read_in_zone(moment, zone).is_null()


def _zoned_dtype(dtype: pl.DataType | None, zone: str) -> pl.DataType | None:
    """with_zone()'s answer: a timestamp in `zone`, in its moment's time unit."""
    if isinstance(dtype, pl.Datetime):
        return pl.Datetime(dtype.time_unit, zone)
    return pl.Datetime("us", zone) if dtype == pl.Null else None


def _months_between(start: pl.Expr, end: pl.Expr, counting: str) -> pl.Expr:
    """Whole months from start to end: the date_diff tool's count, from the same shared function."""
    return count_between(start.cast(pl.Date), end.cast(pl.Date), "month", counting)  # type: ignore[arg-type]


def _days_between(start: pl.Expr, end: pl.Expr, counting: str) -> pl.Expr:
    """Days from start to end: the date_diff tool's count, from the same shared function."""
    return count_between(start.cast(pl.Date), end.cast(pl.Date), "day", counting)  # type: ignore[arg-type]


def _make_date(year: pl.Expr, month: pl.Expr, day: pl.Expr) -> pl.Expr:
    """The date three whole numbers name, or null: the assemble_date tool's build, shared."""
    return date_or_null(year.cast(pl.Int64), month.cast(pl.Int64), day.cast(pl.Int64))


def _month_end(subject: pl.Expr) -> pl.Expr:
    """The last day of the month a date falls in, built the way assemble_date's clamp builds it."""
    day = subject.cast(pl.Date)
    year = day.dt.year().cast(pl.Int64)
    month = day.dt.month().cast(pl.Int64)
    return date_or_null(year, month, days_in_month(year, month))


def _format_number(
    subject: pl.Expr, decimals: int, thousands: str, point: str, *, dtype: pl.DataType | None = None
) -> pl.Expr:
    """A number written as text, digits grouped in threes, to exactly `decimals` places.

    The value is rounded by round()'s rule first, so the two never disagree; a negative value that rounds
    to zero keeps its minus sign (-0.004 reads -0.00). A null stays null. Written row by row, since polars
    has no kernel for grouping digits. The width and separators come from the file, never from a row.
    """
    if isinstance(dtype, pl.Decimal):
        # An exact value is rounded here, in Python's exact decimals, so no figure is too large to round.
        return subject.map_elements(
            lambda value: written_as_text(
                rounded_half_away(value, decimals), decimals, thousands, point, negative=value < 0
            ),
            return_dtype=pl.String,
        )
    # Digits from round()'s answer; the sign from the value itself, so -0.004 reads -0.00.
    return pl.struct(value=subject, rounded=_round(subject, decimals, dtype=dtype)).map_elements(
        lambda row: None
        if row["rounded"] is None
        else written_as_text(row["rounded"], decimals, thousands, point, negative=_below_zero(row["value"])),
        return_dtype=pl.String,
    )


def _below_zero(value: object) -> bool:
    """Whether a value is a number below zero; false for null and NaN."""
    try:
        return bool(value is not None and value < 0)  # type: ignore[operator]
    except TypeError:
        return False


def _uuid5(namespace: uuid.UUID, subject: pl.Expr) -> pl.Expr:
    """A stable id from a namespace and a value: Python's own uuid.uuid5, row by row.

    polars has no SHA-1, so there is no column kernel; about 5 microseconds a row. A null value gives a
    null id. Why: docs/design/expressions.md#the-function-table
    """
    return subject.map_elements(
        lambda value: str(uuid.uuid5(namespace, value)),
        return_dtype=pl.String,
    )


def _lower(subject: pl.Expr) -> pl.Expr:
    return subject.str.to_lowercase()


def _upper(subject: pl.Expr) -> pl.Expr:
    return subject.str.to_uppercase()


def _trim(subject: pl.Expr) -> pl.Expr:
    return subject.str.strip_chars()


def _len(subject: pl.Expr) -> pl.Expr:
    # Characters in the text, not rows.
    return subject.str.len_chars()


def _starts_with(subject: pl.Expr, needle: pl.Expr) -> pl.Expr:
    return subject.str.starts_with(needle)


def _ends_with(subject: pl.Expr, needle: pl.Expr) -> pl.Expr:
    return subject.str.ends_with(needle)


def _contains(subject: pl.Expr, needle: pl.Expr) -> pl.Expr:
    # literal=True: a dot in a code must not mean "any character". Patterns go through regex_match().
    return subject.str.contains(needle, literal=True)


def _left(subject: pl.Expr, count: int) -> pl.Expr:
    # A negative count is PostgreSQL's: all but the last that many. The engine counts the same way.
    return subject.str.head(count)


def _right(subject: pl.Expr, count: int) -> pl.Expr:
    return subject.str.tail(count)


def _substr(subject: pl.Expr, start: int, length: int | None = None) -> pl.Expr:
    # `start` counts from 1, as SQL does; the engine counts from 0. No length runs to the end.
    return subject.str.slice(start - 1, length)


def _split_part(subject: pl.Expr, delimiter: str, part: int) -> pl.Expr:
    """The `part`th piece of text split at `delimiter`, from 1; negative counts from the end.

    A part past the last is empty text, as PostgreSQL gives it; a null is null.
    """
    pieces = subject.str.split(delimiter).list.get(part - 1 if part > 0 else part, null_on_oob=True)
    return pl.when(subject.is_not_null()).then(pieces.fill_null(""))


def _pad_left(subject: pl.Expr, length: int, fill: str) -> pl.Expr:
    # Never cuts: text already longer than `length` is left as it is.
    return subject.str.pad_start(length, fill)


def _pad_right(subject: pl.Expr, length: int, fill: str) -> pl.Expr:
    return subject.str.pad_end(length, fill)


def _regex_match(subject: pl.Expr, pattern: str) -> pl.Expr:
    # Unanchored: does the pattern occur anywhere.
    return subject.str.contains(pattern)


def _regex_extract(subject: pl.Expr, pattern: str, group: int) -> pl.Expr:
    """The text one group matched. A group the pattern does not have is refused, not left null.

    Group 0 is the whole match. polars counts the groups with no row read.
    """
    groups = len(pl.select(pl.lit("", dtype=pl.String).str.extract_groups(pattern)).to_series().struct.fields)
    if group > groups:
        held = f"has {groups} group{'s' if groups != 1 else ''}" if groups else "has no groups (no parentheses)"
        raise Refusal(
            f"regex_extract() was asked for group {group}, but the pattern '{pattern}' {held}, so every row "
            f"would be null; put parentheses round the part to keep, or ask for group 0 for the whole match"
        )
    return subject.str.extract(pattern, group)


def _regex_replace(subject: pl.Expr, pattern: str, replacement: str) -> pl.Expr:
    """Replace every match with the replacement text exactly as written.

    polars reads '$name' in a replacement as a group, so '$' is doubled; the pattern is wrapped in (?:...)
    so polars always takes the path where doubling means one thing.
    """
    engine_pattern = f"(?:{pattern})"
    engine_replacement = replacement.replace("$", "$$")
    probe_pattern("regex_replace", pattern, lambda probe: probe.str.replace_all(engine_pattern, engine_replacement))
    return subject.str.replace_all(engine_pattern, engine_replacement)


# fill()'s text in pieces: {{ and }} (a brace as text), {name} (a placeholder), a brace on its own,
# and a run of text with no brace. _BRACES is the same without the runs of text.
_BRACES: Final[str] = r"\{\{|\}\}|\{[^{}]*\}|[{}]"
_PIECES: Final[str] = _BRACES + r"|[^{}]+"


def _fill(template: pl.Expr, *pairs: Any) -> pl.Expr:
    """The template with each {name} replaced by its value, in one pass, so a value is never read as a placeholder.

    The text is cut into pieces, each piece is swapped for what it stands for, and the pieces are joined
    again: whole columns at a time, with no Python per row. Null if the template or any value is null,
    as concat() is. Why: docs/design/expressions.md#the-function-table
    """
    names: tuple[str, ...] = pairs[0::2]
    values: tuple[pl.Expr, ...] = pairs[1::2]
    # Positions, not names, carry the parts through the struct: a column may fill two placeholders.
    parts = pl.struct([template, *(value.alias(f"fill() value {index}") for index, value in enumerate(values))])
    filled = parts.map_batches(lambda batch: _filled(batch, names), return_dtype=pl.String, is_elementwise=True)
    missing = pl.any_horizontal([template.is_null(), *(value.is_null() for value in values)])
    return pl.when(~missing).then(filled)


def _filled(batch: pl.Series, names: tuple[str, ...]) -> pl.Series:
    """fill() on one batch of rows, worked out on whole columns."""
    frame = batch.struct.unnest()
    template, *values = frame.columns
    pieces = (
        frame.with_row_index("fill() row")
        .with_columns(pl.col(template).str.extract_all(_PIECES).alias("fill() piece"))
        .explode("fill() piece", empty_as_null=True)
    )
    piece = pl.col("fill() piece")
    swapped = pl.when(piece == "{{").then(pl.lit("{")).when(piece == "}}").then(pl.lit("}"))
    for name, value in zip(names, values, strict=True):
        swapped = swapped.when(piece == f"{{{name}}}").then(pl.col(value))
    joined = pieces.group_by("fill() row", maintain_order=True).agg(swapped.otherwise(piece).str.join(""))
    return joined.to_series(1).alias(batch.name)


def _unfilled(template: pl.Expr, *pairs: Any) -> pl.Expr:
    """Per row, the pieces of the template no pair fills: a placeholder with no value, or a brace on its own."""
    filled = ["{{", "}}", *(f"{{{name}}}" for name in pairs[0::2])]
    braces = template.str.extract_all(_BRACES)
    return braces.list.eval(pl.element().filter(~pl.element().is_in(filled)))


def _has_unfilled(template: pl.Expr, *pairs: Any) -> pl.Expr:
    return _unfilled(template, *pairs).list.len() > 0


def _first_unfilled(template: pl.Expr, *pairs: Any) -> pl.Expr:
    return _unfilled(template, *pairs).list.first()


def _check_fill(template: Any, *pairs: Any) -> None:
    """Refuse a name given twice; and, for a template written in the file, a placeholder no pair fills or a pair it never uses."""
    names: tuple[str, ...] = pairs[0::2]
    for index, name in enumerate(names):
        if name in names[:index]:
            raise Refusal(f"fill() was given the name {name!r} twice; give each placeholder one value")
    if not isinstance(template, str):
        return  # worked out per row: each row is checked when the step runs
    pieces = re.findall(_BRACES, template)
    for piece in pieces:
        if piece in ("{{", "}}") or piece[1:-1] in names:
            continue
        if piece in ("{", "}"):
            raise Refusal(
                f"fill()'s text holds a {piece!r} on its own, which is not part of a placeholder; write a brace "
                f"meant as text as {piece * 2!r}"
            )
        if not PLACEHOLDER_NAME.fullmatch(piece[1:-1]):
            raise Refusal(
                f"fill()'s text holds {piece!r}, which is not a placeholder: a name is letters, digits and "
                f"underscores. Write braces meant as text as {{{{ and }}}}"
            )
        raise Refusal(
            f"fill()'s text holds the placeholder {piece!r}, but no pair names {piece[1:-1]!r}; give it a name and "
            f"a value, as in fill(..., {piece[1:-1]!r}, [column])"
        )
    for name in names:
        if f"{{{name}}}" not in pieces:
            raise Refusal(
                f"fill() was given the name {name!r}, but its text holds no {{{name}}}; take the pair out, or put "
                f"{{{name}}} in the text where the value belongs"
            )


_ON_TEXT: Final[Value] = Value(Family.TEXT, "works on text")

_COUNTING: Final[Choice] = Choice(("inclusive", "elapsed"))

_WHOLE_PART: Final[Value] = Value(Family.NUMBER, "builds a date from numbers", whole="builds a date from whole numbers")

_ON_NUMBERS: Final[Value] = Value(Family.NUMBER, "works on numbers")

_AGAINST_TEXT: Final[Value] = Value(Family.TEXT, "compares text against text")

# The table. To add a function, add one entry here and its builder above; never add grammar.
# A test checks the manual's list of functions (section 4.2) against this table.
DEFINITIONS: Final[tuple[Function, ...]] = (
    Function(
        "coalesce",
        params=(Value(None, "needs every value it chooses between in the same type family"),),
        variadic=True,
        result="common",
        result_dtype="common",
        to_polars=_coalesce,
        summary="The first value that is not null: coalesce([discount], 0.0) gives 0.0 where discount is blank.",
        example="coalesce([discount], 0.0)",
        on_exact=exact.coalesce,
    ),
    Function(
        "round",
        params=(_ON_NUMBERS, WholeNumber()),
        result=Family.NUMBER,
        result_dtype="subject",
        to_polars=_round,
        typed=True,
        summary="A number rounded to some decimal places, halves away from zero like a spreadsheet: 2.5 gives 3.",
        example="round([amount], 2)",
        on_exact=exact.round_to,
    ),
    Function(
        TODAY,
        params=(),
        result=Family.DATE,
        result_dtype=pl.Date(),
        to_polars=_today,
        summary="The date the run was given: taken once when the run starts, in the project's time zone, "
        "or set with --as-of.",
        example="today()",
    ),
    Function(
        RUN_STARTED,
        params=(),
        result=Family.DATE,
        result_dtype=pl.Datetime("us"),
        to_polars=_run_started,
        summary="The moment the run started, by the computer's clock, to the second, the same in every row and "
        "step: Alteryx's DateTimeNow, read once for the run. --as-of does not move it. It is local time with "
        "no zone: to compare it with instants from the data, such as from_epoch(), use run_started_utc().",
        example="run_started()",
    ),
    Function(
        RUN_STARTED_UTC,
        params=(),
        result=Family.DATE,
        result_dtype=pl.Datetime("us", "UTC"),
        to_polars=_run_started_utc,
        summary="The same moment as run_started(), as an instant in UTC: the one to compare with instants from "
        "the data, such as from_epoch(), whatever zone the computer is in.",
        example="run_started_utc()",
    ),
    Function(
        "year",
        params=(Value(Family.DATE, "reads the year of a date"),),
        result=Family.NUMBER,
        result_dtype=pl.Int32(),
        to_polars=_year,
        typed=True,
        summary="The year of a date, as a whole number.",
        example="year([starts_on])",
    ),
    Function(
        "month",
        params=(Value(Family.DATE, "reads the month of a date"),),
        result=Family.NUMBER,
        result_dtype=pl.Int32(),
        to_polars=_month,
        typed=True,
        summary="The month of a date, 1 to 12.",
        example="month([starts_on])",
    ),
    Function(
        "day",
        params=(Value(Family.DATE, "reads the day of a date"),),
        result=Family.NUMBER,
        result_dtype=pl.Int32(),
        to_polars=_day,
        typed=True,
        summary="The day of the month of a date, 1 to 31.",
        example="day([starts_on])",
    ),
    Function(
        "quarter",
        params=(Value(Family.DATE, "reads the quarter of a date"),),
        result=Family.NUMBER,
        result_dtype=pl.Int32(),
        to_polars=_quarter,
        typed=True,
        summary="The quarter of the year a date falls in, 1 to 4; January to March is 1.",
        example="quarter([starts_on])",
    ),
    Function(
        "day_of_week",
        params=(Value(Family.DATE, "reads the day of the week of a date"),),
        result=Family.NUMBER,
        result_dtype=pl.Int32(),
        to_polars=_day_of_week,
        typed=True,
        summary="The day of the week of a date, counted the ISO way: Monday is 1 and Sunday is 7.",
        example="day_of_week([ordered_on])",
    ),
    Function(
        "add_months",
        params=(
            Value(Family.DATE, "moves a date"),
            Value(Family.NUMBER, "moves a date by a count of months", whole="moves a date by whole months"),
        ),
        result=Family.DATE,
        to_polars=_add_months,
        typed=True,
        summary="A date moved by whole months; 31 January plus one month is 28 February.",
        example="add_months([starts_on], [months] - 1)",
        no_answer=NoAnswer(
            when=_months_out_of_reach,
            problem="moves a date with add_months() further than the engine can hold a date: {1} holds {found}",
            shows=1,
            remedy=(
                "Dates run from the year -262143 to 262142, and a timestamp kept to the nanosecond from 1677 to "
                "2262. The step stops rather than fail or write a wrong date. Check that {1} is the count of "
                "months you meant"
            ),
            # The most any date from the year 1 to 9999 can be moved by, back and forward.
            written=(_FIRST_MONTH - (MAX_YEAR * 12 + 11), _LAST_MONTH - MIN_YEAR * 12),
        ),
    ),
    Function(
        "add_days",
        params=(
            Value(Family.DATE, "moves a date"),
            Value(Family.NUMBER, "moves a date by a count of days", whole="moves a date by whole days"),
        ),
        result=Family.DATE,
        result_dtype="subject",
        to_polars=_add_days,
        typed=True,
        summary="A date moved by whole days; a negative count goes back.",
        example="add_days([ordered_on], 30)",
        no_answer=NoAnswer(
            when=_too_many_days,
            problem=(
                f"moves a date with add_days() further than the engine can move it exactly, by more than "
                f"{_MOST_DAYS:,} days (about 292 years) or past what the date can hold: "
                "{1} holds {found}"
            ),
            shows=1,
            remedy=(
                "A timestamp kept to the nanosecond also holds only 1677 to 2262. The step stops rather than "
                "write a wrong date. Check that {1} is the count of days you meant"
            ),
            written=(-_MOST_DAYS, _MOST_DAYS),
        ),
    ),
    Function(
        "months_between",
        params=(
            Value(Family.DATE, "counts between dates", no_time_zone=True),
            Value(Family.DATE, "counts between dates", no_time_zone=True),
            _COUNTING,
        ),
        result=Family.NUMBER,
        result_dtype=pl.Int64(),
        to_polars=_months_between,
        summary="Whole months from the first date to the second, counted 'inclusive' or 'elapsed' as date_diff counts.",
        example="months_between([starts_on], [ends_on], 'inclusive')",
    ),
    Function(
        "days_between",
        params=(
            Value(Family.DATE, "counts between dates", no_time_zone=True),
            Value(Family.DATE, "counts between dates", no_time_zone=True),
            _COUNTING,
        ),
        result=Family.NUMBER,
        result_dtype=pl.Int64(),
        to_polars=_days_between,
        summary="Days from the first date to the second, counted 'inclusive' or 'elapsed' as date_diff counts.",
        example="days_between([ordered_on], [paid_on], 'elapsed')",
    ),
    Function(
        "make_date",
        params=(_WHOLE_PART, _WHOLE_PART, _WHOLE_PART),
        result=Family.DATE,
        result_dtype=pl.Date(),
        to_polars=_make_date,
        summary="A date built from a year, a month and a day; null when they make no date, such as 30 February.",
        example="make_date([year], [month], 1)",
    ),
    Function(
        "month_end",
        params=(Value(Family.DATE, "finds the end of a date's month", no_time_zone=True),),
        result=Family.DATE,
        result_dtype=pl.Date(),
        to_polars=_month_end,
        summary="The last day of the month a date falls in.",
        example="month_end([ordered_on])",
    ),
    Function(
        "month_start",
        params=(Value(Family.DATE, "finds the start of a date's month", no_time_zone=True),),
        result=Family.DATE,
        result_dtype=pl.Date(),
        to_polars=_month_start,
        summary="The first day of the month a date falls in.",
        example="month_start([ordered_on])",
    ),
    Function(
        "parse_date",
        params=(Value(Family.TEXT, "reads text as a date"), DateFormat()),
        result=Family.DATE,
        result_dtype=pl.Date(),
        to_polars=_parse_date,
        summary="Text read as a date in a stated format; text that does not match stops the step.",
        example="parse_date([shipped], '%d/%m/%Y')",
        no_answer=NoAnswer(
            when=_unreadable,
            problem="reads text as a date with parse_date(), and {0} holds text that is not a date in the format {1}: {found}",
            shows=0,
            remedy=(
                "The step stops rather than leave those dates blank. Correct the text, or give those rows a "
                "case_when rung of their own before the rung that reads them"
            ),
        ),
    ),
    Function(
        "format_date",
        params=(Value(Family.DATE, "writes a date as text"), TextFormat()),
        result=Family.TEXT,
        result_dtype=pl.String(),
        to_polars=_format_date,
        typed=True,
        summary="A date or timestamp written as text in a stated format: '%B' gives November, '%b' Nov, '%Y%m%d' 20261130.",
        example="format_date([report_date], '%Y%m%d')",
    ),
    Function(
        "from_epoch",
        params=(
            Value(
                Family.NUMBER,
                "reads a whole number of seconds, milliseconds or microseconds since 1970; read text holding "
                "such a number as Int64 first with the cast_columns tool",
                whole="reads a whole number of seconds, milliseconds or microseconds since 1970; round it and "
                "convert it to Int64 first with the cast_columns tool",
            ),
            Choice(tuple(_EPOCH_UNITS)),
        ),
        result=Family.DATE,
        result_dtype=pl.Datetime("us", "UTC"),
        to_polars=_from_epoch,
        typed=True,
        summary="A count of seconds ('s'), milliseconds ('ms') or microseconds ('us') since 1970-01-01 UTC, as "
        "a moment in UTC: from_epoch(1767225600000, 'ms') is 2026-01-01 00:00 UTC.",
        example="from_epoch([created_ms], 'ms')",
        no_answer=NoAnswer(
            when=_epoch_outside,
            problem=(
                "reads {0} as a count of {1} since 1970 with from_epoch(), and on some rows it lands outside "
                "the years 1 to 9999: {0} holds {found}"
            ),
            shows=0,
            remedy=(
                "The step stops rather than write a wrong moment. Check that {1} is the unit the counts are "
                "in: a count of milliseconds read as seconds lands thousands of years away"
            ),
        ),
    ),
    Function(
        "local_time",
        params=(
            Value(
                Family.DATE,
                "reads a timestamp; read text as a Datetime first with the cast_columns tool",
            ),
            TimeZone("the zone a report's clock reads"),
            TimeZone("the zone a column's times were written in"),
        ),
        optional=1,
        result=Family.DATE,
        result_dtype=_local_dtype,
        to_polars=_local_time,
        typed=True,
        summary="The wall-clock time a moment shows in a time zone, as a timestamp with no zone, clock changes "
        "included; a third argument says the zone a timestamp with no zone was written in.",
        example="local_time([paid_at], 'America/New_York')",
        no_answer=NoAnswer(
            when=_clock_change,
            problem=(
                "reads {0} as times written in {2} with local_time(), and on some rows {0} holds a time the "
                "clocks in {2} skip, or show twice, when they change: {found}"
            ),
            shows=0,
            remedy=(
                "A skipped time never happened there, and a time shown twice could be either of two moments, "
                "so the step stops rather than guess. Correct those times, or keep the moments in a column "
                "that carries its time zone"
            ),
        ),
    ),
    Function(
        "with_zone",
        params=(
            Value(
                Family.DATE,
                "reads a timestamp; read text as a Datetime first with the cast_columns tool",
            ),
            TimeZone("the zone a column's times were written in"),
        ),
        result=Family.DATE,
        result_dtype=_zoned_dtype,
        to_polars=_with_zone,
        typed=True,
        summary="A timestamp with no zone, read as the wall-clock time in a time zone, as the same moment "
        "with that zone: what a timestamp with time zone column in a database needs.",
        example="with_zone([paid_at], 'UTC')",
        no_answer=NoAnswer(
            when=_zone_unclear,
            problem=(
                "reads {0} as times written in {1} with with_zone(), and on some rows {0} holds a time the "
                "clocks in {1} skip, or show twice, when they change: {found}"
            ),
            shows=0,
            remedy=(
                "A skipped time never happened there, and a time shown twice could be either of two moments, "
                "so the step stops rather than guess. Correct those times, or read them in the zone they "
                "were really written in"
            ),
        ),
    ),
    Function(
        "abs",
        params=(_ON_NUMBERS,),
        result=Family.NUMBER,
        result_dtype="subject",
        to_polars=_abs,
        typed=True,
        summary="A number without its sign.",
        example="abs([amount])",
    ),
    Function(
        "floor",
        params=(_ON_NUMBERS,),
        result=Family.NUMBER,
        result_dtype="subject",
        to_polars=_floor,
        typed=True,
        summary="A number taken down to the whole number at or below it, in the number's own type: -2.5 gives -3.",
        example="floor([hours])",
        on_exact=exact.floor,
    ),
    Function(
        "ceil",
        params=(_ON_NUMBERS,),
        result=Family.NUMBER,
        result_dtype="subject",
        to_polars=_ceil,
        typed=True,
        summary="A number taken up to the whole number at or above it, in the number's own type: 2.1 gives 3.",
        example="ceil([hours])",
        on_exact=exact.ceil,
    ),
    Function(
        "sign",
        params=(_ON_NUMBERS,),
        result=Family.NUMBER,
        result_dtype="subject",
        to_polars=_sign,
        typed=True,
        summary="-1 for a number below zero, 0 for zero, 1 above zero.",
        example="sign([balance])",
        on_exact=exact.sign,
    ),
    Function(
        "mod",
        params=(_ON_NUMBERS, _ON_NUMBERS),
        result=Family.NUMBER,
        result_dtype="common",
        to_polars=_mod,
        meets="arithmetic",
        divides_by=1,
        summary="The remainder of the first number divided by the second, with the first one's sign: mod(-7, 3) is -1.",
        example="mod([month_number], 3)",
        on_exact=exact.remainder,
    ),
    Function(
        "least",
        params=(Value(None, "needs every value it compares in the same type family"),),
        variadic=True,
        result="common",
        result_dtype="common",
        to_polars=_least,
        typed=True,
        meets="ordered",
        summary="The smallest of the values; nulls are skipped, and only all nulls give null.",
        example="least([due_on], [paid_on])",
        on_exact=exact.least,
    ),
    Function(
        "greatest",
        params=(Value(None, "needs every value it compares in the same type family"),),
        variadic=True,
        result="common",
        result_dtype="common",
        to_polars=_greatest,
        typed=True,
        meets="ordered",
        summary="The largest of the values; nulls are skipped, and only all nulls give null.",
        example="greatest([amount], 0)",
        on_exact=exact.greatest,
    ),
    Function(
        "nullif",
        params=(
            Value(None, "needs both values in the same type family"),
            Value(None, "needs both values in the same type family"),
        ),
        result="common",
        result_dtype="subject",
        to_polars=_nullif,
        meets="compared",
        summary="Null where the first value equals the second, otherwise the first: nullif([code], '') blanks empty text.",
        example="nullif([discount], 0)",
        on_exact=exact.nullif,
    ),
    Function(
        "lower",
        params=(_ON_TEXT,),
        result=Family.TEXT,
        to_polars=_lower,
        summary="Text in lower case.",
        example="lower([name])",
    ),
    Function(
        "upper",
        params=(_ON_TEXT,),
        result=Family.TEXT,
        to_polars=_upper,
        summary="Text in upper case.",
        example="upper([code])",
    ),
    Function(
        "trim",
        params=(_ON_TEXT,),
        result=Family.TEXT,
        to_polars=_trim,
        summary="Text without the spaces at its start and end.",
        example="trim([name])",
    ),
    Function(
        "len",
        params=(_ON_TEXT,),
        result=Family.NUMBER,
        result_dtype=pl.UInt32(),
        to_polars=_len,
        summary="The number of characters in a piece of text.",
        example="len([code])",
    ),
    Function(
        "left",
        params=(_ON_TEXT, WholeNumber(least=-LARGEST_COUNT)),
        result=Family.TEXT,
        to_polars=_left,
        summary="The first characters of text; a negative count gives all but the last that many, as in SQL.",
        example="left([code], 3)",
    ),
    Function(
        "right",
        params=(_ON_TEXT, WholeNumber(least=-LARGEST_COUNT)),
        result=Family.TEXT,
        to_polars=_right,
        summary="The last characters of text; a negative count gives all but the first that many, as in SQL.",
        example="right([account], 4)",
    ),
    Function(
        "substr",
        params=(_ON_TEXT, WholeNumber(least=1), WholeNumber()),
        optional=1,
        result=Family.TEXT,
        to_polars=_substr,
        summary="Part of text: from a start counted from 1, for a length of characters, or to the end if none.",
        example="substr([reference], 4, 2)",
    ),
    Function(
        "split_part",
        params=(_ON_TEXT, Characters(), WholeNumber(least=-LARGEST_COUNT, nonzero=True)),
        result=Family.TEXT,
        to_polars=_split_part,
        summary="One part of text split at a delimiter, counted from 1; past the last part gives empty text.",
        example="split_part([reference], '-', 2)",
    ),
    Function(
        "pad_left",
        params=(_ON_TEXT, WholeNumber(), Characters(exactly_one=True)),
        result=Family.TEXT,
        to_polars=_pad_left,
        summary="Text padded at the start to a length with one character; longer text is never cut.",
        example="pad_left([account], 6, '0')",
    ),
    Function(
        "pad_right",
        params=(_ON_TEXT, WholeNumber(), Characters(exactly_one=True)),
        result=Family.TEXT,
        to_polars=_pad_right,
        summary="Text padded at the end to a length with one character; longer text is never cut.",
        example="pad_right([name], 20, ' ')",
    ),
    Function(
        "starts_with",
        params=(_ON_TEXT, _AGAINST_TEXT),
        result=Family.BOOLEAN,
        to_polars=_starts_with,
        summary="Whether text starts with other text, matched exactly, case included.",
        example="starts_with([code], 'AB-')",
    ),
    Function(
        "ends_with",
        params=(_ON_TEXT, _AGAINST_TEXT),
        result=Family.BOOLEAN,
        to_polars=_ends_with,
        summary="Whether text ends with other text, matched exactly, case included.",
        example="ends_with([file_name], '.csv')",
    ),
    Function(
        "contains",
        params=(_ON_TEXT, _AGAINST_TEXT),
        result=Family.BOOLEAN,
        to_polars=_contains,
        summary="Whether text contains other text, matched exactly; a dot is a dot, not a pattern.",
        example="contains([note], 'refund')",
    ),
    Function(
        "regex_extract",
        params=(_ON_TEXT, Pattern(), WholeNumber()),
        result=Family.TEXT,
        to_polars=_regex_extract,
        summary="The part of text matched by one bracketed group of a regular expression, or null if no match.",
        example="regex_extract([reference], '([0-9]+)', 1)",
    ),
    Function(
        "regex_replace",
        params=(_ON_TEXT, Pattern(), QuotedText(REWRITE_REASON)),
        result=Family.TEXT,
        to_polars=_regex_replace,
        summary="Text with every match of a regular expression replaced by fixed text.",
        example="regex_replace(lower([name]), '[^a-z0-9]+', ' ')",
    ),
    Function(
        "regex_match",
        params=(_ON_TEXT, Pattern()),
        result=Family.BOOLEAN,
        to_polars=_regex_match,
        summary="Whether a regular expression matches anywhere in the text.",
        example="regex_match([code], '^[A-Z]{3}$')",
    ),
    Function(
        "concat",
        params=(Value(Family.TEXT, "joins text"),),
        variadic=True,
        result=Family.TEXT,
        to_polars=_concat,
        summary="Pieces of text joined end to end; null if any piece is null.",
        example="concat('order ', [number])",
    ),
    Function(
        "format_number",
        params=(
            Value(Family.NUMBER, "writes a number as text"),
            WholeNumber(),
            QuotedText(SEPARATOR_REASON),
            QuotedText(SEPARATOR_REASON),
        ),
        result=Family.TEXT,
        result_dtype=pl.String(),
        to_polars=_format_number,
        typed=True,
        summary="A number written as text: decimal places, then the thousands and decimal separators.",
        example="format_number([total], 2, ',', '.')",
    ),
    Function(
        "uuid5",
        params=(Namespace(), Value(Family.TEXT, "derives an id from text")),
        result=Family.TEXT,
        result_dtype=pl.String(),
        to_polars=_uuid5,
        summary="A stable id (RFC 4122 version 5) from a namespace and some text; the same text, the same id.",
        example="uuid5('6ba7b810-9dad-11d1-80b4-00c04fd430c8', concat([code], '|', [period]))",
    ),
    Function(
        "fill",
        params=(
            Value(Family.TEXT, "fills placeholders in text"),
            PlaceholderName(),
            Value(Family.TEXT, "fills a placeholder only with text; write a number as text first with format_number()"),
        ),
        repeats=2,
        result=Family.TEXT,
        result_dtype=pl.String(),
        to_polars=_fill,
        check_written=_check_fill,
        summary="Text with each {name} in it replaced by the value given for that name; every placeholder must be "
        "filled, and {{ and }} write a brace.",
        example="fill('Fee is {pct} of {base}', 'pct', [pct_text], 'base', [base_label])",
        no_answer=NoAnswer(
            when=_has_unfilled,
            shown=_first_unfilled,
            problem="fills text with fill(), and {0} holds a placeholder no pair fills, or a brace on its own: {found}",
            shows=0,
            remedy=(
                "The step stops rather than write the placeholder into the text. Give fill() a name and a value for "
                "each placeholder, and write a brace meant as text as {{ or }}"
            ),
        ),
    ),
)

FUNCTIONS: Final[dict[str, Function]] = {function.name: function for function in DEFINITIONS}

ALLOWED_FUNCTIONS: Final[frozenset[str]] = frozenset(FUNCTIONS)
