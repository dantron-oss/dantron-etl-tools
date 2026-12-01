"""formula's 'places': write a column as an exact Decimal.

The rules pinned here, each with its mirror:

- With 'places' the column is Decimal with those places; without, it keeps the expression's type.
- A typed-in number, a whole number and text digits all convert; a value that does not fit the
  places without rounding stops the run, naming it, and once rounded in the expression it fits.
- An expression that gives no number (a date) is refused from the schema, rows or none.
- 'places' outside 0 to 38 is refused at load.
- The exact column stacks under a Decimal column in union, where the Float64 one is refused.
"""

from datetime import date
from decimal import Decimal

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.formula import Formula
from dantron_etl.tools.union import Union

ROWS = pl.DataFrame({"code": ["A1", "B2"], "rate": [1.005, 2.5], "digits": ["1.50", "-3"], "on": [date(2026, 1, 1), date(2026, 2, 1)]})


def worked_out(frame: pl.DataFrame, value: str, **entry: object) -> pl.Series:
    return run_tool(Formula(), Ports({"rows": frame}), {"columns": [{"name": "out", "value": value, **entry}]})["rows"]["out"]


class TestPlaces:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            pytest.param("0.00", [Decimal("0.00")] * 2, id="typed_float"),
            pytest.param("0", [Decimal("0.00")] * 2, id="whole"),
            pytest.param("[digits]", [Decimal("1.50"), Decimal("-3.00")], id="text_digits"),
            pytest.param("round([rate] * 2, 2)", [Decimal("2.01"), Decimal("5.00")], id="rounded"),
        ],
    )
    def test_the_column_is_exact_with_its_places(self, value: str, expected: list[Decimal]) -> None:
        out = worked_out(ROWS, value, places=2)
        assert (out.dtype, out.to_list()) == (pl.Decimal(38, 2), expected)

    def test_without_places_the_column_keeps_the_expressions_type(self) -> None:
        assert worked_out(ROWS, "0.00").dtype == pl.Float64

    def test_a_value_that_does_not_fit_stops_the_run_and_rounded_it_fits(self) -> None:
        with pytest.raises(DataError, match=r"such as 1\.005"):
            worked_out(ROWS, "[rate]", places=2)
        assert worked_out(ROWS, "round([rate], 2)", places=2).to_list() == [Decimal("1.01"), Decimal("2.50")]

    @pytest.mark.parametrize("frame", [ROWS, ROWS.head(0)], ids=["rows", "no_rows"])
    def test_an_expression_that_gives_no_number_is_refused_rows_or_none(self, frame: pl.DataFrame) -> None:
        with pytest.raises(ConfigError, match="not a number"):
            worked_out(frame, "[on]", places=2)

    @pytest.mark.parametrize("places", [-1, 39, 1.5])
    def test_places_outside_0_to_38_is_refused_at_load(self, places: object) -> None:
        with pytest.raises(ConfigError, match="places"):
            Formula().validate_config({"columns": [{"name": "out", "value": "0", "places": places}]})

    def test_the_exact_column_stacks_under_a_decimal_column_where_a_float_is_refused(self) -> None:
        ledger = pl.DataFrame({"amount": [Decimal("12.50")]}, schema={"amount": pl.Decimal(38, 2)})
        zeros = run_tool(Formula(), Ports({"rows": ROWS.select("code")}), {"columns": [{"name": "amount", "value": "0", "places": 2}]})["rows"]
        stacked = run_tool(Union(), Ports({"top": ledger, "bottom": zeros.select("amount")}), {})
        assert stacked["rows"]["amount"].to_list() == [Decimal("12.50"), Decimal("0.00"), Decimal("0.00")]
        floats = zeros.with_columns(pl.lit(0.0).alias("amount")).select("amount")
        with pytest.raises(ConfigError):
            run_tool(Union(), Ports({"top": ledger, "bottom": floats}), {})
