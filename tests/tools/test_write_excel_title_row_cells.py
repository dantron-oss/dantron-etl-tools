"""write_excel: a tab's title row takes only the cell it is written in, when tables are placed.

The rules pinned here, each with its mirror:

- A title row's text sits in one cell: its own 'column', or column A. A block placed beside the
  table with 'columns_after_previous', with a title of its own in the title rows' band of rows, is
  written, and both titles are there. A block or a fixed cell in a title row, in another column, is
  written too.
- A block whose title lands on the cell a title row is written in is refused, naming both, and no
  file is written. So is a block whose headings land there, and a fixed cell there.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

SALES = pl.DataFrame({"region": ["North", "South"], "amount": [1234.56, 1000.0]})
FEES = pl.DataFrame({"fee": ["Card"], "rate": [0.1]})
TITLE = [{"text": "Sales", "style": "h1"}, {"text": "Figures from the flow.", "style": "note"}, {"text": ""}]


def write(config: dict[str, Any]) -> None:
    ports = {"sales": SALES, "fees": FEES} if "blocks" in config["sheets"][0] else {"sales": SALES}
    run_tool(WriteExcel(), Ports(ports), config)


def refusal(config: dict[str, Any]) -> str:
    with pytest.raises(DataError) as caught:
        write(config)
    return str(caught.value)


def one_tab(tmp_path: Path, title: list[dict[str, Any]], **entry: Any) -> dict[str, Any]:
    return {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "sales", "sheet": "S", "title": title, **entry}]}


def grid(path: Path, cells: str) -> list[list[Any]]:
    return [[cell.value for cell in row] for row in openpyxl.load_workbook(path)["S"][cells]]


class TestBesideTheTitle:
    def test_a_block_with_its_own_title_beside_the_table_is_written(self, tmp_path: Path) -> None:
        block = {"port": "fees", "columns_after_previous": 2, "title": [{"text": "Fees", "style": "h2"}]}
        write(one_tab(tmp_path, TITLE, blocks=[block]))
        # The table's headings are at A4, so the block's are at E4 and its title at E3.
        assert grid(tmp_path / "a.xlsx", "A1:F5") == [
            ["Sales", None, None, None, None, None],
            ["Figures from the flow.", None, None, None, None, None],
            [None, None, None, None, "Fees", None],
            ["region", "amount", None, None, "fee", "rate"],
            ["North", 1234.56, None, None, "Card", 0.1],
        ]

    def test_a_block_at_a_cell_in_a_title_row_in_another_column_is_written(self, tmp_path: Path) -> None:
        write(one_tab(tmp_path, TITLE, blocks=[{"port": "fees", "at": "D1"}]))
        assert grid(tmp_path / "a.xlsx", "A1:E2") == [["Sales", None, None, "fee", "rate"], ["Figures from the flow.", None, None, "Card", 0.1]]

    def test_a_fixed_cell_in_a_title_row_in_another_column_is_written(self, tmp_path: Path) -> None:
        write(one_tab(tmp_path, TITLE, cells=[{"at": "C1", "text": "Draft"}]))
        assert grid(tmp_path / "a.xlsx", "A1:C1") == [["Sales", None, "Draft"]]


class TestOnTheTitlesOwnCell:
    def test_a_block_title_on_a_title_rows_cell_is_refused(self, tmp_path: Path) -> None:
        title = [*TITLE[:2], {"text": "Region North", "column": "E"}]
        block = {"port": "fees", "columns_after_previous": 2, "title": [{"text": "Fees"}]}
        message = refusal(one_tab(tmp_path, title, blocks=[block]))
        assert "the title row in cell E3" in message and "port 'fees'" in message
        assert not (tmp_path / "a.xlsx").exists()

    def test_the_same_block_one_column_further_right_is_written(self, tmp_path: Path) -> None:
        title = [*TITLE[:2], {"text": "Region North", "column": "E"}]
        block = {"port": "fees", "columns_after_previous": 3, "title": [{"text": "Fees"}]}
        write(one_tab(tmp_path, title, blocks=[block]))
        assert grid(tmp_path / "a.xlsx", "E3:F4") == [["Region North", "Fees"], [None, "fee"]]

    def test_a_block_whose_headings_take_a_title_rows_cell_is_refused(self, tmp_path: Path) -> None:
        message = refusal(one_tab(tmp_path, TITLE, blocks=[{"port": "fees", "at": "A1"}]))
        assert "the title row in cell A1" in message and "port 'fees'" in message

    def test_a_fixed_cell_on_a_title_rows_cell_is_refused(self, tmp_path: Path) -> None:
        message = refusal(one_tab(tmp_path, TITLE, cells=[{"at": "A2", "text": "Draft"}]))
        assert "the title row in cell A2" in message and "the fixed cell A2" in message
