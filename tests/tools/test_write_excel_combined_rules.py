"""write_excel settings built separately, checked together.

The rules pinned here, each with its mirror:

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
