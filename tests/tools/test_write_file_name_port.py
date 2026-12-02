"""write_csv, write_excel and write_pdf with file_name_port: one file, named from a port of one row.

The rules pinned here, each with its mirror:

- With file_name_port, the 'file_name_from' column is read from that port alone. One row gives one
  file, its name the '*' of 'path' filled by the value; the receipt names it. Without the setting,
  the column is read from the rows and splits them, as before.
- The other ports need not carry the column, and are not split by it: a 'rows' that does carry it is
  written whole, the column included. write_excel may also write the naming port as a tab, without
  the naming column, or read it for the name only.
- Zero rows and two rows on the naming port are refused before anything is written, naming the count.
- The column missing from the port, or not text, is refused. A value that cannot name a file is
  refused, as file_name_from refuses it.
- Settings refused: file_name_port without file_name_from; a path with no '*'; for write_csv the
  port 'rows', and for write_pdf a port the document draws.
- The folder rules hold: a value fitting except_matching is refused; a matching file this run does
  not write stops the run unless clear_matching_files, which removes it; the same name again needs
  overwrite; a lock file stops the run.
- A pipeline wires the naming port like any other, and the loader still takes the path as a pattern
  that claims the files it fits.
- In S3 the same: one object named by the value; a left-over object refused; cleared when asked.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl import PipelineError, read_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_csv import WriteCsv
from dantron_etl.tools.write_excel import WriteExcel
from dantron_etl.tools.write_pdf import WritePdf

ROWS = pl.DataFrame({"partner": ["Partner A", "Partner B", "Partner A"], "amount": [1234.56, 20.0, -5.5]})
SUMMARY = pl.DataFrame({"region": ["North", "South"], "total": [1229.06, 20.0]})
PERIOD = pl.DataFrame({"period": ["2026-01"], "file": ["ledger_2026-01"]})
PDF_BLOCKS = [{"kind": "table", "port": "lines", "formats": [{"column": "amount", "decimals": 2}]}]


def _period(*values: str | None) -> pl.DataFrame:
    return pl.DataFrame({"file": list(values)}, schema={"file": pl.String})


def _csv(folder: Path, period: pl.DataFrame = PERIOD, rows: pl.DataFrame = ROWS, **config: Any) -> Ports:
    settings = {"path": str(folder / "*.csv"), "file_name_from": "file", "file_name_port": "period", **config}
    return run_tool(WriteCsv(), Ports({"rows": rows, "period": period}), settings)


def _excel(folder: Path, period: pl.DataFrame = PERIOD, **config: Any) -> Ports:
    settings = {
        "path": str(folder / "*.xlsx"),
        "file_name_from": "file",
        "file_name_port": "period",
        "sheets": [{"port": "rows", "sheet": "Lines"}, {"port": "summary", "sheet": "Summary"}],
        **config,
    }
    return run_tool(WriteExcel(), Ports({"rows": ROWS, "summary": SUMMARY, "period": period}), settings)


def _pdf(folder: Path, period: pl.DataFrame = PERIOD, lines: pl.DataFrame = ROWS, **config: Any) -> Ports:
    settings = {"path": str(folder / "*.pdf"), "file_name_from": "file", "file_name_port": "period", "blocks": PDF_BLOCKS, **config}
    return run_tool(WritePdf(), Ports({"lines": lines, "period": period}), settings)


WRITERS = {"csv": (_csv, ".csv"), "excel": (_excel, ".xlsx"), "pdf": (_pdf, ".pdf")}


@pytest.fixture(params=list(WRITERS))
def writer(request: pytest.FixtureRequest) -> tuple[Any, str]:
    return WRITERS[request.param]


def _names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def _cells(path: Path, sheet: str) -> list[tuple[Any, ...]]:
    book = openpyxl.load_workbook(path)
    try:
        return [tuple(row) for row in book[sheet].iter_rows(values_only=True)]
    finally:
        book.close()


class TestOneFileNamedFromOneRow:
    def test_one_row_gives_one_file_named_by_its_value(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        result = write(tmp_path)
        assert _names(tmp_path) == [f"ledger_2026-01{ending}"]
        assert result["written"].rows() == [(str(tmp_path / f"ledger_2026-01{ending}"), "written")]

    def test_csv_writes_every_row_and_the_rows_need_not_carry_the_column(self, tmp_path: Path) -> None:
        _csv(tmp_path)
        assert (tmp_path / "ledger_2026-01.csv").read_bytes() == b"partner,amount\nPartner A,1234.56\nPartner B,20.0\nPartner A,-5.5\n"

    def test_csv_rows_that_carry_the_column_are_written_whole_not_split(self, tmp_path: Path) -> None:
        rows = ROWS.with_columns(pl.Series("file", ["x", "y", "x"]))
        result = _csv(tmp_path, rows=rows)
        assert _names(tmp_path) == ["ledger_2026-01.csv"], "the rows' own 'file' column names nothing"
        assert (tmp_path / "ledger_2026-01.csv").read_bytes().splitlines()[0] == b"partner,amount,file"
        assert result["rows"].equals(rows)

    def test_mirror_without_the_port_the_rows_column_splits_them(self, tmp_path: Path) -> None:
        rows = ROWS.with_columns(pl.Series("file", ["x", "y", "x"]))
        run_tool(WriteCsv(), Ports({"rows": rows}), {"path": str(tmp_path / "*.csv"), "file_name_from": "file"})
        assert _names(tmp_path) == ["x.csv", "y.csv"]

    def test_csv_an_empty_rows_allowed_is_one_header_only_file_under_the_name(self, tmp_path: Path) -> None:
        _csv(tmp_path, rows=ROWS.head(0), allow_empty=True)
        assert (tmp_path / "ledger_2026-01.csv").read_bytes() == b"partner,amount\n"

    def test_csv_an_empty_rows_not_allowed_is_refused_and_nothing_written(self, tmp_path: Path) -> None:
        with pytest.raises(DataError, match="no rows"):
            _csv(tmp_path, rows=ROWS.head(0))
        assert _names(tmp_path) == []

    def test_excel_writes_each_tab_whole_from_ports_without_the_column(self, tmp_path: Path) -> None:
        _excel(tmp_path)
        book = tmp_path / "ledger_2026-01.xlsx"
        assert _cells(book, "Lines") == [("partner", "amount"), ("Partner A", 1234.56), ("Partner B", 20), ("Partner A", -5.5)]
        assert _cells(book, "Summary") == [("region", "total"), ("North", 1229.06), ("South", 20)]
        assert openpyxl.load_workbook(book).sheetnames == ["Lines", "Summary"], "the naming port is read, not written"

    def test_excel_the_naming_port_may_be_a_tab_too_written_without_the_column(self, tmp_path: Path) -> None:
        sheets = [{"port": "period", "sheet": "Cover"}, {"port": "rows", "sheet": "Lines"}]
        settings = {"path": str(tmp_path / "*.xlsx"), "file_name_from": "file", "file_name_port": "period", "sheets": sheets}
        assert WriteExcel().input_ports_for(settings) == ("period", "rows"), "the port is read once"
        run_tool(WriteExcel(), Ports({"rows": ROWS, "period": PERIOD}), settings)
        book = tmp_path / "ledger_2026-01.xlsx"
        assert _cells(book, "Cover") == [("period",), ("2026-01",)]
        assert len(_cells(book, "Lines")) == 4

    def test_excel_a_tab_port_that_carries_the_column_keeps_it_and_is_not_split(self, tmp_path: Path) -> None:
        rows = ROWS.with_columns(pl.Series("file", ["x", "y", "x"]))
        settings = {"path": str(tmp_path / "*.xlsx"), "file_name_from": "file", "file_name_port": "period", "sheets": [{"port": "rows", "sheet": "Lines"}]}
        run_tool(WriteExcel(), Ports({"rows": rows, "period": PERIOD}), settings)
        assert _names(tmp_path) == ["ledger_2026-01.xlsx"]
        assert _cells(tmp_path / "ledger_2026-01.xlsx", "Lines")[0] == ("partner", "amount", "file")
        assert len(_cells(tmp_path / "ledger_2026-01.xlsx", "Lines")) == 4

    def test_excel_a_rule_may_name_the_column_on_a_port_that_is_not_the_naming_port(self, tmp_path: Path) -> None:
        rows = ROWS.with_columns(pl.Series("file", ["x", "y", "x"]))
        sheets = [{"port": "rows", "sheet": "Lines", "hidden_columns": ["file"]}]
        settings = {"path": str(tmp_path / "*.xlsx"), "file_name_from": "file", "file_name_port": "period", "sheets": sheets}
        run_tool(WriteExcel(), Ports({"rows": rows, "period": PERIOD}), settings)
        book = openpyxl.load_workbook(tmp_path / "ledger_2026-01.xlsx")
        assert book["Lines"].column_dimensions["C"].hidden is True

    def test_mirror_a_rule_naming_the_column_on_the_naming_port_is_refused(self, tmp_path: Path) -> None:
        sheets = [{"port": "period", "sheet": "Cover", "hidden_columns": ["file"]}]
        settings = {"path": str(tmp_path / "*.xlsx"), "file_name_from": "file", "file_name_port": "period", "sheets": sheets}
        with pytest.raises(ConfigError, match="file"):
            run_tool(WriteExcel(), Ports({"period": PERIOD}), settings)
        assert _names(tmp_path) == []

    def test_pdf_draws_every_row_into_the_one_document(self, tmp_path: Path) -> None:
        (tmp_path / "named").mkdir()
        (tmp_path / "plain").mkdir()
        _pdf(tmp_path / "named")
        plain = tmp_path / "plain" / "ledger_2026-01.pdf"
        run_tool(WritePdf(), Ports({"lines": ROWS}), {"path": str(plain), "blocks": PDF_BLOCKS})
        # The same rows under the same name, written as one plain PDF, give the same bytes.
        assert (tmp_path / "named" / "ledger_2026-01.pdf").read_bytes() == plain.read_bytes()

    def test_pdf_a_title_from_the_naming_column_is_drawn_from_the_rows(self, tmp_path: Path) -> None:
        lines = ROWS.with_columns(pl.lit("Ledger").alias("file"))
        blocks = [{**PDF_BLOCKS[0], "title_from": "file"}]
        _pdf(tmp_path, lines=lines, blocks=blocks)
        assert _names(tmp_path) == ["ledger_2026-01.pdf"]

    def test_pdf_with_no_rows_allowed_writes_nothing_and_says_skipped_under_the_name(self, tmp_path: Path) -> None:
        blocks = [{**PDF_BLOCKS[0], "allow_empty": True}]
        result = _pdf(tmp_path, lines=ROWS.head(0), blocks=blocks, allow_empty=True)
        assert _names(tmp_path) == []
        assert result["written"].rows() == [(str(tmp_path / "ledger_2026-01.pdf"), "skipped")]


class TestTheNamingPortHoldsOneRow:
    @pytest.mark.parametrize(("values", "count"), [((), "0 rows"), (("ledger_a", "ledger_b"), "2 rows")])
    def test_zero_or_several_rows_are_refused_before_anything_is_written(
        self, tmp_path: Path, writer: tuple[Any, str], values: tuple[str, ...], count: str
    ) -> None:
        write, _ = writer
        with pytest.raises(DataError) as caught:
            write(tmp_path, period=_period(*values))
        assert f"refuses port 'period' in 'file_name_port': it holds {count}" in str(caught.value)
        assert _names(tmp_path) == []

    def test_two_rows_of_the_same_value_are_still_two_rows(self, tmp_path: Path) -> None:
        with pytest.raises(DataError, match="it holds 2 rows"):
            _csv(tmp_path, period=_period("ledger_a", "ledger_a"))

    @pytest.mark.parametrize(("value", "reason"), [("a/b", "holds '/'"), ("..x", "holds '..'"), ("CON", "device"), (None, "is blank")])
    def test_a_value_that_cannot_name_a_file_is_refused(self, tmp_path: Path, writer: tuple[Any, str], value: str | None, reason: str) -> None:
        write, _ = writer
        with pytest.raises(DataError) as caught:
            write(tmp_path, period=_period(value))
        assert "as file names" in str(caught.value) and reason in str(caught.value)
        assert _names(tmp_path) == []

    def test_the_column_missing_from_the_port_is_refused_naming_both(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, _ = writer
        with pytest.raises(ConfigError) as caught:
            write(tmp_path, period=pl.DataFrame({"name": ["ledger_a"]}))
        assert "'file_name_from' names column(s) file that are not on input port 'period'" in str(caught.value)

    def test_a_column_that_is_not_text_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="holds Int64, but a file name is text"):
            _csv(tmp_path, period=pl.DataFrame({"file": [202601]}))


class TestSettingsThatCannotWork:
    def test_file_name_port_without_file_name_from_is_refused(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        with pytest.raises(ConfigError, match="'file_name_port' names port 'period', but 'file_name_from' names no column"):
            write(tmp_path, path=str(tmp_path / f"ledger{ending}"), file_name_from=None)

    def test_a_path_with_no_star_is_refused(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        with pytest.raises(ConfigError, match="must hold one '\\*'"):
            write(tmp_path, path=str(tmp_path / f"ledger{ending}"))

    def test_csv_refuses_rows_as_the_naming_port(self, tmp_path: Path) -> None:
        settings = {"path": str(tmp_path / "*.csv"), "file_name_from": "file", "file_name_port": "rows"}
        with pytest.raises(ConfigError, match="names port 'rows', which write_csv also writes"):
            run_tool(WriteCsv(), Ports({"rows": PERIOD}), settings)

    def test_pdf_refuses_a_port_it_draws_as_the_naming_port(self, tmp_path: Path) -> None:
        settings = {"path": str(tmp_path / "*.pdf"), "file_name_from": "file", "file_name_port": "lines", "blocks": PDF_BLOCKS}
        with pytest.raises(ConfigError, match="names port 'lines', which write_pdf also writes"):
            run_tool(WritePdf(), Ports({"lines": ROWS}), settings)

    def test_the_naming_port_is_read_by_each_writer(self) -> None:
        named = {"path": "out/*.x", "file_name_from": "file", "file_name_port": "period"}
        assert WriteCsv().input_ports_for(named) == ("rows", "period")
        assert WritePdf().input_ports_for({**named, "blocks": PDF_BLOCKS}) == ("lines", "period")
        assert WriteExcel().input_ports_for({**named, "sheets": [{"port": "rows", "sheet": "Lines"}]}) == ("rows", "period")
        # Mirror: without it, no extra port.
        assert WriteCsv().input_ports_for({"path": "out/*.x", "file_name_from": "file"}) == ("rows",)
        assert WritePdf().input_ports_for({"blocks": PDF_BLOCKS}) == ("lines",)


class TestTheFolderRulesStillHold:
    def test_a_value_fitting_except_matching_is_refused(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        with pytest.raises(DataError, match="fits 'ledger_\\*' in 'except_matching'"):
            write(tmp_path, except_matching=["ledger_*"])
        assert _names(tmp_path) == []

    def test_a_left_over_file_stops_the_run_and_clear_matching_files_removes_it(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        (tmp_path / f"ledger_2025-12{ending}").write_bytes(b"last month")
        (tmp_path / "keep.txt").write_bytes(b"not ours")
        with pytest.raises(ConfigError, match="refuses to write beside 'ledger_2025-12"):
            write(tmp_path)
        assert _names(tmp_path) == ["keep.txt", f"ledger_2025-12{ending}"]
        write(tmp_path, clear_matching_files=True)
        assert _names(tmp_path) == ["keep.txt", f"ledger_2026-01{ending}"]

    def test_an_excepted_file_is_not_left_over(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        (tmp_path / f"backup_ledger{ending}").write_bytes(b"kept")
        write(tmp_path, path=str(tmp_path / f"*{ending}"), except_matching=[f"backup_*{ending}"])
        assert _names(tmp_path) == [f"backup_ledger{ending}", f"ledger_2026-01{ending}"]

    def test_the_same_name_again_needs_overwrite(self, tmp_path: Path, writer: tuple[Any, str]) -> None:
        write, ending = writer
        (tmp_path / f"ledger_2026-01{ending}").write_bytes(b"last run")
        with pytest.raises(ConfigError, match="refuses to overwrite 'ledger_2026-01"):
            write(tmp_path)
        assert (tmp_path / f"ledger_2026-01{ending}").read_bytes() == b"last run"
        write(tmp_path, overwrite=True)
        assert (tmp_path / f"ledger_2026-01{ending}").read_bytes() != b"last run"

    def test_a_lock_file_stops_the_run(self, tmp_path: Path) -> None:
        (tmp_path / "~$ledger_2026-01.xlsx").write_bytes(b"")
        with pytest.raises(ConfigError, match="lock file"):
            _excel(tmp_path)


class TestInAPipeline:
    FLOW = (
        "name: named_by_period\nsteps:\n"
        "  - {id: rows, tool: read_csv, config: {path: rows.csv}}\n"
        "  - {id: period, tool: read_csv, config: {path: period.csv}}\n"
        "  - id: write\n    tool: write_csv\n    inputs: {rows: rows.rows, period: period.rows}\n"
        "    config: {path: out/*.csv, file_name_from: file, file_name_port: period}\n"
    )

    def test_a_pipeline_wires_the_naming_port_and_writes_one_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "rows.csv").write_bytes(b"partner,amount\nPartner A,1.5\n")
        (tmp_path / "period.csv").write_bytes(b"file\nledger_2026-01\n")
        (tmp_path / "out").mkdir()
        (tmp_path / "flow.yaml").write_bytes(self.FLOW.encode())
        run_pipeline(read_pipeline(tmp_path / "flow.yaml"), base_dir=tmp_path)
        assert _names(tmp_path / "out") == ["ledger_2026-01.csv"]

    def test_the_naming_port_left_unwired_is_refused_when_the_pipeline_loads(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        flow = self.FLOW.replace(", period: period.rows}", "}").replace("  - {id: period, tool: read_csv, config: {path: period.csv}}\n", "")
        (tmp_path / "out").mkdir()
        (tmp_path / "flow.yaml").write_bytes(flow.encode())
        with pytest.raises(PipelineError, match="does not feed input port 'period'"):
            read_pipeline(tmp_path / "flow.yaml")

    def test_the_path_still_claims_the_files_its_pattern_fits(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        flow = self.FLOW + (
            "  - id: other\n    tool: write_csv\n    inputs: {rows: rows.rows}\n    config: {path: out/ledger_extra.csv}\n"
        )
        (tmp_path / "out").mkdir()
        (tmp_path / "flow.yaml").write_bytes(flow.encode())
        with pytest.raises(PipelineError, match="fits 'out/\\*.csv'"):
            read_pipeline(tmp_path / "flow.yaml")


class TestInS3:
    BUCKET = "example-bucket"

    @pytest.fixture
    def aws(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
        boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
        moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")
        config = tmp_path / "aws_config"
        config.write_bytes(b"[profile reporting]\nregion = us-east-1\n")
        for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.setenv("HOME", str(tmp_path))
        with moto.mock_aws():
            client = boto3.client("s3", region_name="us-east-1")
            client.create_bucket(Bucket=self.BUCKET)
            yield client

    def _keys(self, client: Any) -> list[str]:
        return sorted(item["Key"] for item in client.list_objects_v2(Bucket=self.BUCKET).get("Contents", ()))

    def _settings(self, **extra: Any) -> dict[str, Any]:
        return {"path": f"s3://{self.BUCKET}/out/*.csv", "file_name_from": "file", "file_name_port": "period", **extra}

    def test_one_object_is_named_by_the_value(self, aws: Any) -> None:
        result = run_tool(WriteCsv(), Ports({"rows": ROWS, "period": PERIOD}), self._settings())
        assert self._keys(aws) == ["out/ledger_2026-01.csv"]
        assert result["written"].rows() == [(f"s3://{self.BUCKET}/out/ledger_2026-01.csv", "written")]

    def test_a_left_over_object_is_refused_and_cleared_when_asked(self, aws: Any) -> None:
        aws.put_object(Bucket=self.BUCKET, Key="out/ledger_2025-12.csv", Body=b"old")
        with pytest.raises(ConfigError, match="refuses to write beside 'ledger_2025-12.csv'"):
            run_tool(WriteCsv(), Ports({"rows": ROWS, "period": PERIOD}), self._settings())
        assert self._keys(aws) == ["out/ledger_2025-12.csv"]
        run_tool(WriteCsv(), Ports({"rows": ROWS, "period": PERIOD}), self._settings(clear_matching_files=True))
        assert self._keys(aws) == ["out/ledger_2026-01.csv"]

    def test_two_rows_are_refused_and_nothing_is_uploaded(self, aws: Any) -> None:
        with pytest.raises(DataError, match="it holds 2 rows"):
            run_tool(WriteCsv(), Ports({"rows": ROWS, "period": _period("a", "b")}), self._settings())
        assert self._keys(aws) == []
