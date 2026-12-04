"""A comparison of two timestamps on different clocks is refused by name, before any row is read.

The rules pinned here, each with its mirror case:

- A timestamp with no zone compared with one in a zone is refused, whichever side each is on, with
  with_zone() and local_time() named as the fix. Before, the engine stopped the step with its own error.
- Two timestamps in different zones are refused too. Mirror: two in the same zone, and two with no zone,
  compare as before.
- A timestamp in a zone compared with a date is not this rule's business: it compares as it did before.
"""

from datetime import date, datetime

import polars as pl
import pytest

from dantron_etl.expr import ExpressionError, compile_expr


def frame() -> pl.DataFrame:
    moment = datetime(2026, 1, 2, 12, 0)
    return pl.DataFrame({"plain": [moment], "day": [date(2026, 1, 1)]}).with_columns(
        pl.lit(moment).dt.replace_time_zone("UTC").alias("utc"),
        pl.lit(moment).dt.replace_time_zone("UTC").alias("utc_too"),
        pl.lit(moment).dt.replace_time_zone("Asia/Tokyo").alias("tokyo"),
        pl.lit(moment).alias("plain_too"),
    )


def evaluated(text: str) -> list[object]:
    data = frame()
    return data.select(compile_expr(text, data.schema).alias("x"))["x"].to_list()


@pytest.mark.parametrize("text", ["[plain] >= [utc]", "[utc] < [plain]", "[plain] = [utc]", "[utc] != [plain]"])
def test_a_plain_timestamp_against_a_zoned_one_is_refused_naming_the_fix(text: str) -> None:
    with pytest.raises(ExpressionError) as caught:
        compile_expr(text, frame().schema)
    said = str(caught.value)
    assert "[plain]" in said and "[utc]" in said and "one clock" in said, said
    assert "with_zone(" in said and "local_time(" in said, said


def test_two_zones_are_refused() -> None:
    with pytest.raises(ExpressionError) as caught:
        compile_expr("[utc] > [tokyo]", frame().schema)
    assert "Asia/Tokyo" in str(caught.value)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("[utc] >= [utc_too]", [True]), ("[plain] < [plain_too]", [False]), ("[utc] >= date'2026-01-01'", [True])],
)
def test_mirror_the_same_clock_and_a_date_compare_as_before(text: str, expected: list[object]) -> None:
    assert evaluated(text) == expected
