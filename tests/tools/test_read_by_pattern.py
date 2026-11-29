"""read_csv and read_excel with paths_matching: every file a pattern matches, read and stacked.

The rules the client agreed: a pattern matching nothing is refused, a file whose columns differ is
refused naming it, files are read in name order. A spreadsheet's lock file is refused, and each
file's name and hash is recorded in the saved run.
"""

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import xlsxwriter

from dantron_etl import read_pipeline, run_pipeline
from dantron_etl.preview import PAGE_NAME
from dantron_etl.authoring import ConfigError, DataError, FileRead, Ports, run_tool
from dantron_etl.chains.handoffs import Target, _file
from dantron_etl.tools.read_csv import ReadCsv
from dantron_etl.tools.read_excel import ReadExcel
from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.runs import RUN_FILE, execute


def _csv(folder: Path, name: str, text: str) -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf8")
    return path


def _read_csv(pattern: Path | str, **config: Any) -> Ports:
    return run_tool(ReadCsv(), Ports(), {"paths_matching": str(pattern), "file_column": "file", **config})


def _refused(error: type[Exception], pattern: Path | str, **config: Any) -> str:
    with pytest.raises(error) as raised:
        _read_csv(pattern, **config)
    return str(raised.value)


@pytest.fixture
def bank(tmp_path: Path) -> Path:
    """Three weeks of a bank file, written out of order, and two files the pattern must pass over."""
    folder = tmp_path / "in"
    _csv(folder, "bank_w2.csv", "id,amount\n3,30.5\n")
    _csv(folder, "bank_w1.csv", "id,amount\n1,10.0\n2,20.0\n")
    _csv(folder, "bank_w3.csv", "id,amount\n4,40.25\n")
    _csv(folder, "bank_w1.tsv", "id\tamount\n9\t90\n")
    _csv(folder, "other_w1.csv", "id,amount\n8,80\n")
    return folder


class TestEveryMatchingFileIsRead:
    def test_files_are_stacked_in_name_order_with_the_file_named_on_each_row(self, bank: Path) -> None:
        rows = _read_csv(bank / "bank_*.csv")["rows"]

        assert rows.to_dicts() == [
            {"id": 1, "amount": 10.0, "file": "bank_w1.csv"},
            {"id": 2, "amount": 20.0, "file": "bank_w1.csv"},
            {"id": 3, "amount": 30.5, "file": "bank_w2.csv"},
            {"id": 4, "amount": 40.25, "file": "bank_w3.csv"},
        ]

    def test_name_order_is_character_by_character(self, tmp_path: Path) -> None:
        """'b10' comes before 'b2', as on every computer; a reader who wants weeks in order names them so."""
        for name in ("b2.csv", "b10.csv", "b1.csv"):
            _csv(tmp_path, name, f"id\n{name}\n")

        assert _read_csv(tmp_path / "b*.csv")["rows"]["file"].to_list() == ["b1.csv", "b10.csv", "b2.csv"]

    def test_a_pattern_over_folders_names_each_file_from_the_fixed_folder(self, tmp_path: Path) -> None:
        _csv(tmp_path / "in" / "june", "bank.csv", "id\n1\n")
        _csv(tmp_path / "in" / "july", "bank.csv", "id\n2\n")

        rows = _read_csv(tmp_path / "in" / "*" / "bank.csv")["rows"]

        assert rows["file"].to_list() == ["july/bank.csv", "june/bank.csv"]

    def test_each_file_is_recorded_with_its_rows_and_the_hash_of_its_bytes(self, bank: Path) -> None:
        result = _read_csv(bank / "bank_*.csv")

        assert result.files_read == tuple(
            FileRead(name, hashlib.sha256((bank / name).read_bytes()).hexdigest(), rows)
            for name, rows in (("bank_w1.csv", 2), ("bank_w2.csv", 1), ("bank_w3.csv", 1))
        )

    def test_the_same_settings_apply_to_every_file(self, tmp_path: Path) -> None:
        _csv(tmp_path, "a.csv", "title\nid;code\n1;007\n")
        _csv(tmp_path, "b.csv", "title\nid;code\n2;010\n")

        rows = _read_csv(
            tmp_path / "*.csv", delimiter=";", skip_rows=1, column_types=[{"column": "code", "type": "String"}]
        )["rows"]

        assert rows["code"].to_list() == ["007", "010"]

    def test_a_file_with_only_a_header_adds_no_rows_and_takes_the_others_types(self, tmp_path: Path) -> None:
        _csv(tmp_path, "a.csv", "id,amount\n")
        _csv(tmp_path, "b.csv", "id,amount\n1,2.5\n")

        rows = _read_csv(tmp_path / "*.csv")["rows"]

        assert rows.schema == {"id": pl.Int64, "amount": pl.Float64, "file": pl.String} and rows.height == 1


class TestColumnsMustAgree:
    @pytest.mark.parametrize(
        ("second", "said"),
        [
            ("id\n2\n", "it lacks 'amount'"),
            ("id,amount,note\n2,3,x\n", "it has 'note' as well"),
            ("id,total\n2,3\n", "it lacks 'amount'; it has 'total' as well"),
        ],
    )
    def test_a_file_whose_columns_differ_is_refused_naming_it(self, tmp_path: Path, second: str, said: str) -> None:
        _csv(tmp_path, "a.csv", "id,amount\n1,2\n")
        _csv(tmp_path, "b.csv", second)

        message = _refused(DataError, tmp_path / "*.csv")

        assert "file 'b.csv'" in message and "'a.csv'" in message and said in message

    def test_the_mirror_the_same_columns_in_another_order_are_lined_up_by_name(self, tmp_path: Path) -> None:
        _csv(tmp_path, "a.csv", "id,amount\n1,2\n")
        _csv(tmp_path, "b.csv", "amount,id\n4,3\n")

        assert _read_csv(tmp_path / "*.csv")["rows"].select("id", "amount").rows() == [(1, 2), (3, 4)]

    def test_whole_numbers_and_decimals_become_decimals(self, tmp_path: Path) -> None:
        _csv(tmp_path, "a.csv", "amount\n1\n")
        _csv(tmp_path, "b.csv", "amount\n2.5\n")

        assert _read_csv(tmp_path / "*.csv")["rows"]["amount"].to_list() == [1.0, 2.5]

    def test_text_in_one_file_and_figures_in_another_is_refused_naming_both(self, tmp_path: Path) -> None:
        _csv(tmp_path, "a.csv", "amount\n1\n")
        _csv(tmp_path, "b.csv", "amount\nn/a\n")

        message = _refused(ConfigError, tmp_path / "*.csv")

        assert "file 'a.csv'" in message and "file 'b.csv'" in message and "'amount'" in message

    def test_a_whole_number_a_decimal_cannot_hold_is_refused_rather_than_rounded(self, tmp_path: Path) -> None:
        _csv(tmp_path, "a.csv", "id\n9007199254740993\n")
        _csv(tmp_path, "b.csv", "id\n1.5\n")

        assert "9007199254740993" in _refused(DataError, tmp_path / "*.csv")

    def test_a_file_column_the_files_already_have_is_refused(self, tmp_path: Path) -> None:
        _csv(tmp_path, "a.csv", "id,file\n1,x\n")

        assert "'file'" in _refused(ConfigError, tmp_path / "*.csv")


class TestRefusedBeforeARowIsRead:
    def test_a_pattern_matching_nothing_is_refused(self, bank: Path) -> None:
        message = _refused(ConfigError, bank / "bank_*_2027.csv")

        assert "found no file matching" in message and "bank_*_2027.csv" in message

    def test_a_lock_file_left_by_an_open_spreadsheet_is_refused_naming_it(self, bank: Path) -> None:
        _csv(bank, "~$bank_w4.csv", "x")

        message = _refused(ConfigError, bank / "*bank_*.csv")

        assert "'~$bank_w4.csv'" in message and "open" in message

    @pytest.mark.parametrize("lock", ["~$bank_w2.csv", "~$nk_w2.csv"])
    def test_the_lock_file_beside_a_matched_file_is_refused_though_the_pattern_misses_it(self, bank: Path, lock: str) -> None:
        _csv(bank, lock, "x")

        assert repr(lock) in _refused(ConfigError, bank / "bank_*.csv")

    def test_an_empty_file_is_refused_naming_it(self, bank: Path) -> None:
        _csv(bank, "bank_w4.csv", "")

        assert "'bank_w4.csv'" in _refused(ConfigError, bank / "bank_*.csv")

    @pytest.mark.parametrize(
        ("config", "said"),
        [
            ({"path": "a.csv", "paths_matching": "*.csv", "file_column": "file"}, "both was given"),
            ({}, "neither was given"),
            ({"path": "a.csv", "file_column": "file"}, "only used with 'paths_matching'"),
            ({"paths_matching": "*.csv"}, "'file_column' is required"),
            ({"paths_matching": "in/bank.csv", "file_column": "file"}, "names one file"),
            ({"paths_matching": "in/*.xlsx", "file_column": "file"}, "must end in"),
            ({"paths_matching": "in/*.csv", "file_column": ""}, "file_column"),
        ],
    )
    def test_settings_that_cannot_work_are_refused_by_name(self, config: Mapping[str, Any], said: str) -> None:
        with pytest.raises(ConfigError) as raised:
            run_tool(ReadCsv(), Ports(), dict(config))

        assert said in str(raised.value)


def _workbook(path: Path, rows: list[list[Any]], *, sheet: str = "Data", title: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with xlsxwriter.Workbook(str(path)) as workbook:
        worksheet = workbook.add_worksheet(sheet)
        if title:
            worksheet.write(0, 0, "A TITLE")
        for index, row in enumerate(rows):
            worksheet.write_row(title + index, 0, row)
    return path


class TestWorkbooks:
    def _read(self, pattern: Path, **config: Any) -> Ports:
        return run_tool(ReadExcel(), Ports(), {"paths_matching": str(pattern), "file_column": "file", **config})

    def test_each_workbook_is_read_as_naming_it_would_and_stacked_in_name_order(self, tmp_path: Path) -> None:
        _workbook(tmp_path / "deductions_july.xlsx", [["Client Name", "Amount"], ["B", 2]], title=4)
        _workbook(tmp_path / "deductions_june.xlsx", [["Amount", "Client Name"], [1, "A"]], title=2)

        result = self._read(
            tmp_path / "deductions_*.xlsx", sheet="Data", header_row_containing=["Client Name", "Amount"]
        )

        assert result["rows"].rows() == [("B", 2, "deductions_july.xlsx"), ("A", 1, "deductions_june.xlsx")]
        assert [read.name for read in result.files_read] == ["deductions_july.xlsx", "deductions_june.xlsx"]
        assert result.files_read[0].sha256 == hashlib.sha256((tmp_path / "deductions_july.xlsx").read_bytes()).hexdigest()

    def test_matching_sheets_in_matching_workbooks_name_both(self, tmp_path: Path) -> None:
        _workbook(tmp_path / "a.xlsx", [["k"], [1]], sheet="Jan")
        _workbook(tmp_path / "b.xlsx", [["k"], [2]], sheet="Feb")

        rows = self._read(tmp_path / "*.xlsx", sheets_matching=".", sheet_column="sheet")["rows"]

        assert rows.rows() == [(1, "Jan", "a.xlsx"), (2, "Feb", "b.xlsx")]

    def test_a_lock_file_beside_an_open_workbook_is_refused(self, tmp_path: Path) -> None:
        _workbook(tmp_path / "a.xlsx", [["k"], [1]])
        (tmp_path / "~$a.xlsx").write_bytes(b"\x00lock")

        with pytest.raises(ConfigError) as raised:
            self._read(tmp_path / "*.xlsx", sheet="Data")

        assert "'~$a.xlsx'" in str(raised.value)

    def test_a_workbook_whose_columns_differ_is_refused_naming_it(self, tmp_path: Path) -> None:
        _workbook(tmp_path / "a.xlsx", [["k", "v"], [1, 2]])
        _workbook(tmp_path / "b.xlsx", [["k"], [3]])

        with pytest.raises(DataError) as raised:
            self._read(tmp_path / "*.xlsx", sheet="Data")

        assert "file 'b.xlsx'" in str(raised.value) and "lacks 'v'" in str(raised.value)

    def test_a_pattern_matching_nothing_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as raised:
            self._read(tmp_path / "*.xlsx", sheet="Data")

        assert "found no file matching" in str(raised.value)


class TestTheSavedRun:
    @pytest.fixture
    def project(self, bank: Path) -> Path:
        root = bank.parent
        (root / "etl-project.yaml").write_text("", encoding="utf8")
        (root / "pipelines").mkdir()
        (root / "pipelines" / "weekly.yaml").write_text(
            "name: weekly\nsteps:\n"
            "  - id: bank\n    tool: read_csv\n"
            "    config: {paths_matching: in/bank_*.csv, file_column: file}\n"
            "  - id: kept\n    tool: filter\n    config: {predicate: '[amount] > 0'}\n    inputs: {rows: bank.rows}\n"
            "  - id: check\n    tool: assert_rows\n    config: {predicate: '[id] > 0'}\n    inputs: {rows: kept.true}\n",
            encoding="utf8",
        )
        return root

    def test_the_run_records_each_file_read_and_its_hash(self, project: Path) -> None:
        loaded = load_project(project)

        record = execute(loaded, loaded.pipelines["weekly"], "preview")

        written = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert record.outcome == "finished"
        expected = [
            {"file": name, "rows": rows, "sha256": hashlib.sha256((project / "in" / name).read_bytes()).hexdigest()}
            for name, rows in (("bank_w1.csv", 2), ("bank_w2.csv", 1), ("bank_w3.csv", 1))
        ]
        assert written["files_read"] == {"bank": expected}
        page = (record.directory / PAGE_NAME).read_text(encoding="utf8")
        assert "Files read" in page and "bank_w2.csv" in page and expected[1]["sha256"][:12] in page

    def test_the_event_carries_the_files_and_a_one_file_read_carries_none(self, project: Path) -> None:
        trace = run_pipeline(read_pipeline(project / "pipelines" / "weekly.yaml"), base_dir=project)

        assert [read.name for read in trace.event("bank").files_read] == ["bank_w1.csv", "bank_w2.csv", "bank_w3.csv"]
        assert trace.event("kept").files_read == ()


class TestChainHandOffs:
    def test_a_pattern_read_meets_a_file_an_earlier_pipeline_writes(self, tmp_path: Path) -> None:
        written = _file("stage/bank_w1.csv", tmp_path)
        read = _file("stage/bank_*.csv", tmp_path, pattern=True)

        assert read.matches(written) and written.matches(read)
        assert not read.matches(_file("stage/ledger.csv", tmp_path))

    def test_two_patterns_in_one_folder_with_one_ending_meet(self, tmp_path: Path) -> None:
        one = _file("stage/*_out.csv", tmp_path, pattern=True)

        assert one.matches(_file("stage/bank_*.csv", tmp_path, pattern=True))
        assert not one.matches(_file("other/bank_*.csv", tmp_path, pattern=True))
        assert isinstance(one, Target)
