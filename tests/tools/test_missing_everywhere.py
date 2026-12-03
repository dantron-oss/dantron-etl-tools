"""The 'missing_everywhere' setting of read_csv, read_excel and read_json: a listed column no file has.

The rules pinned here, each with its mirror:

- 'missing_everywhere: fill_blank' needs 'missing_columns: fill_blank': without it the step is
  refused at load, naming both settings, on each of the three readers. With it, it loads. Left out,
  or 'refuse', nothing changes.
- With it, a listed column no file has is blank on every row, and every file's rows are kept. Left
  out, the same column is still refused as a likely typo, and the refusal names the new setting.
- Its type: the type column_types declares for it (a Date, a Decimal with its places), or text when
  column_types does not name it. read_excel has no column_types: text, with as_text or without.
- A column some file has is typed by the files that have it, as before: the setting changes only
  the columns no file has.
- One file named in 'path', a header-only file, and a file with no records (read_json under
  allow_empty) give the column with that type too.
- The values 'refuse' and 'fill_blank' survive YAML.
"""

import datetime as dt
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import xlsxwriter
import yaml

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.config import apply_defaults
from dantron_etl.tools.read_csv import ReadCsv
from dantron_etl.tools.read_excel import ReadExcel
from dantron_etl.tools.read_json import ReadJson

FILL = {"missing_columns": "fill_blank", "missing_everywhere": "fill_blank"}


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _rows(tool: Any, config: dict[str, Any]) -> pl.DataFrame:
    return run_tool(tool, Ports(), config)["rows"]


def _refused(tool: Any, config: dict[str, Any]) -> str:
    with pytest.raises(ConfigError) as caught:
        run_tool(tool, Ports(), config)
    return str(caught.value)


def _workbook(path: Path, rows: list[list[Any]], sheet: str = "Data") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with xlsxwriter.Workbook(str(path)) as workbook:
        worksheet = workbook.add_worksheet(sheet)
        for index, row in enumerate(rows):
            for column, value in enumerate(row):
                worksheet.write(index, column, value)
    return path


@pytest.fixture
def ledgers(tmp_path: Path) -> Path:
    """Two ledger files, neither with a 'region' column."""
    _write(tmp_path / "in" / "a.csv", b"invoice,amount\nINV-1,1234.56\n")
    _write(tmp_path / "in" / "b.csv", b"invoice,amount\nINV-2,100\n")
    return tmp_path / "in"


def _csv_config(folder: Path, **config: Any) -> dict[str, Any]:
    return {"paths_matching": str(folder / "*.csv"), "file_column": "file", "columns": ["invoice", "amount", "region"], **config}


class TestTheSetting:
    @pytest.mark.parametrize(
        ("tool", "config"),
        [
            (ReadCsv(), {"path": "in/a.csv", "columns": ["invoice"]}),
            (ReadExcel(), {"path": "in/a.xlsx", "sheet": "Data", "columns": ["invoice"]}),
            (ReadJson(), {"path": "in/a.json", "fields": ["invoice"]}),
        ],
        ids=["read_csv", "read_excel", "read_json"],
    )
    @pytest.mark.parametrize("missing", [None, "refuse"])
    def test_without_missing_columns_fill_blank_it_is_refused_naming_both(self, tool: Any, config: dict[str, Any], missing: str | None) -> None:
        given = {**config, "missing_everywhere": "fill_blank"}
        if missing is not None:
            given["missing_columns"] = missing

        message = _refused(tool, given)

        assert "'missing_everywhere'" in message and "'missing_columns'" in message and "'refuse'" in message

    @pytest.mark.parametrize(
        ("tool", "config"),
        [
            (ReadCsv(), {"path": "in/a.csv", "columns": ["invoice"]}),
            (ReadExcel(), {"path": "in/a.xlsx", "sheet": "Data", "columns": ["invoice"]}),
            (ReadJson(), {"path": "in/a.json", "fields": ["invoice"]}),
        ],
        ids=["read_csv", "read_excel", "read_json"],
    )
    def test_with_missing_columns_fill_blank_it_loads(self, tool: Any, config: dict[str, Any]) -> None:
        tool.validate_config(_filled(tool, {**config, **FILL}))

    @pytest.mark.parametrize("value", ["refuse", "fill_blank"])
    def test_its_values_survive_yaml(self, value: str) -> None:
        assert yaml.safe_load(f"missing_everywhere: {value}") == {"missing_everywhere": value}


def _filled(tool: Any, config: dict[str, Any]) -> dict[str, Any]:
    """The settings with every default filled in, as the loader hands them to validate_config."""
    return apply_defaults(tool.config_template(), config)


class TestCsv:
    def test_a_column_no_file_has_is_blank_text_on_every_row(self, ledgers: Path) -> None:
        rows = _rows(ReadCsv(), _csv_config(ledgers, **FILL))

        assert rows.to_dicts() == [
            {"invoice": "INV-1", "amount": 1234.56, "region": None, "file": "a.csv"},
            {"invoice": "INV-2", "amount": 100.0, "region": None, "file": "b.csv"},
        ]
        assert rows.schema["region"] == pl.String

    @pytest.mark.parametrize("missing", [{"missing_columns": "fill_blank"}, {"missing_columns": "fill_blank", "missing_everywhere": "refuse"}])
    def test_left_out_or_refuse_it_is_still_refused_as_a_typo_naming_the_setting(self, ledgers: Path, missing: dict[str, str]) -> None:
        message = _refused(ReadCsv(), _csv_config(ledgers, **missing))

        assert "found no column 'region' in any of the 2 file(s)" in message and "missing_everywhere: fill_blank" in message

    @pytest.mark.parametrize(
        ("declared", "dtype"),
        [
            ({"type": "Date"}, pl.Date),
            ({"type": "Decimal", "places": 2}, pl.Decimal(38, 2)),
            ({"type": "Int64"}, pl.Int64),
            ({"type": "String"}, pl.String),
        ],
    )
    def test_it_takes_the_type_column_types_declares(self, ledgers: Path, declared: dict[str, Any], dtype: pl.DataType) -> None:
        rows = _rows(ReadCsv(), _csv_config(ledgers, column_types=[{"column": "region", **declared}], **FILL))

        assert rows.schema["region"] == dtype and rows["region"].to_list() == [None, None]

    def test_a_column_some_file_has_is_typed_by_that_file_as_before(self, ledgers: Path) -> None:
        _write(ledgers / "c.csv", b"invoice,amount,region\nINV-3,5,7\n")

        rows = _rows(ReadCsv(), _csv_config(ledgers, **FILL))

        assert rows.schema["region"] == pl.Int64 and rows["region"].to_list() == [None, None, 7]

    def test_one_file_named_in_path(self, ledgers: Path) -> None:
        rows = _rows(ReadCsv(), {"path": str(ledgers / "a.csv"), "columns": ["region", "invoice"], **FILL})

        assert rows.to_dicts() == [{"region": None, "invoice": "INV-1"}] and rows.schema["region"] == pl.String

    def test_a_header_only_file_gives_the_column_with_its_declared_type(self, tmp_path: Path) -> None:
        path = _write(tmp_path / "a.csv", b"invoice\n")
        config = {"path": str(path), "columns": ["invoice", "booked_on"], "column_types": [{"column": "booked_on", "type": "Date"}]}

        rows = _rows(ReadCsv(), {**config, **FILL})

        assert rows.height == 0 and rows.schema == pl.Schema({"invoice": pl.String, "booked_on": pl.Date})


class TestExcel:
    @pytest.fixture
    def books(self, tmp_path: Path) -> Path:
        _workbook(tmp_path / "a.xlsx", [["invoice", "amount"], ["INV-1", 1234.56]])
        _workbook(tmp_path / "b.xlsx", [["invoice", "amount"], ["INV-2", 100.1]])
        return tmp_path

    def _config(self, folder: Path, **config: Any) -> dict[str, Any]:
        return {"paths_matching": str(folder / "*.xlsx"), "file_column": "file", "sheet": "Data", "columns": ["invoice", "region"], **config}

    @pytest.mark.parametrize("as_text", [False, True])
    def test_a_column_no_workbook_has_is_blank_text(self, books: Path, as_text: bool) -> None:
        rows = _rows(ReadExcel(), self._config(books, as_text=as_text, **FILL))

        assert rows.rows() == [("INV-1", None, "a.xlsx"), ("INV-2", None, "b.xlsx")] and rows.schema["region"] == pl.String

    def test_left_out_it_is_still_refused(self, books: Path) -> None:
        assert "found no column 'region'" in _refused(ReadExcel(), self._config(books, missing_columns="fill_blank"))

    def test_with_sheets_matching_no_sheet_having_it(self, tmp_path: Path) -> None:
        with xlsxwriter.Workbook(str(tmp_path / "a.xlsx")) as workbook:
            for name, invoice in (("Jan", "INV-1"), ("Feb", "INV-2")):
                sheet = workbook.add_worksheet(name)
                sheet.write_row(0, 0, ["invoice"])
                sheet.write_row(1, 0, [invoice])
        config = {"path": str(tmp_path / "a.xlsx"), "sheets_matching": "^(Jan|Feb)$", "sheet_column": "sheet", "columns": ["invoice", "region"]}

        rows = _rows(ReadExcel(), {**config, **FILL})

        assert rows.rows() == [("INV-1", None, "Jan"), ("INV-2", None, "Feb")] and rows.schema["region"] == pl.String

    def test_a_column_some_workbook_has_keeps_its_figures(self, books: Path) -> None:
        rows = _rows(ReadExcel(), self._config(books, columns=["invoice", "amount", "region"], **FILL))

        assert rows.schema["amount"] == pl.Float64 and rows["amount"].to_list() == [1234.56, 100.1]


class TestJson:
    @pytest.fixture
    def exports(self, tmp_path: Path) -> Path:
        _write(tmp_path / "a.json", b'[{"invoice": "INV-1", "amount": 1234.56}]')
        _write(tmp_path / "b.json", b'[{"invoice": "INV-2"}]')
        return tmp_path

    def _config(self, folder: Path, **config: Any) -> dict[str, Any]:
        return {"paths_matching": str(folder / "*.json"), "file_column": "file", "fields": ["invoice", "amount", "region"], **config}

    def test_a_field_no_record_has_is_blank_text(self, exports: Path) -> None:
        rows = _rows(ReadJson(), self._config(exports, **FILL))

        assert rows.rows() == [("INV-1", 1234.56, None, "a.json"), ("INV-2", None, None, "b.json")]
        assert rows.schema["region"] == pl.String

    def test_left_out_it_is_still_refused_naming_the_setting(self, exports: Path) -> None:
        message = _refused(ReadJson(), self._config(exports, missing_columns="fill_blank"))

        assert "found no 'region' (fields) in any record" in message and "missing_everywhere: fill_blank" in message

    def test_it_takes_the_type_column_types_declares(self, exports: Path) -> None:
        declared = [{"column": "region", "type": "Date"}, {"column": "amount", "type": "Decimal", "places": 2}]

        rows = _rows(ReadJson(), self._config(exports, column_types=declared, **FILL))

        assert rows.schema["region"] == pl.Date and rows.schema["amount"] == pl.Decimal(38, 2)
        assert rows["amount"].to_list() == [Decimal("1234.56"), None]

    def test_a_file_with_no_records_gives_the_declared_types(self, tmp_path: Path) -> None:
        path = _write(tmp_path / "a.json", b"[]")
        declared = [{"column": "invoice", "type": "String"}, {"column": "booked_on", "type": "Date"}]
        config = {"path": str(path), "fields": ["invoice", "booked_on"], "allow_empty": True, "column_types": declared}

        rows = _rows(ReadJson(), {**config, **FILL})

        assert rows.height == 0 and rows.schema == pl.Schema({"invoice": pl.String, "booked_on": pl.Date})

    def test_a_dated_field_some_record_has_is_read_as_declared(self, exports: Path) -> None:
        _write(exports / "c.json", b'[{"invoice": "INV-3", "region": "2026-01-31"}]')

        rows = _rows(ReadJson(), self._config(exports, column_types=[{"column": "region", "type": "Date"}], **FILL))

        assert rows["region"].to_list() == [None, None, dt.date(2026, 1, 31)]
