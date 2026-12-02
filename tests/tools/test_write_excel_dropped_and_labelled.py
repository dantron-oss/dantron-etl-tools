"""write_excel: columns left out where they are empty, and heading cells that show a label.

The rules pinned here, each with its mirror:

- 'drop_empty_columns' leaves a listed column out of a workbook (file_name_from) or a tab
  (sheet_name_from) where it holds nothing on any of that table's rows; it stays in the one where it
  holds a value. Null, empty text and spaces are nothing; one value keeps it. A column not listed stays,
  empty or not. A type rule reaches every column of the type and no other.
- The columns to its right move left, each keeping its own format, width and style: a rule follows
  the column's name, never its place. Rules about a column left out do nothing in that file.
- A formula rule filling a column left out is skipped in that file and written in the others. A
  formula or ref that reads a column left out is refused before any file is written, naming the
  file, the tab and the column; the same formula is written where the column stays.
- A rule naming a column the port lacks, or one that is not written, is refused; so is a rule naming
  both or neither of type and column, or one target twice. A table left with no column is refused.
- 'heading_labels' puts the label in the heading cell; the column keeps its name for formats,
  formulas and refs. A fitted width measures the label. A label starting '=' stays text.
- A label for a column not written, two labels for one column, a label over a blank heading or an
  'across' column, and labels with 'headings: false' are refused. Repeated labels are allowed, but
  not with 'table', where a heading may not repeat, ignoring capitals.
- 'heading_labels_from' reads the labels from a port, split per workbook when it carries the
  file_name_from column and shared when it does not. A port without text 'column' and 'label', or
  with a row missing either, is refused. A label for a column left out is not written.
- A template pivot reads the heading cells, so it sees the labels.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools._workbook_layout import stored_width
from dantron_etl.tools.write_excel import WriteExcel

GRID = pl.DataFrame(
    {
        "partner": ["Partner A", "Partner A", "Partner B"],
        "line": ["Gross", "Fee", "Gross"],
        "2026-Q2": [1200.0, 120.0, None],
        "2026-Q3": [1234.56, 123.46, 800.0],
        "note": ["x", "", "  "],
    }
)


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def rows(path: Path, sheet: str = "Grid") -> list[list[Any]]:
    return [[cell.value for cell in row] for row in openpyxl.load_workbook(path)[sheet].iter_rows()]


def per_partner(tmp_path: Path, **entry: Any) -> dict[str, Any]:
    return {"path": str(tmp_path / "*.xlsx"), "file_name_from": "partner", "sheets": [{"port": "grid", "sheet": "Grid", **entry}]}


class TestEmptyColumnsLeftOut:
    def test_a_column_empty_in_one_workbook_is_left_out_there_and_kept_where_it_has_a_value(self, tmp_path: Path) -> None:
        write({"grid": GRID}, per_partner(tmp_path, drop_empty_columns=[{"column": "2026-Q2"}]))
        assert rows(tmp_path / "Partner A.xlsx")[0] == ["line", "2026-Q2", "2026-Q3", "note"]
        assert rows(tmp_path / "Partner B.xlsx") == [["line", "2026-Q3", "note"], ["Gross", 800, "  "]]

    def test_without_the_setting_every_column_is_written(self, tmp_path: Path) -> None:
        write({"grid": GRID}, per_partner(tmp_path))
        assert rows(tmp_path / "Partner B.xlsx")[0] == ["line", "2026-Q2", "2026-Q3", "note"]

    def test_blank_text_counts_as_empty_and_one_value_keeps_the_column(self, tmp_path: Path) -> None:
        write({"grid": GRID}, per_partner(tmp_path, drop_empty_columns=[{"column": "note"}]))
        assert rows(tmp_path / "Partner B.xlsx")[0] == ["line", "2026-Q2", "2026-Q3"]
        assert rows(tmp_path / "Partner A.xlsx")[0] == ["line", "2026-Q2", "2026-Q3", "note"]

    def test_a_type_rule_reaches_every_column_of_its_type_and_no_other(self, tmp_path: Path) -> None:
        write({"grid": GRID}, per_partner(tmp_path, drop_empty_columns=[{"type": "Float64"}]))
        # 'note' is empty for Partner B too, but it is text, which the rule does not reach.
        assert rows(tmp_path / "Partner B.xlsx")[0] == ["line", "2026-Q3", "note"]

    def test_with_one_tab_per_value_each_tab_is_judged_on_its_own_rows(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "grid", "sheet": "P *", "sheet_name_from": "partner", "drop_empty_columns": [{"type": "Float64"}]}]}
        write({"grid": GRID}, config)
        assert rows(tmp_path / "a.xlsx", "P Partner A")[0] == ["line", "2026-Q2", "2026-Q3", "note"]
        assert rows(tmp_path / "a.xlsx", "P Partner B")[0] == ["line", "2026-Q3", "note"]

    def test_a_table_with_no_rows_loses_every_listed_column(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "grid", "sheet": "Grid", "allow_empty": True, "drop_empty_columns": [{"type": "Float64"}]}]}
        write({"grid": GRID.head(0)}, config)
        assert rows(tmp_path / "a.xlsx") == [["partner", "line", "note"]]

    def test_rules_follow_the_columns_name_so_the_one_that_moves_left_keeps_its_own(self, tmp_path: Path) -> None:
        config = per_partner(
            tmp_path,
            drop_empty_columns=[{"column": "2026-Q2"}],
            formats=[{"column": "2026-Q2", "format": "0.0%"}, {"column": "2026-Q3", "format": "#,##0.00"}],
            widths=[{"column": "2026-Q2", "width": 30}, {"column": "2026-Q3", "width": 12}],
            cell_styles=[{"column": "2026-Q2", "bold": True}],
            wrap=[{"column": "2026-Q2"}],
        )
        write({"grid": GRID}, config)
        sheet = openpyxl.load_workbook(tmp_path / "Partner B.xlsx")["Grid"]
        assert sheet["B1"].value == "2026-Q3"
        assert sheet["B2"].number_format == "#,##0.00"
        assert sheet.column_dimensions["B"].width == stored_width(12)
        assert not sheet["B2"].font.b and not sheet["B2"].alignment.wrap_text
        partner_a = openpyxl.load_workbook(tmp_path / "Partner A.xlsx")["Grid"]
        assert partner_a["B2"].number_format == "0.0%" and partner_a["B2"].font.b
        assert partner_a.column_dimensions["B"].width == stored_width(30)

    def test_a_band_and_a_blank_heading_over_a_column_left_out_are_skipped(self, tmp_path: Path) -> None:
        bands = pl.DataFrame({"column": ["2026-Q2", "2026-Q3"], "band": ["2026", "2026"]})
        config = per_partner(tmp_path, drop_empty_columns=[{"column": "2026-Q2"}], header_band={"port": "bands"}, blank_headings=["2026-Q2"], at="A2")
        write({"grid": GRID, "bands": bands}, config)
        sheet = openpyxl.load_workbook(tmp_path / "Partner B.xlsx")["Grid"]
        assert [sheet["B2"].value, sheet["C2"].value] == ["2026", None]
        assert not list(sheet.merged_cells.ranges), "one banded column left, so nothing to merge"
        assert sheet["B3"].value == "2026-Q3"
        partner_a = openpyxl.load_workbook(tmp_path / "Partner A.xlsx")["Grid"]
        assert [str(merged) for merged in partner_a.merged_cells.ranges] == ["B2:C2"]
        assert partner_a["B3"].value is None, "the blank heading where its column stays"

    def test_a_table_left_with_no_column_is_refused_and_nothing_is_written(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"partner": ["Partner A", "Partner B"], "amount": [1.0, None]})
        message = refusal(DataError, {"grid": frame}, per_partner(tmp_path, drop_empty_columns=[{"column": "amount"}]))
        assert "every column" in message and "Partner B.xlsx" in message
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize(
        ("rules", "error", "words"),
        [
            pytest.param([{"column": "2026-Q9"}], ConfigError, "is not on the port", id="a_column_the_port_lacks"),
            pytest.param([{"column": "is_total"}], ConfigError, "is not written", id="a_column_only_picking_rows"),
            pytest.param([{"column": "line", "type": "String"}], ConfigError, "both", id="both"),
            pytest.param([{}], ConfigError, "neither", id="neither"),
            pytest.param([{"column": "line"}, {"column": "line"}], ConfigError, "two 'drop_empty_columns' rules", id="twice"),
        ],
    )
    def test_a_rule_that_cannot_mean_one_thing_is_refused(self, tmp_path: Path, rules: list[Any], error: type[Exception], words: str) -> None:
        frame = GRID.with_columns(pl.lit(False).alias("is_total"))
        config = per_partner(tmp_path, drop_empty_columns=rules, row_styles=[{"when": "is_total", "bold": True}])
        assert words in refusal(error, {"grid": frame}, config)

    def test_a_rule_about_a_column_the_port_lacks_is_refused_even_with_no_rows(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "grid", "sheet": "Grid", "allow_empty": True, "drop_empty_columns": [{"column": "nope"}]}]}
        assert "not on the port" in refusal(ConfigError, {"grid": GRID.head(0)}, config)


FEES = pl.DataFrame(
    {
        "partner": ["Partner A", "Partner B"],
        "gross": [1000.0, 500.0],
        "rate": [0.1, None],
        "fee": [100.0, None],
    }
)


class TestFormulasOverColumnsLeftOut:
    def test_a_formula_filling_a_column_left_out_is_skipped_there_and_written_where_it_stays(self, tmp_path: Path) -> None:
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "partner",
            "sheets": [{"port": "fees", "sheet": "Fees", "drop_empty_columns": [{"column": "fee"}, {"column": "rate"}], "formulas": [{"column": "fee", "value": "[gross] * [rate]"}]}],
        }
        write({"fees": FEES}, config)
        assert rows(tmp_path / "Partner A.xlsx", "Fees") == [["gross", "rate", "fee"], [1000, 0.1, "=A2*B2"]]
        assert rows(tmp_path / "Partner B.xlsx", "Fees") == [["gross"], [500]]

    def test_one_of_several_columns_left_out_is_taken_off_the_rule_and_the_rest_written(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"partner": ["Partner B"], "q2": [None], "q3": [5.0], "base": [5.0]}, schema_overrides={"q2": pl.Float64})
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "partner",
            "sheets": [{"port": "fees", "sheet": "Fees", "drop_empty_columns": [{"column": "q2"}], "formulas": [{"columns": ["q2", "q3"], "value": "[base]"}]}],
        }
        write({"fees": frame}, config)
        assert rows(tmp_path / "Partner B.xlsx", "Fees") == [["q3", "base"], ["=B2", 5]]

    def test_a_formula_reading_a_column_left_out_is_refused_naming_file_tab_and_column(self, tmp_path: Path) -> None:
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "partner",
            "sheets": [{"port": "fees", "sheet": "Fees", "drop_empty_columns": [{"column": "rate"}], "formulas": [{"column": "gross", "value": "[rate] * 10000"}]}],
        }
        frame = FEES.with_columns(pl.Series("gross", [1000.0, None]))
        message = refusal(DataError, {"fees": frame}, config)
        assert "'Partner B.xlsx'" in message and "tab 'Fees'" in message and "column 'rate'" in message
        assert list(tmp_path.iterdir()) == [], "refused before any file is written, Partner A's included"

    def test_the_same_formula_is_written_where_the_column_it_reads_stays(self, tmp_path: Path) -> None:
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "partner",
            "sheets": [{"port": "fees", "sheet": "Fees", "drop_empty_columns": [{"column": "rate"}], "formulas": [{"column": "gross", "value": "[rate] * 10000"}]}],
        }
        write({"fees": FEES.head(1)}, config)
        assert rows(tmp_path / "Partner A.xlsx", "Fees")[1][0] == "=B2*10000"

    @pytest.mark.parametrize(
        "rule",
        [
            pytest.param({"column": "total", "value": "[r] * 1", "refs": [{"name": "r", "port": "rates", "where": {"name": "fee"}, "column": "rate"}]}, id="a_ref"),
            pytest.param({"column": "total", "sum_from": {"port": "rates", "match": ["name"], "column": "rate"}}, id="sum_from"),
            pytest.param({"column": "total", "lookup": {"port": "rates", "match": ["name"], "column": "rate"}}, id="lookup"),
        ],
    )
    def test_a_formula_reading_another_tables_column_left_out_is_refused(self, tmp_path: Path, rule: dict[str, Any]) -> None:
        if "lookup" in rule:
            rule["lookup"]["match"] = "name"
        rates = pl.DataFrame({"partner": ["Partner A"], "name": ["fee"], "rate": [None]}, schema_overrides={"rate": pl.Float64})
        lines = pl.DataFrame({"partner": ["Partner A"], "name": ["fee"], "total": [0.0]})
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "partner",
            "sheets": [
                {"port": "lines", "sheet": "Lines", "formulas": [rule]},
                {"port": "rates", "sheet": "Rates", "drop_empty_columns": [{"column": "rate"}]},
            ],
        }
        message = refusal(DataError, {"lines": lines, "rates": rates}, config)
        assert "column 'rate' of port 'rates'" in message and "'Partner A.xlsx'" in message

    @pytest.mark.parametrize(
        ("rule", "read"),
        [
            pytest.param({"column": "total", "when": "is_total", "total": "weighted_average", "weight": "rate"}, "column 'rate' of port 'lines'", id="a_weight"),
            pytest.param({"column": "total", "row_total": {"columns": ["rate", "base"]}}, "column 'rate' of port 'lines'", id="a_row_total_of_listed_columns"),
            pytest.param({"column": "total", "row_total": {"port": "rates", "where": {"name": "fee"}, "columns": ["rate"]}}, "column 'rate' of port 'rates'", id="a_row_total_of_another_table"),
            pytest.param({"column": "total", "across": {"port": "rates", "heading_match": "name", "sum": "rate"}}, "column 'rate' of port 'rates'", id="across"),
            pytest.param(
                {"column": "total", "terms": {"port": "terms", "match": "name", "tab": "tab", "sum": "add_up", "criteria": ["kind"]}},
                "column 'rate' of port 'rates'",
                id="the_column_a_term_adds_up",
            ),
            pytest.param(
                {"column": "total", "terms": {"port": "terms", "match": "name", "tab": "tab", "sum": "add_up_base", "criteria": ["kind"]}},
                "column 'kind' of port 'rates'",
                id="the_column_a_term_matches_on",
            ),
        ],
    )
    def test_every_kind_of_formula_reading_a_column_left_out_is_refused(self, tmp_path: Path, rule: dict[str, Any], read: str) -> None:
        rates = pl.DataFrame({"partner": ["Partner A"], "name": ["fee"], "rate": [None], "kind": [None], "base": [1.0]}, schema_overrides={"rate": pl.Float64, "kind": pl.String})
        lines = pl.DataFrame({"partner": ["Partner A"], "name": ["fee"], "rate": [None], "base": [1.0], "total": [1.0], "is_total": [True]}, schema_overrides={"rate": pl.Float64})
        terms = pl.DataFrame({"name": ["fee"], "tab": ["Rates"], "add_up": ["rate"], "add_up_base": ["base"], "kind": ["card"]})
        drop = [{"column": "rate"}, {"column": "kind"}]
        frames = {"lines": lines, "rates": rates}
        if "terms" in rule:
            frames["terms"] = terms
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "partner",
            "sheets": [
                {"port": "lines", "sheet": "Lines", "formulas": [rule], "drop_empty_columns": [{"column": "rate"}]},
                {"port": "rates", "sheet": "Rates", "drop_empty_columns": drop},
            ],
        }
        message = refusal(DataError, frames, config)
        assert read in message and "'Partner A.xlsx'" in message and "drop_empty_columns" in message


class TestHeadingLabels:
    def test_the_heading_cell_shows_the_label_and_every_rule_still_names_the_column(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"gross": [1000.0], "rate": [0.1], "fee": [100.0]})
        config = {
            "path": str(tmp_path / "a.xlsx"),
            "sheets": [
                {
                    "port": "fees",
                    "sheet": "Fees",
                    "heading_labels": [{"column": "gross", "label": "Gross (EUR)"}, {"column": "fee", "label": "=Fee"}],
                    "formats": [{"column": "gross", "format": "#,##0.00"}],
                    "formulas": [{"column": "fee", "value": "[gross] * [rate]"}],
                }
            ],
        }
        write({"fees": frame}, config)
        sheet = openpyxl.load_workbook(tmp_path / "a.xlsx")["Fees"]
        assert [sheet["A1"].value, sheet["B1"].value, sheet["C1"].value] == ["Gross (EUR)", "rate", "=Fee"]
        assert sheet["C1"].data_type == "s", "a label starting '=' stays text"
        assert sheet["A2"].number_format == "#,##0.00" and sheet["C2"].value == "=A2*B2"

    def test_a_fitted_width_measures_the_label_not_the_name(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"g": ["a"]})
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S", "fit_widths": True, "heading_labels": [{"column": "g", "label": "A long heading"}]}]}
        write({"p": frame}, config)
        assert openpyxl.load_workbook(tmp_path / "a.xlsx")["S"].column_dimensions["A"].width == stored_width(len("A long heading") + 2)

    def test_repeated_labels_are_allowed_without_a_table(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"q2_amount": [1.0], "q3_amount": [2.0]})
        labels = [{"column": "q2_amount", "label": "Amount"}, {"column": "q3_amount", "label": "Amount"}]
        write({"p": frame}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S", "heading_labels": labels}]})
        assert rows(tmp_path / "a.xlsx", "S")[0] == ["Amount", "Amount"]

    @pytest.mark.parametrize(
        ("labels", "words"),
        [
            pytest.param([{"column": "q2_amount", "label": "Amount"}, {"column": "q3_amount", "label": "amount"}], "the heading 'amount' twice", id="two_labels_alike"),
            pytest.param([{"column": "q2_amount", "label": "Q3_AMOUNT"}], "the heading 'q3_amount' twice", id="a_label_like_another_name"),
        ],
    )
    def test_with_a_table_a_heading_may_not_repeat(self, tmp_path: Path, labels: list[Any], words: str) -> None:
        frame = pl.DataFrame({"q2_amount": [1.0], "q3_amount": [2.0]})
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S", "table": {}, "heading_labels": labels}]}
        assert words in refusal(ConfigError, {"p": frame}, config)

    def test_a_table_with_distinct_labels_takes_them_as_its_column_names(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"q2_amount": [1.0], "q3_amount": [2.0]})
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S", "table": {}, "heading_labels": [{"column": "q2_amount", "label": "Apr-Jun"}]}]}
        write({"p": frame}, config)
        table = next(iter(openpyxl.load_workbook(tmp_path / "a.xlsx")["S"].tables.values()))
        assert [column.name for column in table.tableColumns] == ["Apr-Jun", "q3_amount"]

    @pytest.mark.parametrize(
        ("entry", "words"),
        [
            pytest.param({"heading_labels": [{"column": "nope", "label": "X"}]}, "not written", id="a_column_the_port_lacks"),
            pytest.param({"heading_labels": [{"column": "is_total", "label": "X"}], "row_styles": [{"when": "is_total", "bold": True}]}, "not written", id="a_column_only_picking_rows"),
            pytest.param({"heading_labels": [{"column": "gross", "label": "X"}, {"column": "gross", "label": "Y"}]}, "two labels for the column 'gross'", id="two_labels_for_one_column"),
            pytest.param({"heading_labels": [{"column": "gross", "label": "X"}], "blank_headings": ["gross"]}, "blank_headings", id="over_a_blank_heading"),
            pytest.param({"heading_labels": [{"column": "gross", "label": "X"}], "headings": False}, "headings: false", id="with_no_heading_row"),
            pytest.param(
                {"heading_labels": [{"column": "gross", "label": "X"}], "formulas": [{"column": "gross", "across": {"port": "src", "heading_match": "period", "sum": "amount"}}]},
                "'across' formula",
                id="over_an_across_column",
            ),
            pytest.param(
                {"heading_labels": [{"column": "gross", "label": "X"}], "formulas": [{"column_type": "Float64", "across": {"port": "src", "heading_match": "period", "sum": "amount"}}]},
                "'across' formula",
                id="over_an_across_column_by_type",
            ),
        ],
    )
    def test_a_label_that_cannot_be_shown_is_refused(self, tmp_path: Path, entry: dict[str, Any], words: str) -> None:
        frame = pl.DataFrame({"gross": [1.0], "is_total": [False]})
        source = pl.DataFrame({"period": ["gross"], "amount": [1.0]})
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S", **entry}, {"port": "src", "sheet": "Src"}]}
        assert words in refusal(ConfigError, {"p": frame, "src": source}, config)

    def test_a_label_on_a_column_no_across_formula_fills_is_allowed_beside_one(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"line": ["Gross"], "gross": [1.0]})
        source = pl.DataFrame({"period": ["gross"], "amount": [1.0]})
        entry = {"port": "p", "sheet": "S", "heading_labels": [{"column": "line", "label": "Line"}], "formulas": [{"column": "gross", "across": {"port": "src", "heading_match": "period", "sum": "amount"}}]}
        write({"p": frame, "src": source}, {"path": str(tmp_path / "a.xlsx"), "sheets": [entry, {"port": "src", "sheet": "Src"}]})
        assert rows(tmp_path / "a.xlsx", "S")[0] == ["Line", "gross"]

    def test_a_block_takes_labels_of_its_own(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S", "blocks": [{"port": "q", "at": "D1", "heading_labels": [{"column": "b", "label": "Bee"}]}]}]}
        write({"p": pl.DataFrame({"b": [1]}), "q": pl.DataFrame({"b": [2]})}, config)
        assert rows(tmp_path / "a.xlsx", "S")[0] == ["b", None, None, "Bee"]


class TestHeadingLabelsFromAPort:
    def test_a_port_carrying_the_file_column_is_split_per_workbook(self, tmp_path: Path) -> None:
        labels = pl.DataFrame({"partner": ["Partner A", "Partner B"], "column": ["line", "line"], "label": ["Line (A)", "Line (B)"]})
        write({"grid": GRID, "labels": labels}, per_partner(tmp_path, heading_labels_from="labels"))
        assert rows(tmp_path / "Partner A.xlsx")[0][0] == "Line (A)"
        assert rows(tmp_path / "Partner B.xlsx")[0][0] == "Line (B)"

    def test_a_port_without_the_file_column_is_shared_by_every_workbook(self, tmp_path: Path) -> None:
        labels = pl.DataFrame({"column": ["line"], "label": ["Line"]})
        write({"grid": GRID, "labels": labels}, per_partner(tmp_path, heading_labels_from="labels"))
        assert rows(tmp_path / "Partner A.xlsx")[0][0] == "Line" and rows(tmp_path / "Partner B.xlsx")[0][0] == "Line"

    def test_a_label_for_a_column_left_out_is_not_written_and_the_others_are(self, tmp_path: Path) -> None:
        labels = pl.DataFrame({"column": ["2026-Q2", "2026-Q3"], "label": ["Apr-Jun", "Jul-Sep"]})
        write({"grid": GRID, "labels": labels}, per_partner(tmp_path, heading_labels_from="labels", drop_empty_columns=[{"type": "Float64"}]))
        assert rows(tmp_path / "Partner B.xlsx")[0] == ["line", "Jul-Sep", "note"]
        assert rows(tmp_path / "Partner A.xlsx")[0] == ["line", "Apr-Jun", "Jul-Sep", "note"]

    @pytest.mark.parametrize(
        ("labels", "error", "words"),
        [
            pytest.param(pl.DataFrame({"column": ["line"]}), ConfigError, "text columns 'column' and 'label'", id="no_label_column"),
            pytest.param(pl.DataFrame({"column": ["line"], "label": [1]}), ConfigError, "text columns 'column' and 'label'", id="a_label_not_text"),
            pytest.param(pl.DataFrame({"column": ["line"], "label": [None]}, schema_overrides={"label": pl.String}), DataError, "no 'column' or no 'label'", id="a_row_missing_its_label"),
            pytest.param(pl.DataFrame({"column": ["nope"], "label": ["X"]}), DataError, "not written", id="a_column_not_written"),
            pytest.param(pl.DataFrame({"column": ["line", "line"], "label": ["X", "Y"]}), DataError, "two labels for the column 'line'", id="two_labels_for_one_column"),
            pytest.param(pl.DataFrame({"column": ["note"], "label": ["X"]}), DataError, "two labels for the column 'note'", id="the_same_column_as_an_inline_label"),
        ],
    )
    def test_a_labels_port_that_cannot_be_shown_is_refused_before_any_file(self, tmp_path: Path, labels: pl.DataFrame, error: type[Exception], words: str) -> None:
        config = per_partner(tmp_path, heading_labels_from="labels", heading_labels=[{"column": "note", "label": "Note"}])
        assert words in refusal(error, {"grid": GRID, "labels": labels}, config)
        assert list(tmp_path.iterdir()) == []

    def test_repeated_labels_from_a_port_are_refused_with_a_table(self, tmp_path: Path) -> None:
        labels = pl.DataFrame({"column": ["2026-Q2", "2026-Q3"], "label": ["Amount", "Amount"]})
        config = per_partner(tmp_path, heading_labels_from="labels", table={})
        assert "'Amount' twice" in refusal(DataError, {"grid": GRID, "labels": labels}, config)


class TestAPivotReadsTheLabels:
    TEMPLATE = Path(__file__).parent.parent / "fixtures" / "pivot_saved_by_excel.xlsx"
    ROWS = pl.DataFrame({"Date": ["2026-04-02"], "Region": ["East"], "Product": ["Widget"], "amount_eur": [10.0]}).with_columns(pl.col("Date").str.to_date())

    def config(self, tmp_path: Path, **entry: Any) -> dict[str, Any]:
        sheet = {"port": "rows", "sheet": "Data", **entry}
        return {"path": str(tmp_path / "out.xlsx"), "template": str(self.TEMPLATE), "overwrite": True, "pivots": {"refresh_on_open": True}, "sheets": [sheet]}

    def test_a_column_labelled_as_the_pivot_field_feeds_it(self, tmp_path: Path) -> None:
        write({"rows": self.ROWS}, self.config(tmp_path, heading_labels=[{"column": "amount_eur", "label": "Amount"}]))
        assert openpyxl.load_workbook(tmp_path / "out.xlsx")["Data"]["D1"].value == "Amount"

    def test_without_the_label_the_pivot_field_is_missing_and_refused(self, tmp_path: Path) -> None:
        assert "'Amount'" in refusal(ConfigError, {"rows": self.ROWS}, self.config(tmp_path))

    def test_a_turned_tab_is_no_table_a_pivot_can_read(self, tmp_path: Path) -> None:
        config = self.config(tmp_path, orientation="columns", heading_labels=[{"column": "amount_eur", "label": "Amount"}])
        assert "writes no table on tab 'Data'" in refusal(ConfigError, {"rows": self.ROWS}, config)
