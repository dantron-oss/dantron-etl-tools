"""make_folders: a writer makes its missing output folder, and the folders above it, when asked.

The rules pinned here, each with its mirror:

- Left out, a path whose folder is missing is refused when the settings are checked, and nothing is
  made: write_csv, write_excel and write_pdf. With make_folders: true the folder, and every missing
  folder above it, is made and the file written into it. An existing folder keeps what it holds.
- The folder is made only after every check has passed, just before the first write: a step refused
  for any other reason (no rows, a value that cannot name a file, a template tab it may not replace,
  a bad setting) leaves no folder behind.
- A file standing where the folder, or a folder above it, must go is refused by name, with or
  without the setting, and nothing is written.
- With file_name_from, and with file_name_port, the one folder of the pattern is made.
- An address in storage (s3://) needs no folder: the setting is accepted and does nothing there.
- get_api's land_to and land_files' folder already make their last folder; with make_folders they
  make the missing folders above it too, and without it a missing parent is still refused. get_api
  refuses make_folders without land_to. A step refused before landing makes nothing.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi
from dantron_etl.tools.land_files import LandFiles
from dantron_etl.tools.write_csv import WriteCsv
from dantron_etl.tools.write_excel import WriteExcel
from dantron_etl.tools.write_pdf import WritePdf

ROWS = pl.DataFrame({"partner": ["Partner A", "Partner B"], "amount": [1234.56, -5.5]})
PDF_BLOCKS = [{"kind": "table", "port": "rows", "formats": [{"column": "amount", "decimals": 2}]}]


def _csv(path: Path, rows: pl.DataFrame = ROWS, **config: Any) -> Ports:
    return run_tool(WriteCsv(), Ports({"rows": rows}), {"path": str(path), **config})


def _excel(path: Path, rows: pl.DataFrame = ROWS, **config: Any) -> Ports:
    return run_tool(WriteExcel(), Ports({"rows": rows}), {"path": str(path), "sheets": [{"port": "rows", "sheet": "Lines"}], **config})


def _pdf(path: Path, rows: pl.DataFrame = ROWS, **config: Any) -> Ports:
    return run_tool(WritePdf(), Ports({"rows": rows}), {"path": str(path), "blocks": PDF_BLOCKS, **config})


WRITERS = {"csv": (_csv, ".csv"), "excel": (_excel, ".xlsx"), "pdf": (_pdf, ".pdf")}


@pytest.fixture(params=list(WRITERS))
def writer(request: pytest.FixtureRequest) -> tuple[Any, str]:
    return WRITERS[request.param]


class TestAMissingFolder:
    def test_left_out_a_missing_folder_is_refused_and_nothing_is_made(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        with pytest.raises(ConfigError, match="does not exist.*make_folders: true"):
            write(tmp_path / "2026-01" / f"ledger{ending}")
        assert list(tmp_path.iterdir()) == []

    def test_with_it_the_folder_and_every_one_above_it_is_made(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        target = tmp_path / "out" / "2026" / "01" / f"ledger{ending}"
        result = write(target, make_folders=True)
        assert target.is_file() and target.stat().st_size > 0
        assert result["written"].rows() == [(str(target), "written")]

    def test_an_existing_folder_keeps_what_it_holds(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        (tmp_path / "out").mkdir()
        (tmp_path / "out" / "notes.txt").write_bytes(b"kept")
        write(tmp_path / "out" / f"ledger{ending}", make_folders=True)
        assert sorted(path.name for path in (tmp_path / "out").iterdir()) == [f"ledger{ending}", "notes.txt"]
        assert (tmp_path / "out" / "notes.txt").read_bytes() == b"kept"

    def test_the_same_file_from_a_made_folder_as_from_an_existing_one(self, tmp_path: Path) -> None:
        (tmp_path / "there").mkdir()
        _csv(tmp_path / "there" / "ledger.csv")
        _csv(tmp_path / "made" / "ledger.csv", make_folders=True)
        assert (tmp_path / "made" / "ledger.csv").read_bytes() == (tmp_path / "there" / "ledger.csv").read_bytes()


class TestOnlyWhenAsked:
    def test_without_it_a_folder_gone_by_the_time_the_step_writes_is_not_made(self, tmp_path: Path) -> None:
        """The folder is checked when the settings are; if it goes before the write, the write fails rather than make it."""
        (tmp_path / "out").mkdir()
        tool = WriteCsv()
        settings = {"path": str(tmp_path / "out" / "ledger.csv"), "delimiter": ",", "overwrite": False, "allow_empty": False}
        tool.validate_config(settings)
        (tmp_path / "out").rmdir()
        with pytest.raises(OSError):
            tool.execute(Ports({"rows": ROWS}), settings)
        assert list(tmp_path.iterdir()) == []
        tool.execute(Ports({"rows": ROWS}), {**settings, "make_folders": True})
        assert (tmp_path / "out" / "ledger.csv").is_file()


class TestRefusedStepsMakeNothing:
    def test_no_rows_refuses_the_step_and_leaves_no_folder(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        with pytest.raises(DataError):
            write(tmp_path / "out" / "2026-01" / f"ledger{ending}", rows=ROWS.head(0), make_folders=True)
        assert list(tmp_path.iterdir()) == []

    def test_a_bad_setting_refuses_the_step_and_leaves_no_folder(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="delimiter"):
            _csv(tmp_path / "out" / "ledger.csv", delimiter="ab", make_folders=True)
        assert list(tmp_path.iterdir()) == []

    def test_a_value_that_cannot_name_a_file_leaves_no_folder(self, tmp_path: Path) -> None:
        rows = ROWS.with_columns(pl.Series("file", ["ok", "a/b"]))
        with pytest.raises(DataError, match="as file names"):
            _csv(tmp_path / "out" / "*.csv", rows=rows, file_name_from="file", make_folders=True)
        assert list(tmp_path.iterdir()) == []

    def test_a_template_tab_it_may_not_replace_is_refused_as_it_runs_and_leaves_no_folder(self, tmp_path: Path) -> None:
        template = tmp_path / "template.xlsx"
        book = openpyxl.Workbook()
        book.active.title = "Lines"
        book.save(template)
        rows = ROWS.with_columns(pl.lit("ledger_2026-01").alias("file"))
        with pytest.raises(ConfigError, match="Lines"):
            _excel(tmp_path / "out" / "*.xlsx", rows=rows, file_name_from="file", template=str(template), make_folders=True)
        assert sorted(path.name for path in tmp_path.iterdir()) == ["template.xlsx"]


class TestAFileInTheWay:
    def test_a_file_where_the_folder_goes_is_refused_with_or_without_the_setting(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        (tmp_path / "out").write_bytes(b"a file")
        with pytest.raises(ConfigError, match="'.*out' is a file, not a folder"):
            write(tmp_path / "out" / f"ledger{ending}", make_folders=True)
        with pytest.raises(ConfigError, match="does not exist"):
            write(tmp_path / "out" / f"ledger{ending}")
        assert (tmp_path / "out").read_bytes() == b"a file"

    def test_a_file_where_a_folder_above_it_goes_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "out").write_bytes(b"a file")
        with pytest.raises(ConfigError, match="is a file, not a folder"):
            _csv(tmp_path / "out" / "2026" / "01" / "ledger.csv", make_folders=True)
        assert (tmp_path / "out").read_bytes() == b"a file"


class TestOneFolderOfAPattern:
    def test_file_name_from_makes_the_folder_of_the_pattern(self, tmp_path: Path) -> None:
        rows = ROWS.with_columns(pl.Series("file", ["North", "South"]))
        _csv(tmp_path / "out" / "2026-01" / "*.csv", rows=rows, file_name_from="file", make_folders=True)
        assert sorted(path.name for path in (tmp_path / "out" / "2026-01").iterdir()) == ["North.csv", "South.csv"]

    def test_mirror_file_name_from_without_it_is_refused(self, tmp_path: Path) -> None:
        rows = ROWS.with_columns(pl.Series("file", ["North", "South"]))
        with pytest.raises(ConfigError, match="does not exist"):
            _csv(tmp_path / "out" / "*.csv", rows=rows, file_name_from="file")
        assert list(tmp_path.iterdir()) == []

    def test_a_workbook_per_value_and_a_pdf_named_from_a_port(self, tmp_path: Path) -> None:
        rows = ROWS.with_columns(pl.Series("file", ["North", "South"]))
        _excel(tmp_path / "books" / "*.xlsx", rows=rows, file_name_from="file", make_folders=True)
        assert sorted(path.name for path in (tmp_path / "books").iterdir()) == ["North.xlsx", "South.xlsx"]
        period = pl.DataFrame({"file": ["ledger_2026-01"]})
        settings = {
            "path": str(tmp_path / "pdfs" / "2026-01" / "*.pdf"),
            "file_name_from": "file",
            "file_name_port": "period",
            "blocks": PDF_BLOCKS,
            "make_folders": True,
        }
        run_tool(WritePdf(), Ports({"rows": ROWS, "period": period}), settings)
        assert [path.name for path in (tmp_path / "pdfs" / "2026-01").iterdir()] == ["ledger_2026-01.pdf"]

    def test_the_check_of_the_folder_at_run_time_holds_for_a_pattern_too(self, tmp_path: Path) -> None:
        """Checked again as the step runs: a folder removed between loading and running is still refused."""
        rows = ROWS.with_columns(pl.Series("file", ["North", "South"]))
        (tmp_path / "out").mkdir()
        tool = WriteCsv()
        settings = {"path": str(tmp_path / "out" / "*.csv"), "file_name_from": "file", "delimiter": ",", "overwrite": False,
                    "allow_empty": False, "clear_matching_files": False}
        tool.validate_config(settings)
        (tmp_path / "out").rmdir()
        with pytest.raises(ConfigError, match="does not exist"):
            tool.validate_inputs(Ports({"rows": rows}), settings)
        tool.validate_inputs(Ports({"rows": rows}), {**settings, "make_folders": True})
        assert list(tmp_path.iterdir()) == [], "checking makes nothing"


class TestInStorage:
    def test_the_setting_is_accepted_and_does_nothing_for_an_address(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
        moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")
        for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.chdir(tmp_path)
        with moto.mock_aws():
            client = boto3.client("s3", region_name="us-east-1")
            client.create_bucket(Bucket="example-bucket")
            run_tool(WriteCsv(), Ports({"rows": ROWS}), {"path": "s3://example-bucket/new/2026-01/ledger.csv", "make_folders": True})
            keys = [item["Key"] for item in client.list_objects_v2(Bucket="example-bucket")["Contents"]]
        assert keys == ["new/2026-01/ledger.csv"], "one object, and no empty 'folder' objects beside it"
        # An address read as a local path would make 's3:/example-bucket/new/2026-01' in the working folder.
        assert list(tmp_path.iterdir()) == [], "no folder was made on this computer"


class TestLandingFolders:
    def test_land_to_with_a_missing_parent_is_refused_without_it_and_made_with_it(self, api_server: Any, tmp_path: Path) -> None:
        api_server.answer("/rates", raw=b'{"data": [{"region": "North", "rate": 1.25}]}')
        config = {"url": api_server.url("/rates"), "records_at": "data", "land_to": str(tmp_path / "landed" / "2026-01" / "rates")}
        with pytest.raises(ConfigError, match="does not exist.*make_folders: true"):
            run_tool(GetApi(), Ports({}), config)
        assert api_server.requests == [] and list(tmp_path.iterdir()) == []
        run_tool(GetApi(), Ports({}), {**config, "make_folders": True})
        assert sorted(path.name for path in (tmp_path / "landed" / "2026-01" / "rates").iterdir()) == [
            "landing.json", "manifest.json", "page-0001.json"
        ]

    def test_get_api_refused_before_landing_makes_no_folder(self, api_server: Any, tmp_path: Path) -> None:
        api_server.answer("/rates", raw=b'{"other": []}')
        config = {"url": api_server.url("/rates"), "records_at": "data", "land_to": str(tmp_path / "landed" / "rates"), "make_folders": True}
        with pytest.raises((ConfigError, DataError)):
            run_tool(GetApi(), Ports({}), config)
        assert list(tmp_path.iterdir()) == []

    def test_get_api_refuses_make_folders_without_land_to(self, api_server: Any) -> None:
        with pytest.raises(ConfigError, match="'make_folders' only with 'land_to'"):
            run_tool(GetApi(), Ports({}), {"url": api_server.url("/rates"), "make_folders": True})

    def test_land_to_under_a_file_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        (tmp_path / "landed").write_bytes(b"a file")
        config = {"url": api_server.url("/rates"), "land_to": str(tmp_path / "landed" / "2026-01" / "rates"), "make_folders": True}
        with pytest.raises(ConfigError, match="is a file, not a folder"):
            run_tool(GetApi(), Ports({}), config)
        assert api_server.requests == []

    def _files(self, *paths: Path) -> Ports:
        return Ports({"files": pl.DataFrame({"path": [str(path) for path in paths]}, schema={"path": pl.String})})

    def test_land_files_with_a_missing_parent_is_refused_without_it_and_made_with_it(self, tmp_path: Path) -> None:
        source = tmp_path / "rates.csv"
        source.write_bytes(b"region,rate\nNorth,1.25\n")
        folder = tmp_path / "landed" / "2026-01" / "files"
        with pytest.raises(ConfigError, match="does not exist.*make_folders: true"):
            run_tool(LandFiles(), self._files(source), {"folder": str(folder)})
        assert not (tmp_path / "landed").exists()
        run_tool(LandFiles(), self._files(source), {"folder": str(folder), "make_folders": True})
        assert (folder / "rates.csv").read_bytes() == source.read_bytes()

    def test_land_files_refused_for_a_missing_source_makes_no_folder(self, tmp_path: Path) -> None:
        with pytest.raises(DataError, match="there is no file there"):
            run_tool(LandFiles(), self._files(tmp_path / "missing.csv"), {"folder": str(tmp_path / "landed" / "files"), "make_folders": True})
        assert list(tmp_path.iterdir()) == []

    def test_land_files_under_a_file_is_refused(self, tmp_path: Path) -> None:
        source = tmp_path / "rates.csv"
        source.write_bytes(b"region,rate\n")
        (tmp_path / "landed").write_bytes(b"a file")
        with pytest.raises(ConfigError, match="is a file, not a folder"):
            run_tool(LandFiles(), self._files(source), {"folder": str(tmp_path / "landed" / "2026" / "files"), "make_folders": True})
