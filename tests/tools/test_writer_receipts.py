"""What a writer hands on: a receipt naming each file it wrote or skipped.

The rules pinned here, each with its mirror:

- write_excel's and write_csv's 'written' port has one row per file, in the order written, with
  the path the step was given and 'written'.
- 'skip_file_when_empty' writes no workbook when its port has no rows for it, and says 'skipped';
  with rows, the workbook is written. A skipped workbook's empty tabs need no 'allow_empty'.
- A skipped workbook does not leave last run's file standing in for it: one file is removed (it
  needs 'overwrite'), and per-value files follow 'clear_matching_files'.
"""

from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.write_csv import WriteCsv
from dantron_etl.tools.write_excel import WriteExcel


def excel(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> list[dict[str, str]]:
    return run_tool(WriteExcel(), Ports(frames), config)["written"].to_dicts()


OVERVIEW = pl.DataFrame({"partner": ["A", "B"], "amount": [1.0, 2.0]})
DETAIL = pl.DataFrame({"partner": ["A"], "line": ["x"]})


def pack(path: Path, **extra: Any) -> dict[str, Any]:
    return {
        "path": str(path),
        "sheets": [{"port": "overview", "sheet": "Overview", "allow_empty": False}, {"port": "detail", "sheet": "Detail"}],
        **extra,
    }


class TestTheReceipt:
    def test_one_workbook_is_one_row(self, tmp_path: Path) -> None:
        assert excel({"overview": OVERVIEW, "detail": DETAIL}, pack(tmp_path / "a.xlsx")) == [{"path": str(tmp_path / "a.xlsx"), "status": "written"}]

    def test_one_row_per_workbook_in_the_order_written(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "p_*.xlsx"), "file_name_from": "partner", "sheets": [{"port": "overview", "sheet": "O"}]}
        assert excel({"overview": OVERVIEW}, config) == [
            {"path": str(tmp_path / "p_A.xlsx"), "status": "written"},
            {"path": str(tmp_path / "p_B.xlsx"), "status": "written"},
        ]

    def test_write_csv_names_each_file(self, tmp_path: Path) -> None:
        result = run_tool(WriteCsv(), Ports({"rows": OVERVIEW}), {"path": str(tmp_path / "r_*.csv"), "file_name_from": "partner"})
        assert result["written"]["path"].to_list() == [str(tmp_path / "r_A.csv"), str(tmp_path / "r_B.csv")]
        assert result["rows"].equals(OVERVIEW)


class TestSkipFileWhenEmpty:
    def test_an_empty_port_writes_no_workbook_and_says_skipped(self, tmp_path: Path) -> None:
        config = pack(tmp_path / "a.xlsx", skip_file_when_empty="overview")
        assert excel({"overview": OVERVIEW.head(0), "detail": DETAIL.head(0)}, config) == [{"path": str(tmp_path / "a.xlsx"), "status": "skipped"}]
        assert not (tmp_path / "a.xlsx").exists()

    def test_a_port_with_rows_writes_the_workbook(self, tmp_path: Path) -> None:
        config = pack(tmp_path / "a.xlsx", skip_file_when_empty="overview")
        config["sheets"][1]["allow_empty"] = True
        assert excel({"overview": OVERVIEW, "detail": DETAIL.head(0)}, config)[0]["status"] == "written"
        assert (tmp_path / "a.xlsx").exists()

    def test_last_runs_file_is_removed_not_left_standing_in(self, tmp_path: Path) -> None:
        excel({"overview": OVERVIEW, "detail": DETAIL}, pack(tmp_path / "a.xlsx"))
        config = pack(tmp_path / "a.xlsx", skip_file_when_empty="overview", overwrite=True)
        assert excel({"overview": OVERVIEW.head(0), "detail": DETAIL}, config)[0]["status"] == "skipped"
        assert not (tmp_path / "a.xlsx").exists()

    def test_without_overwrite_last_runs_file_stops_the_run_as_before(self, tmp_path: Path) -> None:
        excel({"overview": OVERVIEW, "detail": DETAIL}, pack(tmp_path / "a.xlsx"))
        with pytest.raises(ConfigError):
            excel({"overview": OVERVIEW.head(0), "detail": DETAIL}, pack(tmp_path / "a.xlsx", skip_file_when_empty="overview"))
        assert (tmp_path / "a.xlsx").exists()

    def test_per_value_a_workbook_with_no_key_rows_is_skipped_and_the_others_written(self, tmp_path: Path) -> None:
        detail = pl.DataFrame({"partner": ["A", "C"], "line": ["x", "y"]})
        config = {
            "path": str(tmp_path / "p_*.xlsx"),
            "file_name_from": "partner",
            "skip_file_when_empty": "overview",
            "sheets": [{"port": "overview", "sheet": "Overview"}, {"port": "detail", "sheet": "Detail", "allow_empty": True}],
        }
        assert [row["status"] for row in excel({"overview": OVERVIEW, "detail": detail}, config)] == ["written", "written", "skipped"]
        assert sorted(path.name for path in tmp_path.glob("*.xlsx")) == ["p_A.xlsx", "p_B.xlsx"]

    def test_per_value_a_skipped_workbooks_old_file_follows_clear_matching_files(self, tmp_path: Path) -> None:
        (tmp_path / "p_C.xlsx").write_bytes(b"last month")
        detail = pl.DataFrame({"partner": ["A", "C"], "line": ["x", "y"]})
        config = {
            "path": str(tmp_path / "p_*.xlsx"),
            "file_name_from": "partner",
            "skip_file_when_empty": "overview",
            "sheets": [{"port": "overview", "sheet": "Overview"}, {"port": "detail", "sheet": "Detail", "allow_empty": True}],
        }
        with pytest.raises(ConfigError, match="p_C.xlsx"):
            excel({"overview": OVERVIEW, "detail": detail}, config)
        excel({"overview": OVERVIEW, "detail": detail}, {**config, "clear_matching_files": True})
        assert not (tmp_path / "p_C.xlsx").exists()

    def test_a_port_that_makes_no_table_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="'skip_file_when_empty'"):
            excel({"overview": OVERVIEW, "detail": DETAIL}, pack(tmp_path / "a.xlsx", skip_file_when_empty="nowhere"))


class TestPathsAsGiven:
    """A receipt names each file as the step was given it, with the value in place of the '*', never
    re-spelt by the computer: on Windows that would turn every '/' into '\\', and here './' would go.
    So a receipt, and package_files' 'source' taken from it, reads the same on every system."""

    def test_each_writer_names_its_files_as_given(self, tmp_path: Path) -> None:
        from dantron_etl.tools.write_pdf import WritePdf

        given = f"{tmp_path}/./p_*"
        csv = run_tool(WriteCsv(), Ports({"rows": OVERVIEW}), {"path": given + ".csv", "file_name_from": "partner"})["written"]
        book = excel({"overview": OVERVIEW}, {"path": given + ".xlsx", "file_name_from": "partner", "sheets": [{"port": "overview", "sheet": "O"}]})
        pdf = run_tool(WritePdf(), Ports({"overview": OVERVIEW}), {
            "path": given + ".pdf", "file_name_from": "partner", "blocks": [{"kind": "table", "port": "overview", "formats": [{"column": "amount", "decimals": 2}]}],
        })["written"]
        assert csv["path"].to_list() == [f"{tmp_path}/./p_A.csv", f"{tmp_path}/./p_B.csv"]
        assert [row["path"] for row in book] == [f"{tmp_path}/./p_A.xlsx", f"{tmp_path}/./p_B.xlsx"]
        assert pdf["path"].to_list() == [f"{tmp_path}/./p_A.pdf", f"{tmp_path}/./p_B.pdf"]

    def test_package_files_names_each_source_as_given(self, tmp_path: Path) -> None:
        from dantron_etl.tools.package_files import PackageFiles

        (tmp_path / "a.csv").write_text("x\n")
        files = pl.DataFrame({"path": [f"{tmp_path}/./a.csv"], "status": ["written"]})
        bundled = run_tool(PackageFiles(), Ports({"files": files}), {"folder": str(tmp_path / "bundle")})["bundled"]
        assert bundled["source"].to_list() == [f"{tmp_path}/./a.csv"]
