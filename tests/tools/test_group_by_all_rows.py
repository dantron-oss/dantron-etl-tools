"""group_by with 'by' left out: one summary row over every row, as SQL's aggregate without GROUP BY.

The rules pinned here, each with its mirror:

- Left out, every row is one group and exactly one row comes out, holding only the aggregations, in
  the order they are written. Every aggregate function gives the same answer it gives for one group
  holding every row (the mirror: 'by' naming a column that is the same on every row).
- From zero rows there is still exactly one row: 'count', 'count_non_null' and 'count_distinct'
  are 0, 'join_text' is empty text, every other aggregation is null, each in the type it has with
  rows. The mirror: with 'by' given, zero rows give zero groups.
- Nulls are skipped as for any group; a column of nulls sums to null, not zero.
- An exact sum past 38 digits, and an Int32 sum past its limit, stop the run with 'by' left out too,
  naming every row; just inside the limit the type is kept.
- 'by: []' is refused on the configuration, on zero rows and on many, saying to leave 'by' out.
  Leaving it out and writing it as null are the same.
- cross_tab, which shares group_by's aggregates, still requires its own 'by'.
"""

from decimal import Decimal
from typing import Any

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from dantron_etl import load_pipeline
from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.cross_tab import CrossTab
from dantron_etl.tools.group_by import AGGREGATE_FUNCTIONS, GroupBy

# Each function with the column it reads, chosen so the column suits it.
READS: dict[str, str | None] = {
    "sum": "[amount]",
    "count": None,
    "count_non_null": "[amount]",
    "count_distinct": "[note]",
    "min": "[amount]",
    "max": "[amount]",
    "first": "[amount]",
    "first_non_null": "[amount]",
    "last": "[amount]",
    "last_non_null": "[amount]",
    "join_text": "[note]",
    "mean": "[amount]",
    "median": "[amount]",
    "std": "[amount]",
    "quantile": "[amount]",
    "any_true": "[paid]",
    "all_true": "[paid]",
}

# What each gives over no rows at all: a count is 0, joined text is empty, the rest are null.
OVER_NO_ROWS: dict[str, Any] = {
    **{function: None for function in READS},
    "count": 0,
    "count_non_null": 0,
    "count_distinct": 0,
    "join_text": "",
}


def rows() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "region": ["North", "South", "North", "South"],
            "amount": [None, 20.0, 5.0, 2.5],
            "note": ["b", None, "a", "b"],
            "paid": [True, None, False, True],
        }
    )


def aggregation(function: str) -> dict[str, Any]:
    element: dict[str, Any] = {"name": f"out_{function}", "function": function}
    if READS[function] is not None:
        element["value"] = READS[function]
    if function == "quantile":
        element["fraction"] = 0.25
    return element


def summarised(frame: pl.DataFrame, **config: Any) -> pl.DataFrame:
    return run_tool(GroupBy(), Ports({"rows": frame}), config)["rows"]


def test_the_table_covers_every_aggregate_function() -> None:
    assert set(READS) == AGGREGATE_FUNCTIONS


class TestOneRowOverEveryRow:
    @pytest.mark.parametrize("function", sorted(AGGREGATE_FUNCTIONS))
    def test_each_function_gives_what_one_group_of_every_row_gives(self, function: str) -> None:
        frame = rows()
        alone = summarised(frame, aggregations=[aggregation(function)])
        one_group = summarised(frame.with_columns(pl.lit("all").alias("k")), by=["k"], aggregations=[aggregation(function)])
        assert alone.height == 1
        assert_frame_equal(alone, one_group.drop("k"))

    def test_the_figures_by_hand(self) -> None:
        functions = ["sum", "count", "count_non_null", "count_distinct", "join_text", "first", "any_true", "all_true"]
        result = summarised(rows(), aggregations=[aggregation(function) for function in functions])
        assert result.columns == [f"out_{function}" for function in functions]
        assert result.row(0) == (27.5, 4, 3, 2, "b, a, b", None, True, False)

    def test_given_by_the_same_rows_give_a_row_per_group(self) -> None:
        assert summarised(rows(), by=["region"], aggregations=[aggregation("sum")]).height == 2

    def test_a_column_of_nulls_sums_to_null_not_zero(self) -> None:
        frame = pl.DataFrame({"amount": [None, None]}, schema={"amount": pl.Float64})
        assert summarised(frame, aggregations=[aggregation("sum")])["out_sum"].to_list() == [None]

    def test_by_written_as_null_is_the_same_as_left_out(self) -> None:
        config = {"aggregations": [aggregation("sum")]}
        assert_frame_equal(summarised(rows(), by=None, **config), summarised(rows(), **config))


class TestNoRows:
    @pytest.mark.parametrize("function", sorted(AGGREGATE_FUNCTIONS))
    def test_no_rows_still_give_exactly_one_row(self, function: str) -> None:
        empty = rows().head(0)
        result = summarised(empty, aggregations=[aggregation(function)])
        assert result.height == 1
        assert result.row(0) == (OVER_NO_ROWS[function],)
        # Each column keeps the type it has when there are rows.
        assert result.schema == summarised(rows(), aggregations=[aggregation(function)]).schema

    def test_given_by_no_rows_give_no_groups(self) -> None:
        assert summarised(rows().head(0), by=["region"], aggregations=[aggregation("count")]).height == 0

    @pytest.mark.parametrize("function", ["sum", "mean", "median", "min"])
    def test_an_exact_column_over_no_rows_is_null_in_its_exact_type(self, function: str) -> None:
        frame = pl.DataFrame({"amount": pl.Series([], dtype=pl.Decimal(38, 2))})
        result = summarised(frame, aggregations=[{"name": "out", "function": function, "value": "[amount]"}])
        assert result["out"].to_list() == [None] and isinstance(result.schema["out"], pl.Decimal)


class TestLimits:
    def test_an_exact_sum_that_fits_is_exact(self) -> None:
        frame = pl.DataFrame({"amount": pl.Series([Decimal("1234.56"), Decimal("0.01")], dtype=pl.Decimal(38, 2))})
        assert summarised(frame, aggregations=[{"name": "total", "function": "sum", "value": "[amount]"}])["total"].to_list() == [
            Decimal("1234.57")
        ]

    def test_an_exact_sum_past_38_digits_stops_the_run_naming_every_row(self) -> None:
        largest = Decimal("9" * 36 + ".99")
        frame = pl.DataFrame({"amount": pl.Series([largest, Decimal("0.01")], dtype=pl.Decimal(38, 2))})
        with pytest.raises(DataError) as caught:
            summarised(frame, aggregations=[{"name": "total", "function": "sum", "value": "[amount]"}])
        message = str(caught.value)
        assert "over every row" in message and "'by' is left out" in message and "38 digits" in message
        assert caught.value.offending_rows == 1 and caught.value.examples == ({"group": "every row"},)

    @pytest.mark.parametrize(("values", "fits"), [([2**31 - 2, 1], True), ([2**31 - 1, 1], False)])
    def test_an_int32_sum_keeps_its_type_or_stops(self, values: list[int], fits: bool) -> None:
        frame = pl.DataFrame({"qty": pl.Series(values, dtype=pl.Int32)})
        config = {"aggregations": [{"name": "total", "function": "sum", "value": "[qty]"}]}
        if fits:
            assert summarised(frame, **config).schema["total"] == pl.Int32
        else:
            with pytest.raises(DataError, match="does not fit in Int32"):
                summarised(frame, **config)


class TestAnEmptyByList:
    @pytest.mark.parametrize("height", [4, 0], ids=["with_rows", "with_no_rows"])
    def test_an_empty_list_is_refused_saying_to_leave_it_out(self, height: int) -> None:
        with pytest.raises(ConfigError) as caught:
            summarised(rows().head(height), by=[], aggregations=[aggregation("count")])
        assert "'by' is an empty list" in str(caught.value) and "leave 'by' out" in str(caught.value)

    def test_the_rule_is_on_the_configuration_alone(self) -> None:
        with pytest.raises(ConfigError, match="leave 'by' out"):
            GroupBy().validate_config({"by": [], "aggregations": [aggregation("count")]})

    def test_a_pipeline_leaving_by_out_loads(self) -> None:
        document = {
            "name": "x",
            "steps": [
                {"id": "a", "tool": "list_to_rows", "config": {"text": "A,B", "column": "code"}},
                {"id": "all", "tool": "group_by", "config": {"aggregations": [{"name": "n", "function": "count"}]}, "inputs": {"rows": "a.rows"}},
                {"id": "save", "tool": "write_csv", "config": {"path": "x.csv"}, "inputs": {"rows": "all.rows"}},
            ],
        }
        assert [step.id for step in load_pipeline(document).steps] == ["a", "all", "save"]


class TestCrossTabIsUnaffected:
    def test_cross_tab_still_requires_by(self) -> None:
        template = CrossTab().config_template()
        assert (template["by"].required, template["by"].non_empty) == (True, True)
        with pytest.raises(ConfigError, match="'by'"):
            run_tool(CrossTab(), Ports({"rows": rows()}), {"names_from": "region", "values_from": "amount", "function": "sum"})
