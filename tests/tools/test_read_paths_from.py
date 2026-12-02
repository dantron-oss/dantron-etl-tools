"""read_excel, read_csv and read_json with 'paths_from': the files to read come from the rows of a port.

The rules pinned here, each with its mirror:

- list_files, then filter, then read_excel reads exactly the files the filter kept, plain files and
  files inside zip archives alike, with 'columns' picking one column from all of them.
- A port naming the same files as a pattern gives the same rows and the same records of each file
  read (rows, SHA-256); only file_column differs: the path as the row wrote it, not the name from the
  pattern's folder. Files are read in the rows' order, not name order.
- A row naming a plain file and a row naming a file inside a zip archive are both read.
- No rows is refused, naming the port; one row is read. A null or blank path, a path given twice, a
  pattern, a path with the wrong ending, a lock file, a lock file beside a listed workbook, a file
  that is not there, an archive or entry that is not there, and an empty CSV or JSON file are
  refused, naming them. A missing or non-text column is refused, naming the port.
- Exactly one of 'path', 'paths_matching' and 'paths_from'; file_column is required with
  'paths_from'. The port is the step's one input port, and none without 'paths_from'.
- A relative path is read from the folder the run started in, as list_files lists it.
- An 's3://' address in a row is read as the object.
- A preview saves each file read, as for a pattern read.
"""

import hashlib
import io
import json
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import xlsxwriter

from dantron_etl import read_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, DataError, FileRead, Ports, run_tool
from dantron_etl.contract import input_ports_for
from dantron_etl.tools.read_csv import ReadCsv
from dantron_etl.tools.read_excel import ReadExcel
from dantron_etl.tools.read_json import ReadJson
from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.runs import RUN_FILE, execute

LISTED = {"port": "paths", "column": "path"}


def _workbook_bytes(rows: list[list[Any]], sheet: str = "Data") -> bytes:
    packed = io.BytesIO()
    with xlsxwriter.Workbook(packed, {"in_memory": True}) as workbook:
        worksheet = workbook.add_worksheet(sheet)
        for index, row in enumerate(rows):
            worksheet.write_row(index, 0, row)
    return packed.getvalue()


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _zip(path: Path, members: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def _paths(*paths: Any) -> Ports:
    return Ports({"paths": pl.DataFrame({"path": list(paths)}, schema={"path": pl.String})})


def _excel(paths: Ports, **config: Any) -> Ports:
    return run_tool(ReadExcel(), paths, {"paths_from": LISTED, "file_column": "file", "sheet": "Data", **config})


def _refused(tool: Any, paths: Ports, config: dict[str, Any], error: type[Exception] = ConfigError) -> str:
    with pytest.raises(error) as caught:
        run_tool(tool, paths, {"paths_from": LISTED, "file_column": "file", **config})
    return str(caught.value)


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    """Two ledgers on their own (one made by hand, with a note), one in a zip archive, and one other workbook."""
    folder = tmp_path / "in"
    _write(folder / "ledger_2026-01.xlsx", _workbook_bytes([["invoice", "amount"], ["INV-1", 1234.56]]))
    _write(folder / "ledger_2026-02.xlsx", _workbook_bytes([["invoice", "amount", "note"], ["INV-2", 100.1, "by hand"]]))
    _write(folder / "rates.xlsx", _workbook_bytes([["currency", "rate"], ["EUR", 1.1]]))
    _zip(folder / "sent.zip", {"ledger_2026-03.xlsx": _workbook_bytes([["amount", "invoice"], [-50.0, "INV-3"]])})
    return folder


class TestListThenFilterThenRead:
    def test_the_files_the_filter_keeps_are_read_and_no_other(self, inbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = inbox.parent
        monkeypatch.chdir(root)
        pipeline = _write(
            root / "pipelines" / "pick.yaml",
            b"name: pick\nsteps:\n"
            b"  - id: patterns\n    tool: list_to_rows\n"
            b"    config: {values: ['in/*.xlsx', 'in/*.zip!*.xlsx'], column: pattern}\n"
            b"  - id: listed\n    tool: list_files\n    config: {patterns_from: patterns}\n"
            b"    inputs: {patterns: patterns.rows}\n"
            b"  - id: pick\n    tool: filter\n    config: {predicate: \"regex_match([name], '^ledger_')\"}\n"
            b"    inputs: {rows: listed.rows}\n"
            b"  - id: read\n    tool: read_excel\n"
            b"    config: {paths_from: {port: paths, column: path}, sheet: Data, columns: [invoice], file_column: file}\n"
            b"    inputs: {paths: pick.true}\n"
            b"  - id: check\n    tool: assert_rows\n    config: {predicate: \"[invoice] != ''\"}\n    inputs: {rows: read.rows}\n",
        )

        trace = run_pipeline(read_pipeline(pipeline), base_dir=root)

        assert trace.frame("read.rows").rows() == [
            ("INV-1", "in/ledger_2026-01.xlsx"),
            ("INV-2", "in/ledger_2026-02.xlsx"),
            ("INV-3", "in/sent.zip!ledger_2026-03.xlsx"),
        ]
        assert [read.name for read in trace.event("read").files_read] == [
            "in/ledger_2026-01.xlsx",
            "in/ledger_2026-02.xlsx",
            "in/sent.zip!ledger_2026-03.xlsx",
        ]


class TestTheSameAsAPattern:
    def test_a_port_naming_the_files_a_pattern_matches_gives_the_same_rows_and_records(self, inbox: Path) -> None:
        by_pattern = run_tool(
            ReadExcel(),
            Ports(),
            {"paths_matching": str(inbox / "ledger_*.xlsx"), "file_column": "file", "sheet": "Data", "columns": ["invoice", "amount"]},
        )
        listed = [str(inbox / "ledger_2026-01.xlsx"), str(inbox / "ledger_2026-02.xlsx")]
        by_port = _excel(_paths(*listed), columns=["invoice", "amount"])

        assert by_port["rows"].drop("file").equals(by_pattern["rows"].drop("file"))
        assert by_pattern["rows"]["file"].to_list() == ["ledger_2026-01.xlsx", "ledger_2026-02.xlsx"]
        assert by_port["rows"]["file"].to_list() == listed
        assert [(read.sha256, read.rows) for read in by_port.files_read] == [(read.sha256, read.rows) for read in by_pattern.files_read]
        assert by_port.files_read[0] == FileRead(listed[0], hashlib.sha256(Path(listed[0]).read_bytes()).hexdigest(), 1)

    def test_files_are_read_in_the_rows_order(self, inbox: Path) -> None:
        rows = _excel(_paths(str(inbox / "ledger_2026-02.xlsx"), str(inbox / "ledger_2026-01.xlsx")), columns=["invoice"])["rows"]

        assert rows["invoice"].to_list() == ["INV-2", "INV-1"]

    def test_without_columns_workbooks_whose_columns_differ_are_refused_as_for_a_pattern(self, inbox: Path) -> None:
        message = _refused(ReadExcel(), _paths(str(inbox / "ledger_2026-01.xlsx"), str(inbox / "ledger_2026-02.xlsx")), {"sheet": "Data"}, DataError)

        assert "it has 'note' as well" in message


class TestPlainFileAndZipEntry:
    def test_a_plain_file_is_read(self, inbox: Path) -> None:
        assert _excel(_paths(str(inbox / "ledger_2026-01.xlsx")))["rows"].rows() == [("INV-1", 1234.56, str(inbox / "ledger_2026-01.xlsx"))]

    def test_a_file_inside_a_zip_archive_is_read(self, inbox: Path) -> None:
        entry = f"{inbox / 'sent.zip'}!ledger_2026-03.xlsx"

        result = _excel(_paths(entry), columns=["invoice", "amount"])

        assert result["rows"].rows() == [("INV-3", -50.0, entry)]
        with zipfile.ZipFile(inbox / "sent.zip") as archive:
            assert result.files_read[0].sha256 == hashlib.sha256(archive.read("ledger_2026-03.xlsx")).hexdigest()

    def test_an_entry_or_archive_that_is_not_there_is_refused_naming_it(self, inbox: Path) -> None:
        assert "found no file 'nope.xlsx' inside the archive" in _refused(
            ReadExcel(), _paths(f"{inbox / 'sent.zip'}!nope.xlsx"), {"sheet": "Data"}
        )
        assert "found no archive" in _refused(ReadExcel(), _paths(f"{inbox / 'gone.zip'}!a.xlsx"), {"sheet": "Data"})


class TestTheRows:
    def test_no_rows_is_refused_naming_the_port(self, inbox: Path) -> None:
        message = _refused(ReadExcel(), _paths(), {"sheet": "Data"})

        assert "port 'paths', which has no rows" in message

    def test_one_row_is_read(self, inbox: Path) -> None:
        assert _excel(_paths(str(inbox / "ledger_2026-01.xlsx")))["rows"].height == 1

    @pytest.mark.parametrize("value", [None, "", "  "])
    def test_a_null_or_blank_path_is_refused(self, inbox: Path, value: Any) -> None:
        message = _refused(ReadExcel(), _paths(str(inbox / "ledger_2026-01.xlsx"), value), {"sheet": "Data"}, DataError)

        assert "null or blank on 1 row(s)" in message

    def test_a_path_given_twice_is_refused(self, inbox: Path) -> None:
        one = str(inbox / "ledger_2026-01.xlsx")

        assert f"gives {one!r} on more than one row" in _refused(ReadExcel(), _paths(one, one), {"sheet": "Data"}, DataError)

    @pytest.mark.parametrize(
        ("path", "said"),
        [
            ("in/*.xlsx", "a pattern"),
            ("in/ledger_2026-0?.xlsx", "a pattern"),
            ("in/ledger.csv", "reads only .xlsx or .xls files"),
            ("in/sent.zip!ledger.csv", "reads only .xlsx or .xls files"),
            ("in/~$ledger_2026-01.xlsx", "lock file"),
            ("in/sent.zip!", "names the archive"),
            ("s3://", "no bucket"),
        ],
    )
    def test_a_path_that_cannot_name_one_workbook_is_refused(self, path: str, said: str) -> None:
        assert said in _refused(ReadExcel(), _paths(path), {"sheet": "Data"})

    def test_a_workbook_that_is_not_there_is_refused_naming_it(self, inbox: Path) -> None:
        gone = str(inbox / "ledger_2026-09.xlsx")

        assert f"found no file at '{gone}'" in _refused(ReadExcel(), _paths(gone), {"sheet": "Data"})

    def test_a_lock_file_beside_a_listed_workbook_is_refused(self, inbox: Path) -> None:
        _write(inbox / "~$ledger_2026-01.xlsx", b"\x00lock")

        assert "'~$ledger_2026-01.xlsx'" in _refused(ReadExcel(), _paths(str(inbox / "ledger_2026-01.xlsx")), {"sheet": "Data"})

    def test_a_missing_or_non_text_column_is_refused_naming_the_port(self) -> None:
        assert "not on input port 'paths'" in _refused(
            ReadExcel(), Ports({"paths": pl.DataFrame({"name": ["a.xlsx"]})}), {"sheet": "Data"}
        )
        assert "holds Int64, not text" in _refused(ReadExcel(), Ports({"paths": pl.DataFrame({"path": [1]})}), {"sheet": "Data"})

    def test_a_relative_path_is_read_from_the_folder_the_run_started_in(self, inbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(inbox.parent)

        assert _excel(_paths("in/ledger_2026-01.xlsx"))["rows"]["file"].to_list() == ["in/ledger_2026-01.xlsx"]


class TestTheSettings:
    @pytest.mark.parametrize(
        ("config", "said"),
        [
            ({"path": "a.xlsx", "paths_from": LISTED}, "'path' and 'paths_from' were given"),
            ({"paths_matching": "*.xlsx", "paths_from": LISTED, "file_column": "file"}, "'paths_matching' and 'paths_from' were given"),
            ({"paths_from": LISTED}, "'file_column' is required with 'paths_from'"),
            ({"paths_from": {"port": "paths"}, "file_column": "file"}, "column"),
        ],
    )
    def test_settings_that_cannot_work_are_refused_by_name(self, config: dict[str, Any], said: str) -> None:
        with pytest.raises(ConfigError) as caught:
            run_tool(ReadExcel(), _paths("a.xlsx"), {"sheet": "Data", **config})

        assert said in str(caught.value)

    @pytest.mark.parametrize("tool", [ReadExcel(), ReadCsv(), ReadJson()])
    def test_the_port_is_the_step_s_input_and_none_without_paths_from(self, tool: Any) -> None:
        assert input_ports_for(tool, {"paths_from": LISTED}) == ("paths",)
        assert input_ports_for(tool, {"paths_from": {"column": "path"}}) == ()
        assert input_ports_for(tool, {"path": "a"}) == ()


class TestCsvAndJson:
    def test_read_csv_reads_each_listed_file_and_records_it(self, tmp_path: Path) -> None:
        one = _write(tmp_path / "a.csv", b"invoice,amount\nINV-1,1234.56\n")
        two = _zip(tmp_path / "b.zip", {"x/b.csv": b"invoice\nINV-2\n"})
        paths = _paths(str(one), f"{two}!x/b.csv")

        result = run_tool(ReadCsv(), paths, {"paths_from": LISTED, "file_column": "file", "columns": ["invoice", "amount"], "missing_columns": "fill_blank"})

        assert result["rows"].rows() == [("INV-1", 1234.56, str(one)), ("INV-2", None, f"{two}!x/b.csv")]
        assert [read.rows for read in result.files_read] == [1, 1]

    def test_an_empty_csv_or_json_file_is_refused_naming_it(self, tmp_path: Path) -> None:
        empty_csv = _write(tmp_path / "a.csv", b"")
        empty_json = _write(tmp_path / "a.json", b"")

        assert f"found no bytes in '{empty_csv}'" in _refused(ReadCsv(), _paths(str(empty_csv)), {})
        assert f"found no bytes in '{empty_json}'" in _refused(ReadJson(), _paths(str(empty_json)), {})

    def test_read_json_reads_each_listed_file_in_row_order(self, tmp_path: Path) -> None:
        one = _write(tmp_path / "a.json", b'[{"invoice": "INV-1"}]')
        two = _write(tmp_path / "b.json", b'[{"invoice": "INV-2", "note": "x"}]')

        result = run_tool(ReadJson(), _paths(str(two), str(one)), {"paths_from": LISTED, "file_column": "file", "fields": ["invoice"]})

        assert result["rows"].rows() == [("INV-2", str(two)), ("INV-1", str(one))]
        assert [read.name for read in result.files_read] == [str(two), str(one)]

    def test_a_json_path_with_the_wrong_ending_is_refused(self) -> None:
        assert "reads only .json files" in _refused(ReadJson(), _paths("in/a.csv"), {})


class TestStorage:
    @pytest.fixture
    def aws(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
        """An empty bucket in moto's S3, with every AWS setting of this machine out of reach."""
        boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
        moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")
        config = _write(tmp_path / "aws_config", b"[profile reporting]\nregion = us-east-1\n")
        credentials = _write(tmp_path / "aws_credentials", b"[reporting]\naws_access_key_id = testing\naws_secret_access_key = testing\n")
        for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.setenv("HOME", str(tmp_path))
        with moto.mock_aws():
            client = boto3.client("s3", region_name="us-east-1")
            client.create_bucket(Bucket="example-bucket")
            yield client

    def test_an_address_in_a_row_is_read_as_the_object(self, aws: Any) -> None:
        aws.put_object(Bucket="example-bucket", Key="in/a.csv", Body=b"invoice\nINV-1\n")

        rows = run_tool(ReadCsv(), _paths("s3://example-bucket/in/a.csv"), {"paths_from": LISTED, "file_column": "file"})["rows"]

        assert rows.rows() == [("INV-1", "s3://example-bucket/in/a.csv")]
        assert "found no file at 's3://example-bucket/in/b.csv'" in _refused(ReadCsv(), _paths("s3://example-bucket/in/b.csv"), {})


class TestThePreview:
    def test_a_preview_saves_each_file_read(self, inbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = inbox.parent
        monkeypatch.chdir(root)
        _write(root / "etl-project.yaml", b"")
        _write(
            root / "pipelines" / "pick.yaml",
            b"name: pick\nsteps:\n"
            b"  - id: listed\n    tool: list_files\n    config: {paths_matching: 'in/ledger_*.xlsx'}\n"
            b"  - id: read\n    tool: read_excel\n"
            b"    config: {paths_from: {port: paths, column: path}, sheet: Data, columns: [invoice], file_column: file}\n"
            b"    inputs: {paths: listed.rows}\n"
            b"  - id: check\n    tool: assert_rows\n    config: {predicate: \"[invoice] != ''\"}\n    inputs: {rows: read.rows}\n",
        )
        loaded = load_project(root)

        record = execute(loaded, loaded.pipelines["pick"], "preview")

        assert record.outcome == "finished"
        written = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert written["files_read"]["read"] == [
            {"file": f"in/{name}", "rows": 1, "sha256": hashlib.sha256((inbox / name).read_bytes()).hexdigest()}
            for name in ("ledger_2026-01.xlsx", "ledger_2026-02.xlsx")
        ]
