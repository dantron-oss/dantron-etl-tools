"""read_json with 'paths_from' and a port with no rows: a first run, with nothing saved yet.

The rules pinned here, each with its mirror:

- Under allow_empty: true, a port with no rows reads no file and gives a table with no rows: the
  columns column_types lists, then file_column, typed exactly as a read of one file holding the same
  records would be. With key_column, and with fields, the same. The mirror: one row still reads its file.
- Without allow_empty, no rows is refused, naming the port and saying to set allow_empty. read_csv
  and read_excel have no allow_empty: they refuse no rows as before, and their refusal does not
  mention a setting they lack.
- Refusals on the port's shape stay, rows or none: a missing column, or one that is not text, is
  refused under allow_empty with no rows too.
- The step says it read no file: a note on the step (so the run marks it), no file on the event's
  files read, and the viewer's step panel shows "no files" under Files read. The mirror: a step
  that read files lists them and does not say "no files"; a step without paths_from shows no
  Files read section at all.
- list_files on a folder that is not there yet, under allow_empty, gives no rows, so the whole first
  run (list_files, filter, read_json) finishes with an empty, typed table.
"""

import io
import json
import re
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import xlsxwriter

from dantron_etl import read_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.config import apply_defaults
from dantron_etl.trace import StepFailedError
from dantron_etl.tools.read_csv import ReadCsv
from dantron_etl.tools.read_excel import ReadExcel
from dantron_etl.tools.read_json import ReadJson
from dantron_etl.viewer.render import build

LISTED = {"port": "paths", "column": "path"}
TYPES = [
    {"column": "request", "type": "String"},
    {"column": "rows", "type": "Int64"},
    {"column": "amount", "type": "Decimal", "places": 2},
    {"column": "received_on", "type": "Date"},
]
RECORD = {"request": "4000", "rows": 3, "amount": "1234.56", "received_on": "2026-01-31"}


def _paths(*paths: str) -> Ports:
    return Ports({"paths": pl.DataFrame({"path": list(paths)}, schema={"path": pl.String})})


def _read(paths: Ports, **config: Any) -> Ports:
    return run_tool(ReadJson(), paths, {"paths_from": LISTED, "file_column": "night", **config})


def _refused(tool: Any, paths: Ports, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        run_tool(tool, paths, {"paths_from": LISTED, "file_column": "night", **config})
    return str(caught.value)


def _saved(folder: Path, content: Any) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.json").write_bytes(json.dumps(content).encode())
    return str(folder / "manifest.json")


class TestNoRowsUnderAllowEmpty:
    def test_no_rows_gives_the_columns_column_types_lists_then_file_column(self) -> None:
        result = _read(_paths(), allow_empty=True, column_types=TYPES)

        assert result["rows"].height == 0
        assert result["rows"].schema == pl.Schema(
            {"request": pl.String, "rows": pl.Int64, "amount": pl.Decimal(38, 2), "received_on": pl.Date, "night": pl.String}
        )

    def test_the_empty_table_is_typed_as_a_read_of_one_file_is(self, tmp_path: Path) -> None:
        one = _saved(tmp_path / "2026-01-31", [RECORD])

        read = _read(_paths(one), allow_empty=True, column_types=TYPES)["rows"]
        empty = _read(_paths(), allow_empty=True, column_types=TYPES)["rows"]

        assert read.height == 1
        assert empty.schema == read.schema

    def test_with_key_column_the_key_is_a_column_as_column_types_says(self, tmp_path: Path) -> None:
        keyed = [{"column": "file", "type": "String"}, {"column": "rows", "type": "Int64"}]
        one = _saved(tmp_path / "2026-01-31", {"page-0001.json": {"rows": 3}})

        read = _read(_paths(one), allow_empty=True, column_types=keyed, key_column="file")["rows"]
        empty = _read(_paths(), allow_empty=True, column_types=keyed, key_column="file")["rows"]

        assert read.rows() == [("page-0001.json", 3, one)]
        assert empty.height == 0 and empty.schema == read.schema

    def test_with_fields_and_key_column_the_key_comes_first_as_text(self, tmp_path: Path) -> None:
        settings = {
            "allow_empty": True,
            "key_column": "file",
            "fields": ["rows", "error"],
            "missing_columns": "fill_blank",
            "missing_everywhere": "fill_blank",
            "column_types": [{"column": "rows", "type": "Int64"}, {"column": "error", "type": "String"}],
        }
        one = _saved(tmp_path / "2026-01-31", {"page-0001.json": {"rows": 3}})

        read = _read(_paths(one), **settings)["rows"]
        empty = _read(_paths(), **settings)["rows"]

        assert read.rows() == [("page-0001.json", 3, None, one)]
        assert empty.height == 0 and empty.schema == read.schema
        assert empty.columns == ["file", "rows", "error", "night"]

    def test_the_mirror_one_row_still_reads_its_file(self, tmp_path: Path) -> None:
        one = _saved(tmp_path / "2026-01-31", [RECORD])

        result = _read(_paths(one), allow_empty=True, column_types=TYPES)

        assert result["rows"]["request"].to_list() == ["4000"]
        assert [read.name for read in result.files_read] == [one]
        assert result.notes == ()

    def test_no_rows_reads_no_file_and_says_so(self) -> None:
        result = _read(_paths(), allow_empty=True, column_types=TYPES)

        assert result.files_read == ()
        assert result.notes == (
            "read no file: port 'paths', named in 'paths_from', has no rows, and allow_empty: true gives a table "
            "with no rows",
        )

    @pytest.mark.parametrize("frame", [pl.DataFrame(schema={"other": pl.String}), pl.DataFrame(schema={"path": pl.Int64})])
    def test_a_port_of_the_wrong_shape_is_refused_with_no_rows_too(self, frame: pl.DataFrame) -> None:
        message = _refused(ReadJson(), Ports({"paths": frame}), allow_empty=True, column_types=TYPES)
        assert "path" in message and "paths" in message


class TestNoRowsRefused:
    def test_without_allow_empty_no_rows_is_refused_naming_allow_empty(self) -> None:
        message = _refused(ReadJson(), _paths())

        assert "names port 'paths', which has no rows, so there is no file to read" in message
        assert "set allow_empty: true where no file to read is a correct answer" in message

    def test_it_is_refused_when_the_inputs_are_checked_before_the_step_runs(self) -> None:
        tool = ReadJson()
        config = apply_defaults(tool.config_template(), {"paths_from": LISTED, "file_column": "night"})
        with pytest.raises(ConfigError, match="which has no rows"):
            tool.validate_inputs(_paths(), config)
        tool.validate_inputs(_paths(), {**config, "allow_empty": True, "column_types": TYPES})

    @pytest.mark.parametrize("tool", [ReadCsv(), ReadExcel()])
    def test_a_reader_without_allow_empty_refuses_as_before_and_names_no_such_setting(self, tool: Any) -> None:
        settings = {"sheet": "Data"} if isinstance(tool, ReadExcel) else {}

        message = _refused(tool, _paths(), **settings)

        assert "names port 'paths', which has no rows" in message
        assert "allow_empty" not in message

    def test_the_mirror_read_csv_and_read_excel_still_read_one_row(self, tmp_path: Path) -> None:
        (tmp_path / "a.csv").write_bytes(b"invoice\nINV-1\n")
        packed = io.BytesIO()
        with xlsxwriter.Workbook(packed, {"in_memory": True}) as workbook:
            workbook.add_worksheet("Data").write_row(0, 0, ["invoice"])
            workbook.worksheets()[0].write_row(1, 0, ["INV-2"])
        (tmp_path / "a.xlsx").write_bytes(packed.getvalue())

        csv = run_tool(ReadCsv(), _paths(str(tmp_path / "a.csv")), {"paths_from": LISTED, "file_column": "f"})
        excel = run_tool(ReadExcel(), _paths(str(tmp_path / "a.xlsx")), {"paths_from": LISTED, "file_column": "f", "sheet": "Data"})

        assert csv["rows"]["invoice"].to_list() == ["INV-1"]
        assert excel["rows"]["invoice"].to_list() == ["INV-2"]


def _first_run_flow(root: Path) -> Path:
    path = root / "pipelines" / "saved.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"name: saved\nsteps:\n"
        b"  - id: listed\n    tool: list_files\n    config: {paths_matching: 'saved/*/manifest.json', allow_empty: true}\n"
        b"  - id: done\n    tool: filter\n    config: {predicate: \"[bytes] > 0\"}\n    inputs: {rows: listed.rows}\n"
        b"  - id: read\n    tool: read_json\n"
        b"    config:\n      paths_from: {port: paths, column: path}\n      file_column: night\n"
        b"      key_column: file\n      allow_empty: true\n"
        b"      column_types: [{column: file, type: String}, {column: rows, type: Int64}]\n"
        b"    inputs: {paths: done.true}\n"
        b"  - id: check\n    tool: assert_rows\n    config: {predicate: \"[rows] >= 0\", allow_empty: true}\n    inputs: {rows: read.rows}\n",
    )
    return path


def _detail(page: str, step_id: str) -> str:
    found = re.search(rf'<section class="detail[^"]*" data-step="{step_id}"(.*?)</section>', page, re.DOTALL)
    assert found is not None
    return found.group(1)


def _files_read_section(detail: str) -> str | None:
    found = re.search(r'<h5 class="caps">Files read</h5>(.*?)(?:<h5|$)', detail, re.DOTALL)
    return None if found is None else found.group(1)


class TestAFirstRun:
    def test_a_folder_not_there_yet_gives_an_empty_typed_table_and_the_step_says_no_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        spec = read_pipeline(_first_run_flow(tmp_path))

        trace = run_pipeline(spec, base_dir=tmp_path)

        assert not (tmp_path / "saved").exists()
        assert trace.frame("read.rows").height == 0
        assert trace.frame("read.rows").schema == pl.Schema({"file": pl.String, "rows": pl.Int64, "night": pl.String})
        event = trace.event("read")
        assert event.files_read == ()
        assert event.level == "warning"
        assert any(note.startswith("read no file: port 'paths'") for note in event.notes)
        section = _files_read_section(_detail(build(spec, trace, None), "read"))
        assert section is not None and "no files" in section and "<table" not in section

    def test_the_mirror_a_later_run_lists_the_files_and_says_nothing_of_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        _saved(tmp_path / "saved" / "2026-01-31", {"page-0001.json": {"rows": 3}})
        spec = read_pipeline(_first_run_flow(tmp_path))

        trace = run_pipeline(spec, base_dir=tmp_path)

        assert trace.frame("read.rows").rows() == [("page-0001.json", 3, "saved/2026-01-31/manifest.json")]
        assert not any(note.startswith("read no file") for note in trace.event("read").notes)
        section = _files_read_section(_detail(build(spec, trace, None), "read"))
        assert section is not None and "no files" not in section
        assert "saved/2026-01-31/manifest.json" in section

    def test_a_read_that_failed_is_not_shown_as_no_files(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        _saved(tmp_path / "saved" / "2026-01-31", ["not an object"])
        spec = read_pipeline(_first_run_flow(tmp_path))

        with pytest.raises(StepFailedError) as caught:
            run_pipeline(spec, base_dir=tmp_path)

        trace = caught.value.trace
        assert trace.event("read").level == "error" and trace.event("read").inputs[0].rows == 1
        assert _files_read_section(_detail(build(spec, trace, None), "read")) is None

    def test_a_step_without_paths_from_shows_no_files_read_section_even_with_an_empty_input(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        spec = read_pipeline(_first_run_flow(tmp_path))
        trace = run_pipeline(spec, base_dir=tmp_path)
        page = build(spec, trace, None)
        assert trace.event("done").inputs[0].rows == 0
        assert _files_read_section(_detail(page, "done")) is None
        assert _files_read_section(_detail(page, "listed")) is None
