"""write_csv and write_excel with file_name_from: one file per value of a column.

The client's rulings: the value is the whole file-name stem; a value that cannot name a file safely,
and two values that differ only in capitals, are refused; every workbook is checked against the
rows a tab holds before any is written; a matching file this run does not write stops the run
unless clear_matching_files asks for the folder to be cleared first.
"""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl import read_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.chains.handoffs import _targets
from dantron_etl.tools import write_excel as write_excel_module
from dantron_etl.tools.write_csv import WriteCsv
from dantron_etl.tools.write_excel import WriteExcel

ROWS = pl.DataFrame(
    {
        "file": ["Acme_2026-06", "Birch_2026-06", "Acme_2026-06", "Cedar_2026-06"],
        "key": ["r1", "r2", "r3", "r4"],
        "amount": [10.25, 4.0, -5.5, 7.0],
    }
)


def _csv(folder: Path, frame: pl.DataFrame = ROWS, **config: Any) -> Ports:
    return run_tool(WriteCsv(), Ports({"rows": frame}), {"path": str(folder / "*.csv"), "file_name_from": "file", **config})


def _excel(folder: Path, frame: pl.DataFrame = ROWS, sheet: Mapping[str, Any] | None = None, **config: Any) -> Ports:
    entry = {"port": "rows", "sheet": "Deductions", **(sheet or {})}
    return run_tool(
        WriteExcel(),
        Ports({"rows": frame}),
        {"path": str(folder / "*.xlsx"), "file_name_from": "file", "sheets": [entry], **config},
    )


WRITERS = {"csv": (_csv, ".csv"), "excel": (_excel, ".xlsx")}


def _cells(path: Path) -> list[tuple[Any, ...]]:
    book = openpyxl.load_workbook(path)
    try:
        return [tuple(row) for row in book["Deductions"].iter_rows(values_only=True)]
    finally:
        book.close()


def _names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


@pytest.fixture(params=list(WRITERS))
def writer(request: pytest.FixtureRequest) -> tuple[Any, str]:
    return WRITERS[request.param]


class TestOneFilePerValue:
    def test_each_value_gets_its_rows_in_order_without_the_naming_column_csv(self, tmp_path: Path) -> None:
        result = _csv(tmp_path)

        assert _names(tmp_path) == ["Acme_2026-06.csv", "Birch_2026-06.csv", "Cedar_2026-06.csv"]
        assert (tmp_path / "Acme_2026-06.csv").read_text(encoding="utf8") == "key,amount\nr1,10.25\nr3,-5.5\n"
        assert (tmp_path / "Birch_2026-06.csv").read_text(encoding="utf8") == "key,amount\nr2,4.0\n"
        assert result["rows"].equals(ROWS), "every row passes on, naming column included"

    def test_each_value_gets_its_rows_in_order_without_the_naming_column_excel(self, tmp_path: Path) -> None:
        _excel(tmp_path)

        assert _names(tmp_path) == ["Acme_2026-06.xlsx", "Birch_2026-06.xlsx", "Cedar_2026-06.xlsx"]
        assert _cells(tmp_path / "Acme_2026-06.xlsx") == [("key", "amount"), ("r1", 10.25), ("r3", -5.5)]
        assert _cells(tmp_path / "Cedar_2026-06.xlsx") == [("key", "amount"), ("r4", 7)]

    def test_the_path_around_the_star_is_kept(self, tmp_path: Path) -> None:
        run_tool(WriteCsv(), Ports({"rows": ROWS}), {"path": str(tmp_path / "pay_*_final.csv"), "file_name_from": "file"})

        assert "pay_Acme_2026-06_final.csv" in _names(tmp_path)

    def test_every_workbook_gets_the_same_layout_and_template(self, tmp_path: Path) -> None:
        template = tmp_path / "templates" / "pack.xlsx"
        template.parent.mkdir()
        book = openpyxl.Workbook()
        book.active.title = "Read me"
        book.active["A1"] = "Deductions for one partner"
        book.save(template)
        out = tmp_path / "out"
        out.mkdir()

        _excel(out, sheet={"formats": [{"column": "amount", "format": "0.000"}]}, template=str(template))

        for name in _names(out):
            written = openpyxl.load_workbook(out / name)
            assert written.sheetnames == ["Read me", "Deductions"]
            assert written["Deductions"]["B2"].number_format == "0.000"

    def test_a_pipeline_writes_one_workbook_per_value(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data.csv").write_text("file,amount\nA,1\nB,2\n", encoding="utf8")
        (tmp_path / "out").mkdir()
        (tmp_path / "flow.yaml").write_text(
            "name: per_partner\nsteps:\n"
            "  - {id: read, tool: read_csv, config: {path: data.csv}}\n"
            "  - id: write\n    tool: write_excel\n    inputs: {rows: read.rows}\n"
            "    config: {path: out/*.xlsx, file_name_from: file, sheets: [{port: rows, sheet: Deductions}]}\n",
            encoding="utf8",
        )

        run_pipeline(read_pipeline(tmp_path / "flow.yaml"), base_dir=tmp_path)

        assert _names(tmp_path / "out") == ["A.xlsx", "B.xlsx"]


class TestNamesThatCannotBeFiles:
    @pytest.mark.parametrize(
        ("value", "said"),
        [
            (None, "is blank"),
            ("", "is blank"),
            ("   ", "is blank"),
            ("a/b", "holds '/'"),
            ("a\\b", "holds '/'"),
            ("..", "holds '..'"),
            ("a..b", "holds '..'"),
            ("a:b", "holds '/'"),
            ("a*b", "holds '/'"),
            ("a?b", "holds '/'"),
            ("tab\there", "holds '/'"),
            (" Acme", "starts or ends with a space"),
            ("Acme ", "starts or ends with a space"),
            ("Acme.", "ends with a full stop"),
            ("~$Acme", "lock file"),
            ("con", "device"),
            ("LPT1", "device"),
            ("x" * 201, "longer than 200"),
        ],
    )
    def test_a_value_that_cannot_name_a_file_is_refused_and_nothing_is_written(
        self, tmp_path: Path, writer: tuple[Any, str], value: str | None, said: str
    ) -> None:
        write, _ = writer
        frame = pl.DataFrame({"file": ["Acme", value], "amount": [1.0, 2.0]}, schema={"file": pl.String, "amount": pl.Float64})

        with pytest.raises(DataError) as raised:
            write(tmp_path, frame)

        assert said in str(raised.value) and "'file'" in str(raised.value)
        assert _names(tmp_path) == []

    def test_a_value_with_a_full_stop_inside_is_a_name(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        write(tmp_path, pl.DataFrame({"file": ["Acme.Ltd v2"], "amount": [1.0]}))

        assert _names(tmp_path) == [f"Acme.Ltd v2{ending}"]

    def test_two_values_that_differ_only_in_capitals_are_refused(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, _ = writer
        frame = pl.DataFrame({"file": ["Acme", "Birch", "ACME"], "amount": [1.0, 2.0, 3.0]})

        with pytest.raises(DataError) as raised:
            write(tmp_path, frame)

        assert "'Acme' and 'ACME' differ only in capitals" in str(raised.value)
        assert _names(tmp_path) == []

    def test_a_column_that_is_not_text_is_refused(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, _ = writer
        with pytest.raises(ConfigError) as raised:
            write(tmp_path, pl.DataFrame({"file": [1, 2], "amount": [1.0, 2.0]}))

        assert "holds Int64" in str(raised.value) and "concat(" in str(raised.value)

    def test_a_column_that_is_not_there_is_refused(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, _ = writer
        with pytest.raises(ConfigError) as raised:
            write(tmp_path, ROWS.drop("file"))

        assert "'file_name_from' names column(s) file" in str(raised.value) and "key, amount" in str(raised.value)


class TestTheRowsATabHolds:
    def test_every_workbook_is_checked_before_any_is_written(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Here a tab holds one row. Acme has two; Birch and Cedar fit. Nothing at all may be written."""
        monkeypatch.setattr(write_excel_module, "MAX_DATA_ROWS", 1)

        with pytest.raises(DataError) as raised:
            _excel(tmp_path)

        assert "'Acme_2026-06.xlsx'" in str(raised.value) and "No workbook was written" in str(raised.value)
        assert _names(tmp_path) == []

    def test_the_mirror_more_rows_in_all_than_a_tab_holds_is_fine_when_each_workbook_fits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(write_excel_module, "MAX_DATA_ROWS", 2)

        _excel(tmp_path)

        assert len(_names(tmp_path)) == 3


class TestFilesAlreadyInTheFolder:
    def test_a_matching_file_this_run_does_not_write_stops_the_run(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        (tmp_path / f"Dogwood_2026-05{ending}").write_bytes(b"last month")

        with pytest.raises(ConfigError) as raised:
            write(tmp_path)

        assert f"'Dogwood_2026-05{ending}'" in str(raised.value) and "clear_matching_files" in str(raised.value)
        assert _names(tmp_path) == [f"Dogwood_2026-05{ending}"]

    def test_clear_matching_files_removes_them_first_and_leaves_other_files(
        self, tmp_path: Path, writer: tuple[Any, str]
    ) -> None:
        write, ending = writer
        (tmp_path / f"Dogwood_2026-05{ending}").write_bytes(b"last month")
        (tmp_path / "notes.txt").write_text("keep me", encoding="utf8")

        write(tmp_path, clear_matching_files=True)

        assert _names(tmp_path) == sorted(["notes.txt", *(f"{v}_2026-06{ending}" for v in ("Acme", "Birch", "Cedar"))])

    def test_a_file_this_run_writes_again_needs_overwrite(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        write(tmp_path)

        with pytest.raises(ConfigError) as raised:
            write(tmp_path)
        assert "overwrite: true" in str(raised.value)

        write(tmp_path, overwrite=True)
        assert len(_names(tmp_path)) == 3

    def test_a_file_differing_only_in_capitals_is_left_over_not_overwritten(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        """On a computer that tells capitals apart, both would stay; the old one must not pass as this run's."""
        write, ending = writer
        (tmp_path / f"ACME_2026-06{ending}").write_bytes(b"old")

        with pytest.raises(ConfigError) as raised:
            write(tmp_path, overwrite=True)

        assert f"'ACME_2026-06{ending}'" in str(raised.value)

    def test_a_lock_file_stops_the_run_even_with_clear(self, tmp_path: Path) -> None:
        (tmp_path / "~$Acme_2026-06.xlsx").write_bytes(b"lock")

        with pytest.raises(ConfigError) as raised:
            _excel(tmp_path, clear_matching_files=True)

        assert "open" in str(raised.value)
        assert _names(tmp_path) == ["~$Acme_2026-06.xlsx"]

    def test_a_template_tab_refused_without_overwrite_leaves_the_folder_untouched(self, tmp_path: Path) -> None:
        template = tmp_path / "template.xlsx"
        book = openpyxl.Workbook()
        book.active.title = "Deductions"
        book.save(template)
        out = tmp_path / "out"
        out.mkdir()
        (out / "Dogwood.xlsx").write_bytes(b"last month")

        with pytest.raises(ConfigError) as raised:
            _excel(out, template=str(template), clear_matching_files=True)

        assert "refuses to overwrite the tab 'Deductions'" in str(raised.value)
        assert _names(out) == ["Dogwood.xlsx"], "nothing is removed when the write is refused"


class TestNoRows:
    def test_no_rows_writes_no_file_when_allowed(self, tmp_path: Path) -> None:
        _csv(tmp_path, ROWS.head(0), allow_empty=True)
        _excel(tmp_path, ROWS.head(0), sheet={"allow_empty": True})

        assert _names(tmp_path) == []

    def test_no_rows_is_refused_when_not_allowed(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, _ = writer
        with pytest.raises(DataError):
            write(tmp_path, ROWS.head(0))

    def test_no_rows_still_refuses_last_runs_files_unless_cleared(self, tmp_path: Path) -> None:
        (tmp_path / "Acme_2026-05.csv").write_text("x", encoding="utf8")

        with pytest.raises(ConfigError):
            _csv(tmp_path, ROWS.head(0), allow_empty=True)
        _csv(tmp_path, ROWS.head(0), allow_empty=True, clear_matching_files=True)

        assert _names(tmp_path) == []


class TestSettingsThatCannotWork:
    @pytest.mark.parametrize(
        ("config", "said"),
        [
            ({"path": "out/*.csv"}, "'file_name_from'"),
            ({"path": "out/partners.csv", "file_name_from": "file"}, "one '*'"),
            ({"path": "out/*_*.csv", "file_name_from": "file"}, "one '*'"),
            ({"path": "*/x_*.csv", "file_name_from": "file"}, "one '*'"),
            ({"path": "out/?_*.csv", "file_name_from": "file"}, "one '*'"),
            ({"path": "out/x.csv", "clear_matching_files": True}, "only used with 'file_name_from'"),
        ],
    )
    def test_write_csv_refuses_by_name(self, tmp_path: Path, config: Mapping[str, Any], said: str) -> None:
        (tmp_path / "out").mkdir()
        config = {**config, "path": str(tmp_path / config["path"])}

        with pytest.raises(ConfigError) as raised:
            run_tool(WriteCsv(), Ports({"rows": ROWS}), config)

        assert said in str(raised.value)

    def test_write_excel_needs_exactly_one_tab(self, tmp_path: Path) -> None:
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "file",
            "sheets": [{"port": "a", "sheet": "A"}, {"port": "b", "sheet": "B"}],
        }
        with pytest.raises(ConfigError) as raised:
            run_tool(WriteExcel(), Ports({"a": ROWS, "b": ROWS}), config)

        assert "exactly one entry" in str(raised.value)

    def test_write_excel_refuses_a_template_that_fits_its_own_path(self, tmp_path: Path) -> None:
        template = tmp_path / "pack_template.xlsx"
        openpyxl.Workbook().save(template)

        with pytest.raises(ConfigError) as raised:
            run_tool(
                WriteExcel(),
                Ports({"rows": ROWS}),
                {"path": str(tmp_path / "pack_*.xlsx"), "file_name_from": "file", "template": str(template),
                 "sheets": [{"port": "rows", "sheet": "D"}], "clear_matching_files": True},
            )

        assert "fits its own path" in str(raised.value)
        assert template.exists()


class TestChainHandOffs:
    def test_a_per_value_write_is_a_pattern_a_later_read_can_meet(self, tmp_path: Path) -> None:
        (written,) = _targets({"path": "out/*.xlsx", "file_name_from": "file"}, tmp_path)
        (read,) = _targets({"path": "out/Acme.xlsx"}, tmp_path)

        assert written.pattern and written.matches(read)
