"""Two small rules from rebuilding weekly outputs.

The rules pinned here, each with its mirror:

- cast_columns reads a bare date as its midnight when the type is Datetime, and accepts a space or
  a 'T' before the time; text in another form is still refused.
- A single-file writer that skips its file removes last run's copy at its path and says 'removed';
  with no copy there it says 'skipped'. write_pdf's allow_empty now works without file_name_from.
- package_files leaves out a 'removed' row as it does a 'skipped' one.
"""

from datetime import datetime
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import DataError, Ports, run_tool
from dantron_etl.tools.cast_columns import CastColumns
from dantron_etl.tools.package_files import PackageFiles
from dantron_etl.tools.write_excel import WriteExcel
from dantron_etl.tools.write_pdf import WritePdf


class TestMidnight:
    def cast(self, values: list[str | None]) -> list[Any]:
        frame = pl.DataFrame({"at": values}, schema={"at": pl.String})
        return run_tool(CastColumns(), Ports({"rows": frame}), {"columns": [{"column": "at", "type": "Datetime"}]})["rows"]["at"].to_list()

    def test_a_bare_date_is_its_midnight_beside_times_written_with_a_space_or_a_t(self) -> None:
        assert self.cast(["2026-01-05", "2026-01-05T10:30:00", "2026-01-05 10:30:00", None]) == [
            datetime(2026, 1, 5), datetime(2026, 1, 5, 10, 30), datetime(2026, 1, 5, 10, 30), None
        ]

    @pytest.mark.parametrize("value", ["05/01/2026", "2026-1-5", "2026-01-05 noon"])
    def test_text_in_another_form_is_still_refused(self, value: str) -> None:
        with pytest.raises(DataError, match="does not read as Datetime"):
            self.cast([value])


FINDINGS = pl.DataFrame({"finding": ["late"], "amount": [1.5]})


class TestRemoved:
    def excel(self, path: Path, rows: pl.DataFrame) -> list[dict[str, Any]]:
        config = {"path": str(path), "overwrite": True, "skip_file_when_empty": "f", "sheets": [{"port": "f", "sheet": "F", "allow_empty": True}]}
        return run_tool(WriteExcel(), Ports({"f": rows}), config)["written"].to_dicts()

    def pdf(self, path: Path, rows: pl.DataFrame) -> list[dict[str, Any]]:
        block = {"kind": "table", "port": "f", "allow_empty": True, "formats": [{"column": "amount", "decimals": 2}]}
        config = {"path": str(path), "overwrite": True, "allow_empty": True, "blocks": [block]}
        return run_tool(WritePdf(), Ports({"f": rows}), config)["written"].to_dicts()

    @pytest.mark.parametrize("writer", ["excel", "pdf"])
    def test_a_skipped_file_removes_last_runs_copy_and_says_so_and_with_none_says_skipped(self, tmp_path: Path, writer: str) -> None:
        write = getattr(self, writer)
        path = tmp_path / ("findings.xlsx" if writer == "excel" else "findings.pdf")
        assert write(path, FINDINGS)[0]["status"] == "written" and path.exists()
        assert write(path, FINDINGS.head(0)) == [{"path": str(path), "status": "removed"}]
        assert not path.exists()
        assert write(path, FINDINGS.head(0)) == [{"path": str(path), "status": "skipped"}]

    def test_package_files_leaves_out_removed_rows_like_skipped_ones(self, tmp_path: Path) -> None:
        kept = tmp_path / "kept.csv"
        kept.write_bytes(b"a\n1\n")
        files = pl.DataFrame({"path": [str(kept), str(tmp_path / "gone.xlsx"), str(tmp_path / "never.pdf")], "status": ["written", "removed", "skipped"]})
        bundled = run_tool(PackageFiles(), Ports({"files": files}), {"folder": str(tmp_path / "bundle")})["bundled"]
        assert bundled["bundled"].to_list() == ["kept.csv"]
