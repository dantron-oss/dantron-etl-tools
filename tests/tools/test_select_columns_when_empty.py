"""select_columns' 'drop_when_empty': leave out named columns that are empty on every row.

The rules pinned here, each with its mirror:

- A named column empty on every row is left out; one with a single value stays.
- Empty means null, or text that is blank (spaces count as blank); a zero is a value.
- A column not named stays even when empty.
- A table with no rows loses every column named.
- Patterns work as in 'columns'; an entry that matches no kept column is refused, rows or none.
- Leaving out every column stops the run.
"""

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.select_columns import SelectColumns

ROWS = pl.DataFrame(
    {"partner": ["A", "B"], "fee": [None, 0.0], "credit": [None, None], "note_1": [" ", None], "note_2": ["", "late"], "spare": [None, None]},
    schema={"partner": pl.String, "fee": pl.Float64, "credit": pl.Float64, "note_1": pl.String, "note_2": pl.String, "spare": pl.Int64},
)


def kept(frame: pl.DataFrame, **config: object) -> list[str]:
    return run_tool(SelectColumns(), Ports({"rows": frame}), {"columns": ["*"], **config})["rows"].columns


class TestDropWhenEmpty:
    def test_an_empty_column_goes_and_one_with_a_value_stays_even_a_zero(self) -> None:
        assert kept(ROWS, drop_when_empty=["fee", "credit"]) == ["partner", "fee", "note_1", "note_2", "spare"]

    def test_blank_text_is_empty_and_text_with_a_value_is_not(self) -> None:
        assert kept(ROWS, drop_when_empty=["note_*"]) == ["partner", "fee", "credit", "note_2", "spare"]

    def test_a_column_not_named_stays_even_when_empty(self) -> None:
        assert "spare" in kept(ROWS, drop_when_empty=["credit"])

    def test_with_no_rows_every_named_column_goes(self) -> None:
        assert kept(ROWS.head(0), drop_when_empty=["fee", "note_*"]) == ["partner", "credit", "spare"]

    def test_the_rows_are_untouched(self) -> None:
        result = run_tool(SelectColumns(), Ports({"rows": ROWS}), {"columns": ["*"], "drop_when_empty": ["credit"]})["rows"]
        assert result.equals(ROWS.drop("credit"))

    @pytest.mark.parametrize("frame", [ROWS, ROWS.head(0)], ids=["rows", "no_rows"])
    def test_an_entry_that_matches_no_kept_column_is_refused(self, frame: pl.DataFrame) -> None:
        with pytest.raises(ConfigError, match="'drop_when_empty' entry 'region'"):
            kept(frame, drop_when_empty=["region"])
        with pytest.raises(ConfigError, match="'drop_when_empty' entry 'fee'"):
            run_tool(SelectColumns(), Ports({"rows": frame}), {"columns": ["partner"], "drop_when_empty": ["fee"]})

    def test_leaving_out_every_column_stops_the_run(self) -> None:
        with pytest.raises(DataError, match="every column"):
            run_tool(SelectColumns(), Ports({"rows": ROWS}), {"columns": ["credit", "spare"], "drop_when_empty": ["*"]})
