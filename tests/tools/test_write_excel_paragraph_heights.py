"""write_excel notes tabs: 'paragraph_heights: estimate | auto'.

The rules pinned here, each with its mirror:

- 'auto' stores no height on a wrapped paragraph's row, so the spreadsheet fits it; left out
  ('estimate'), the long paragraph's row stores its counted height, as before.
- Either way the paragraphs wrap and sit at the top of their rows.
- A style's 'row_height', and the tab's 'row_height', still apply with 'auto'.
- 'paragraph_heights' on a tab that is not a notes tab is refused.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

LONG = "This workbook lists each region's monthly figures, one tab per month, with a summary tab at the front that adds them up and shows the change from the month before."
NOTES = pl.DataFrame({"text": ["Overview", LONG, None], "style": ["h2", "body", None]}, schema={"text": pl.String, "style": pl.String})


def sheet(tmp_path: Path, **entry: Any) -> Any:
    path = tmp_path / "a.xlsx"
    config = {"path": str(path), "overwrite": True, "sheets": [{"port": "n", "sheet": "Cover", "kind": "notes", "notes_width": 118, **entry}]}
    run_tool(WriteExcel(), Ports({"n": NOTES}), config)
    return openpyxl.load_workbook(path)["Cover"]


def heights(cover: Any) -> list[Any]:
    return [cover.row_dimensions[row].height for row in range(1, 4)]


def test_auto_stores_no_height_and_estimate_stores_the_counted_one(tmp_path: Path) -> None:
    assert heights(sheet(tmp_path, paragraph_heights="auto")) == [None, None, None]
    assert heights(sheet(tmp_path))[1] == 30.0
    assert heights(sheet(tmp_path, paragraph_heights="estimate"))[1] == 30.0


def test_either_way_the_paragraph_wraps_at_the_top_of_its_row(tmp_path: Path) -> None:
    for setting in ("auto", "estimate"):
        cell = sheet(tmp_path, paragraph_heights=setting)["A2"]
        assert (cell.alignment.wrap_text, cell.alignment.vertical) == (True, "top")


def test_a_styles_and_the_tabs_row_height_still_apply_with_auto(tmp_path: Path) -> None:
    path = tmp_path / "b.xlsx"
    config = {
        "path": str(path),
        "text_styles": {"h2": {"row_height": 24}},
        "sheets": [{"port": "n", "sheet": "Cover", "kind": "notes", "paragraph_heights": "auto"}],
    }
    run_tool(WriteExcel(), Ports({"n": NOTES}), config)
    assert heights(openpyxl.load_workbook(path)["Cover"]) == [24, None, None]
    assert heights(sheet(tmp_path, paragraph_heights="auto", row_height=18)) == [18, 18, 18]


def test_on_a_table_tab_it_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="'paragraph_heights'"):
        run_tool(WriteExcel(), Ports({"t": pl.DataFrame({"a": [1]})}), {"path": str(tmp_path / "c.xlsx"), "sheets": [{"port": "t", "sheet": "T", "paragraph_heights": "auto"}]})
