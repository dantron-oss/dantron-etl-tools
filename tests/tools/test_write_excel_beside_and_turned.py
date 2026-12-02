"""write_excel: blocks beside the table before them, blocks left out when empty, turned tables, and
the small layout options (fitted width floor, notes width, row heights, the band's own style).

The rules pinned here, each with its mirror:

- 'columns_after_previous: N' puts a block's headings in the previous table's heading row, N blank
  columns right of its last column, so a wider table in one workbook pushes the block right there.
  0 is allowed. A block takes exactly one of 'at', 'gap_after_previous', 'columns_after_previous';
  'column' goes only with 'gap_after_previous'. Title rows and a band sit above the headings and
  must fit above that row. After paragraphs or fields there is no heading row: refused.
- 'omit_when_empty' on a block leaves it out, title rows and all, where its port has no rows, and
  the next block is placed from the last table written, down or across. Where it has rows it is
  written as before. With 'allow_empty' too it is refused. A formula naming it where it is left out
  is refused naming the file; where it is written the formula is written.
- 'orientation: columns' writes the names down the first column and each row in the next column,
  formats following the field. 'header'/'header_styles' style the names, 'body'/'cell_styles' the
  values. Settings about rows under headings are refused with it; without it they are accepted.
  A turned table's size counts in placing the next block and in overlaps; too many rows for the
  tab's columns is refused, one fewer is written. A formula naming a turned table is refused.
- 'fit_min_width' lifts a narrow fitted column and leaves a wide one; it needs 'fit_widths' and
  may not pass the cap. 'notes_width' sets the notes column and the paragraph heights; it is
  refused on a table. A text style's 'row_height' lifts every row written in it, and no other row.
  'header: {height}' lifts the heading row, not the data rows. A band's own 'style' replaces the
  heading look on the band row; 'fill_unbanded' carries it over the columns with no band, and
  needs a 'style'.
"""

from datetime import date
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import SCRATCH_TOKEN, ConfigError, DataError, Ports, run_tool
from dantron_etl.tools._workbook_examples import empty_quarters_left_out_example, side_by_side_example, turned_table_example
from dantron_etl.tools._workbook_layout import stored_width
from dantron_etl.tools.write_excel import WriteExcel


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def sheet_of(path: Path, name: str = "S") -> Any:
    return openpyxl.load_workbook(path)[name]


def grid(sheet: Any, cells: str) -> list[list[Any]]:
    return [[cell.value for cell in row] for row in sheet[cells]]


def one_tab(tmp_path: Path, **entry: Any) -> dict[str, Any]:
    return {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S", **entry}]}


GRID = pl.DataFrame({"partner": ["Partner A", "Partner B"], "line": ["Gross", "Gross"], "q2": [1.0, 2.0], "q3": [None, 3.0]})
FEES = pl.DataFrame({"partner": ["Partner A", "Partner B"], "fee": ["Card", "Card"], "rate": [0.1, 0.2]})


class TestColumnsAfterPrevious:
    def test_the_block_shares_the_heading_row_and_follows_each_workbooks_width(self, tmp_path: Path) -> None:
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "partner",
            "sheets": [{"port": "grid", "sheet": "S", "at": "A3", "drop_empty_columns": [{"type": "Float64"}], "blocks": [{"port": "fees", "columns_after_previous": 2}]}],
        }
        write({"grid": GRID, "fees": FEES}, config)
        # Partner A's grid is A:B, so its fees start in E; Partner B's is A:C, so in F.
        assert grid(sheet_of(tmp_path / "Partner A.xlsx"), "A3:F4") == [["line", "q2", None, None, "fee", "rate"], ["Gross", 1, None, None, "Card", 0.1]]
        assert grid(sheet_of(tmp_path / "Partner B.xlsx"), "F3:G4") == [["fee", "rate"], ["Card", 0.2]]
        assert sheet_of(tmp_path / "Partner B.xlsx")["E3"].value is None

    def test_none_blank_puts_it_right_against_the_table(self, tmp_path: Path) -> None:
        write({"p": pl.DataFrame({"a": [1]}), "q": pl.DataFrame({"b": [2]})}, one_tab(tmp_path, blocks=[{"port": "q", "columns_after_previous": 0}]))
        assert grid(sheet_of(tmp_path / "a.xlsx"), "A1:B2") == [["a", "b"], [1, 2]]

    def test_title_rows_and_a_band_go_above_the_shared_heading_row(self, tmp_path: Path) -> None:
        bands = pl.DataFrame({"column": ["b"], "band": ["2026"]})
        block = {"port": "q", "columns_after_previous": 1, "title": [{"text": "Fees", "style": "h2"}], "header_band": {"port": "bands"}}
        write({"p": pl.DataFrame({"a": [1]}), "q": pl.DataFrame({"b": [2]}), "bands": bands}, one_tab(tmp_path, at="A3", blocks=[block]))
        assert grid(sheet_of(tmp_path / "a.xlsx"), "C1:C4") == [["Fees"], ["2026"], ["b"], [2]]

    def test_title_rows_that_would_go_above_row_one_are_refused(self, tmp_path: Path) -> None:
        block = {"port": "q", "columns_after_previous": 1, "title": [{"text": "Fees"}, {"text": "note"}]}
        message = refusal(ConfigError, {"p": pl.DataFrame({"a": [1]}), "q": pl.DataFrame({"b": [2]})}, one_tab(tmp_path, at="A2", blocks=[block]))
        assert "above row 1" in message
        assert not (tmp_path / "a.xlsx").exists()

    def test_a_block_title_beside_the_tabs_own_title_row_is_written(self, tmp_path: Path) -> None:
        # The tab's title takes only A1, so the block's title in C1 sits beside it.
        block = {"port": "q", "columns_after_previous": 1, "title": [{"text": "Fees"}]}
        config = one_tab(tmp_path, title=[{"text": "Statement"}], blocks=[block])
        write({"p": pl.DataFrame({"a": [1]}), "q": pl.DataFrame({"b": [2]})}, config)
        assert grid(sheet_of(tmp_path / "a.xlsx"), "A1:C3") == [["Statement", None, "Fees"], ["a", None, "b"], [1, None, 2]]

    @pytest.mark.parametrize(
        ("block", "words"),
        [
            pytest.param({"columns_after_previous": 1, "at": "D1"}, "both of 'at' and 'columns_after_previous'", id="with_at"),
            pytest.param({"columns_after_previous": 1, "gap_after_previous": 1}, "both of 'gap_after_previous' and 'columns_after_previous'", id="with_a_gap"),
            pytest.param({"columns_after_previous": 1, "gap_after_previous": 1, "at": "D1"}, "all of", id="all_three"),
            pytest.param({"columns_after_previous": 1, "column": "D"}, "'column' with 'columns_after_previous'", id="with_column"),
            pytest.param({"columns_after_previous": -1}, "0 to 16,383", id="negative"),
        ],
    )
    def test_a_block_placed_more_than_one_way_is_refused(self, tmp_path: Path, block: dict[str, Any], words: str) -> None:
        config = one_tab(tmp_path, blocks=[{"port": "q", **block}])
        assert words in refusal(ConfigError, {"p": pl.DataFrame({"a": [1]}), "q": pl.DataFrame({"b": [2]})}, config)

    @pytest.mark.parametrize(
        ("entry", "frame"),
        [
            pytest.param({"kind": "notes"}, pl.DataFrame({"text": ["Hello"]}), id="after_paragraphs"),
            pytest.param({"kind": "fields"}, pl.DataFrame({"label": ["Rate"], "number": [0.1]}), id="after_fields"),
        ],
    )
    def test_after_paragraphs_or_fields_there_is_no_heading_row_to_share(self, tmp_path: Path, entry: dict[str, Any], frame: pl.DataFrame) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S", **entry, "blocks": [{"port": "q", "columns_after_previous": 1}]}]}
        message = refusal(ConfigError, {"p": frame, "q": pl.DataFrame({"b": [2]})}, config)
        assert "no heading row" in message and f"after the tab's {entry['kind']}" in message, "refused from the settings alone"

    def test_after_paragraphs_with_the_block_between_left_out_there_is_no_heading_row_either(self, tmp_path: Path) -> None:
        blocks = [{"port": "q", "gap_after_previous": 1, "omit_when_empty": True}, {"port": "r", "columns_after_previous": 1}]
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S", "kind": "notes", "blocks": blocks}]}
        frames = {"p": pl.DataFrame({"text": ["Hello"]}), "q": pl.DataFrame({"b": [2]}).head(0), "r": pl.DataFrame({"c": [3]})}
        assert "follows the tab's paragraphs" in refusal(ConfigError, frames, config)
        assert not (tmp_path / "a.xlsx").exists()


class TestABlockLeftOutWhenEmpty:
    def frames(self, adjustments: pl.DataFrame) -> dict[str, pl.DataFrame]:
        return {"p": pl.DataFrame({"a": [1, 2]}), "adj": adjustments, "tot": pl.DataFrame({"a": [3]})}

    ADJ = pl.DataFrame({"a": [9]})

    def config(self, tmp_path: Path, **adj: Any) -> dict[str, Any]:
        blocks = [
            {"port": "adj", "gap_after_previous": 1, "title": [{"text": "Adjustments"}], **adj},
            {"port": "tot", "gap_after_previous": 1},
        ]
        return one_tab(tmp_path, blocks=blocks)

    def test_an_empty_block_is_left_out_with_its_title_and_the_next_stacks_under_the_last_written(self, tmp_path: Path) -> None:
        write(self.frames(self.ADJ.head(0)), self.config(tmp_path, omit_when_empty=True))
        assert grid(sheet_of(tmp_path / "a.xlsx"), "A1:A6") == [["a"], [1], [2], [None], ["a"], [3]]

    def test_a_block_with_rows_is_written_as_before(self, tmp_path: Path) -> None:
        write(self.frames(self.ADJ), self.config(tmp_path, omit_when_empty=True))
        assert grid(sheet_of(tmp_path / "a.xlsx"), "A4:A9") == [[None], ["Adjustments"], ["a"], [9], [None], ["a"]]

    def test_without_it_an_empty_block_is_refused(self, tmp_path: Path) -> None:
        assert "allow_empty: true on that block" in refusal(DataError, self.frames(self.ADJ.head(0)), self.config(tmp_path))

    def test_with_allow_empty_too_it_is_refused(self, tmp_path: Path) -> None:
        assert "both 'omit_when_empty' and 'allow_empty'" in refusal(ConfigError, self.frames(self.ADJ), self.config(tmp_path, omit_when_empty=True, allow_empty=True))

    def test_a_block_beside_one_left_out_goes_beside_the_last_table_written(self, tmp_path: Path) -> None:
        blocks = [{"port": "adj", "columns_after_previous": 1, "omit_when_empty": True}, {"port": "tot", "columns_after_previous": 1}]
        write(self.frames(self.ADJ.head(0)), one_tab(tmp_path, blocks=blocks))
        assert grid(sheet_of(tmp_path / "a.xlsx"), "A1:C1") == [["a", None, "a"]]

    def test_a_left_out_blocks_table_name_is_not_made(self, tmp_path: Path) -> None:
        blocks = [{"port": "adj", "gap_after_previous": 1, "omit_when_empty": True, "table": {"name": "Adj"}}, {"port": "tot", "at": "D1", "table": {"name": "Tot"}}]
        write(self.frames(self.ADJ.head(0)), one_tab(tmp_path, blocks=blocks))
        assert list(sheet_of(tmp_path / "a.xlsx").tables) == ["Tot"]

    def test_a_left_out_blocks_table_name_cannot_clash_and_a_written_ones_can(self, tmp_path: Path) -> None:
        blocks = [{"port": "adj", "gap_after_previous": 1, "omit_when_empty": True, "table": {"name": "Tot"}}, {"port": "tot", "at": "D1", "table": {"name": "Tot"}}]
        write(self.frames(self.ADJ.head(0)), one_tab(tmp_path, blocks=blocks))
        assert "two tables named 'Tot'" in refusal(DataError, self.frames(self.ADJ), {**one_tab(tmp_path, blocks=blocks), "path": str(tmp_path / "b.xlsx")})

    def test_a_formula_naming_it_where_it_is_left_out_is_refused_naming_the_file(self, tmp_path: Path) -> None:
        lines = pl.DataFrame({"partner": ["Partner A", "Partner B"], "count": [0, 1]})
        adj = pl.DataFrame({"partner": ["Partner B"], "a": [9]})
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "partner",
            "sheets": [{"port": "lines", "sheet": "S", "formulas": [{"column": "count", "count": {"port": "adj"}}], "blocks": [{"port": "adj", "gap_after_previous": 1, "omit_when_empty": True}]}],
        }
        message = refusal(DataError, {"lines": lines, "adj": adj}, config)
        assert "'Partner A.xlsx'" in message and "port 'adj'" in message
        assert list(tmp_path.iterdir()) == []

    def test_the_same_formula_is_written_where_the_block_has_rows(self, tmp_path: Path) -> None:
        lines = pl.DataFrame({"partner": ["Partner B"], "count": [1]})
        adj = pl.DataFrame({"partner": ["Partner B"], "a": [9]})
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "partner",
            "sheets": [{"port": "lines", "sheet": "S", "formulas": [{"column": "count", "count": {"port": "adj"}}], "blocks": [{"port": "adj", "gap_after_previous": 1, "omit_when_empty": True}]}],
        }
        write({"lines": lines, "adj": adj}, config)
        assert sheet_of(tmp_path / "Partner B.xlsx")["A2"].value == "=ROWS('S'!$A$5:$A$5)"


PAYMENTS = pl.DataFrame({"date": [date(2026, 1, 31), date(2026, 2, 28)], "quarter": ["2026-Q1", "2026-Q1"], "amount": [1234.56, 99.0]})


class TestTurnedTables:
    def test_names_go_down_and_each_row_takes_the_next_column_in_its_fields_format(self, tmp_path: Path) -> None:
        config = one_tab(tmp_path, at="B2", orientation="columns", formats=[{"type": "Float64", "format": "#,##0.00"}])
        write({"p": PAYMENTS}, config)
        sheet = sheet_of(tmp_path / "a.xlsx")
        assert grid(sheet, "B2:D4") == [
            ["date", sheet["C2"].value, sheet["D2"].value],
            ["quarter", "2026-Q1", "2026-Q1"],
            ["amount", 1234.56, 99],
        ]
        assert sheet["C2"].value.date() == date(2026, 1, 31) and sheet["C2"].number_format == "yyyy-mm-dd"
        assert sheet["C4"].number_format == "#,##0.00" and sheet["D4"].number_format == "#,##0.00"
        assert sheet["C3"].number_format == "General" and sheet["B4"].number_format == "General"
        assert sheet["A2"].value is None and sheet["B1"].value is None and sheet["E2"].value is None

    def test_header_styles_the_names_and_body_and_cell_styles_the_values(self, tmp_path: Path) -> None:
        config = one_tab(
            tmp_path,
            orientation="columns",
            header={"bold": True},
            header_styles=[{"column": "amount", "fill": "#FFFF00"}],
            body={"italic": True},
            cell_styles=[{"column": "amount", "font_colour": "#9C0006"}],
            heading_labels=[{"column": "amount", "label": "Amount paid"}],
        )
        write({"p": PAYMENTS}, config)
        sheet = sheet_of(tmp_path / "a.xlsx")
        assert sheet["A1"].font.b and sheet["A3"].font.b and not sheet["B1"].font.b
        assert sheet["A3"].value == "Amount paid" and sheet["A3"].fill.fgColor.rgb == "FFFFFF00"
        assert sheet["A2"].fill.fill_type is None
        assert sheet["B1"].font.i and sheet["C3"].font.i and not sheet["A1"].font.i
        assert sheet["C3"].font.color.rgb == "FF9C0006" and sheet["C2"].font.color.rgb != "FF9C0006"

    def test_no_rows_writes_the_names_alone(self, tmp_path: Path) -> None:
        write({"p": PAYMENTS.head(0)}, one_tab(tmp_path, orientation="columns", allow_empty=True))
        assert grid(sheet_of(tmp_path / "a.xlsx"), "A1:B3") == [["date", None], ["quarter", None], ["amount", None]]

    def test_the_rows_way_is_the_default(self, tmp_path: Path) -> None:
        write({"p": PAYMENTS}, one_tab(tmp_path, orientation="rows"))
        assert grid(sheet_of(tmp_path / "a.xlsx"), "A1:C1") == [["date", "quarter", "amount"]]

    @pytest.mark.parametrize(
        "setting",
        [
            pytest.param({"table": {}}, id="table"),
            pytest.param({"autofilter": True}, id="autofilter"),
            pytest.param({"formulas": [{"column": "amount", "value": "[amount_again] * 1"}]}, id="formulas"),
            pytest.param({"header_band": {"port": "bands"}}, id="header_band"),
            pytest.param({"blank_headings": ["amount"]}, id="blank_headings"),
            pytest.param({"row_styles": [{"when": "is_total", "bold": True}]}, id="row_styles"),
            pytest.param({"wrap": [{"column": "quarter"}]}, id="wrap"),
            pytest.param({"widths": [{"column": "quarter", "width": 10}]}, id="widths"),
            pytest.param({"fit_widths": True}, id="fit_widths"),
            pytest.param({"drop_empty_columns": [{"column": "amount"}]}, id="drop_empty_columns"),
            pytest.param({"headings": False}, id="headings_false"),
            pytest.param({"header": {"height": 30}}, id="header_height"),
            pytest.param({"formats": [{"column": "amount", "format": "0", "when": "is_total"}]}, id="a_format_with_when"),
            pytest.param({"cell_styles": [{"column": "amount", "bold": True, "when": "is_total"}]}, id="a_cell_style_with_when"),
        ],
    )
    def test_a_setting_about_rows_under_headings_is_refused_and_accepted_without_turning(self, tmp_path: Path, setting: dict[str, Any]) -> None:
        frames = {"p": PAYMENTS.with_columns(pl.lit(False).alias("is_total"), pl.col("amount").alias("amount_again"))}
        if "header_band" in setting:
            frames["bands"] = pl.DataFrame({"column": ["amount"], "band": ["2026"]})
        assert "orientation: columns" in refusal(ConfigError, frames, one_tab(tmp_path, orientation="columns", **setting))
        write(frames, one_tab(tmp_path, **setting))

    def test_a_block_after_a_turned_table_starts_under_its_last_name(self, tmp_path: Path) -> None:
        config = one_tab(tmp_path, orientation="columns", blocks=[{"port": "q", "gap_after_previous": 1}, {"port": "r", "columns_after_previous": 1}])
        write({"p": PAYMENTS, "q": pl.DataFrame({"b": [1]}), "r": pl.DataFrame({"c": [2]})}, config)
        sheet = sheet_of(tmp_path / "a.xlsx")
        assert grid(sheet, "A4:C6") == [[None, None, None], ["b", None, "c"], [1, None, 2]]

    def test_a_block_beside_a_turned_table_starts_past_its_last_row_column(self, tmp_path: Path) -> None:
        # Four payments: names in A, payments in B to E, so one blank column F and the block in G.
        payments = pl.concat([PAYMENTS, PAYMENTS])
        config = one_tab(tmp_path, orientation="columns", blocks=[{"port": "q", "columns_after_previous": 1}])
        write({"p": payments, "q": pl.DataFrame({"b": [1]})}, config)
        sheet = sheet_of(tmp_path / "a.xlsx")
        assert sheet["E2"].value == "2026-Q1" and grid(sheet, "F1:G2") == [[None, "b"], [None, 1]]

    def test_its_whole_size_counts_in_overlaps(self, tmp_path: Path) -> None:
        config = one_tab(tmp_path, orientation="columns", blocks=[{"port": "q", "at": "C3"}])
        assert "same cells" in refusal(DataError, {"p": PAYMENTS, "q": pl.DataFrame({"b": [1]})}, config)
        write({"p": PAYMENTS, "q": pl.DataFrame({"b": [1]})}, one_tab(tmp_path, orientation="columns", blocks=[{"port": "q", "at": "D3"}]))

    def test_more_rows_than_the_tab_has_columns_is_refused_and_one_fewer_is_written(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"n": [1, 2, 3, 4]})
        assert "16,384 columns" in refusal(DataError, {"p": frame}, one_tab(tmp_path, orientation="columns", at="XFA1"))
        write({"p": frame.head(3)}, one_tab(tmp_path, orientation="columns", at="XFA1"))
        assert sheet_of(tmp_path / "a.xlsx")["XFD1"].value == 3

    def test_a_formula_naming_a_turned_table_is_refused(self, tmp_path: Path) -> None:
        config = {
            "path": str(tmp_path / "a.xlsx"),
            "sheets": [
                {"port": "lines", "sheet": "Lines", "formulas": [{"column": "n", "count": {"port": "p"}}]},
                {"port": "p", "sheet": "S", "orientation": "columns"},
            ],
        }
        assert "written turned" in refusal(ConfigError, {"lines": pl.DataFrame({"n": [2]}), "p": PAYMENTS}, config)


class TestSmallOptions:
    def test_fit_min_width_lifts_a_narrow_column_and_leaves_a_wide_one(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"a": ["x"], "b": ["a fairly long value here"]})
        write({"p": frame}, one_tab(tmp_path, fit_widths=True, fit_min_width=10))
        sheet = sheet_of(tmp_path / "a.xlsx")
        assert sheet.column_dimensions["A"].width == stored_width(10)
        assert sheet.column_dimensions["B"].width == stored_width(len("a fairly long value here") + 2)

    @pytest.mark.parametrize(
        ("entry", "words"),
        [
            pytest.param({"fit_min_width": 10}, "without 'fit_widths: true'", id="without_fit_widths"),
            pytest.param({"fit_widths": True, "fit_min_width": 61}, "no more than the widest", id="past_the_default_cap"),
            pytest.param({"fit_widths": True, "fit_max_width": 20, "fit_min_width": 21}, "no more than the widest", id="past_fit_max_width"),
            pytest.param({"fit_widths": True, "fit_min_width": 0}, "more than 0", id="zero"),
        ],
    )
    def test_a_floor_that_cannot_hold_is_refused(self, tmp_path: Path, entry: dict[str, Any], words: str) -> None:
        assert words in refusal(ConfigError, {"p": pl.DataFrame({"a": ["x"]})}, one_tab(tmp_path, **entry))

    def test_notes_width_sets_the_column_and_the_paragraph_heights(self, tmp_path: Path) -> None:
        text = "word " * 30
        notes = pl.DataFrame({"text": [text]})
        write({"p": notes}, one_tab(tmp_path, kind="notes", notes_width=50))
        sheet = sheet_of(tmp_path / "a.xlsx")
        assert sheet.column_dimensions["A"].width == stored_width(50)
        assert sheet.row_dimensions[1].height == 3 * 15, "150 characters wrap onto 3 lines of 50"
        write({"p": notes}, {**one_tab(tmp_path, kind="notes"), "path": str(tmp_path / "b.xlsx")})
        default = sheet_of(tmp_path / "b.xlsx")
        assert default.column_dimensions["A"].width == stored_width(100) and default.row_dimensions[1].height == round(2 * 15, 2)

    @pytest.mark.parametrize(
        ("entry", "words"),
        [
            pytest.param({"notes_width": 50}, "not a notes tab", id="on_a_table"),
            pytest.param({"kind": "notes", "notes_width": 300}, "at most 255", id="too_wide"),
            pytest.param({"kind": "fields", "notes_width": 50}, "'notes_width'", id="on_a_fields_list"),
        ],
    )
    def test_notes_width_is_refused_where_it_cannot_hold(self, tmp_path: Path, entry: dict[str, Any], words: str) -> None:
        frame = pl.DataFrame({"text": ["x"]}) if entry.get("kind") == "notes" else pl.DataFrame({"label": ["x"], "text": ["y"]})
        assert words in refusal(ConfigError, {"p": frame}, one_tab(tmp_path, **entry))

    def test_a_text_styles_row_height_lifts_every_row_written_in_it_and_no_other(self, tmp_path: Path) -> None:
        config = {
            "path": str(tmp_path / "a.xlsx"),
            "text_styles": {"h1": {"row_height": 28}, "label": {"row_height": 20}},
            "sheets": [
                {"port": "p", "sheet": "S", "title": [{"text": "Title", "style": "h1"}, {"text": "Note", "style": "note"}], "cells": [{"at": "D5", "text": "Big", "style": "h1"}]},
                {"port": "notes", "sheet": "N", "kind": "notes"},
                {"port": "fields", "sheet": "F", "kind": "fields", "label_style": "label"},
            ],
        }
        frames = {"p": pl.DataFrame({"a": [1]}), "notes": pl.DataFrame({"text": ["Heading", "short"], "style": ["h1", None]}), "fields": pl.DataFrame({"label": ["Rate"], "number": [0.1]})}
        write(frames, config)
        book = openpyxl.load_workbook(tmp_path / "a.xlsx")
        assert book["S"].row_dimensions[1].height == 28 and book["S"].row_dimensions[5].height == 28
        assert book["S"].row_dimensions[2].height is None and book["S"].row_dimensions[3].height is None
        assert book["N"].row_dimensions[1].height == 28 and book["N"].row_dimensions[2].height is None
        assert book["F"].row_dimensions[1].height == 20

    def test_a_paragraph_taller_than_its_styles_row_height_keeps_its_own(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "text_styles": {"body": {"row_height": 16}}, "sheets": [{"port": "p", "sheet": "S", "kind": "notes"}]}
        write({"p": pl.DataFrame({"text": ["word " * 30]})}, config)
        assert sheet_of(tmp_path / "a.xlsx").row_dimensions[1].height == 30

    def test_header_height_lifts_the_heading_row_only(self, tmp_path: Path) -> None:
        write({"p": pl.DataFrame({"a": [1]})}, one_tab(tmp_path, at="A3", header={"height": 30}))
        sheet = sheet_of(tmp_path / "a.xlsx")
        assert sheet.row_dimensions[3].height == 30 and sheet.row_dimensions[4].height is None and not sheet["A3"].font.b

    @pytest.mark.parametrize(
        ("config_part", "words"),
        [
            pytest.param({"sheets": [{"port": "p", "sheet": "S", "header": {"height": 0}}]}, "more than 0", id="a_header_height_of_0"),
            pytest.param({"sheets": [{"port": "p", "sheet": "S", "header": {"height": 410}}]}, "at most 409", id="a_header_height_too_tall"),
            pytest.param({"text_styles": {"h1": {"row_height": -1}}}, "more than 0", id="a_style_row_height_below_0"),
        ],
    )
    def test_a_height_a_spreadsheet_refuses_is_refused(self, tmp_path: Path, config_part: dict[str, Any], words: str) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S"}], **config_part}
        assert words in refusal(ConfigError, {"p": pl.DataFrame({"a": [1]})}, config)

    BANDS = pl.DataFrame({"column": ["b", "c"], "band": ["2026", "2026"]})
    ROWS = pl.DataFrame({"a": ["x"], "b": [1.0], "c": [2.0]})

    def test_a_bands_own_style_replaces_the_heading_look_and_fill_unbanded_carries_it(self, tmp_path: Path) -> None:
        band = {"port": "bands", "style": {"fill": "#1F4E79", "font_colour": "#FFFFFF"}, "fill_unbanded": True}
        write({"p": self.ROWS, "bands": self.BANDS}, one_tab(tmp_path, header={"bold": True}, header_band=band))
        sheet = sheet_of(tmp_path / "a.xlsx")
        assert sheet["B1"].value == "2026" and sheet["B1"].fill.fgColor.rgb == "FF1F4E79" and not sheet["B1"].font.b
        assert sheet["A1"].value is None and sheet["A1"].fill.fgColor.rgb == "FF1F4E79"
        assert sheet["D1"].fill.fill_type is None, "only over the table's own columns"
        assert sheet["A2"].font.b and sheet["A2"].fill.fill_type is None

    def test_without_fill_unbanded_the_cells_with_no_band_are_left_alone(self, tmp_path: Path) -> None:
        band = {"port": "bands", "style": {"fill": "#1F4E79"}}
        write({"p": self.ROWS, "bands": self.BANDS}, one_tab(tmp_path, header_band=band))
        sheet = sheet_of(tmp_path / "a.xlsx")
        assert sheet["B1"].fill.fgColor.rgb == "FF1F4E79" and sheet["A1"].fill.fill_type is None

    def test_without_a_style_the_band_looks_like_the_headings(self, tmp_path: Path) -> None:
        write({"p": self.ROWS, "bands": self.BANDS}, one_tab(tmp_path, header={"bold": True}, header_band={"port": "bands"}))
        sheet = sheet_of(tmp_path / "a.xlsx")
        assert sheet["B1"].font.b and sheet["B1"].alignment.horizontal == "center"

    @pytest.mark.parametrize(
        ("band", "words"),
        [
            pytest.param({"port": "bands", "fill_unbanded": True}, "without a 'style'", id="fill_unbanded_with_no_style"),
            pytest.param({"port": "bands", "style": {"fill": "blue"}}, "six hexadecimal digits", id="a_bad_colour"),
            pytest.param({"port": "bands", "style": {}}, "styles nothing", id="an_empty_style"),
        ],
    )
    def test_a_band_style_that_cannot_hold_is_refused(self, tmp_path: Path, band: dict[str, Any], words: str) -> None:
        assert words in refusal(ConfigError, {"p": self.ROWS, "bands": self.BANDS}, one_tab(tmp_path, header_band=band))


class TestTheNewWorkedExamplesShowWhatTheySay:
    """The catalog check compares only the receipts; these read the cells each explanation describes."""

    def run(self, tmp_path: Path, example: Any) -> None:
        config = {**example.configuration, "path": example.configuration["path"].replace(SCRATCH_TOKEN, str(tmp_path))}
        write(dict(example.inputs.items()), config)

    def test_the_quarter_grid_per_partner(self, tmp_path: Path) -> None:
        self.run(tmp_path, empty_quarters_left_out_example())
        book = openpyxl.load_workbook(tmp_path / "quarters.xlsx")
        assert grid(book["Grid Partner A"], "A1:C1") == [["Line", "Apr-Jun 2026", "2026-Q3"]]
        assert [[cell.value for cell in row] for row in book["Grid Partner B"].iter_rows()] == [["Line", "2026-Q3"], ["Gross", 800]]

    def test_the_fee_table_beside_the_grid(self, tmp_path: Path) -> None:
        self.run(tmp_path, side_by_side_example())
        partner_a = sheet_of(tmp_path / "statement_Partner A.xlsx", "Statement")
        assert grid(partner_a, "A2:F2") == [["line", "2026-Q2", None, None, "fee", "rate"]] and partner_a["E1"].value == "Fees"
        assert partner_a.max_row == 3, "no adjustments block"
        partner_b = sheet_of(tmp_path / "statement_Partner B.xlsx", "Statement")
        assert grid(partner_b, "F1:G6") == [["Fees", None], ["fee", "rate"], ["Card", 0.031], [None, None], ["reason", "amount"], ["Refund", -40]]

    def test_the_payments_across(self, tmp_path: Path) -> None:
        self.run(tmp_path, turned_table_example())
        sheet = sheet_of(tmp_path / "payments_across.xlsx", "Payments")
        assert grid(sheet, "B3:D4") == [["quarter", "2026-Q1", "2026-Q1"], ["Amount paid", 1234.56, 99]]
        assert sheet["B2"].value == "date" and sheet["B2"].font.b and sheet["C4"].number_format == "#,##0.00"
