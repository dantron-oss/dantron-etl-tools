"""write_excel: the tab's 'font' reaches every text the step writes on the tab, and a text style may name a font.

The rules pinned here, each with its mirror:

- With 'font: {name, size}' on a sheet entry, the tab's title rows, its fixed 'cells', each block's
  title rows and a header band's text take that name and size, as the tables already do. A text style
  that sets its own size (h1 is 14, h2 is 12) keeps it, and takes the tab's font name.
- Without a tab 'font', those texts look exactly as before: the spreadsheet's default font, the
  style's own size where it sets one.
- 'text_styles.<style>.font_name' names a font for text in that style: title rows, cells, notes
  paragraphs and field labels. It beats the tab's font name; text in other styles keeps the tab's.
  It works with no tab font too. A text style giving only 'font_name' is accepted; one giving nothing
  is still refused, and so is an empty font name.
- A header band's own 'style' size beats the tab's size, as 'header' does for the headings.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.config import apply_defaults, validate_against_template
from dantron_etl.tools.write_excel import WriteExcel

SUMMARY = pl.DataFrame({"partner": ["Partner A", "Partner B"], "amount": [1234.56, 12.0]})
DETAIL = pl.DataFrame({"account": ["4000", "1000"], "amount": [1194.56, 40.0]})
BAND = pl.DataFrame({"column": ["amount"], "band": ["2026"]})
#: The font a new workbook gives a cell nobody styled.
DEFAULT_NAME, DEFAULT_SIZE = "Calibri", 11


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def at_load(config: dict[str, Any]) -> None:
    tool = WriteExcel()
    validate_against_template(tool.config_template(), config)
    tool.validate_config(apply_defaults(tool.config_template(), config))


def tab_with_everything(**extra: Any) -> dict[str, Any]:
    """A tab with title rows, fixed cells, a band and a block with title rows of its own."""
    return {
        "port": "summary",
        "sheet": "S",
        "title": [{"text": "Pack 2026-01", "style": "h1"}, {"text": "Figures in EUR."}, {"text": "Draft", "style": "note"}],
        "cells": [{"at": "F1", "text": "Checked"}, {"at": "F2", "text": "By", "style": "label"}],
        "header_band": {"port": "band"},
        "blocks": [{"port": "detail", "gap_after_previous": 1, "title": [{"text": "Detail", "style": "h2"}, {"text": "From the ledger"}]}],
        **extra,
    }


#: Each written text, by cell: tab title rows, fixed cells, the band (row 4), the block's title rows.
TEXTS = {"A1": "h1", "A2": "body", "A3": "note", "F1": "body", "F2": "label", "B4": "band", "A9": "h2", "A10": "body"}


def written(tmp_path: Path, entry: dict[str, Any], **config: Any) -> Any:
    path = tmp_path / "a.xlsx"
    write({"summary": SUMMARY, "detail": DETAIL, "band": BAND}, {"path": str(path), "sheets": [entry], **config})
    tab = openpyxl.load_workbook(path)["S"]
    assert {cell: tab[cell].value for cell in TEXTS} == {
        "A1": "Pack 2026-01", "A2": "Figures in EUR.", "A3": "Draft", "F1": "Checked", "F2": "By", "B4": "2026", "A9": "Detail", "A10": "From the ledger",
    }, "the layout this file's cells are read from"
    return tab


class TestTheTabFontReachesEveryText:
    def test_title_rows_cells_band_and_block_titles_take_the_tab_font(self, tmp_path: Path) -> None:
        tab = written(tmp_path, tab_with_everything(font={"name": "Arial", "size": 10}))
        assert {cell: tab[cell].font.name for cell in TEXTS} == dict.fromkeys(TEXTS, "Arial")
        # A style with a size of its own keeps it; every other text takes the tab's size.
        assert {cell: tab[cell].font.sz for cell in TEXTS} == {"A1": 14, "A2": 10, "A3": 10, "F1": 10, "F2": 10, "B4": 10, "A9": 12, "A10": 10}
        # The style's other properties still hold.
        assert (tab["A1"].font.b, tab["A3"].font.i, tab["F2"].font.b) == (True, True, True)
        # The tables had the font already, and keep it.
        assert (tab["A5"].font.name, tab["A5"].font.sz, tab["A12"].font.name) == ("Arial", 10, "Arial")

    def test_a_font_name_alone_leaves_every_size_as_the_style_gives_it(self, tmp_path: Path) -> None:
        tab = written(tmp_path, tab_with_everything(font={"name": "Arial"}))
        assert {cell: tab[cell].font.name for cell in TEXTS} == dict.fromkeys(TEXTS, "Arial")
        assert {cell: tab[cell].font.sz for cell in TEXTS} == {"A1": 14, "A2": 11, "A3": 11, "F1": 11, "F2": 11, "B4": 11, "A9": 12, "A10": 11}

    def test_without_a_tab_font_every_text_looks_as_before(self, tmp_path: Path) -> None:
        tab = written(tmp_path, tab_with_everything())
        assert {cell: tab[cell].font.name for cell in TEXTS} == dict.fromkeys(TEXTS, DEFAULT_NAME)
        assert {cell: tab[cell].font.sz for cell in TEXTS} == {"A1": 14, "A2": 11, "A3": 11, "F1": 11, "F2": 11, "B4": 11, "A9": 12, "A10": 11}
        # The band row is styled like the headings, as before: bold where the header is bold.
        assert tab["B4"].font.b is None or tab["B4"].font.b is False

    def test_a_bands_own_size_beats_the_tab_size(self, tmp_path: Path) -> None:
        entry = tab_with_everything(font={"name": "Arial", "size": 10}, header_band={"port": "band", "style": {"size": 9, "bold": True}})
        tab = written(tmp_path, entry)
        assert (tab["B4"].font.name, tab["B4"].font.sz, tab["B4"].font.b) == ("Arial", 9, True)

    def test_a_header_size_beats_the_tab_size_on_the_band_as_on_the_headings(self, tmp_path: Path) -> None:
        tab = written(tmp_path, tab_with_everything(font={"name": "Arial", "size": 10}, header={"size": 12, "bold": True}))
        assert (tab["B4"].font.sz, tab["B5"].font.sz) == (12, 12)
        assert tab["B4"].font.name == tab["B5"].font.name == "Arial"


class TestATextStyleNamesAFont:
    def test_a_styles_font_name_beats_the_tab_font_and_other_styles_keep_the_tabs(self, tmp_path: Path) -> None:
        styles = {"h1": {"font_name": "Georgia"}, "label": {"font_name": "Georgia"}}
        tab = written(tmp_path, tab_with_everything(font={"name": "Arial", "size": 10}), text_styles=styles)
        assert {cell: tab[cell].font.name for cell in TEXTS} == {**dict.fromkeys(TEXTS, "Arial"), "A1": "Georgia", "F2": "Georgia"}
        assert (tab["A1"].font.sz, tab["F2"].font.sz) == (14, 10)

    def test_a_styles_font_name_works_without_a_tab_font(self, tmp_path: Path) -> None:
        tab = written(tmp_path, tab_with_everything(), text_styles={"body": {"font_name": "Georgia"}})
        assert {cell: tab[cell].font.name for cell in TEXTS} == {
            **dict.fromkeys(TEXTS, DEFAULT_NAME), "A2": "Georgia", "F1": "Georgia", "A10": "Georgia",
        }

    def test_notes_paragraphs_and_field_labels_take_a_styles_font_name(self, tmp_path: Path) -> None:
        notes = pl.DataFrame({"text": ["Pack", "Read me"], "style": ["h1", None]})
        fields = pl.DataFrame({"label": ["Rate"], "number": [0.25]})
        path = tmp_path / "a.xlsx"
        sheets = [
            {"port": "notes", "sheet": "READ ME", "kind": "notes", "font": {"name": "Arial"}},
            {"port": "fields", "sheet": "Fields", "kind": "fields", "label_style": "label", "font": {"name": "Arial"}},
        ]
        write({"notes": notes, "fields": fields}, {"path": str(path), "sheets": sheets, "text_styles": {"h1": {"font_name": "Georgia"}, "label": {"font_name": "Georgia"}}})
        book = openpyxl.load_workbook(path)
        assert (book["READ ME"]["A1"].font.name, book["READ ME"]["A2"].font.name) == ("Georgia", "Arial")
        # The label takes its style's font; the value, in no text style, the tab's.
        assert (book["Fields"]["A1"].value, book["Fields"]["A1"].font.name, book["Fields"]["B1"].font.name) == ("Rate", "Georgia", "Arial")

    def test_a_style_giving_only_a_font_name_is_accepted_and_one_giving_nothing_is_not(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S"}]}
        at_load({**config, "text_styles": {"h1": {"font_name": "Georgia"}}})
        at_load({**config, "text_styles": {"h1": {"font_name": "Georgia", "row_height": 20}}})
        with pytest.raises(ConfigError, match="styles nothing"):
            at_load({**config, "text_styles": {"h1": {}}})

    def test_an_empty_font_name_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="font_name"):
            at_load({"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S"}], "text_styles": {"h1": {"font_name": ""}}})
