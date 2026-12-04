"""An expression compiles to an engine tree that grows with the expression as written, never faster.

Before 0.19.3 each exact operation, and some functions, read their values several times, and a value
that was itself a calculation was copied into the tree at every read. Nesting multiplied the tree:
`[a] * [g] * [r]` compiled to 76,967 parts and took 585 MB on ten rows, and
`round([a] * round([g], 12) * [r], 10)` passed 2,000,000 parts and never finished. A value read more
than once is now worked out once (`expr/once.py`).

The rules pinned here, each with its mirror:

- Size: a nested exact expression compiles to a few hundred parts, not millions; so does a nested
  function that reads its value many times (`mod`, `month_end`, float `round`). Mirror: a value
  read once, or a plain column, is left where it stands, with no batch at all.
- Same answers: every exact answer is the same as the 0.19.2 code gives (kept below, verbatim, as the
  oracle), on random synthetic values at every scale from 0 to 30 places, both signs, nulls and
  values at the 38-digit limit, nested up to four deep: the same values, places, column names and
  types, the same row checks failing on the same rows, the same refusals word for word. Mirror: the
  same holds for answers that fit and for rows too large to hold. A Python-decimal model checks the
  values independently, past the depth the old code could work out.
- Every tool that reads an expression gives the same answer for a nested exact expression:
  formula, filter, case_when, multi_row_formula (with and without groups), group_by (inside the
  groups) and write_excel's value formulas. A too-large row stops formula with the same refusal and
  rows as before.
- The size guard refuses an expression whose tree passes MAX_COMPILED_PARTS, naming it and saying
  to split it across formula steps, in a tool as in the language. Mirror: depth-6 exact products and
  the largest expressions the parse limits allow are never refused; no operation costs enough per
  part of the text for a plainly written expression to reach the limit.
- Speed: `round([a] * round([g], 12) * [r], 10)` compiles in well under a second and works out 20,000
  rows with a small, bounded growth in memory.
"""

import ast
import dataclasses
import random
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import ROUND_HALF_UP, Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final, NamedTuple

import polars as pl
import pytest

import dantron_etl.expr.compiler as compiler_module
import dantron_etl.expr.exact as exact_module
from dantron_etl.authoring import REGISTRY, ConfigError, DataError, Ports, run_tool
from dantron_etl.column_types import EXACT_DIGITS, exact_dtype
from dantron_etl.expr import MAX_NODES, ExpressionError, compile_exact, compile_expr, divisions, row_checks
from dantron_etl.expr.compiler import MAX_COMPILED_PARTS
from dantron_etl.expr.exact import Exact
from dantron_etl.expr.functions import FUNCTIONS
from dantron_etl.expr.once import once
from dantron_etl.expr.parse import front_door

# ---------------------------------------------------------------------------
# The oracle: the exact builders as 0.19.2 shipped them, copied verbatim from src/dantron_etl/expr/exact.py
# ---------------------------------------------------------------------------

Part = tuple[pl.Expr, pl.DataType]

def places_of(dtype: pl.DataType) -> int:
    """The places of an exact dtype; a whole number counts as 0."""
    return dtype.scale if isinstance(dtype, pl.Decimal) else 0  # type: ignore[attr-defined]


def largest(places: int) -> pl.Expr:
    """The largest value an exact decimal with these places holds: 38 nines."""
    # Built from its digits: arithmetic on a Decimal would round it to the default context's 28 digits.
    return pl.lit(Decimal((0, (9,) * EXACT_DIGITS, -places)), dtype=exact_dtype(places))


def at_places(value: pl.Expr, dtype: pl.DataType, places: int) -> tuple[pl.Expr, pl.Expr]:
    """``value`` written with ``places`` places, and where it has too many whole digits for that.

    A whole number becomes exact with 0 places first. More places never round. A value too large to
    hold at those places is null, and the second column is true there.
    """
    if dtype == pl.Decimal(EXACT_DIGITS, places):
        return value, pl.lit(False)
    written = value.cast(exact_dtype(places), strict=False)
    return written, value.is_not_null() & written.is_null()


def add(left: pl.Expr, left_dtype: pl.DataType, right: pl.Expr, right_dtype: pl.DataType, *, subtract: bool) -> Exact:
    """``left + right`` or ``left - right`` with the larger of the two places, exactly.

    Each side is written at those places first. The answer is too large when either side does not
    fit there, or when both lean the same way and together pass 38 digits.
    """
    places = max(places_of(left_dtype), places_of(right_dtype))
    first, first_misfit = at_places(left, left_dtype, places)
    second, second_misfit = at_places(right, right_dtype, places)
    if subtract:
        second = -second
    same_way = ((first > 0) & (second > 0)) | ((first < 0) & (second < 0))
    # Worked out on sizes that each fit, so the check itself cannot pass 38 digits.
    past = same_way & (first.abs() > largest(places) - second.abs())
    too_large = first_misfit | second_misfit | past.fill_null(False)
    return Exact(_unless(too_large, first) + _unless(too_large, second), places, too_large)


def multiply(left: pl.Expr, left_dtype: pl.DataType, right: pl.Expr, right_dtype: pl.DataType) -> Exact:
    """``left * right`` with the two places added, exactly: 812.40 * 0.0725 is 58.899000.

    The caller refuses a product whose places pass 38 before this is built. The digits each side
    holds, places included, are multiplied as whole numbers, and the point is put back. The engine's
    own product is not used: it first writes both sides at the larger places, which rounds, and
    gives a blank where a large value meets a small one. The answer is too large when the two
    whole numbers multiply to 10^38 or more (see `_product_reaches`).
    """
    places = places_of(left_dtype) + places_of(right_dtype)
    first, second = _digits_held(left, left_dtype), _digits_held(right, right_dtype)
    too_large = _product_reaches(first.abs(), second.abs())
    zero = pl.lit(0, dtype=pl.Int128)
    product = pl.when(too_large).then(None).otherwise(
        pl.when(too_large).then(zero).otherwise(first) * pl.when(too_large).then(zero).otherwise(second)
    )
    return Exact(_with_places(product, places), places, too_large)


#: 10^19, where a whole number of up to 38 digits is split in two, so each half times the other fits.
_HALF: Final[int] = 10**19


def _digits_held(value: pl.Expr, dtype: pl.DataType) -> pl.Expr:
    """The digits a value holds, places included, as a whole number with its sign: -812.40 gives -81240.

    Read from the value's own text, which is exact, into the engine's 128-bit whole numbers, which
    hold 38 digits.
    """
    if isinstance(dtype, pl.Decimal):
        value = value.cast(pl.String).str.replace(".", "", literal=True)
    return value.cast(pl.Int128)


def _with_places(number: pl.Expr, places: int) -> pl.Expr:
    """A 128-bit whole number read as digits with ``places`` of them after the point: 58899000 at 6 is 58.899000.

    Done through text, which is exact. The number must be below 10^38.
    """
    if places == 0:
        return number.cast(pl.String).cast(exact_dtype(0))
    digits = number.abs().cast(pl.String).str.zfill(places + 1)
    sign = pl.when(number < 0).then(pl.lit("-")).otherwise(pl.lit(""))
    text = pl.concat_str([sign, digits.str.head(-places), pl.lit("."), digits.str.tail(places)])
    return text.cast(exact_dtype(places))


def _product_reaches(first: pl.Expr, second: pl.Expr) -> pl.Expr:
    """True where ``first * second`` is 10^38 or more. Both are below 10^38 and not negative.

    Each is split into a high and a low half at 10^19. When both high halves are above zero, the
    product is at least 10^38. Otherwise at most one cross term is left, below 10^38, and the product
    is ``cross * 10^19 + low``, which reaches 10^38 exactly when ``cross + low // 10^19`` reaches 10^19.
    No step passes what a 128-bit whole number holds.
    """
    half = pl.lit(_HALF, dtype=pl.Int128)
    first_high, first_low = first // half, first % half
    second_high, second_low = second // half, second % half
    both_high = (first_high > 0) & (second_high > 0)
    zero = pl.lit(0, dtype=pl.Int128)
    first_high = pl.when(both_high).then(zero).otherwise(first_high)
    second_high = pl.when(both_high).then(zero).otherwise(second_high)
    cross = first_high * second_low + first_low * second_high
    reaches = both_high | (cross + (first_low * second_low) // half >= half)
    return reaches.fill_null(False)


#: The places a division gives at least, by the owner's ruling: 16, or more if either side has more.
DIVISION_PLACES: Final[int] = 16


class Quotient(NamedTuple):
    """One exact division: the answer, and where a side has too many whole digits for its places."""

    answer: Exact
    dividend_too_wide: pl.Expr
    divisor_too_wide: pl.Expr


def divide(dividend: Part, divisor: Part) -> Quotient:
    """``dividend / divisor`` with 16 places, or more if either side has more; the last rounded half away from zero.

    Both sides are written at those places first, as the engine needs, so each may have at most
    38 minus that many whole digits (22 at 16 places). The engine divides and rounds the last place
    half to even. Where the exact quotient lies exactly half way, the remainder shows it, and the
    answer is moved one place away from zero. A zero divisor gives null here; the step has already
    stopped on it.
    """
    places = max(DIVISION_PLACES, places_of(dividend[1]), places_of(divisor[1]))
    top, top_misfit = at_places(*dividend, places)
    bottom, bottom_misfit = at_places(*divisor, places)
    held, by = _digits_held(top, exact_dtype(places)), _digits_held(bottom, exact_dtype(places))
    one = pl.lit(10**places, dtype=pl.Int128)
    # The quotient reaches 10^(38 - places) only when the divisor is below 1; then this product fits.
    below_one = by.abs() < one
    reach = pl.when(below_one).then(by.abs()).otherwise(pl.lit(0, dtype=pl.Int128)) * pl.lit(
        10 ** (EXACT_DIGITS - places), dtype=pl.Int128
    )
    too_large = (below_one & (by != 0) & (held.abs() >= reach)).fill_null(False)
    unusable = top_misfit | bottom_misfit | too_large | (by == 0).fill_null(False)
    quotient = _unless(unusable, top) / _unless(unusable, bottom)
    answer = quotient + _away_from_a_tie(held, by, _digits_held(quotient, exact_dtype(places)), places)
    return Quotient(Exact(answer, places, too_large), top_misfit, bottom_misfit)


def _away_from_a_tie(held: pl.Expr, by: pl.Expr, quotient: pl.Expr, places: int) -> pl.Expr:
    """One unit of the last place, away from zero, where the engine rounded an exact half towards zero.

    ``held / by`` is the quotient wanted, and ``quotient`` the engine's, all as whole numbers of the
    last place. The remainder ``held * 10^places - quotient * by`` is at most half of ``by``, so it
    is worked out exactly even though the two products wrap round past 128 bits: the engine's
    128-bit arithmetic wraps, and the wrapped difference is the true one. A tie is a remainder of
    exactly half of ``by``. The engine rounded it towards zero when the remainder has the dividend's
    sign.
    """
    remainder = held * pl.lit(10**places, dtype=pl.Int128) - quotient * by
    tie = (remainder != 0) & (remainder.abs() * pl.lit(2, dtype=pl.Int128) == by.abs())
    towards_zero = tie & ((remainder > 0) == (held > 0))
    unit = Decimal((0, (1,), -places))
    step = pl.when((held > 0) == (by > 0)).then(pl.lit(unit)).otherwise(pl.lit(-unit))
    return pl.when(towards_zero.fill_null(False)).then(step).otherwise(pl.lit(Decimal((0, (0,), -places)))).cast(
        exact_dtype(places)
    )


def round_to(subject: Part, digits: int) -> Exact:
    """``subject`` rounded half away from zero to exactly ``digits`` places: 1.005 to 2 is 1.01, and 1.5 is 1.50.

    Fewer places are worked out on the digits held, as whole numbers, so nothing is rounded twice
    and a value that rounds up to one more whole digit is still held. More places are padded with
    zeros; a value with too many whole digits for them is too large.
    """
    value, dtype = subject
    if not 0 <= digits <= EXACT_DIGITS:
        from dantron_etl.expr.errors import Refusal

        raise Refusal(
            f"round() was asked for {digits} places of an exact decimal, which holds {EXACT_DIGITS} digits in "
            f"all, so at most {EXACT_DIGITS} places"
        )
    places = places_of(dtype)
    if digits >= places:
        written, misfit = at_places(value, dtype, digits)
        return Exact(written, digits, misfit)
    held = _digits_held(value, dtype)
    unit = 10 ** (places - digits)
    size = (held.abs() + pl.lit(unit // 2, dtype=pl.Int128)) // pl.lit(unit, dtype=pl.Int128)
    signed = pl.when(held < 0).then(pl.lit(0, dtype=pl.Int128) - size).otherwise(size)
    return Exact(_with_places(signed, digits), digits, pl.lit(False))


def floor(subject: Part) -> Exact:
    """The whole number at or below, in the column's own type; too large where that needs another digit."""
    value, dtype = subject
    too_large = (value < -_largest_whole(dtype)).fill_null(False)
    return Exact(_unless(too_large, value).floor(), places_of(dtype), too_large, dtype)


def ceil(subject: Part) -> Exact:
    """The whole number at or above, in the column's own type; too large where that needs another digit."""
    value, dtype = subject
    too_large = (value > _largest_whole(dtype)).fill_null(False)
    return Exact(_unless(too_large, value).ceil(), places_of(dtype), too_large, dtype)


def sign(subject: Part) -> Exact:
    """-1, 0 or 1 in the column's own type; too large only in a column with no room for a whole digit."""
    value, dtype = subject
    too_large = (value != 0).fill_null(False) & (_largest_whole(dtype) < 1)
    return Exact(_unless(too_large, value).sign(), places_of(dtype), too_large, dtype)


def _largest_whole(dtype: pl.DataType) -> pl.Expr:
    """The largest whole number a column of this type holds: 38 digits less its places, all nines."""
    precision = dtype.precision if isinstance(dtype, pl.Decimal) and dtype.precision else EXACT_DIGITS  # type: ignore[attr-defined]
    whole = precision - places_of(dtype)
    return pl.lit(Decimal(10**whole - 1), dtype=exact_dtype(0))



def coalesce(*parts: Part) -> Exact:
    """The first value that is not null, with the largest places of them all.

    Too large where the value chosen has too many whole digits to be written at those places.
    """
    places = max(places_of(dtype) for _, dtype in parts)
    written = [at_places(value, dtype, places) for value, dtype in parts]
    chosen_misfit = pl.coalesce([pl.when(value.is_not_null()).then(misfit) for (value, _), (_, misfit) in zip(parts, written)])
    return Exact(pl.coalesce([value for value, _ in written]), places, chosen_misfit.fill_null(False))


def least(*parts: Part) -> Exact:
    """The smallest value, nulls skipped, with the largest places of them all."""
    return _ordered(pl.min_horizontal, parts)


def greatest(*parts: Part) -> Exact:
    """The largest value, nulls skipped, with the largest places of them all."""
    return _ordered(pl.max_horizontal, parts)


def _ordered(pick: Any, parts: tuple[Part, ...]) -> Exact:
    places = max(places_of(dtype) for _, dtype in parts)
    written = [at_places(value, dtype, places) for value, dtype in parts]
    too_large = pl.any_horizontal([misfit for _, misfit in written])
    return Exact(pick([value for value, _ in written]), places, too_large)


def nullif(subject: Part, other: Part) -> Exact:
    """Null where the first value equals the second, otherwise the first, in its own type."""
    (value, dtype), (against, _) = subject, other
    return Exact(pl.when(value == against).then(None).otherwise(value), places_of(dtype), pl.lit(False), dtype)


def remainder(dividend: Part, divisor: Part) -> Exact:
    """The remainder of the first value divided by the second, with the first one's sign, as SQL's MOD.

    Both are written at the larger places, and the remainder is worked out on the digits they hold,
    which is exact. A zero divisor gives null here; the step has already stopped on it.
    """
    places = max(places_of(dividend[1]), places_of(divisor[1]))
    first, first_misfit = at_places(*dividend, places)
    second, second_misfit = at_places(*divisor, places)
    held, by = _digits_held(first, exact_dtype(places)), _digits_held(second, exact_dtype(places)).abs()
    by = pl.when(by == 0).then(None).otherwise(by)
    left = held.abs() % by
    # The engine has no minus sign for a 128-bit whole number, so it is taken from zero.
    signed = pl.when(held < 0).then(pl.lit(0, dtype=pl.Int128) - left).otherwise(left)
    return Exact(_with_places(signed, places), places, first_misfit | second_misfit)


def compare(operation: Any, first: Part, second: Part) -> pl.Expr:
    """``first`` compared with ``second`` by value, whatever the places of each: 1.50 equals 1.5000.

    Both are written at the larger places. A value with too many whole digits to be written there is
    larger than anything the other side can hold, so only its sign decides the answer.
    """
    places = max(places_of(first[1]), places_of(second[1]))
    left, left_misfit = at_places(*first, places)
    right, right_misfit = at_places(*second, places)
    zero = pl.lit(0)
    left_side = pl.when(first[0] > 0).then(pl.lit(1)).otherwise(pl.lit(-1))
    right_side = pl.when(second[0] > 0).then(pl.lit(1)).otherwise(pl.lit(-1))
    return (
        pl.when(left_misfit)
        .then(operation(left_side, zero))
        .when(right_misfit)
        .then(operation(zero, right_side))
        .otherwise(operation(left, right))
    )


def _unless(too_large: pl.Expr, value: pl.Expr) -> pl.Expr:
    """``value``, or null on a row whose answer is too large, so the engine never works it out."""
    return pl.when(too_large).then(None).otherwise(value)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

#: The builders the compiler reaches through its `exact` module, as 0.19.2 had them.
_BEFORE_BUILDERS: Final[dict[str, Any]] = {
    "add": add, "multiply": multiply, "divide": divide, "round_to": round_to, "floor": floor, "ceil": ceil,
    "sign": sign, "coalesce": coalesce, "least": least, "greatest": greatest, "nullif": nullif,
    "remainder": remainder, "compare": compare, "at_places": at_places, "places_of": places_of,
}

#: The function table's exact builders, as 0.19.2 had them.
_BEFORE_FUNCTIONS: Final[dict[str, Any]] = {
    "coalesce": coalesce, "round": round_to, "floor": floor, "ceil": ceil, "sign": sign, "mod": remainder,
    "least": least, "greatest": greatest, "nullif": nullif,
}

#: How large a 0.19.2 tree may be for this file to work it out; past it the old code takes too long.
_BEFORE_BUDGET: Final[int] = 20_000


@contextmanager
def before_0_19_3(budget: int = _BEFORE_BUDGET) -> Iterator[None]:
    """The compiler as 0.19.2 had it: the old exact builders, and every value copied where it is read."""
    namespace = SimpleNamespace(**{**vars(exact_module), **_BEFORE_BUILDERS})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(compiler_module, "exact", namespace)
        patch.setattr(compiler_module, "once", lambda build, values, schema=None: build(*values))
        # 0.19.2 had no size guard; this file's own budget stands in for it, so a tree too large to
        # work out here is skipped rather than refused.
        patch.setattr(compiler_module, "MAX_COMPILED_PARTS", budget)
        for name, builder in _BEFORE_FUNCTIONS.items():
            patch.setitem(FUNCTIONS, name, dataclasses.replace(FUNCTIONS[name], on_exact=builder))
        yield


def parts(expression: pl.Expr, budget: int = 10_000_000) -> int:
    """The parts in an expression's engine tree, counted no further than ``budget``."""
    counted, waiting = 0, [expression]
    while waiting and counted <= budget:
        counted += 1
        waiting.extend(waiting.pop().meta.pop())
    return counted


def exact(values: list[str | None], places: int, precision: int = EXACT_DIGITS) -> pl.Series:
    return pl.Series([None if value is None else Decimal(value) for value in values], dtype=pl.Decimal(precision, places))


def column(frame: pl.DataFrame, expression: pl.Expr) -> list[Any]:
    """One value per row, a fixed value repeated on every row."""
    return frame.with_columns(expression.alias("__column"))["__column"].to_list()


def shown(values: list[Any]) -> list[str]:
    """Values as text, so 1.50 and 1.5 are told apart."""
    return [repr(value) for value in values]


def outcome(text: str, frame: pl.DataFrame) -> Any:
    """Everything a tool reads from an expression: the answer, its name and type, and every row check."""
    try:
        expression = compile_expr(text, frame.schema)
        checks = row_checks(text, frame.schema)
        found = divisions(text, frame.schema)
    except ExpressionError as error:
        return ("refused", str(error))
    answer = frame.select(expression)
    return (
        answer.columns,
        answer.dtypes,
        shown(answer.to_series().to_list()),
        [
            (
                check.problem,
                check.remedy,
                check.written,
                column(frame, check.failing.fill_null(False)),
                shown(column(frame, check.shown)),
            )
            for check in checks
        ],
        [(division.divisor, shown(column(frame, division.expr))) for division in found],
    )


def before(text: str, frame: pl.DataFrame, budget: int = _BEFORE_BUDGET) -> Any:
    """``outcome`` as 0.19.2 gives it, or None where its tree has more than ``budget`` parts."""
    with before_0_19_3(budget):
        try:
            compile_expr(text, frame.schema)
        except ExpressionError as error:
            if "parts for the engine" in str(error):
                return None
        return outcome(text, frame)


# ---------------------------------------------------------------------------
# Random synthetic exact values and expressions
# ---------------------------------------------------------------------------

#: Columns at scales from 0 to 30 places, a narrow one, and a whole number.
_SCHEMA: Final[dict[str, pl.DataType]] = {
    "p0": pl.Decimal(38, 0), "p2": pl.Decimal(38, 2), "p6": pl.Decimal(38, 6), "p16": pl.Decimal(38, 16),
    "p30": pl.Decimal(38, 30), "narrow": pl.Decimal(10, 4), "whole": pl.Int64(),
}
_TYPED: Final[tuple[str, ...]] = ("1.5", "0.0725", "3", "100.25", "2.50", "0.000001", "12345678.9", "7")
_ROWS: Final[int] = 16


def _random_value(rng: random.Random, dtype: pl.DataType) -> Any:
    roll = rng.random()
    if roll < 0.08:
        return None
    if roll < 0.13:
        return 0 if dtype == pl.Int64 else Decimal(0)
    if dtype == pl.Int64:
        return rng.choice([1, -1]) * rng.choice([rng.randint(0, 999), rng.randint(0, 10**12), rng.randint(0, 2**62)])
    places, room = dtype.scale, dtype.precision - dtype.scale  # type: ignore[attr-defined]
    # Near the limit, the whole digits fill the room; otherwise a few of them.
    whole = room if roll > 0.85 else rng.randint(0, min(room, 6))
    digits = "".join(rng.choice("0123456789" if roll < 0.95 else "9") for _ in range(whole)) or "0"
    fraction = "".join(rng.choice("0123456789") for _ in range(places))
    if fraction and rng.random() < 0.3:
        fraction = fraction[: rng.randint(0, places)].ljust(places, "0")
    text = digits + ("." + fraction if places else "")
    return Decimal(("-" if rng.random() < 0.4 else "") + text)


def random_frame(seed: int) -> pl.DataFrame:
    rng = random.Random(seed)
    return pl.DataFrame(
        {name: pl.Series([_random_value(rng, dtype) for _ in range(_ROWS)], dtype=dtype) for name, dtype in _SCHEMA.items()}
    )


def _leaf(rng: random.Random, columns: tuple[str, ...]) -> str:
    return rng.choice(_TYPED) if rng.random() < 0.2 else f"[{rng.choice(columns)}]"


def random_expression(rng: random.Random, depth: int, columns: tuple[str, ...] = tuple(_SCHEMA)) -> str:
    """An expression with exactly ``depth`` operations nested along its deepest path."""
    if depth == 0:
        return _leaf(rng, columns)
    inner = random_expression(rng, depth - 1, columns)
    other = random_expression(rng, rng.randint(0, depth - 1), columns)
    if rng.random() < 0.5:
        inner, other = other, inner
    deep = inner if inner.count("(") + inner.count("[") >= other.count("(") + other.count("[") else other
    kind = rng.choice(["+", "-", "*", "/", "round", "least", "greatest", "coalesce", "nullif", "mod", "abs", "sign", "floor", "ceil", "neg"])
    if kind in "+-*/":
        return f"({inner} {kind} {other})"
    if kind == "round":
        return f"round({deep}, {rng.randint(0, 12)})"
    if kind in ("abs", "sign", "floor", "ceil"):
        return f"{kind}({deep})"
    if kind == "neg":
        return f"-({deep})"
    return f"{kind}({inner}, {other})"


def _cases(seed: int, count: int, depths: tuple[int, ...]) -> list[str]:
    rng = random.Random(seed)
    texts = []
    for index in range(count):
        text = random_expression(rng, depths[index % len(depths)])
        if rng.random() < 0.2:
            text = f"{text} {rng.choice(['=', '<', '>=', '!='])} {random_expression(rng, 1)}"
        texts.append(text)
    return texts


# ---------------------------------------------------------------------------
# The cases that were reported, kept as tests
# ---------------------------------------------------------------------------

THE_REPORTED: Final[str] = "round([a] * round([g], 12) * [r], 10)"


def reported_frame(rows: int) -> pl.DataFrame:
    """Synthetic amounts, rates and factors at 2, 16 and 6 places, as the report described."""
    rng = random.Random(7)
    return pl.DataFrame(
        {
            "key": [f"Partner {'AB'[index % 2]}" for index in range(rows)],
            "a": exact([f"{rng.randint(-99999, 99999)}.{rng.randint(0, 99):02d}" for _ in range(rows)], 2),
            "g": exact([f"0.{rng.randint(0, 10**16 - 1):016d}" for _ in range(rows)], 16),
            "r": exact([f"{rng.randint(0, 9)}.{rng.randint(0, 999999):06d}" for _ in range(rows)], 6),
        }
    )


def reported_answers(frame: pl.DataFrame) -> list[Decimal]:
    """The reported expression worked out in Python's decimals, row by row, rounding half away from zero."""
    with localcontext() as context:
        context.prec = 100
        return [
            (a * g.quantize(Decimal("1e-12"), ROUND_HALF_UP) * r).quantize(Decimal("1e-10"), ROUND_HALF_UP)
            for a, g, r in frame.select("a", "g", "r").iter_rows()
        ]


class TestTheTreeGrowsWithTheTextNotFaster:
    def test_the_reported_product_of_three_is_small_and_right(self) -> None:
        frame = reported_frame(50)
        expression = compile_expr("[a] * [g] * [r]", frame.schema)
        assert parts(expression) < 3_000  # 76,967 in 0.19.2
        with localcontext() as context:
            context.prec = 100
            expected = [a * g * r for a, g, r in frame.select("a", "g", "r").iter_rows()]
        assert frame.select(expression).to_series().to_list() == expected
        assert frame.select(expression).dtypes == [pl.Decimal(38, 24)]

    def test_the_reported_rounding_compiles_small_and_gives_the_right_figures(self) -> None:
        frame = reported_frame(200)
        expression = compile_expr(THE_REPORTED, frame.schema)
        assert parts(expression) < 1_000  # past 2,000,000 in 0.19.2
        values = frame.select(expression).to_series()
        assert values.dtype == pl.Decimal(38, 10)
        assert shown(values.to_list()) == shown(reported_answers(frame))

    def test_the_old_code_grew_without_bound_on_the_same_text(self) -> None:
        """The oracle reproduces the report, so the comparisons below are made against the code that failed."""
        frame = reported_frame(4)
        with before_0_19_3(budget=MAX_COMPILED_PARTS):
            assert parts(compile_expr("[a] * [g] * [r]", frame.schema)) > 50_000
            # Compiled the old way, the reported expression is one the size guard refuses.
            with pytest.raises(ExpressionError, match="parts for the engine"):
                compile_expr(THE_REPORTED, frame.schema)

    @pytest.mark.parametrize(
        "template",
        ["[a] * (@)", "round(@, 4)", "(@) + [a]", "(@) / [r]", "mod(@, [r])", "least(@, [a])", "sign(@) * [a]", "abs(@) - [r]"],
    )
    def test_each_exact_operation_adds_a_few_parts_at_each_level(self, template: str) -> None:
        schema = {"a": pl.Decimal(38, 2), "r": pl.Decimal(38, 1)}
        text, sizes = "[a]", []
        for _ in range(5):
            text = template.replace("@", text)
            sizes.append(parts(compile_expr(text, schema)))
        steps = [later - earlier for earlier, later in zip(sizes[1:], sizes[2:])]
        # One more level costs no more than one more operation on plain columns: a constant, not a factor.
        assert max(steps) <= 2 * max(sizes[0], 50), (template, sizes)

    @pytest.mark.parametrize(
        ("template", "leaf", "dtype"),
        [
            ("mod(@, 3)", "[x]", pl.Float64()),
            ("round(@, 2)", "[x]", pl.Float64()),
            ("greatest(@, 0)", "[x]", pl.Float64()),
            ("floor(@)", "[x]", pl.Float64()),
            ("month_end(add_days(@, 1))", "[x]", pl.Date()),
            ("add_months([x], months_between([x], @, 'inclusive'))", "[x]", pl.Date()),
            ("add_days([x], days_between([x], @, 'elapsed'))", "[x]", pl.Date()),
        ],
    )
    def test_a_function_that_reads_its_value_many_times_also_grows_by_a_constant(
        self, template: str, leaf: str, dtype: pl.DataType
    ) -> None:
        text, sizes = leaf, []
        for _ in range(5):
            text = template.replace("@", text)
            sizes.append(parts(compile_expr(text, {"x": dtype})))
        steps = [later - earlier for earlier, later in zip(sizes[1:], sizes[2:])]
        assert max(steps) <= 2 * sizes[0], (template, sizes)

    def test_a_function_of_a_nested_value_gives_what_it_gave_before(self) -> None:
        frame = pl.DataFrame(
            {
                "x": [1.005, -2.5, 7.25, None, 1234.5678],
                "d": pl.Series(["2026-01-31", "2026-02-15", None, "2026-12-01", "2026-03-31"]).str.to_date(),
                "i": [7, -7, 0, None, 12],
            }
        )
        for text in [
            "round(round(round(round([x], 3) * 1.1, 2) / 3, 2), 1)",
            "mod(mod(mod([i], 5) + 11, 4) - 9, 3)",
            "greatest(greatest(round([x], 1), 2.5) - 1, floor([x]))",
            "month_end(add_months(month_end([d]), 1))",
            "add_days([d], days_between([d], month_end(add_days([d], 3)), 'elapsed'))",
        ]:
            old = before(text, frame, budget=100_000)
            assert old is not None and outcome(text, frame) == old, text

    def test_a_comparison_reads_each_side_once(self) -> None:
        """A comparison is never nested in another, but it would copy a large side four times."""
        schema = {"a": pl.Decimal(38, 2), "b": pl.Decimal(38, 4), "c": pl.Decimal(38, 1)}
        side = "round(round([a] * [b], 3) * [c], 2) * [a]"
        alone = parts(compile_expr(side, schema))
        for text in [f"{side} > [a]", f"[a] = {side}", f"{side} <= {side}"]:
            assert parts(compile_expr(text, schema)) <= text.count(side) * alone + 300, text

    def test_a_check_that_can_never_fail_is_not_worked_out(self) -> None:
        """round() to fewer places is never too large, so its check is a fixed false and reads no rows."""
        schema = {"a": pl.Decimal(38, 2), "b": pl.Decimal(38, 4)}
        checks = row_checks("round([a] * [b], 1)", schema)
        assert "python_udf" in str(compile_expr("round([a] * [b], 1)", schema))
        assert checks[-1].failing.meta.is_literal()

    def test_a_value_the_engine_cannot_type_is_left_where_it_stands(self) -> None:
        """Then the step refuses it where it always did, naming the field, not in the middle of compiling."""
        text = pl.col("n").list.len().abs().abs().abs()
        built = once(lambda value: {"value": value[0] + value[0]}, [(text, None)], schema={"n": pl.Int64()})
        assert "python_udf" not in str(built["value"])
        # The mirror: the same value on a list, which it can type, is worked out once.
        built = once(lambda value: {"value": value[0] + value[0]}, [(text, None)], schema={"n": pl.List(pl.Int64())})
        assert "python_udf" in str(built["value"])

    def test_a_value_read_once_is_left_where_it_stands(self) -> None:
        """The mirror: nothing is worked out in batches where no value is read twice."""
        schema = {"a": pl.Decimal(38, 2), "b": pl.Decimal(38, 4), "x": pl.Float64()}
        for text in ["[a] * [b]", "round([a], 1)", "[a] + [b]", "abs([a] + [b])", "-([a] * [b])", "round([x] * 2, 2)", "upper(lower('a'))"]:
            assert "python_udf" not in str(compile_expr(text, schema)), text
        assert "python_udf" in str(compile_expr("round([a] * [b], 1)", schema))


# ---------------------------------------------------------------------------
# Same answers as 0.19.2
# ---------------------------------------------------------------------------


class TestEveryExactAnswerIsTheSameAsBefore:
    @pytest.mark.parametrize("seed", range(3))
    def test_random_expressions_up_to_four_deep_agree_with_the_old_code(self, seed: int) -> None:
        frame = random_frame(seed)
        compared = {depth: 0 for depth in (1, 2, 3, 4)}
        evaluated = 0
        for text in _cases(seed, 48, (1, 2, 3, 4)):
            after = outcome(text, frame)
            assert "parts for the engine" not in str(after), text
            if after[0] != "refused":
                evaluated += 1
            old = before(text, frame)
            if old is None:
                continue
            assert after == old, text
            depth = max(depth for depth in (1, 2, 3, 4) if text.count("(") >= depth) if "(" in text else 1
            compared[depth] += 1
        # Enough cases are worked out, and compared at every depth, for the agreement to mean something.
        assert evaluated >= 15
        assert all(count >= 2 for count in compared.values()), compared

    def test_the_rows_too_large_are_the_same_rows_as_before(self) -> None:
        """The mirror of agreeing on answers that fit: the rows past 38 digits, nested and flat."""
        frame = pl.DataFrame(
            {
                "big": exact(["9" * 30 + ".25", "1.00", None, "-" + "9" * 34 + ".10", "12.34"], 2),
                "g": exact(["0.1234567890123456", "0.5000000000000000", "0.1", "1.0000000000000001", None], 16),
                "r": exact(["99999.999999", "1.5", "0.000001", "2.000000", "-3.25"], 6),
            }
        )
        # Nested no deeper than the old code can still work out here: two products deep it passes
        # 400,000 parts.
        texts = [
            "[big] * [g]",
            "round([big] * [g], 2)",
            "([big] + [big]) * [r]",
            "least([big] * [r], [g] * [r]) - greatest([big], [r])",
            "mod([big] * [r], [g])",
            "sign([big] * [g]) + [r]",
            "coalesce(nullif([big] * [r], 0), [g] * [r]) > [big]",
        ]
        flagged = 0
        for text in texts:
            after, old = outcome(text, frame), before(text, frame, budget=200_000)
            assert old is not None and after == old, text
            flagged += any(any(check[3]) for check in after[3])
        assert flagged >= 3

    def test_refusals_are_word_for_word_the_same(self) -> None:
        schema = {"a": pl.Decimal(38, 20), "b": pl.Decimal(38, 30), "x": pl.Float64()}
        frame = pl.DataFrame(schema=schema)
        for text in ["[a] * [b]", "round([a] * 2, 10) * [b]", "[a] + [x]", "round([a], 40)", "([a] - 1) / 0"]:
            after = outcome(text, frame)
            assert after[0] == "refused" and after == before(text, frame), text


# A Python-decimal model of + - * / and round(), to check past the depth the old code could work out.


class _Refused(Exception):
    pass


def _fits(value: Decimal, places: int) -> bool:
    return abs(value) < Decimal(10) ** (EXACT_DIGITS - places)


def _model(node: ast.expr, row: dict[str, Any], schema: dict[str, pl.DataType], flags: list[bool]) -> tuple[Decimal | None, int]:
    """One row of ``node``: its value and places. Appends True to ``flags`` wherever the step would stop."""
    if isinstance(node, ast.Constant):
        value = Decimal(str(node.value)) if not isinstance(node.value, str) else Decimal(node.value)
        return value, max(0, -value.as_tuple().exponent)  # type: ignore[operator]
    if isinstance(node, ast.List):
        name = node.elts[0].id  # type: ignore[attr-defined]
        value = row[name]
        return (None if value is None else Decimal(value)), (schema[name].scale if isinstance(schema[name], pl.Decimal) else 0)  # type: ignore[attr-defined]
    if isinstance(node, ast.UnaryOp):
        value, places = _model(node.operand, row, schema, flags)
        return (None if value is None else -value), places
    if isinstance(node, ast.Call):
        value, places = _model(node.args[0], row, schema, flags)
        digits = node.args[1].value  # type: ignore[attr-defined]
        if digits >= places:
            if value is not None and not _fits(value, digits):
                flags.append(True)
                return None, digits
        return (None if value is None else value.quantize(Decimal(1).scaleb(-digits), ROUND_HALF_UP)), digits
    assert isinstance(node, ast.BinOp)
    left, left_places = _model(node.left, row, schema, flags)
    right, right_places = _model(node.right, row, schema, flags)
    if isinstance(node.op, (ast.Add, ast.Sub)):
        places = max(left_places, right_places)
        if any(side is not None and not _fits(side, places) for side in (left, right)):
            flags.append(True)
            return None, places
        if left is None or right is None:
            return None, places
        total = left + right if isinstance(node.op, ast.Add) else left - right
        if not _fits(total, places):
            flags.append(True)
            return None, places
        return total.quantize(Decimal(1).scaleb(-places)), places
    if isinstance(node.op, ast.Mult):
        places = left_places + right_places
        if places > EXACT_DIGITS:
            raise _Refused
        if left is None or right is None:
            return None, places
        product = left * right
        if not _fits(product, places):
            flags.append(True)
            return None, places
        return product.quantize(Decimal(1).scaleb(-places)), places
    places = max(16, left_places, right_places)
    if right is not None and right == 0:
        flags.append(True)
    if any(side is not None and not _fits(side, places) for side in (left, right)):
        flags.append(True)
        return None, places
    if left is None or right is None or right == 0:
        return None, places
    if abs(right) < 1 and abs(left) >= abs(right) * Decimal(10) ** (EXACT_DIGITS - places):
        flags.append(True)
        return None, places
    exact_quotient = Fraction(left) / Fraction(right) * 10**places
    size, rest = divmod(abs(exact_quotient.numerator), exact_quotient.denominator)
    size += 2 * rest >= exact_quotient.denominator
    return Decimal(size if exact_quotient >= 0 else -size).scaleb(-places), places


def _arithmetic(rng: random.Random, depth: int) -> str:
    if depth == 0:
        return rng.choice(["[p0]", "[p2]", "[p6]", "[narrow]", "[p2]"])
    inner = _arithmetic(rng, depth - 1)
    other = _arithmetic(rng, rng.randint(0, depth - 1))
    kind = rng.choice(["+", "-", "*", "/", "round", "*"])
    if kind == "round":
        return f"round({inner}, {rng.randint(0, 8)})"
    return f"({inner} {kind} {other})" if rng.random() < 0.5 else f"({other} {kind} {inner})"


class TestAPythonDecimalModelAgrees:
    @pytest.mark.parametrize("seed", range(2))
    def test_arithmetic_four_deep_gives_the_model_answer_and_stops_on_the_model_rows(self, seed: int) -> None:
        rng = random.Random(100 + seed)
        frame = random_frame(100 + seed)
        rows = frame.to_dicts()
        checked = 0
        for _ in range(25):
            text = _arithmetic(rng, 4)
            tree = ast.parse(text.replace("[", "[").replace("]", "]"), mode="eval").body
            try:
                expression = compile_expr(text, frame.schema)
            except ExpressionError as error:
                assert "places" in str(error), text  # only a product with more than 38 places is refused
                continue
            values = frame.select(expression).to_series().to_list()
            stopped = [False] * frame.height
            for check in row_checks(text, frame.schema):
                stopped = [a or b for a, b in zip(stopped, column(frame, check.failing.fill_null(False)), strict=True)]
            for division in divisions(text, frame.schema):
                stopped = [a or b for a, b in zip(stopped, column(frame, (division.expr == 0).fill_null(False)), strict=True)]
            for index, row in enumerate(rows):
                flags: list[bool] = []
                with localcontext() as context:
                    context.prec = 200
                    want, places = _model(tree, row, _SCHEMA, flags)
                    want = None if want is None else want.quantize(Decimal(1).scaleb(-places))
                assert stopped[index] == bool(flags), (text, row)
                if not flags:
                    got = values[index]
                    # Equal by value and written with the same places; a zero has no sign to compare.
                    assert (got is None) == (want is None), (text, row)
                    assert got is None or (got == want and got.as_tuple().exponent == want.as_tuple().exponent), (text, row)
            checked += 1
        assert checked >= 10


# ---------------------------------------------------------------------------
# Every tool that reads an expression
# ---------------------------------------------------------------------------


def tool(name: str, frame: pl.DataFrame, config: dict[str, Any]) -> pl.DataFrame:
    return run_tool(REGISTRY.get(name), Ports({"rows": frame}), config)["rows"]


class TestEveryToolGivesTheSameAnswer:
    FRAME = reported_frame(40)
    ANSWERS = reported_answers(FRAME)

    def test_formula(self) -> None:
        out = tool("formula", self.FRAME, {"columns": [{"name": "v", "value": THE_REPORTED}]})
        assert shown(out["v"].to_list()) == shown(self.ANSWERS)

    def test_filter(self) -> None:
        out = run_tool(REGISTRY.get("filter"), Ports({"rows": self.FRAME}), {"predicate": f"{THE_REPORTED} > 100"})["true"]
        assert out["a"].to_list() == [a for a, answer in zip(self.FRAME["a"], self.ANSWERS) if answer > 100]
        assert 0 < out.height < self.FRAME.height

    def test_case_when(self) -> None:
        config = {"cases": [{"when": f"{THE_REPORTED} > 0", "then": THE_REPORTED}], "otherwise": "-[a]", "output": "v"}
        out = tool("case_when", self.FRAME, config)
        expected = [answer if answer > 0 else -a for a, answer in zip(self.FRAME["a"], self.ANSWERS)]
        assert [value == want for value, want in zip(out["v"], expected)] == [True] * self.FRAME.height

    def test_multi_row_formula_with_and_without_groups(self) -> None:
        for group_by in ([], ["key"]):
            config: dict[str, Any] = {"output": "v", "expression": f"{THE_REPORTED} + coalesce([Row-1:a], 0)"}
            if group_by:
                config["group_by"] = group_by
            out = tool("multi_row_formula", self.FRAME, config)
            previous: dict[Any, Decimal] = {}
            for row, answer, value in zip(self.FRAME.iter_rows(named=True), self.ANSWERS, out["v"]):
                group = row["key"] if group_by else None
                assert value == answer + previous.get(group, Decimal(0))
                previous[group] = row["a"]

    def test_group_by_works_it_out_inside_the_groups(self) -> None:
        config = {"by": ["key"], "aggregations": [{"name": "total", "function": "sum", "value": THE_REPORTED}, {"name": "most", "function": "max", "value": THE_REPORTED}]}
        out = tool("group_by", self.FRAME, config)
        for key, total, most in out.iter_rows():
            mine = [answer for row_key, answer in zip(self.FRAME["key"], self.ANSWERS) if row_key == key]
            assert (total, most) == (sum(mine), max(mine))
        assert out.schema["total"] == pl.Decimal(38, 10)

    def test_group_by_works_each_value_out_once_for_all_the_groups(self) -> None:
        """Not once per group: 3,000 groups would each pay the cost of a batch, and take a minute."""
        frame = reported_frame(6_000).with_columns(pl.Series("key", [f"Partner {index % 3_000}" for index in range(6_000)]))
        config = {"by": ["key"], "aggregations": [{"name": "total", "function": "sum", "value": THE_REPORTED}]}
        started = time.perf_counter()
        out = tool("group_by", frame, config)
        assert time.perf_counter() - started < 5.0
        assert out.height == 3_000 and out["total"].sum() == sum(reported_answers(frame))

    def test_write_excel_value_formulas(self, tmp_path: Path) -> None:
        """write_excel checks each formula's figure against the flow's own, so writing at all is agreement."""
        import openpyxl

        # A spreadsheet cell keeps 15 significant digits, so these figures are written with fewer.
        frame = pl.DataFrame(
            {
                "key": ["Partner A", "Partner B", "Partner A"],
                "a": exact(["812.40", "-999.99", "1.05"], 2),
                "g": exact(["0.0725000000000000", "0.1234567890120000", "0.5000000000000000"], 16),
                "r": exact(["1.500000", "1.999999", "0.250000"], 6),
            }
        )
        frame = frame.with_columns(pl.Series("v", reported_answers(frame), dtype=pl.Decimal(38, 10)))
        path = tmp_path / "a.xlsx"
        config = {"path": str(path), "sheets": [{"port": "p", "sheet": "Fees", "formulas": [{"column": "v", "value": THE_REPORTED}]}]}
        run_tool(REGISTRY.get("write_excel"), Ports({"p": frame}), config)
        cells = [row[4] for row in openpyxl.load_workbook(path)["Fees"].iter_rows(min_row=2, values_only=True)]
        assert cells == [f"=ROUND(B{row}*ROUND(C{row},12)*D{row},10)" for row in (2, 3, 4)]

    def test_a_too_large_row_stops_formula_with_the_same_refusal_and_rows_as_before(self) -> None:
        frame = pl.DataFrame(
            {
                "big": exact(["1.00", "9" * 30 + ".25", "12.34", "-" + "9" * 30 + ".10"], 2),
                "r": exact(["1.5"] * 4, 6),
            }
        )
        config = {"columns": [{"name": "v", "value": "([big] + [big]) * [r]"}]}

        def refusal() -> str:
            with pytest.raises(DataError) as caught:
                tool("formula", frame, config)
            assert caught.value.offending_rows == 2
            return str(caught.value)

        after = refusal()
        with before_0_19_3(budget=200_000):
            assert refusal() == after


# ---------------------------------------------------------------------------
# The size guard
# ---------------------------------------------------------------------------

#: An expression of typed numbers only, nested: such a value has no rows to work out once, so it is
#: still copied at every read, and mod() reads its value many times.
MONSTER: Final[str] = "mod(mod(mod(mod(7, 3), 3), 3), 3)"


class TestTheSizeGuard:
    def test_a_monster_is_refused_naming_it_and_saying_to_split_it(self) -> None:
        with pytest.raises(ExpressionError) as caught:
            compile_expr(MONSTER, {"a": pl.Int64()})
        message = str(caught.value)
        assert f"more than {MAX_COMPILED_PARTS:,} parts" in message
        assert "Split it across formula steps" in message
        assert MONSTER in message

    def test_a_monster_is_refused_by_a_tool_naming_the_field_before_any_row_is_read(self) -> None:
        with pytest.raises(ConfigError, match=r"columns\[0\]\.value.*Split it across formula steps"):
            tool("formula", pl.DataFrame({"a": [1]}), {"columns": [{"name": "v", "value": MONSTER}]})

    def test_a_monster_beside_an_exact_branch_is_refused_too(self) -> None:
        with pytest.raises(ExpressionError, match="parts for the engine"):
            compile_exact(MONSTER, {"a": pl.Decimal(38, 2)}, 2)

    def test_the_monster_really_is_that_large(self) -> None:
        """So the guard is what refuses it, and the limit is what it is measured against."""
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(compiler_module, "MAX_COMPILED_PARTS", 10**9)
            assert parts(compile_expr(MONSTER, {"a": pl.Int64()}), budget=MAX_COMPILED_PARTS) > MAX_COMPILED_PARTS
            # And one level less is well under it, so the guard is not what stops ordinary nesting.
            assert parts(compile_expr("mod(mod(mod(7, 3), 3), 3)", {"a": pl.Int64()})) < MAX_COMPILED_PARTS

    @pytest.mark.parametrize(
        "text",
        [
            "[a] * [b] * [c] * [d] * [e] * [f] * [h]",
            "round(round(round(round(round(round([g], 12) * [a], 10) * [b], 8) * [c], 6) * [d], 4) * [e], 2)",
            "(([a] * [b] + [c]) * ([d] - [e]) / [f]) * ([h] * [a] * [b] / ([c] + [d]))",
        ],
    )
    def test_depth_six_exact_products_are_not_refused(self, text: str) -> None:
        schema = {name: pl.Decimal(38, 2) for name in "abcdefh"} | {"g": pl.Decimal(38, 16)}
        frame = pl.DataFrame({name: exact(["1.25", "-3.50", None], dtype.scale) for name, dtype in schema.items()})  # type: ignore[attr-defined]
        assert parts(compile_expr(text, schema)) < MAX_COMPILED_PARTS // 20
        assert frame.select(compile_expr(text, schema)).height == 3

    def test_the_largest_expression_the_parse_limits_allow_is_not_refused(self) -> None:
        terms = [f"[c{index % 8}] * [c{(index + 1) % 8}]" for index in range(41)]
        while len(terms) > 1:
            terms = [f"({terms[i]} + {terms[i + 1]})" if i + 1 < len(terms) else terms[i] for i in range(0, len(terms), 2)]
        schema = {f"c{index}": pl.Decimal(38, 2) for index in range(8)}
        assert parts(compile_expr(terms[0], schema)) < MAX_COMPILED_PARTS

    def test_no_operation_costs_enough_for_plain_text_to_reach_the_limit(self) -> None:
        """Every function and operator on plain columns, times the parse limit, stays under the guard.

        A tree grows with its text, so the guard can only fire on one that grew faster. A new
        function must be added here; the test refuses one that is missing.
        """
        schema = {"x": pl.Float64(), "i": pl.Int64(), "s": pl.String(), "d": pl.Date(), "t": pl.Datetime("us"), "a": pl.Decimal(38, 2), "b": pl.Decimal(38, 16)}
        samples = {
            "abs": "abs([b])", "add_days": "add_days([d], [i])", "add_months": "add_months([t], [i])", "ceil": "ceil([b])",
            "coalesce": "coalesce([a], [b])", "concat": "concat([s], [s])", "contains": "contains([s], 'x')", "day": "day([t])",
            "day_of_week": "day_of_week([t])", "days_between": "days_between([t], [t], 'elapsed')", "ends_with": "ends_with([s], 'x')",
            "fill": "fill('{a}{b}', 'a', [s], 'b', [s])", "floor": "floor([b])", "format_date": "format_date([t], '%Y%m%d %H')", "format_number": "format_number([b], 2, ',', '.')",
            "greatest": "greatest([a], [b])", "least": "least([a], [b])", "left": "left([s], 3)", "len": "len([s])", "lower": "lower([s])",
            "make_date": "make_date([i], [i], [i])", "mod": "mod([a], [b])", "month": "month([t])", "month_end": "month_end([t])",
            "month_start": "month_start([t])", "months_between": "months_between([t], [t], 'inclusive')", "nullif": "nullif([a], [b])",
            "pad_left": "pad_left([s], 6, '0')", "pad_right": "pad_right([s], 6, '0')", "parse_date": "parse_date([s], '%Y-%m-%d')",
            "quarter": "quarter([t])", "regex_extract": "regex_extract([s], '([0-9]+)', 1)", "regex_match": "regex_match([s], '^a$')",
            "regex_replace": "regex_replace([s], 'a', 'b')", "right": "right([s], 4)", "round": "round([b], 2)", "sign": "sign([b])",
            "split_part": "split_part([s], '-', 2)", "starts_with": "starts_with([s], 'a')", "substr": "substr([s], 2, 3)",
            "today": "today()", "run_started": "run_started()",
            "run_started_utc": "run_started_utc()", "trim": "trim([s])", "upper": "upper([s])", "uuid5": "uuid5('6ba7b810-9dad-11d1-80b4-00c04fd430c8', [s])",
            "year": "year([t])", "from_epoch": "from_epoch([i], 'ms')", "local_time": "local_time([t], 'America/New_York', 'UTC')",
            "with_zone": "with_zone([t], 'America/New_York')",
        }
        operators = ["[a] * [b]", "[a] / [b]", "[a] + [b]", "[a] - [b]", "[a] < [b]", "[a] = [b]", "[a] in (1.5, 2.25)", "round([x] * [x], 2)", "mod([x], [x])"]
        assert set(samples) == set(FUNCTIONS), "add a sample for each function"
        for text in [*samples.values(), *operators]:
            tree, _, _ = front_door(text, schema)
            per_part = parts(compile_expr(text, schema)) / sum(1 for _ in ast.walk(tree))
            assert per_part * MAX_NODES < MAX_COMPILED_PARTS * 0.75, (text, per_part)


# ---------------------------------------------------------------------------
# Speed and memory
# ---------------------------------------------------------------------------


class TestTheReportedExpressionIsQuick:
    def test_it_compiles_in_well_under_a_second(self) -> None:
        frame = reported_frame(20_000)
        started = time.perf_counter()
        expression = compile_expr(THE_REPORTED, frame.schema)
        row_checks(THE_REPORTED, frame.schema)
        assert time.perf_counter() - started < 1.0
        started = time.perf_counter()
        assert frame.select(expression).height == 20_000
        assert time.perf_counter() - started < 5.0

    def test_twenty_thousand_rows_take_little_memory(self) -> None:
        """Measured in a fresh process, from before the expression is compiled, so the peak is this work's alone.

        It grows about 23 MB. In 0.19.2 the smaller `[a] * [g] * [r]` grew 585 MB on 10 rows, most of
        it the engine's plan for the copied tree, and this expression passed 28 GB on 13,477 rows.
        """
        resource = pytest.importorskip("resource", reason="the peak memory of a process is read this way only on Unix")
        del resource
        script = (
            "import resource, sys; sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[2]);"
            "from test_expression_size import THE_REPORTED, reported_frame;"
            "from dantron_etl.expr import compile_expr;"
            "frame = reported_frame(20_000); frame.head(10).select(frame.columns[1:]);"
            "start = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss;"
            "frame.select(compile_expr(THE_REPORTED, frame.schema));"
            "print((resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - start) // 1024)"
        )
        here = Path(__file__).resolve()
        finished = subprocess.run(
            [sys.executable, "-c", script, str(here.parents[2] / "src"), str(here.parent)],
            capture_output=True, text=True, timeout=120, check=True,
        )
        grew = int(finished.stdout.strip())
        assert grew < 100, f"{grew} MB"
