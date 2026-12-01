"""write_excel: 'headings: false', 'tab_colour', 'row_height', and notes rows as tall as their text.

The rules pinned here, each with its mirror:

- With 'headings: false' a table's rows start where its headings would be, and nothing is written
  in the row above; with headings, the heading row is there and the rows follow it.
- A block with 'headings: false' and 'gap_after_previous: 0' continues the table above on the very
  next row, leaving its last row untouched; one with headings puts its heading row there.
- 'headings: false' with something that needs the heading row (a table, a filter, a heading style,
  a band, blank headings, an 'across' formula) is refused, naming it.
- Formulas on a table with no headings point at its own rows.
- 'tab_colour' colours the tab; left out, the tab has no colour. A colour not '#RRGGBB' is refused.
- 'row_height' sets every written row; left out, no row has a height. Out of range is refused.
- A notes paragraph that wraps onto several lines gets a row as tall as those lines; a one-line
  paragraph keeps the spreadsheet's height; 'wrap_paragraphs: false' sizes nothing.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

LINES = pl.DataFrame({"account": ["4000", "4100"], "amount": [10.0, 20.0]})
EXTRA = pl.DataFrame({"account": ["Total"], "amount": [30.0]})


def write(path: Path, frames: dict[str, pl.DataFrame], sheet: dict[str, Any], **extra: Any) -> Any:
    run_tool(WriteExcel(), Ports(frames), {"path": str(path), "sheets": [{"sheet": "S", **sheet}], **extra})
    return openpyxl.load_workbook(path)["S"]


def values(sheet: Any) -> list[list[Any]]:
    return [[cell.value for cell in row] for row in sheet.iter_rows()]


class TestHeadingsFalse:
    def test_the_rows_start_where_the_headings_would_be(self, tmp_path: Path) -> None:
        plain = write(tmp_path / "a.xlsx", {"l": LINES}, {"port": "l", "at": "B3"})
        headless = write(tmp_path / "b.xlsx", {"l": LINES}, {"port": "l", "at": "B3", "headings": False})
        assert values(plain)[2:] == [[None, "account", "amount"], [None, "4000", 10.0], [None, "4100", 20.0]]
        assert values(headless) == [[None, None, None], [None, None, None], [None, "4000", 10.0], [None, "4100", 20.0]]

    def test_a_block_with_no_headings_continues_the_table_on_the_next_row(self, tmp_path: Path) -> None:
        block = {"port": "e", "gap_after_previous": 0}
        headless = write(tmp_path / "a.xlsx", {"l": LINES, "e": EXTRA}, {"port": "l", "font": {"name": "Arial"}, "blocks": [{**block, "headings": False}]})
        with_headings = write(tmp_path / "b.xlsx", {"l": LINES, "e": EXTRA}, {"port": "l", "blocks": [block]})
        assert values(headless) == [["account", "amount"], ["4000", 10.0], ["4100", 20.0], ["Total", 30.0]]
        assert values(with_headings)[3:] == [["account", "amount"], ["Total", 30.0]]
        assert headless["A3"].font.name == "Arial", "the row above the block is the table's, and keeps its look"

    def test_the_row_above_keeps_its_own_look(self, tmp_path: Path) -> None:
        sheet = write(tmp_path / "a.xlsx", {"l": LINES}, {"port": "l", "at": "A3", "headings": False, "font": {"size": 10}, "cells": [{"at": "A2", "text": "Lines", "style": "h1"}]})
        assert (sheet["A2"].value, sheet["A2"].font.size, sheet["A3"].font.size) == ("Lines", 14, 10)

    def test_a_formula_on_a_table_with_no_headings_reads_its_own_rows(self, tmp_path: Path) -> None:
        rows = pl.DataFrame({"what": ["a", "b"], "amount": [1.5, 2.0], "double": [3.0, 4.0]})
        sheet = write(tmp_path / "a.xlsx", {"r": rows}, {"port": "r", "at": "A5", "headings": False, "formulas": [{"column": "double", "value": "[amount] * 2"}]})
        assert (sheet["C5"].value, sheet["C6"].value) == ("=B5*2", "=B6*2")

    @pytest.mark.parametrize(
        ("setting", "says"),
        [
            pytest.param({"table": {}}, "'table'", id="table"),
            pytest.param({"autofilter": True}, "'autofilter'", id="autofilter"),
            pytest.param({"header": {"bold": True}}, "'header'", id="header"),
            pytest.param({"header_styles": [{"column": "amount", "bold": True}]}, "'header_styles'", id="header_styles"),
            pytest.param({"blank_headings": ["amount"]}, "'blank_headings'", id="blank_headings"),
            pytest.param({"header_band": {"port": "band"}}, "'header_band'", id="header_band"),
        ],
    )
    def test_with_something_that_needs_the_heading_row_is_refused(self, tmp_path: Path, setting: dict[str, Any], says: str) -> None:
        frames = {"l": LINES, "band": pl.DataFrame({"column": ["amount"], "band": ["x"]})} if "header_band" in setting else {"l": LINES}
        with pytest.raises(ConfigError, match=f"'headings: false' with {says}"):
            write(tmp_path / "a.xlsx", frames, {"port": "l", "headings": False, **setting})

    def test_on_a_block_with_an_across_formula_is_refused(self, tmp_path: Path) -> None:
        rule = {"columns": ["amount"], "across": {"port": "l", "sum": "amount", "heading_match": "account"}}
        with pytest.raises(ConfigError, match="'blocks' entry 1.*across|across.*'blocks' entry 1"):
            write(tmp_path / "a.xlsx", {"l": LINES, "e": EXTRA}, {"port": "l", "blocks": [{"port": "e", "gap_after_previous": 0, "headings": False, "formulas": [rule]}]})


class TestTabColourAndRowHeight:
    def test_a_tab_colour_and_without_one_none(self, tmp_path: Path) -> None:
        assert write(tmp_path / "a.xlsx", {"l": LINES}, {"port": "l", "tab_colour": "#1f4e79"}).sheet_properties.tabColor.rgb == "001F4E79"
        assert write(tmp_path / "b.xlsx", {"l": LINES}, {"port": "l"}).sheet_properties.tabColor is None

    def test_a_row_height_on_every_written_row_and_without_one_none(self, tmp_path: Path) -> None:
        sheet = write(tmp_path / "a.xlsx", {"l": LINES}, {"port": "l", "title": [{"text": "Lines"}], "row_height": 18})
        assert [sheet.row_dimensions[row].height for row in range(1, 5)] == [18, 18, 18, 18]
        plain = write(tmp_path / "b.xlsx", {"l": LINES}, {"port": "l"})
        assert [plain.row_dimensions[row].height for row in range(1, 4)] == [None, None, None]

    @pytest.mark.parametrize(
        ("setting", "says"),
        [
            pytest.param({"tab_colour": "1F4E79"}, "'#RRGGBB'", id="colour_without_hash"),
            pytest.param({"tab_colour": "#12345G"}, "'#RRGGBB'", id="colour_not_hex"),
            pytest.param({"row_height": 0}, "row_height", id="height_zero"),
            pytest.param({"row_height": 410}, "row_height", id="height_too_tall"),
        ],
    )
    def test_a_setting_out_of_range_is_refused(self, tmp_path: Path, setting: dict[str, Any], says: str) -> None:
        with pytest.raises(ConfigError, match=says):
            write(tmp_path / "a.xlsx", {"l": LINES}, {"port": "l", **setting})


class TestNotesRows:
    NOTES = pl.DataFrame({"text": ["Short.", "word " * 50, "one\ntwo\nthree", None], "style": [None, None, None, None]}, schema={"text": pl.String, "style": pl.String})

    def test_a_paragraph_that_wraps_gets_a_row_as_tall_as_its_lines(self, tmp_path: Path) -> None:
        sheet = write(tmp_path / "a.xlsx", {"n": self.NOTES}, {"port": "n", "kind": "notes"})
        assert [sheet.row_dimensions[row].height for row in range(1, 5)] == [None, 45.0, 45.0, None]

    def test_row_height_is_the_least_a_paragraph_is_given(self, tmp_path: Path) -> None:
        sheet = write(tmp_path / "a.xlsx", {"n": self.NOTES}, {"port": "n", "kind": "notes", "row_height": 20})
        assert [sheet.row_dimensions[row].height for row in range(1, 5)] == [20, 45.0, 45.0, 20]

    def test_unwrapped_paragraphs_are_not_sized(self, tmp_path: Path) -> None:
        sheet = write(tmp_path / "a.xlsx", {"n": self.NOTES}, {"port": "n", "kind": "notes", "wrap_paragraphs": False})
        assert [sheet.row_dimensions[row].height for row in range(1, 5)] == [None, None, None, None]

    def test_a_bigger_heading_style_wraps_sooner_and_each_line_is_taller(self, tmp_path: Path) -> None:
        notes = pl.DataFrame({"text": ["x" * 90, "x" * 90], "style": ["body", "h1"]})
        sheet = write(tmp_path / "a.xlsx", {"n": notes}, {"port": "n", "kind": "notes"})
        assert sheet.row_dimensions[1].height is None
        assert sheet.row_dimensions[2].height == round(2 * 14 * 15 / 11, 2)
