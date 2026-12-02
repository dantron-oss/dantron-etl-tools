"""read_excel 'error_cells': what a cell holding an error value, such as #N/A or #DIV/0!, reads as.

Every workbook here is synthetic, built by the test with xlsxwriter, which saves a formula's error
result as a spreadsheet does: the cell marked t="e", the error text as its value.

The rules pinned here, each with its mirror:

- 'empty' (left out) reads an error cell as null, as before, and the step's note says how many, in
  which columns, on which sheet. A sheet with no error cell leaves no note. An error in the title
  block above the header is not counted; one in the rows read is, whether the header was found by
  'skip_rows' or by 'header_row_containing'. A row of nothing but error cells is dropped as a blank
  row, and still counted.
- 'text' reads each error cell as its error text, in its own row and column, and keeps a row of
  nothing but error cells. With as_text every column takes its error text. In a column read as
  figures it is refused, naming the column, its type and the cell; a text column beside it is not.
- 'refuse' stops the run, naming the sheet, the first error cell, its error and the count; with no
  error cell in the rows read, it reads as 'empty' would.
- The note adds up error cells over the sheets matched and the workbooks matched.
- 'text' and 'refuse' are refused at load for an .xls workbook; 'empty' is not. An unknown value is
  refused at load.
- A sheet whose XML names its cells with a prefix, such as <x:c>, has its error cells found too.
- A real text cell that looks like the copy's mark is read as itself, and is not counted.
"""

import io
import re
import zipfile
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import xlsxwriter
from polars.testing import assert_frame_equal

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.config import apply_defaults, validate_against_template
from dantron_etl.tools.read_excel import ReadExcel


def ledger(path: Path, *, errors: bool = True, sheet: str = "Ledger") -> Path:
    """A title row with an error in it, a blank row, then the header in row 3 and four rows under it.

    Row 5 holds #DIV/0! in 'amount' and #N/A in 'label'; row 6 #N/A in 'label'; row 8 errors only."""
    with xlsxwriter.Workbook(str(path)) as book:
        _ledger_sheet(book, sheet, errors)
    return path


def _ledger_sheet(book: Any, name: str, errors: bool) -> None:
    tab = book.add_worksheet(name)
    tab.write_string("A1", "Ledger 2026-01")
    tab.write_formula("C1", "=#REF!", None, "#REF!")
    tab.write_row("A3", ["account", "amount", "label"])
    tab.write_row("A4", ["4000", 1234.56, "North"])
    tab.write_string("A5", "1000")
    if errors:
        tab.write_formula("B5", "=1/0", None, "#DIV/0!")
        tab.write_formula("C5", "=NA()", None, "#N/A")
    else:
        tab.write_number("B5", 40.0)
        tab.write_string("C5", "South")
    tab.write_row("A6", ["4000", 12.0])
    if errors:
        tab.write_formula("C6", "=NA()", None, "#N/A")
    else:
        tab.write_string("C6", "North")
    tab.write_row("A7", ["1000", 5.5, "South"])
    if errors:
        tab.write_formula("A8", "=NA()", None, "#N/A")
        tab.write_formula("C8", "=NA()", None, "#N/A")


def read(config: dict[str, Any]) -> Ports:
    return run_tool(ReadExcel(), Ports({}), config)


def at_load(config: dict[str, Any]) -> None:
    tool = ReadExcel()
    validate_against_template(tool.config_template(), config)
    tool.validate_config(apply_defaults(tool.config_template(), config))


def ledger_config(path: Path, **extra: Any) -> dict[str, Any]:
    return {"path": str(path), "sheet": "Ledger", "skip_rows": 2, **extra}


class TestEmpty:
    def test_error_cells_read_as_null_and_the_note_counts_them_by_column(self, tmp_path: Path) -> None:
        result = read(ledger_config(ledger(tmp_path / "book.xlsx")))
        expected = pl.DataFrame(
            {"account": ["4000", "1000", "4000", "1000"], "amount": [1234.56, None, 12.0, 5.5], "label": ["North", None, None, "South"]}
        )
        assert_frame_equal(result["rows"], expected)
        assert result.notes == (
            "read_excel read 5 error cell(s), such as #N/A or #DIV/0!, as empty: sheet 'Ledger' of 'book.xlsx': "
            "1 in column 'account', 1 in column 'amount', 3 in column 'label'. Set 'error_cells: text' to read them as "
            "their error text, or 'refuse' to stop the run",
        )

    def test_a_sheet_without_error_cells_leaves_no_note(self, tmp_path: Path) -> None:
        result = read(ledger_config(ledger(tmp_path / "book.xlsx", errors=False)))
        assert result.notes == () and result["rows"].height == 4

    def test_the_header_found_by_its_headings_counts_the_same_cells(self, tmp_path: Path) -> None:
        made = ledger(tmp_path / "book.xlsx")
        by_skip = read(ledger_config(made))
        by_headings = read({"path": str(made), "sheet": "Ledger", "header_row_containing": ["account", "amount"]})
        assert by_headings.notes == by_skip.notes
        assert_frame_equal(by_headings["rows"], by_skip["rows"])

    def test_the_note_adds_up_over_matched_sheets_and_workbooks(self, tmp_path: Path) -> None:
        folder = tmp_path / "in"
        folder.mkdir()
        for name in ("a", "b"):
            with xlsxwriter.Workbook(str(folder / f"{name}.xlsx")) as book:
                _ledger_sheet(book, "Ledger 01", errors=True)
                _ledger_sheet(book, "Ledger 02", errors=name == "a")
        result = read(
            {"paths_matching": str(folder / "*.xlsx"), "file_column": "file", "sheets_matching": "^Ledger", "sheet_column": "sheet", "skip_rows": 2}
        )
        note = result.notes[0]
        assert note.startswith("read_excel read 15 error cell(s)")
        assert "sheet 'Ledger 01' of 'a.xlsx'" in note and "sheet 'Ledger 02' of 'a.xlsx'" in note and "sheet 'Ledger 01' of 'b.xlsx'" in note
        assert "sheet 'Ledger 02' of 'b.xlsx'" not in note


class TestText:
    def test_a_text_column_takes_the_error_text_and_a_figure_column_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(DataError, match="column 'amount' of sheet 'Ledger'.*reads as Float64 and holds the error #DIV/0! at B5.*as_text: true"):
            read(ledger_config(ledger(tmp_path / "book.xlsx"), error_cells="text"))

    def test_with_only_text_columns_hit_each_cell_takes_its_error_text_and_the_row_of_errors_stays(self, tmp_path: Path) -> None:
        made = tmp_path / "book.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            tab = book.add_worksheet("Ledger")
            tab.write_row("A1", ["account", "amount", "label", "check"])
            tab.write_row("A2", ["4000", 1234.56, "North"])
            tab.write_row("A3", ["1000", 40.0])
            tab.write_formula("C3", "=NA()", None, "#N/A")
            tab.write_formula("A4", "=1/0", None, "#DIV/0!")
            tab.write_formula("C4", "=#REF!", None, "#REF!")
            for row in (2, 3, 4):
                tab.write_formula(f"D{row}", "=NA()", None, "#N/A")
        result = read({"path": str(made), "sheet": "Ledger", "error_cells": "text"})
        expected = pl.DataFrame(
            {"account": ["4000", "1000", "#DIV/0!"], "amount": [1234.56, 40.0, None], "label": ["North", "#N/A", "#REF!"], "check": ["#N/A"] * 3}
        )
        assert_frame_equal(result["rows"], expected)
        assert result.notes == ()

    def test_with_as_text_every_column_takes_its_error_text(self, tmp_path: Path) -> None:
        result = read(ledger_config(ledger(tmp_path / "book.xlsx"), error_cells="text", as_text=True))
        expected = pl.DataFrame(
            {
                "account": ["4000", "1000", "4000", "1000", "#N/A"],
                "amount": ["1234.56", "#DIV/0!", "12", "5.5", None],
                "label": ["North", "#N/A", "#N/A", "South", "#N/A"],
            }
        )
        assert_frame_equal(result["rows"], expected)


class TestRefuse:
    def test_refused_naming_the_sheet_the_first_cell_and_the_count(self, tmp_path: Path) -> None:
        with pytest.raises(DataError, match="sheet 'Ledger' of '.*book.xlsx': it holds 5 error cell\\(s\\) in the rows read, the first at B5 \\(#DIV/0!\\)"):
            read(ledger_config(ledger(tmp_path / "book.xlsx"), error_cells="refuse"))

    def test_an_error_only_in_the_title_block_is_not_refused(self, tmp_path: Path) -> None:
        result = read(ledger_config(ledger(tmp_path / "book.xlsx", errors=False), error_cells="refuse"))
        assert result["rows"].height == 4 and result.notes == ()


class TestRefusedAtLoad:
    @pytest.mark.parametrize("handling", ["text", "refuse"])
    def test_text_or_refuse_with_an_xls_workbook_is_refused_and_empty_is_not(self, tmp_path: Path, handling: str) -> None:
        for field, value in (("path", "in/book.xls"), ("paths_matching", "in/*.xls")):
            config = {field: value, "sheet": "Ledger", "error_cells": handling, **({"file_column": "file"} if field == "paths_matching" else {})}
            with pytest.raises(ConfigError, match=f"'error_cells: {handling}' with {field}.*an .xls workbook"):
                at_load(config)
            at_load({**config, "error_cells": "empty"})

    def test_an_unknown_value_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="error_cells.*must be one of: empty, text, refuse"):
            at_load({"path": "in/book.xlsx", "sheet": "Ledger", "error_cells": "blank"})


def test_a_text_cell_that_looks_like_the_copys_mark_is_not_taken_for_an_error(tmp_path: Path) -> None:
    """The copy marks each error cell with a private-use character and its address; a real text cell
    holding the same is read as itself, and not counted."""
    made = tmp_path / "book.xlsx"
    with xlsxwriter.Workbook(str(made)) as book:
        tab = book.add_worksheet("Ledger")
        tab.write_row("A1", ["account", "label"])
        tab.write_row("A2", ["4000", "B3"])
        tab.write_string("A3", "1000")
        tab.write_formula("B3", "=NA()", None, "#N/A")
    result = read({"path": str(made), "sheet": "Ledger", "error_cells": "text"})
    assert result["rows"]["label"].to_list() == ["B3", "#N/A"]
    with pytest.raises(DataError, match="holds 1 error cell"):
        read({"path": str(made), "sheet": "Ledger", "error_cells": "refuse"})


def test_cells_named_with_a_prefix_are_found_too(tmp_path: Path) -> None:
    made = ledger(tmp_path / "plain.xlsx")
    parts = {}
    with zipfile.ZipFile(made) as source:
        for name in source.namelist():
            parts[name] = source.read(name)
    sheet = parts["xl/worksheets/sheet1.xml"]
    sheet = sheet.replace(b'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"', b'xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main"')
    parts["xl/worksheets/sheet1.xml"] = re.sub(rb"<(/?)([A-Za-z]+)([\s>/])", rb"<\1x:\2\3", sheet)
    prefixed = io.BytesIO()
    with zipfile.ZipFile(prefixed, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in parts.items():
            target.writestr(name, data)
    (tmp_path / "prefixed.xlsx").write_bytes(prefixed.getvalue())
    plain, with_prefix = read(ledger_config(made)), read(ledger_config(tmp_path / "prefixed.xlsx"))
    assert_frame_equal(with_prefix["rows"], plain["rows"])
    assert with_prefix.notes == tuple(note.replace("plain.xlsx", "prefixed.xlsx") for note in plain.notes)
