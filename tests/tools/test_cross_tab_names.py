"""cross_tab's 'names': exactly the listed columns, in the listed order.

The rules pinned here, each with its mirror:

- A listed name with no rows still gets its column, all null; a listed name with rows is filled.
- The columns come in the listed order, not sorted; without 'names' they are sorted.
- A value not listed stops the run, naming it; a value differing only in capitals is not listed.
- An empty table gives every listed column; without 'names' it gives none.
- A name listed twice, or one that is also a 'by' column, is refused at load, before any frame.
"""

from decimal import Decimal

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.cross_tab import CrossTab

QUARTER = ["2026-01", "2026-02", "2026-03"]
SALES = pl.DataFrame({"code": ["A", "B", "A"], "month": ["2026-03", "2026-01", "2026-01"], "amount": [1.5, 2.0, 4.0]})


def grid(frame: pl.DataFrame, **config: object) -> pl.DataFrame:
    settings = {"by": ["code"], "names_from": "month", "values_from": "amount", "function": "sum", **config}
    return run_tool(CrossTab(), Ports({"rows": frame}), settings)["rows"]


class TestTheListedColumns:
    def test_a_month_with_no_rows_still_gets_its_column_all_null(self) -> None:
        assert grid(SALES, names=QUARTER).to_dict(as_series=False) == {
            "code": ["A", "B"], "2026-01": [4.0, 2.0], "2026-02": [None, None], "2026-03": [1.5, None],
        }

    def test_the_columns_come_in_the_listed_order_and_without_names_sorted(self) -> None:
        assert grid(SALES, names=["2026-03", "2026-01"]).columns == ["code", "2026-03", "2026-01"]
        assert grid(SALES).columns == ["code", "2026-01", "2026-03"]

    def test_an_empty_table_gives_every_listed_column_and_without_names_none(self) -> None:
        assert grid(SALES.head(0), names=QUARTER).schema == pl.Schema({"code": pl.String, **dict.fromkeys(QUARTER, pl.Float64)})
        assert grid(SALES.head(0)).columns == ["code"]

    @pytest.mark.parametrize(
        ("dtype", "values"),
        [pytest.param(pl.Int32, [1, 2, 4], id="narrow"), pytest.param(pl.Decimal(10, 2), [Decimal("1.50"), Decimal("2.00"), Decimal("4.00")], id="exact")],
    )
    def test_a_column_with_no_rows_keeps_the_type_of_the_others(self, dtype: pl.DataType, values: list) -> None:
        typed = SALES.with_columns(pl.Series("amount", values, dtype=dtype))
        result = grid(typed, names=QUARTER)
        assert result.schema["2026-02"] == result.schema["2026-01"] == grid(typed).schema["2026-01"]
        assert result["2026-02"].to_list() == [None, None]


class TestRefusals:
    def test_a_value_not_listed_stops_the_run_naming_it(self) -> None:
        with pytest.raises(DataError, match="'2026-03'"):
            grid(SALES, names=["2026-01", "2026-02"])

    def test_a_value_differing_only_in_capitals_is_not_listed(self) -> None:
        with pytest.raises(DataError, match="'q1'"):
            grid(SALES.with_columns(pl.lit("q1").alias("month")), names=["Q1"])

    @pytest.mark.parametrize(
        ("names", "says"),
        [pytest.param(["2026-01", "2026-01"], "twice", id="twice"), pytest.param(["code"], "'by' column", id="by_column")],
    )
    def test_a_list_that_cannot_work_is_refused_before_any_frame(self, names: list[str], says: str) -> None:
        config = {"by": ["code"], "names_from": "month", "values_from": "amount", "function": "sum", "names": names}
        with pytest.raises(ConfigError, match=says):
            CrossTab().validate_config(config)
