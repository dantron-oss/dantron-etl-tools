"""write_excel with 'streaming: true': a large plain tab written a slice of rows at a time.

The rules pinned here, each with its mirror:

- For every setting streaming allows, the streamed workbook holds the same cells as the normal
  writer's: values, types, number formats, fonts, fills, borders, alignment, protection, column
  widths, hidden columns, row heights, frozen panes, filters, tables, gridlines, tab colours, tab order and saved
  formula figures. Rows cross several slices, so a slice boundary is crossed in every case.
- A rerun writes identical bytes; different rows write different bytes. 'owner_only' holds.
- Memory stays flat: ten times the rows barely moves the streamed peak, while the normal writer's
  peak is many times higher on the same rows.
- 'template', 'blocks', 'cells', 'header_band', 'kind: notes', 'kind: fields', every formula kind
  but 'value', and 'refs' are refused at load with streaming, naming the setting; without
  streaming the same settings are not refused for it.
- 'overflow' carries rows past a tab's limit on to new tabs named from its pattern, each with the
  title rows, headings and look of the first, and each the same cells the normal writer gives
  those rows. At the limit exactly, no new tab; one row past, one. Without 'overflow', too many
  rows are refused, streamed or not.
- 'overflow' is refused without streaming, without one '*', with a name a tab cannot take, with a
  name another tab has, with 'sheet_name_from', and with a table 'name'. A refusal leaves no file.
"""

import os
import re
import tracemalloc
import zipfile
from copy import copy
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.config import apply_defaults, validate_against_template
from dantron_etl.tools import _workbook_stream
from dantron_etl.tools._workbook_stream import validate_streaming
from dantron_etl.tools import write_excel as write_excel_module
from dantron_etl.tools.write_excel import WriteExcel

_CELL_PROPERTIES = ("value", "data_type", "number_format", "font", "fill", "border", "alignment", "protection", "quotePrefix")


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def at_load(config: dict[str, Any]) -> None:
    """Check a configuration as the loader does: against the template, then with validate_config."""
    tool = WriteExcel()
    validate_against_template(tool.config_template(), config)
    tool.validate_config(apply_defaults(tool.config_template(), config))


@pytest.fixture
def small_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every slice two rows, so each case crosses slice boundaries."""
    monkeypatch.setattr(_workbook_stream, "_SLICE_ROWS", 2)


def ledger() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "partner": ["Partner A", "=SUM(A1)", "", None, "Partner B", "North", "South"],
            "month": [date(2026, month, 1) for month in range(1, 8)],
            "posted": [datetime(2026, month, 2, 9, 30) for month in range(1, 8)],
            "amount": [1234.56, -40.0, 0.5, None, 12.0, 7.25, -3.0],
            "rate": [0.1, 0.2, 0.3, 0.4, 0.5, 0.25, 0.75],
            "count": [2, 1, 3, None, 4, 5, 6],
            "exact": pl.Series([Decimal("1.10"), Decimal("2.25"), None, Decimal("-3.00"), Decimal("4.50"), Decimal("0.01"), Decimal("9.99")], dtype=pl.Decimal(10, 2)),
            "flag": [True, False, None, True, False, True, False],
            "is_total": [False, False, True, None, False, True, False],
            "is_negative": [False, True, None, False, False, False, True],
        }
    )


def figures() -> pl.DataFrame:
    frame = pl.DataFrame(
        {
            "region": ["North", "South", "North", "South", "North"],
            "gross": [1234.56, 100.0, 40.0, 7.5, 12.25],
            "rate": [0.1, 0.25, 0.5, 0.2, 0.3],
            "is_fee": [True, True, False, None, True],
        }
    )
    return frame.with_columns((pl.col("gross") * pl.col("rate")).round(2).alias("fee"), (pl.col("gross") * 2).alias("double"))


_CASES: list[Any] = [
    pytest.param({"p": ledger()}, [{}], {}, id="plain values of every kind"),
    pytest.param(
        {"p": ledger()},
        [{"formats": [{"type": "Float64", "format": "#,##0.00"}, {"column": "count", "format": "0"}, {"type": "Date", "format": "mmm yyyy"},
                      {"column": "amount", "format": "0.0%", "when": "is_total"}]}],
        {},
        id="formats, with a when",
    ),
    pytest.param(
        {"p": ledger()},
        [{"fit_widths": True, "fit_max_width": 12, "widths": [{"column": "partner", "width": 30}, {"type": "Date", "width": 11}],
          "formats": [{"type": "Float64", "format": "#,##0.00"}]}],
        {},
        id="widths and fitted widths",
    ),
    pytest.param(
        {"p": ledger()},
        [{"font": {"name": "Arial", "size": 10}, "header": {"bold": True, "fill": "#DDEBF7", "bottom_border": "thin", "align": "center"},
          "header_styles": [{"type": "Float64", "fill": "#FFFF00"}, {"column": "rate", "italic": True}], "body": {"border": "thin"}}],
        {},
        id="font, header, header styles and body",
    ),
    pytest.param(
        {"p": ledger()},
        [{"row_styles": [{"when": "is_total", "bold": True, "top_border": "medium"}, {"when": "is_negative", "fill": "#FCE4D6"}],
          "cell_styles": [{"type": "Float64", "font_colour": "#000000"}, {"column": "amount", "when": "is_negative", "font_colour": "#9C0006"},
                          {"column": "partner", "wrap": True, "valign": "top"}]}],
        {},
        id="row and cell styles picked by when",
    ),
    pytest.param(
        {"p": ledger()},
        [{"freeze": "B2", "autofilter": True, "gridlines": False, "tab_colour": "#1F4E79", "row_height": 18}],
        {},
        id="freeze, filter, gridlines, tab colour, row height",
    ),
    pytest.param(
        {"p": ledger()},
        [{"title": [{"text": "Ledger 2026-01", "style": "h1"}, {"text": ""}, {"text": "=not a formula", "style": "note", "column": "C"}],
          "at": "B5", "header": {"bold": True}, "row_height": 20}],
        {"text_styles": {"note": {"font_colour": "#404040"}}},
        id="title rows, at, and text styles",
    ),
    pytest.param({"p": ledger()}, [{"table": {"style": "TableStyleLight9"}, "fit_widths": True}], {}, id="table"),
    pytest.param(
        {"p": figures()},
        [{"formulas": [{"column": "fee", "value": "round([gross] * [rate], 2)", "when": "is_fee"}, {"column": "double", "value": "[gross] * 2"}],
          "formats": [{"type": "Float64", "format": "#,##0.00"}], "formula_tolerance": 0.001}],
        {},
        id="value formulas with when",
    ),
    pytest.param(
        {"p": pl.DataFrame({"units": [1, 2, 3, 4, 5]}).with_columns((pl.col("units") * 2.5).alias("q1"), (pl.col("units") * 2.5).alias("q2"))},
        [{"formulas": [{"column_type": "Float64", "value": "[units] * 2.5"}]}],
        {},
        id="formulas over a column type",
    ),
    pytest.param({"p": ledger()}, [{"wrap": [{"type": "String"}], "blank_headings": ["rate"]}], {}, id="wrap and blank headings"),
    pytest.param(
        {"p": ledger()},
        [{"hidden_columns": ["rate", "count"], "widths": [{"column": "rate", "width": 9}]}],
        {},
        id="hidden columns, with and without a width",
    ),
    pytest.param({"p": ledger()}, [{"headings": False, "title": [{"text": "Continued"}], "font": {"size": 9}}], {}, id="no heading row"),
    pytest.param({"p": ledger().head(0)}, [{"allow_empty": True, "table": {}, "autofilter": None}], {}, id="an empty port with a table"),
    pytest.param(
        {"p": figures(), "q": ledger(), "r": ledger().head(0)},
        [{"sheet": "Region *", "sheet_name_from": "region", "header": {"bold": True}},
         {"port": "q", "sheet": "Ledger", "first": True, "freeze": "A2"},
         {"port": "r", "sheet": "Empty", "omit_when_empty": True}],
        {},
        id="a tab per value, a first tab, an omitted tab",
    ),
]


def _entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"port": "p", "sheet": "Ledger", **entry} for entry in entries]


def write_both(tmp_path: Path, frames: dict[str, pl.DataFrame], config: dict[str, Any], name: str = "pack.xlsx") -> tuple[Path, Path]:
    """Write the same rows and settings without streaming and with it, each into a folder of its own."""
    folders = tmp_path / "normal", tmp_path / "streamed"
    for folder, streaming in zip(folders, (False, True), strict=True):
        folder.mkdir()
        write(frames, {**config, "path": str(folder / name), "streaming": streaming})
    return folders


def assert_same_books(normal: Path, streamed: Path) -> None:
    """Every cell and every tab-wide setting of two workbooks is the same, formula figures included."""
    for formulas in (True, False):
        left, right = openpyxl.load_workbook(normal, data_only=not formulas), openpyxl.load_workbook(streamed, data_only=not formulas)
        assert left.sheetnames == right.sheetnames
        for name in left.sheetnames:
            assert_same_sheets(left[name], right[name])


def assert_same_sheets(normal: Any, streamed: Any, *, tables_named_alike: bool = True) -> None:
    where = f"tab {streamed.title!r}"
    assert (normal.max_row, normal.max_column) == (streamed.max_row, streamed.max_column), where
    for row in range(1, normal.max_row + 1):
        for column in range(1, normal.max_column + 1):
            mine, theirs = normal.cell(row=row, column=column), streamed.cell(row=row, column=column)
            for name in _CELL_PROPERTIES:
                assert copy(getattr(mine, name)) == copy(getattr(theirs, name)), f"{where} cell {mine.coordinate}: {name}"
    letters = set(normal.column_dimensions) | set(streamed.column_dimensions)
    for letter in letters:
        assert normal.column_dimensions[letter].width == streamed.column_dimensions[letter].width, f"{where} column {letter}"
        assert normal.column_dimensions[letter].customWidth == streamed.column_dimensions[letter].customWidth, f"{where} column {letter}"
        assert normal.column_dimensions[letter].hidden == streamed.column_dimensions[letter].hidden, f"{where} column {letter}"
    for row in range(1, normal.max_row + 1):
        assert normal.row_dimensions[row].height == streamed.row_dimensions[row].height, f"{where} row {row}"
    assert normal.freeze_panes == streamed.freeze_panes, where
    assert normal.auto_filter.ref == streamed.auto_filter.ref, where
    assert normal.sheet_view.showGridLines == streamed.sheet_view.showGridLines, where
    assert copy(normal.sheet_properties.tabColor) == copy(streamed.sheet_properties.tabColor), where
    tables = [(table.ref, table.tableStyleInfo and table.tableStyleInfo.name, [column.name for column in table.tableColumns]) for table in normal.tables.values()]
    assert tables == [
        (table.ref, table.tableStyleInfo and table.tableStyleInfo.name, [column.name for column in table.tableColumns]) for table in streamed.tables.values()
    ], where
    if tables_named_alike:
        assert list(normal.tables) == list(streamed.tables), where


@pytest.mark.usefixtures("small_slices")
class TestTheSameCellsAsTheNormalWriter:
    @pytest.mark.parametrize(("frames", "entries", "extra"), _CASES)
    def test_every_cell_and_tab_setting_matches(self, tmp_path: Path, frames: dict[str, pl.DataFrame], entries: list[dict[str, Any]], extra: dict[str, Any]) -> None:
        normal, streamed = write_both(tmp_path, frames, {"sheets": _entries(entries), **extra})
        assert_same_books(normal / "pack.xlsx", streamed / "pack.xlsx")

    def test_one_workbook_per_value_matches_file_by_file(self, tmp_path: Path) -> None:
        normal, streamed = write_both(
            tmp_path, {"p": figures()}, {"file_name_from": "region", "skip_file_when_empty": "p", "sheets": _entries([{"fit_widths": True}])}, "*.xlsx"
        )
        names = sorted(path.name for path in normal.iterdir())
        assert names == ["North.xlsx", "South.xlsx"]
        assert names == sorted(path.name for path in streamed.iterdir())
        for name in names:
            assert_same_books(normal / name, streamed / name)

    def test_the_comparison_sees_a_difference(self, tmp_path: Path) -> None:
        """The check above is not vacuous: one style setting apart, the books differ."""
        for folder, entry in (("bold", {"header": {"bold": True}}), ("plain", {})):
            (tmp_path / folder).mkdir()
            write({"p": ledger()}, {"path": str(tmp_path / folder / "pack.xlsx"), "streaming": True, "sheets": _entries([entry])})
        with pytest.raises(AssertionError):
            assert_same_books(tmp_path / "bold" / "pack.xlsx", tmp_path / "plain" / "pack.xlsx")

    def test_formula_cells_hold_the_flows_figures(self, tmp_path: Path) -> None:
        path = tmp_path / "pack.xlsx"
        write({"p": figures()}, {"path": str(path), "streaming": True, "sheets": _entries([{"formulas": [{"column": "fee", "value": "round([gross] * [rate], 2)", "when": "is_fee"}]}])})
        tab = openpyxl.load_workbook(path)["Ledger"]
        # Rows where 'is_fee' is false or empty keep their plain value.
        assert [tab.cell(row=row, column=4).value for row in range(2, 7)] == ["=ROUND(B2*C2,2)", "=ROUND(B3*C3,2)", 20.0, 1.5, "=ROUND(B6*C6,2)"]
        saved = openpyxl.load_workbook(path, data_only=True)["Ledger"]
        assert [saved.cell(row=row, column=4).value for row in range(2, 7)] == figures()["fee"].to_list()

    def test_a_formula_giving_another_figure_is_refused_before_any_file(self, tmp_path: Path) -> None:
        wrong = figures().with_columns(pl.when(pl.col("region") == "South").then(999.0).otherwise(pl.col("fee")).alias("fee"))
        path = tmp_path / "pack.xlsx"
        with pytest.raises(DataError, match="row 3"):
            write({"p": wrong}, {"path": str(path), "streaming": True, "sheets": _entries([{"formulas": [{"column": "fee", "value": "round([gross] * [rate], 2)"}]}])})
        assert not path.exists()

    def test_a_formula_refused_in_the_second_workbook_leaves_the_first_unwritten(self, tmp_path: Path) -> None:
        wrong = figures().with_columns(pl.when(pl.col("region") == "South").then(999.0).otherwise(pl.col("fee")).alias("fee"))
        config = {"path": str(tmp_path / "*.xlsx"), "file_name_from": "region", "streaming": True,
                  "sheets": _entries([{"formulas": [{"column": "fee", "value": "round([gross] * [rate], 2)"}]}])}
        with pytest.raises(DataError, match="999"):
            write({"p": wrong}, config)
        assert list(tmp_path.iterdir()) == []


class TestTheSameBytesOnARerun:
    def test_a_rerun_writes_identical_bytes_and_other_rows_do_not(self, tmp_path: Path) -> None:
        config = {"streaming": True, "sheets": _entries([{"formulas": [{"column": "fee", "value": "round([gross] * [rate], 2)"}], "table": {}}])}
        for name in ("first.xlsx", "second.xlsx"):
            write({"p": figures()}, {**config, "path": str(tmp_path / name)})
        write({"p": figures().head(4)}, {**config, "path": str(tmp_path / "other.xlsx")})
        assert (tmp_path / "first.xlsx").read_bytes() == (tmp_path / "second.xlsx").read_bytes()
        assert (tmp_path / "first.xlsx").read_bytes() != (tmp_path / "other.xlsx").read_bytes()
        # Nothing in the file records when it was written.
        saved = zipfile.ZipFile(tmp_path / "first.xlsx")
        assert {item.date_time for item in saved.infolist()} == {(1980, 1, 1, 0, 0, 0)}
        assert re.findall(rb"<dcterms:(?:created|modified)\b", saved.read("docProps/core.xml")) == []

    @pytest.mark.skipif(os.name == "nt", reason="owner-only permissions are refused on Windows")
    def test_owner_only_makes_the_file_the_owners_alone(self, tmp_path: Path) -> None:
        for name, permissions in (("owner.xlsx", "owner_only"), ("folder.xlsx", None)):
            write({"p": ledger()}, {"path": str(tmp_path / name), "streaming": True, "permissions": permissions, "sheets": _entries([{}])})
        assert (tmp_path / "owner.xlsx").stat().st_mode & 0o777 == 0o600
        assert (tmp_path / "folder.xlsx").stat().st_mode & 0o077 != 0


class TestMemoryStaysFlat:
    def test_ten_times_the_rows_barely_moves_the_streamed_peak_and_the_normal_writer_peaks_far_higher(self, tmp_path: Path) -> None:
        # Warm up, so the first measured run does not count the imports.
        write({"p": pl.DataFrame({"amount": [1.0]})}, {"path": str(tmp_path / "warm.xlsx"), "streaming": True, "sheets": _entries([{}])})
        peaks = {}
        for rows, streaming in ((2_000, True), (20_000, True), (20_000, False)):
            frame = pl.DataFrame({"amount": pl.int_range(rows, eager=True).cast(pl.Float64) / 100})
            config = {"path": str(tmp_path / f"{rows}_{streaming}.xlsx"), "streaming": streaming, "sheets": _entries([{"formats": [{"type": "Float64", "format": "#,##0.00"}]}])}
            tracemalloc.start()
            try:
                write({"p": frame}, config)
                peaks[rows, streaming] = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
        assert peaks[20_000, True] < 1.5 * peaks[2_000, True], peaks
        assert peaks[20_000, False] > 8 * peaks[20_000, True], peaks


class TestSettingsRefusedWithStreaming:
    @pytest.mark.parametrize(
        ("change", "named"),
        [
            ({"template": "template.xlsx"}, "'template'"),
            ({"sheets": [{"port": "p", "sheet": "Ledger", "blocks": [{"port": "q", "gap_after_previous": 1}]}]}, "'blocks'"),
            ({"sheets": [{"port": "p", "sheet": "Ledger", "cells": [{"at": "H1", "text": "Note"}]}]}, "'cells'"),
            ({"sheets": [{"port": "p", "sheet": "Ledger", "header_band": {"port": "q"}}]}, "'header_band'"),
            ({"sheets": [{"port": "p", "sheet": "Ledger", "kind": "notes"}]}, "kind: notes"),
            ({"sheets": [{"port": "p", "sheet": "Ledger", "kind": "fields"}]}, "kind: fields"),
            *[
                ({"sheets": [{"port": "p", "sheet": "Ledger", "formulas": [{"column": "amount", **rule}]}]}, f"'{kind}'")
                for kind, rule in (
                    ("total", {"total": "sum", "when": "is_total"}),
                    ("sum_from", {"sum_from": {"port": "q", "column": "amount", "match": ["partner"]}}),
                    ("row_total", {"row_total": {"columns": ["count"]}}),
                    ("terms", {"terms": {"port": "q", "match": "partner", "tab": "tab", "sum": "sum"}}),
                    ("across", {"across": {"port": "q", "heading_match": "partner", "sum": "amount"}}),
                    ("average_from", {"average_from": {"port": "q", "column": "amount", "match": ["partner"]}}),
                    ("lookup", {"lookup": {"port": "q", "match": "partner", "column": "amount"}}),
                    ("count", {"count": {"port": "q"}}),
                )
            ],
            (
                {"sheets": [{"port": "p", "sheet": "Ledger", "formulas": [{"column": "fee", "value": "[gross] * [r]",
                                                                         "refs": [{"name": "r", "port": "q", "where": {"name": "rate"}, "column": "value"}]}]}]},
                "'refs'",
            ),
        ],
    )
    def test_refused_at_load_naming_the_setting_and_not_without_streaming(self, tmp_path: Path, change: dict[str, Any], named: str) -> None:
        config = {"path": str(tmp_path / "pack.xlsx"), "sheets": _entries([{}]), **change}
        with pytest.raises(ConfigError) as caught:
            at_load({**config, "streaming": True})
        assert named in str(caught.value)
        assert "streaming" in str(caught.value)
        validate_streaming({**config, "streaming": False})
        validate_streaming({**config})

    def test_settings_streaming_allows_are_not_refused(self, tmp_path: Path) -> None:
        entry = {"title": [{"text": "Ledger"}], "formulas": [{"column": "fee", "value": "[gross] * [rate]", "when": "is_fee"}], "table": {},
                 "overflow": {"sheet": "Ledger *"}}
        at_load({"path": str(tmp_path / "pack.xlsx"), "streaming": True, "sheets": _entries([entry])})


class TestOverflow:
    @pytest.fixture(autouse=True)
    def five_rows_a_tab(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(write_excel_module, "MAX_DATA_ROWS", 5)
        monkeypatch.setattr(_workbook_stream, "_SLICE_ROWS", 2)

    def numbered(self, rows: int) -> pl.DataFrame:
        frame = pl.DataFrame({"line": list(range(1, rows + 1)), "gross": [float(index) * 1.5 for index in range(rows)], "rate": [0.2] * rows})
        return frame.with_columns((pl.col("gross") * pl.col("rate")).alias("fee"), (pl.col("line") % 3 == 0).alias("is_third"))

    def config(self, path: Path, **entry: Any) -> dict[str, Any]:
        return {"path": str(path), "streaming": True, "sheets": _entries([{"overflow": {"sheet": "Ledger *"}, **entry}])}

    def test_rows_past_the_limit_go_on_to_numbered_tabs_each_like_the_normal_writers_tab_of_those_rows(self, tmp_path: Path) -> None:
        look = {
            "header": {"bold": True, "fill": "#DDEBF7"}, "formats": [{"type": "Float64", "format": "#,##0.00"}], "freeze": "A2",
            "autofilter": True, "row_styles": [{"when": "is_third", "italic": True}], "widths": [{"column": "line", "width": 8}],
            "formulas": [{"column": "fee", "value": "[gross] * [rate]"}], "row_height": 16,
        }
        frame = self.numbered(12)
        write({"p": frame}, self.config(tmp_path / "pack.xlsx", **look))
        book = openpyxl.load_workbook(tmp_path / "pack.xlsx")
        assert book.sheetnames == ["Ledger", "Ledger 2", "Ledger 3"]
        for index, sheet in enumerate(book.sheetnames):
            alone = tmp_path / f"alone_{index}.xlsx"
            # The normal writer, given only this tab's rows, writes the same tab.
            write({"p": frame.slice(5 * index, 5)}, {"path": str(alone), "sheets": _entries([look])})
            assert_same_sheets(openpyxl.load_workbook(alone)["Ledger"], book[sheet])
            figures_saved = openpyxl.load_workbook(tmp_path / "pack.xlsx", data_only=True)[sheet]
            assert [figures_saved.cell(row=row, column=4).value for row in range(2, figures_saved.max_row + 1)] == frame.slice(5 * index, 5)["fee"].to_list()

    def test_the_numbers_start_at_start(self, tmp_path: Path) -> None:
        write({"p": self.numbered(11)}, {**self.config(tmp_path / "pack.xlsx"), "sheets": _entries([{"overflow": {"sheet": "Part *", "start": 7}}])})
        assert openpyxl.load_workbook(tmp_path / "pack.xlsx").sheetnames == ["Ledger", "Part 7", "Part 8"]

    def test_at_the_limit_no_new_tab_and_one_row_past_one(self, tmp_path: Path) -> None:
        write({"p": self.numbered(5)}, self.config(tmp_path / "five.xlsx"))
        write({"p": self.numbered(6)}, self.config(tmp_path / "six.xlsx"))
        assert openpyxl.load_workbook(tmp_path / "five.xlsx").sheetnames == ["Ledger"]
        six = openpyxl.load_workbook(tmp_path / "six.xlsx")
        assert six.sheetnames == ["Ledger", "Ledger 2"]
        assert [[cell.value for cell in row] for row in six["Ledger 2"].iter_rows()] == [["line", "gross", "rate", "fee", "is_third"], [6, 7.5, 0.2, 1.5, True]]

    def test_title_rows_take_room_and_come_again_on_each_tab(self, tmp_path: Path) -> None:
        write({"p": self.numbered(6)}, self.config(tmp_path / "pack.xlsx", title=[{"text": "Ledger 2026-01", "style": "h1"}]))
        book = openpyxl.load_workbook(tmp_path / "pack.xlsx")
        # Under one title row and the headings, a tab of five rows holds four.
        assert [book[name].max_row - 2 for name in book.sheetnames] == [4, 2]
        assert book["Ledger 2"]["A1"].value == "Ledger 2026-01"
        assert book["Ledger 2"]["A1"].font.sz == book["Ledger"]["A1"].font.sz == 14

    def test_fitted_widths_measure_every_row_so_every_tab_shares_them(self, tmp_path: Path) -> None:
        frame = self.numbered(7).with_columns(pl.when(pl.col("line") == 7).then(123456789.0).otherwise(pl.col("gross")).alias("gross"))
        write({"p": frame}, self.config(tmp_path / "pack.xlsx", fit_widths=True))
        book = openpyxl.load_workbook(tmp_path / "pack.xlsx")
        assert book["Ledger"].column_dimensions["B"].width == book["Ledger 2"].column_dimensions["B"].width > 11

    def test_a_table_on_each_tab_named_after_it(self, tmp_path: Path) -> None:
        write({"p": self.numbered(7)}, self.config(tmp_path / "pack.xlsx", table={"style": "TableStyleLight1"}))
        book = openpyxl.load_workbook(tmp_path / "pack.xlsx")
        assert [(list(book[name].tables), [table.ref for table in book[name].tables.values()]) for name in book.sheetnames] == [
            (["Ledger"], ["A1:E6"]),
            (["Ledger_2"], ["A1:E3"]),
        ]

    def test_without_overflow_too_many_rows_are_refused_streamed_or_not(self, tmp_path: Path) -> None:
        for streaming in (True, False):
            path = tmp_path / f"{streaming}.xlsx"
            with pytest.raises(DataError, match="6 row"):
                write({"p": self.numbered(6)}, {"path": str(path), "streaming": streaming, "sheets": _entries([{}])})
            assert not path.exists()
        write({"p": self.numbered(5)}, {"path": str(tmp_path / "fits.xlsx"), "streaming": True, "sheets": _entries([{}])})

    def test_refused_without_streaming(self, tmp_path: Path) -> None:
        config = self.config(tmp_path / "pack.xlsx")
        with pytest.raises(ConfigError, match="'overflow' on tab 'Ledger' without 'streaming: true'"):
            at_load({**config, "streaming": False})
        at_load(config)

    @pytest.mark.parametrize("pattern", ["Ledger more", "Ledger * of *"])
    def test_a_pattern_without_one_star_is_refused(self, tmp_path: Path, pattern: str) -> None:
        with pytest.raises(ConfigError, match="must hold one '\\*'"):
            at_load({**self.config(tmp_path / "pack.xlsx"), "sheets": _entries([{"overflow": {"sheet": pattern}}])})

    def test_a_name_a_tab_cannot_take_is_refused_at_load(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="character /"):
            at_load({**self.config(tmp_path / "pack.xlsx"), "sheets": _entries([{"overflow": {"sheet": "Ledger 1/*"}}])})

    def test_a_name_too_long_once_numbered_is_refused_before_any_file(self, tmp_path: Path) -> None:
        pattern = "L" * 29 + " *"
        path = tmp_path / "pack.xlsx"
        # 'start' 9 makes a 31-character name, which fits; the next, 10, makes 32.
        with pytest.raises(ConfigError, match="at most 31 characters"):
            write({"p": self.numbered(11)}, {**self.config(path), "sheets": _entries([{"overflow": {"sheet": pattern, "start": 9}}])})
        assert not path.exists()
        write({"p": self.numbered(10)}, {**self.config(path), "sheets": _entries([{"overflow": {"sheet": pattern, "start": 9}}])})

    def test_a_name_another_tab_has_is_refused_ignoring_capitals(self, tmp_path: Path) -> None:
        path = tmp_path / "pack.xlsx"
        sheets = [{"port": "p", "sheet": "Ledger", "overflow": {"sheet": "Ledger *"}}, {"port": "q", "sheet": "LEDGER 2"}]
        with pytest.raises(ConfigError, match="already has the tab 'LEDGER 2'"):
            write({"p": self.numbered(6), "q": self.numbered(1)}, {"path": str(path), "streaming": True, "sheets": sheets})
        assert not path.exists()
        sheets[1]["sheet"] = "Ledger 3"
        write({"p": self.numbered(6), "q": self.numbered(1)}, {"path": str(path), "streaming": True, "sheets": sheets})

    def test_a_table_name_another_table_has_is_refused(self, tmp_path: Path) -> None:
        sheets = [{"port": "p", "sheet": "Ledger", "table": {}, "overflow": {"sheet": "Ledger *"}}, {"port": "q", "sheet": "Other", "table": {"name": "ledger_2"}}]
        with pytest.raises(DataError, match="two tables named 'Ledger_2'"):
            write({"p": self.numbered(6), "q": self.numbered(1)}, {"path": str(tmp_path / "pack.xlsx"), "streaming": True, "sheets": sheets})

    def test_refused_with_sheet_name_from_and_with_a_table_name(self, tmp_path: Path) -> None:
        for extra, named in (({"sheet": "Ledger *", "sheet_name_from": "region"}, "'sheet_name_from'"), ({"table": {"name": "Ledger"}}, "table 'name'")):
            with pytest.raises(ConfigError) as caught:
                at_load({**self.config(tmp_path / "pack.xlsx"), "sheets": _entries([{"overflow": {"sheet": "More *"}, **extra}])})
            assert named in str(caught.value)
