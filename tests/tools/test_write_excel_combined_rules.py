"""write_excel settings built separately, checked together.

The rules pinned here, each with its mirror:

- Streaming refuses heading labels and turned tables, which it cannot write the same way, and
  writes drop_empty_columns, a header height and fit_min_width exactly as the normal writer does.
- A 'sum_of' total reading a column that 'drop_empty_columns' leaves out of that workbook is
  refused before any file is written, naming the column; when the column has values in that
  workbook, the total is written.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel


def config(path: Path) -> dict[str, Any]:
    return {
        "path": str(path),
        "sheets": [
            {
                "port": "lines",
                "sheet": "Lines",
                "drop_empty_columns": [{"column": "fee"}],
                "blocks": [
                    {
                        "port": "total",
                        "gap_after_previous": 1,
                        "headings": False,
                        "formulas": [{"column": "fee", "sum_of": {"port": "lines"}}],
                    }
                ],
            }
        ],
    }


def test_a_total_of_a_dropped_column_is_refused_and_of_a_kept_one_written(tmp_path: Path) -> None:
    empty = pl.DataFrame({"line": ["a", "b"], "fee": [None, None]}, schema={"line": pl.String, "fee": pl.Float64})
    with pytest.raises((ConfigError, DataError), match="fee"):
        run_tool(WriteExcel(), Ports({"lines": empty, "total": pl.DataFrame({"line": ["Total"], "fee": [None]}, schema=empty.schema)}), config(tmp_path / "a.xlsx"))
    assert not (tmp_path / "a.xlsx").exists()
    kept = pl.DataFrame({"line": ["a", "b"], "fee": [1.5, 2.0]})
    run_tool(WriteExcel(), Ports({"lines": kept, "total": pl.DataFrame({"line": ["Total"], "fee": [3.5]})}), config(tmp_path / "b.xlsx"))
    assert openpyxl.load_workbook(tmp_path / "b.xlsx")["Lines"]["B5"].value == "=SUM('Lines'!$B$2:$B$3)"


ROWS = pl.DataFrame({"code": ["A", "B"], "amount": [1.5, 2.0], "note": [None, None]}, schema={"code": pl.String, "amount": pl.Float64, "note": pl.String})


@pytest.mark.parametrize(
    ("setting", "named"),
    [
        pytest.param({"heading_labels": [{"column": "amount", "label": "Amount"}]}, "heading_labels", id="labels"),
        pytest.param({"heading_labels_from": "labels"}, "heading_labels_from", id="labels_from"),
        pytest.param({"orientation": "columns"}, "orientation", id="turned"),
    ],
)
def test_streaming_refuses_what_it_cannot_write_alike(tmp_path: Path, setting: dict[str, Any], named: str) -> None:
    frames = {"rows": ROWS, "labels": pl.DataFrame({"column": ["amount"], "label": ["Amount"]})} if named == "heading_labels_from" else {"rows": ROWS}
    config = {"path": str(tmp_path / "a.xlsx"), "streaming": True, "sheets": [{"port": "rows", "sheet": "R", **setting}]}
    with pytest.raises(ConfigError, match=named):
        run_tool(WriteExcel(), Ports(frames), config)
    run_tool(WriteExcel(), Ports(frames), {**config, "streaming": False})


@pytest.mark.parametrize(
    "setting",
    [{"drop_empty_columns": [{"column": "note"}]}, {"header": {"bold": True, "height": 30}}, {"fit_widths": True, "fit_min_width": 12}],
    ids=["drop_empty", "header_height", "fit_min_width"],
)
def test_streaming_writes_new_layout_settings_as_the_normal_writer_does(tmp_path: Path, setting: dict[str, Any]) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).parent))
    from test_write_excel_streaming import assert_same_books, write_both

    normal, streamed = write_both(tmp_path, {"rows": ROWS}, {"sheets": [{"port": "rows", "sheet": "R", **setting}]})
    assert_same_books(normal / "pack.xlsx", streamed / "pack.xlsx")
