"""A tab named from another port holding blocks, and blank headings that keep the heading look.

The rules pinned here, each with its mirror:

- With file_name_from, a tab named by 'sheet_name_from_port' (its whole name, sheet '*') holds its
  table and a block placed under it, in every workbook; with sheet_name_from, blocks stay refused.
- 'blank_headings_styled: true' gives a blank heading cell the heading row's bold, border, fill and
  alignment and no text; left out, the blank heading is a bare cell, as before.
- 'blank_headings_styled' without 'blank_headings' is refused.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

LINES = pl.DataFrame({"region": ["Region A"] * 3 + ["Region B"] * 3, "item": list("abcdef"), "amount": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]})
EXTRA = pl.DataFrame({"region": ["Region A"] * 4 + ["Region B"] * 4, "note": list("wxyzwxyz"), "value": [1.0] * 8})


def test_each_workbooks_one_named_tab_holds_its_table_and_block(tmp_path: Path) -> None:
    config = {
        "path": str(tmp_path / "*_202611.xlsx"),
        "file_name_from": "region",
        "sheets": [
            {
                "port": "lines",
                "sheet": "*",
                "sheet_name_from_port": {"port": "label", "column": "tab"},
                "blocks": [{"port": "extra", "gap_after_previous": 2}],
            }
        ],
    }
    run_tool(WriteExcel(), Ports({"lines": LINES, "extra": EXTRA, "label": pl.DataFrame({"tab": ["Nov 2026"]})}), config)
    for region, first in (("Region A", "a"), ("Region B", "d")):
        book = openpyxl.load_workbook(tmp_path / f"{region}_202611.xlsx")
        assert book.sheetnames == ["Nov 2026"]
        rows = [[cell.value for cell in row] for row in book["Nov 2026"].iter_rows()]
        assert rows[0:2] == [["item", "amount"], [first, rows[1][1]]] and rows[4:7] == [[None, None], [None, None], ["note", "value"]]
        assert len(rows) == 11


def test_with_sheet_name_from_blocks_stay_refused(tmp_path: Path) -> None:
    config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "lines", "sheet": "*", "sheet_name_from": "region", "blocks": [{"port": "extra", "gap_after_previous": 2}]}]}
    with pytest.raises(ConfigError, match="blocks"):
        run_tool(WriteExcel(), Ports({"lines": LINES, "extra": EXTRA}), config)


HEADER = {"bold": True, "border": "thin", "align": "center", "fill": "#DDEEFF"}


def heading_cells(tmp_path: Path, **extra: Any) -> tuple[Any, Any]:
    path = tmp_path / "b.xlsx"
    frame = pl.DataFrame({"label": ["x"], "value": [1.0]})
    entry = {"port": "t", "sheet": "T", "header": HEADER, "blank_headings": ["label"], **extra}
    run_tool(WriteExcel(), Ports({"t": frame}), {"path": str(path), "overwrite": True, "sheets": [entry]})
    sheet = openpyxl.load_workbook(path)["T"]
    return sheet["A1"], sheet["B1"]


def look(cell: Any) -> tuple[Any, ...]:
    return (cell.font.bold, cell.border.left.style, cell.border.bottom.style, cell.alignment.horizontal, cell.fill.fgColor.rgb)


def test_styled_blank_headings_share_the_heading_look_and_unstyled_ones_are_bare(tmp_path: Path) -> None:
    blank, neighbour = heading_cells(tmp_path, blank_headings_styled=True)
    assert blank.value is None and neighbour.value == "value"
    assert look(blank) == look(neighbour) == (True, "thin", "thin", "center", "FFDDEEFF")
    bare, _ = heading_cells(tmp_path)
    assert bare.value is None and look(bare) != look(neighbour) and not bare.font.bold


def test_styled_without_blank_headings_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="'blank_headings_styled'"):
        run_tool(WriteExcel(), Ports({"t": pl.DataFrame({"a": [1]})}), {"path": str(tmp_path / "c.xlsx"), "sheets": [{"port": "t", "sheet": "T", "blank_headings_styled": True}]})
