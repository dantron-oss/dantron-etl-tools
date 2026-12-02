"""write_excel 'hidden_columns': written columns hidden on a sheet entry or a block.

The rules pinned here, each with its mirror:

- A listed column is written and hidden: its cells hold their values, and its column is marked
  hidden. A column not listed is not hidden.
- A hidden column keeps its width: one set by 'widths' stays, and one with no width stores none, so
  the spreadsheet's default applies when a reader shows it again.
- On a block, the block's own column is hidden; the table above it hides nothing.
- A name the table does not write is refused, on a port with rows and on one with none alike; so
  is a column that only picks rows, and a name listed twice.
- With 'drop_empty_columns', a column left out of a file is not there to hide, and the column that
  moves into its place is not hidden; in a file where it holds a value, it is hidden.
- A hidden column is hidden down the whole tab, so another table writing into it without hiding it
  there is refused, naming both, before any file; both hiding it, or tables side by side, are not.
- Refused on a turned table and on a notes tab. A filled template tab's own column width stays.
"""

import re
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest
import xlsxwriter

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.config import apply_defaults, validate_against_template
from dantron_etl.tools.write_excel import WriteExcel

INVOICES = pl.DataFrame({"partner": ["Partner A", "Partner B"], "key": ["K-1", "K-2"], "amount": [1234.56, 99.0]})


def write(tmp_path: Path, frames: dict[str, pl.DataFrame], sheets: list[dict[str, Any]], **extra: Any) -> Path:
    out = tmp_path / "out.xlsx"
    run_tool(WriteExcel(), Ports(frames), {"path": str(out), "sheets": sheets, **extra})
    return out


def hidden(path: Path, sheet: str = "Invoices") -> list[str]:
    tab = openpyxl.load_workbook(path)[sheet]
    return sorted(letter for letter, dimension in tab.column_dimensions.items() if dimension.hidden)


def col_elements(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as book:
        return re.findall(r"<col [^>]*>", book.read("xl/worksheets/sheet1.xml").decode())


def at_load(config: dict[str, Any]) -> None:
    tool = WriteExcel()
    validate_against_template(tool.config_template(), config)
    tool.validate_config(apply_defaults(tool.config_template(), config))


class TestHiding:
    def test_a_listed_column_is_written_and_hidden_and_the_others_are_not(self, tmp_path: Path) -> None:
        out = write(tmp_path, {"rows": INVOICES}, [{"port": "rows", "sheet": "Invoices", "hidden_columns": ["key"]}])
        assert hidden(out) == ["B"]
        tab = openpyxl.load_workbook(out)["Invoices"]
        assert [tab["B1"].value, tab["B2"].value, tab["B3"].value] == ["key", "K-1", "K-2"]

    def test_without_it_nothing_is_hidden(self, tmp_path: Path) -> None:
        assert hidden(write(tmp_path, {"rows": INVOICES}, [{"port": "rows", "sheet": "Invoices"}])) == []

    def test_a_set_width_stays_and_a_column_with_none_stores_none(self, tmp_path: Path) -> None:
        sheets = [{"port": "rows", "sheet": "Invoices", "hidden_columns": ["key", "amount"], "widths": [{"column": "key", "width": 20}]}]
        cols = col_elements(write(tmp_path, {"rows": INVOICES}, sheets))
        assert len(cols) == 2
        key, amount = sorted(cols, key=lambda text: int(re.search(r'min="(\d+)"', text).group(1)))
        assert 'hidden="1"' in key and 'width="20.' in key
        assert 'hidden="1"' in amount and "width" not in amount

    def test_on_a_block_its_own_column_is_hidden(self, tmp_path: Path) -> None:
        rates = pl.DataFrame({"code": ["R1"], "rate": [0.2]})
        sheets = [{"port": "rows", "sheet": "Invoices", "blocks": [{"port": "rates", "columns_after_previous": 1, "hidden_columns": ["rate"]}]}]
        assert hidden(write(tmp_path, {"rows": INVOICES, "rates": rates}, sheets)) == ["F"]


class TestRefused:
    @pytest.mark.parametrize("rows", [INVOICES, INVOICES.head(0)], ids=["rows", "no rows"])
    def test_a_name_the_table_does_not_write_is_refused_rows_or_none(self, tmp_path: Path, rows: pl.DataFrame) -> None:
        sheets = [{"port": "rows", "sheet": "Invoices", "allow_empty": True, "hidden_columns": ["region"]}]
        with pytest.raises(ConfigError, match="'region' in 'hidden_columns' on the table from port 'rows'.*is not on the port.*partner, key, amount"):
            write(tmp_path, {"rows": rows}, sheets)
        assert not (tmp_path / "out.xlsx").exists()

    def test_a_column_that_only_picks_rows_is_refused(self, tmp_path: Path) -> None:
        rows = INVOICES.with_columns(is_total=pl.lit(False))
        sheets = [{"port": "rows", "sheet": "Invoices", "row_styles": [{"when": "is_total", "bold": True}], "hidden_columns": ["is_total"]}]
        with pytest.raises(ConfigError, match="'is_total' in 'hidden_columns'.*only used to pick rows"):
            write(tmp_path, {"rows": rows}, sheets)

    def test_a_name_listed_twice_is_refused_at_load(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="'key' twice in 'hidden_columns'"):
            at_load({"path": str(tmp_path / "o.xlsx"), "sheets": [{"port": "rows", "sheet": "Invoices", "hidden_columns": ["key", "key"]}]})
        at_load({"path": str(tmp_path / "o.xlsx"), "sheets": [{"port": "rows", "sheet": "Invoices", "hidden_columns": ["key"]}]})

    def test_refused_on_a_turned_table_and_a_notes_tab(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="'orientation: columns' with 'hidden_columns'"):
            at_load({"path": str(tmp_path / "o.xlsx"), "sheets": [{"port": "rows", "sheet": "S", "orientation": "columns", "hidden_columns": ["key"]}]})
        with pytest.raises(ConfigError, match="hidden_columns"):
            at_load({"path": str(tmp_path / "o.xlsx"), "sheets": [{"port": "rows", "sheet": "S", "kind": "notes", "hidden_columns": ["text"]}]})


class TestWithDroppedColumns:
    def test_a_dropped_column_is_not_hidden_nor_the_one_moving_into_its_place(self, tmp_path: Path) -> None:
        rows = pl.DataFrame(
            {"partner": ["Partner A", "Partner B"], "q1": [1.5, None], "q2": [2.5, 3.0], "region": ["North", "South"]}
        )
        sheets = [{"port": "rows", "sheet": "Grid *", "sheet_name_from": "region", "drop_empty_columns": [{"type": "Float64"}], "hidden_columns": ["q1"]}]
        out = write(tmp_path, {"rows": rows}, sheets)
        assert hidden(out, "Grid North") == ["B"]
        book = openpyxl.load_workbook(out)
        assert [book["Grid South"]["B1"].value, book["Grid South"]["C1"].value] == ["q2", None]
        assert hidden(out, "Grid South") == []


class TestOtherTablesInTheColumn:
    TOTAL = pl.DataFrame({"partner": ["Total"], "key": [None], "amount": [1333.56]}, schema=INVOICES.schema)

    def sheets(self, block_hides: bool) -> list[dict[str, Any]]:
        block: dict[str, Any] = {"port": "total", "gap_after_previous": 1, "headings": False}
        if block_hides:
            block["hidden_columns"] = ["key"]
        return [{"port": "rows", "sheet": "Invoices", "hidden_columns": ["key"], "blocks": [block]}]

    def test_a_table_below_writing_into_it_unhidden_is_refused_naming_both(self, tmp_path: Path) -> None:
        with pytest.raises(DataError, match="hide column B of tab 'Invoices'.*'key' of the table from port 'rows', but the table from port 'total' also writes"):
            write(tmp_path, {"rows": INVOICES, "total": self.TOTAL}, self.sheets(block_hides=False))
        assert not (tmp_path / "out.xlsx").exists()

    def test_both_hiding_it_is_written(self, tmp_path: Path) -> None:
        assert hidden(write(tmp_path, {"rows": INVOICES, "total": self.TOTAL}, self.sheets(block_hides=True))) == ["B"]


def test_a_filled_template_tabs_own_width_stays(tmp_path: Path) -> None:
    made = tmp_path / "t.xlsx"
    with xlsxwriter.Workbook(str(made)) as book:
        sheet = book.add_worksheet("Invoices")
        sheet.set_column("B:B", 30)
        sheet.write_row(0, 0, ["partner", "key", "amount"])
    out = write(tmp_path, {"rows": INVOICES}, [{"port": "rows", "sheet": "Invoices", "template_tab": "fill", "hidden_columns": ["key"]}], template=str(made))
    dimension = openpyxl.load_workbook(out)["Invoices"].column_dimensions["B"]
    assert dimension.hidden and round(dimension.width) == 31
