"""cross_tab's 'names_order_from': the new columns sorted by another column's value.

The rules pinned here, each with its mirror:

- The columns follow the order column, as its own type sorts (a date as a date, a number as a
  number); without the setting they are sorted as text.
- The order column is not in the output; the 'by' columns are.
- A label with one order value on many rows is fine; a label with two different order values stops
  the run, naming the label and both values.
- A null order value stops the run; a null in 'values_from' does not.
- Two labels sharing one order value come in text order, whichever arrives first.
- An empty table gives only the 'by' columns, as without the setting; a missing order column is
  refused on an empty table and a full one alike.
- Beside 'names', or naming a 'by', 'names_from' or 'values_from' column, it is refused at load,
  before any frame; on its own it loads.
"""

from datetime import date

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.cross_tab import CrossTab

SALES = pl.DataFrame(
    {
        "code": ["A", "A", "B", "B"],
        "month": ["Mar 2026", "Jan 2026", "Feb 2026", "Mar 2026"],
        "month_start": [date(2026, 3, 1), date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)],
        "amount": [5.0, 10.0, 7.0, 1.5],
    }
)
CONFIG = {"by": ["code"], "names_from": "month", "values_from": "amount", "function": "sum"}


def grid(frame: pl.DataFrame, **config: object) -> pl.DataFrame:
    return run_tool(CrossTab(), Ports({"rows": frame}), {**CONFIG, **config})["rows"]


class TestTheOrder:
    def test_dates_sort_as_dates_and_without_the_setting_as_text(self) -> None:
        assert grid(SALES, names_order_from="month_start").columns == ["code", "Jan 2026", "Feb 2026", "Mar 2026"]
        assert grid(SALES).columns == ["code", "Feb 2026", "Jan 2026", "Mar 2026"]

    def test_numbers_sort_as_numbers_not_as_text(self) -> None:
        frame = pl.DataFrame({"code": ["A", "A"], "month": ["P10", "P9"], "seq": [10, 9], "amount": [1.0, 2.0]})
        assert grid(frame, names_order_from="seq").columns == ["code", "P9", "P10"]
        assert grid(frame).columns == ["code", "P10", "P9"]

    def test_the_cells_are_the_same_as_in_text_order(self) -> None:
        ordered = grid(SALES, names_order_from="month_start")
        assert ordered.to_dict(as_series=False) == {
            "code": ["A", "B"], "Jan 2026": [10.0, None], "Feb 2026": [None, 7.0], "Mar 2026": [5.0, 1.5],
        }
        assert ordered.equals(grid(SALES).select(ordered.columns))

    def test_the_order_column_is_not_in_the_output_and_the_by_columns_are(self) -> None:
        result = grid(SALES, names_order_from="month_start")
        assert "month_start" not in result.columns
        assert result.columns[0] == "code"

    def test_two_labels_with_one_order_value_come_in_text_order_whichever_arrives_first(self) -> None:
        frame = pl.DataFrame({"code": ["A", "A"], "month": ["b", "a"], "seq": [1, 1], "amount": [1.0, 2.0]})
        assert grid(frame, names_order_from="seq").columns == ["code", "a", "b"]
        assert grid(frame.reverse(), names_order_from="seq").columns == ["code", "a", "b"]

    def test_an_empty_table_gives_only_the_by_columns_as_without_the_setting(self) -> None:
        assert grid(SALES.head(0), names_order_from="month_start").columns == grid(SALES.head(0)).columns == ["code"]


class TestRefusedOnTheRows:
    def test_a_label_with_two_order_values_stops_the_run_naming_both(self) -> None:
        clash = SALES.with_columns(
            pl.when(pl.col("code") == "B").then(pl.col("month_start").dt.offset_by("1mo")).otherwise("month_start").alias("month_start")
        )
        with pytest.raises(DataError, match=r"'Mar 2026'.*2026, 3, 1.*2026, 4, 1"):
            grid(clash, names_order_from="month_start")

    def test_a_null_order_value_stops_the_run_naming_the_label(self) -> None:
        missing = SALES.with_columns(pl.when(pl.col("code") == "B").then(None).otherwise("month_start").alias("month_start"))
        with pytest.raises(DataError, match=r"null.*'Feb 2026'"):
            grid(missing, names_order_from="month_start")

    def test_a_null_amount_is_not_an_order_problem(self) -> None:
        blank = SALES.with_columns(pl.lit(None, dtype=pl.Float64).alias("amount"))
        assert grid(blank, names_order_from="month_start").columns == ["code", "Jan 2026", "Feb 2026", "Mar 2026"]


class TestRefusedOnTheSchema:
    @pytest.mark.parametrize("frame", [pytest.param(SALES, id="rows"), pytest.param(SALES.head(0), id="empty")])
    def test_a_missing_order_column_is_refused_with_or_without_rows(self, frame: pl.DataFrame) -> None:
        with pytest.raises(ConfigError, match="names_order_from.*month_begin"):
            grid(frame, names_order_from="month_begin")

    def test_an_order_column_that_does_not_sort_is_refused(self) -> None:
        nested = SALES.with_columns(pl.concat_list("amount").alias("listed"))
        with pytest.raises(ConfigError, match="names_order_from.*'listed'.*List"):
            grid(nested.head(0), names_order_from="listed")


class TestRefusedAtLoad:
    @pytest.mark.parametrize(
        ("extra", "says"),
        [
            pytest.param({"names_order_from": "month_start", "names": ["Jan 2026"]}, "'names' is set", id="with_names"),
            pytest.param({"names_order_from": "region", "by": ["code", "region"]}, "also in 'by'", id="by_column"),
            pytest.param({"names_order_from": "month"}, "'names_from' column", id="names_from"),
            pytest.param({"names_order_from": "amount"}, "'values_from' column", id="values_from"),
        ],
    )
    def test_an_order_that_cannot_work_is_refused_before_any_frame(self, extra: dict, says: str) -> None:
        with pytest.raises(ConfigError, match=says):
            CrossTab().validate_config({**CONFIG, **extra})

    def test_an_order_column_of_its_own_loads(self) -> None:
        CrossTab().validate_config({**CONFIG, "names_order_from": "month_start"})
