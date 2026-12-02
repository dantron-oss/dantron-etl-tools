"""read_csv and read_excel with 'columns' and 'missing_columns', and read_json's 'fields' with 'missing_columns'.

The rules pinned here, each with its mirror:

- With 'columns', each file gives only those columns, in that order. A file with an extra column and
  one without it stack to the same columns. Without 'columns', the file with the extra column is
  still refused, as before.
- A left-out column is not typed or checked: a leading zero in a CSV column, text far down a
  workbook column of figures, and an error cell under 'error_cells: refuse' stop the run in a kept
  column and not in a left-out one. The header is still checked whole.
- A listed column one file lacks: 'refuse' (the default) stops the run naming the file, the column
  and the columns it has; 'fill_blank' gives that file's rows a blank, typed as the other files type
  the column (a declared Decimal, or figures). A listed column every file lacks is refused under
  both, as a typo; so is one the only file read lacks.
- A header-only file lacking a listed column is refused under 'refuse', and takes part under
  'fill_blank'.
- Types follow the stacking rule already there: whole and decimal figures together become decimal;
  text and figures in a kept column are refused; the same clash in a left-out column is not.
- Leaving columns out never drops a row: a workbook row blank in the kept columns but not in a
  left-out one is kept; a row blank everywhere is dropped, as before.
- With sheets_matching, a column counts as in the workbook when any matched sheet has it.
- Settings: a column listed twice, 'fill_blank' without a list, column_types naming a column the list
  leaves out, and a listed column that file_column or sheet_column adds are refused. The values
  'refuse' and 'fill_blank' survive YAML.
- read_json: 'fields' is its list. A field a record lacks is refused by default and null with
  'fill_blank'; a field no record of any file has is refused even then, but not when no record was read.
"""

from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import xlsxwriter
import yaml

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.read_csv import ReadCsv
from dantron_etl.tools.read_excel import ReadExcel
from dantron_etl.tools.read_json import ReadJson


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _csv(config: dict[str, Any]) -> pl.DataFrame:
    return run_tool(ReadCsv(), Ports(), config)["rows"]


def _refused(tool: Any, config: dict[str, Any], error: type[Exception] = ConfigError) -> str:
    with pytest.raises(error) as caught:
        run_tool(tool, Ports(), config)
    return str(caught.value)


@pytest.fixture
def ledgers(tmp_path: Path) -> Path:
    """Two delivered files and one made by hand, with an extra 'note' column whose values are awkward."""
    _write(tmp_path / "in" / "a.csv", b"invoice,amount\nINV-1,1234.56\n")
    _write(tmp_path / "in" / "b.csv", b"amount,invoice,note\n100,INV-2,007\n")
    return tmp_path / "in"


def _stacked(folder: Path, **config: Any) -> dict[str, Any]:
    return {"paths_matching": str(folder / "*.csv"), "file_column": "file", **config}


class TestTheListedColumnsOnly:
    def test_a_file_with_an_extra_column_and_one_without_give_the_same_columns(self, ledgers: Path) -> None:
        rows = _csv(_stacked(ledgers, columns=["invoice", "amount"]))

        assert rows.to_dicts() == [
            {"invoice": "INV-1", "amount": 1234.56, "file": "a.csv"},
            {"invoice": "INV-2", "amount": 100.0, "file": "b.csv"},
        ]

    def test_without_columns_the_file_with_the_extra_column_is_still_refused(self, ledgers: Path) -> None:
        _write(ledgers / "b.csv", b"amount,invoice,note\n100,INV-2,late\n")

        message = _refused(ReadCsv(), _stacked(ledgers), DataError)

        assert "'b.csv'" in message and "it has 'note' as well" in message

    def test_the_order_is_the_list_s_not_the_file_s(self, ledgers: Path) -> None:
        assert _csv(_stacked(ledgers, columns=["amount", "invoice"])).columns == ["amount", "invoice", "file"]

    def test_a_left_out_column_is_not_typed_and_a_kept_one_is(self, ledgers: Path) -> None:
        """'007' would lose its zero read as a number: refused where it is kept, ignored where it is not."""
        assert _csv(_stacked(ledgers, columns=["invoice"]))["invoice"].to_list() == ["INV-1", "INV-2"]

        _write(ledgers / "a.csv", b"invoice,amount,note\nINV-1,1,012\n")
        message = _refused(ReadCsv(), _stacked(ledgers, columns=["invoice", "note"]), DataError)
        assert "'note'" in message and "leading zero" in message

    def test_a_type_clash_in_a_left_out_column_is_not_refused_and_in_a_kept_one_is(self, tmp_path: Path) -> None:
        _write(tmp_path / "a.csv", b"invoice,note\nINV-1,7\n")
        _write(tmp_path / "b.csv", b"invoice,note\nINV-2,late\n")

        assert _csv(_stacked(tmp_path, columns=["invoice"])).height == 2
        assert "cannot stack column 'note'" in _refused(ReadCsv(), _stacked(tmp_path, columns=["invoice", "note"]))

    def test_whole_and_decimal_figures_from_two_files_become_decimal(self, tmp_path: Path) -> None:
        _write(tmp_path / "a.csv", b"amount\n7\n")
        _write(tmp_path / "b.csv", b"amount,note\n2.5,x\n")

        assert _csv(_stacked(tmp_path, columns=["amount"]))["amount"].to_list() == [7.0, 2.5]

    def test_one_file_named_in_path_keeps_the_listed_columns(self, ledgers: Path) -> None:
        rows = _csv({"path": str(ledgers / "b.csv"), "columns": ["invoice", "amount"]})

        assert rows.to_dicts() == [{"invoice": "INV-2", "amount": 100}]

    def test_the_header_is_still_checked_whole(self, tmp_path: Path) -> None:
        _write(tmp_path / "a.csv", b"invoice,note,note\nINV-1,x,y\n")

        assert "more than once" in _refused(ReadCsv(), {"path": str(tmp_path / "a.csv"), "columns": ["invoice"]})


class TestAColumnAFileLacks:
    @pytest.fixture
    def one_lacks(self, tmp_path: Path) -> Path:
        _write(tmp_path / "a.csv", b"invoice,amount\nINV-1,1234.56\n")
        _write(tmp_path / "b.csv", b"invoice\nINV-2\nINV-3\n")
        return tmp_path

    def test_refuse_is_the_default_and_names_the_file_the_column_and_what_it_has(self, one_lacks: Path) -> None:
        message = _refused(ReadCsv(), _stacked(one_lacks, columns=["invoice", "amount"]))

        assert "found no column 'amount'" in message and "b.csv" in message and "it has: 'invoice'" in message

    def test_fill_blank_leaves_that_file_s_rows_blank_typed_as_the_others(self, one_lacks: Path) -> None:
        rows = _csv(_stacked(one_lacks, columns=["invoice", "amount"], missing_columns="fill_blank"))

        assert rows.to_dicts() == [
            {"invoice": "INV-1", "amount": 1234.56, "file": "a.csv"},
            {"invoice": "INV-2", "amount": None, "file": "b.csv"},
            {"invoice": "INV-3", "amount": None, "file": "b.csv"},
        ]
        assert rows.schema["amount"] == pl.Float64

    def test_fill_blank_takes_a_declared_type(self, one_lacks: Path) -> None:
        rows = _csv(
            _stacked(
                one_lacks,
                columns=["invoice", "amount"],
                missing_columns="fill_blank",
                column_types=[{"column": "amount", "type": "Decimal", "places": 2}],
            )
        )

        assert rows.schema["amount"] == pl.Decimal(38, 2)
        assert rows["amount"].to_list() == [Decimal("1234.56"), None, None]

    def test_fill_blank_when_the_file_lacking_it_comes_first(self, tmp_path: Path) -> None:
        _write(tmp_path / "a.csv", b"invoice\nINV-1\n")
        _write(tmp_path / "b.csv", b"invoice,amount\nINV-2,5\n")

        rows = _csv(_stacked(tmp_path, columns=["invoice", "amount"], missing_columns="fill_blank"))

        assert rows["amount"].to_list() == [None, 5] and rows.schema["amount"] == pl.Int64

    def test_fill_blank_takes_the_type_of_a_file_that_has_the_column_even_when_it_is_empty(self, tmp_path: Path) -> None:
        """The file lacking it comes first; the one that has it holds it as text, all blank. Text it is."""
        _write(tmp_path / "a.csv", b"invoice\nINV-1\n")
        _write(tmp_path / "b.csv", b"invoice,amount\nINV-2,\n")

        rows = _csv(_stacked(tmp_path, columns=["invoice", "amount"], missing_columns="fill_blank"))

        assert rows.schema["amount"] == pl.String and rows["amount"].to_list() == [None, None]

    def test_a_file_with_none_of_the_listed_columns_keeps_its_rows(self, tmp_path: Path) -> None:
        _write(tmp_path / "a.csv", b"invoice\nINV-1\n")
        _write(tmp_path / "b.csv", b"note\nx\ny\n")

        rows = _csv(_stacked(tmp_path, columns=["invoice"], missing_columns="fill_blank"))

        assert rows["invoice"].to_list() == ["INV-1", None, None]

    @pytest.mark.parametrize("missing", ["refuse", "fill_blank"])
    def test_a_column_every_file_lacks_is_refused_as_a_typo(self, one_lacks: Path, missing: str) -> None:
        message = _refused(ReadCsv(), _stacked(one_lacks, columns=["invoice", "amout"], missing_columns=missing))

        assert "'amout'" in message
        if missing == "fill_blank":
            assert "in any of the 2 file(s)" in message and "most likely a typo" in message

    @pytest.mark.parametrize("missing", ["refuse", "fill_blank"])
    def test_one_file_lacking_it_is_every_file_lacking_it(self, one_lacks: Path, missing: str) -> None:
        message = _refused(ReadCsv(), {"path": str(one_lacks / "b.csv"), "columns": ["amount"], "missing_columns": missing})

        assert "'amount'" in message

    def test_a_header_only_file_lacking_it_is_refused_under_refuse(self, tmp_path: Path) -> None:
        _write(tmp_path / "a.csv", b"invoice,amount\nINV-1,2.5\n")
        _write(tmp_path / "b.csv", b"invoice\n")

        assert "b.csv" in _refused(ReadCsv(), _stacked(tmp_path, columns=["invoice", "amount"]))
        rows = _csv(_stacked(tmp_path, columns=["invoice", "amount"], missing_columns="fill_blank"))
        assert rows.height == 1 and rows.schema["amount"] == pl.Float64


class TestTheSettings:
    @pytest.mark.parametrize(
        ("config", "said"),
        [
            ({"columns": ["invoice", "invoice"]}, "names 'invoice' twice"),
            ({"missing_columns": "fill_blank"}, "only used with 'columns'"),
            ({"columns": ["invoice"], "column_types": [{"column": "amount", "type": "Float64"}]}, "does not keep"),
            ({"columns": ["invoice", "file"], "paths_matching": "in/*.csv", "file_column": "file"}, "file_column"),
            ({"columns": []}, "columns"),
            ({"columns": ["invoice"], "missing_columns": "blank"}, "missing_columns"),
        ],
    )
    def test_settings_that_cannot_work_are_refused_by_name(self, tmp_path: Path, config: dict[str, Any], said: str) -> None:
        source = {} if "paths_matching" in config else {"path": str(_write(tmp_path / "a.csv", b"invoice\nINV-1\n"))}

        assert said in _refused(ReadCsv(), {**source, **config})

    def test_read_excel_refuses_a_listed_column_sheet_column_adds(self, tmp_path: Path) -> None:
        message = _refused(
            ReadExcel(), {"path": "a.xlsx", "sheets_matching": ".", "sheet_column": "sheet", "columns": ["sheet"]}
        )

        assert "sheet_column" in message

    def test_the_values_survive_yaml(self) -> None:
        template = ReadCsv().config_template()
        loaded = yaml.safe_load("[" + ", ".join(template["missing_columns"].enum or ()) + "]")

        assert loaded == ["refuse", "fill_blank"] and template["missing_columns"].default == "refuse"

    def test_a_pipeline_file_with_both_settings_loads_and_runs(self, ledgers: Path) -> None:
        from dantron_etl import read_pipeline, run_pipeline

        pipeline = _write(
            ledgers.parent / "pipelines" / "pick.yaml",
            b"name: pick\nsteps:\n"
            b"  - id: read\n    tool: read_csv\n"
            b"    config: {paths_matching: in/*.csv, file_column: file, columns: [invoice], missing_columns: refuse}\n"
            b"  - id: check\n    tool: assert_rows\n    config: {predicate: \"[invoice] != ''\"}\n    inputs: {rows: read.rows}\n",
        )

        trace = run_pipeline(read_pipeline(pipeline), base_dir=ledgers.parent)

        assert trace.frame("read.rows")["invoice"].to_list() == ["INV-1", "INV-2"]


# ---------------------------------------------------------------------------
# Workbooks
# ---------------------------------------------------------------------------


def _workbook(path: Path, sheets: dict[str, list[list[Any]]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with xlsxwriter.Workbook(str(path)) as workbook:
        for name, rows in sheets.items():
            worksheet = workbook.add_worksheet(name)
            for index, row in enumerate(rows):
                for column, value in enumerate(row):
                    if isinstance(value, str) and value.startswith("="):
                        worksheet.write_formula(index, column, value, None, "#N/A")
                    elif value is not None:
                        worksheet.write(index, column, value)
    return path


def _excel(config: dict[str, Any]) -> pl.DataFrame:
    return run_tool(ReadExcel(), Ports(), config)["rows"]


def _figures_then_text() -> list[list[Any]]:
    """A 'note' column of figures with text far below, past the rows the engine decides a type from."""
    return [["invoice", "amount", "note"], *[[f"INV-{n}", n, n] for n in range(1, 120)], ["INV-120", 120, "see Partner A"]]


class TestWorkbooks:
    def test_a_workbook_with_an_extra_column_and_one_without_give_the_same_columns(self, tmp_path: Path) -> None:
        _workbook(tmp_path / "a.xlsx", {"Data": [["invoice", "amount"], ["INV-1", 1234.56]]})
        _workbook(tmp_path / "b.xlsx", {"Data": [["amount", "note", "invoice"], [100.1, "by hand", "INV-2"]]})

        rows = _excel({"paths_matching": str(tmp_path / "*.xlsx"), "file_column": "file", "sheet": "Data", "columns": ["invoice", "amount"]})

        assert rows.rows() == [("INV-1", 1234.56, "a.xlsx"), ("INV-2", 100.1, "b.xlsx")]

    def test_text_far_down_a_left_out_column_is_let_through_and_in_a_kept_one_is_refused(self, tmp_path: Path) -> None:
        path = str(_workbook(tmp_path / "a.xlsx", {"Data": _figures_then_text()}))

        assert _excel({"path": path, "sheet": "Data", "columns": ["invoice", "amount"]}).height == 120
        message = _refused(ReadExcel(), {"path": path, "sheet": "Data", "columns": ["invoice", "note"]}, DataError)
        assert "'note'" in message and "see Partner A" in message

    def test_an_error_cell_in_a_left_out_column_is_let_through_and_in_a_kept_one_is_refused(self, tmp_path: Path) -> None:
        path = str(_workbook(tmp_path / "a.xlsx", {"Data": [["invoice", "region"], ["INV-1", "=NA()"]]}))
        config = {"path": path, "sheet": "Data", "error_cells": "refuse"}

        assert _excel({**config, "columns": ["invoice"]}).rows() == [("INV-1",)]
        assert "error cell" in _refused(ReadExcel(), {**config, "columns": ["invoice", "region"]}, DataError)

    def test_a_left_out_error_cell_is_not_counted_in_the_note(self, tmp_path: Path) -> None:
        path = str(_workbook(tmp_path / "a.xlsx", {"Data": [["invoice", "region"], ["INV-1", "=NA()"]]}))

        assert run_tool(ReadExcel(), Ports(), {"path": path, "sheet": "Data", "columns": ["invoice"]}).notes == ()
        assert run_tool(ReadExcel(), Ports(), {"path": path, "sheet": "Data", "columns": ["region"]}).notes != ()

    def test_leaving_columns_out_never_drops_a_row(self, tmp_path: Path) -> None:
        path = str(_workbook(tmp_path / "a.xlsx", {"Data": [["invoice", "note"], ["INV-1", None], [None, "a note"], [None, None], ["INV-2", None]]}))

        assert _excel({"path": path, "sheet": "Data", "columns": ["invoice"]})["invoice"].to_list() == ["INV-1", None, "INV-2"]

    def test_fill_blank_across_workbooks_takes_the_other_workbook_s_type(self, tmp_path: Path) -> None:
        _workbook(tmp_path / "a.xlsx", {"Data": [["invoice"], ["INV-1"]]})
        _workbook(tmp_path / "b.xlsx", {"Data": [["invoice", "paid"], ["INV-2", True]]})
        config = {"paths_matching": str(tmp_path / "*.xlsx"), "file_column": "file", "sheet": "Data", "columns": ["invoice", "paid"]}

        message = _refused(ReadExcel(), config)
        assert "sheet 'Data' of" in message and "a.xlsx" in message and "it has: 'invoice'" in message
        rows = _excel({**config, "missing_columns": "fill_blank"})
        assert rows["paid"].to_list() == [None, True] and rows.schema["paid"] == pl.Boolean

    def test_a_header_only_sheet_lacking_a_column_is_refused_under_refuse(self, tmp_path: Path) -> None:
        _workbook(tmp_path / "a.xlsx", {"Data": [["invoice", "amount"], ["INV-1", 2.5]]})
        _workbook(tmp_path / "b.xlsx", {"Data": [["invoice"]]})
        config = {"paths_matching": str(tmp_path / "*.xlsx"), "file_column": "file", "sheet": "Data", "columns": ["invoice", "amount"]}

        assert "b.xlsx" in _refused(ReadExcel(), config)
        assert _excel({**config, "missing_columns": "fill_blank"}).rows() == [("INV-1", 2.5, "a.xlsx")]

    def test_with_sheets_matching_a_column_any_sheet_has_is_in_the_workbook(self, tmp_path: Path) -> None:
        path = str(
            _workbook(
                tmp_path / "a.xlsx",
                {"Jan": [["invoice", "note"], ["INV-1", 5]], "Feb": [["invoice", "amount", "note"], ["INV-2", 2.5, "late"]]},
            )
        )
        config = {"path": path, "sheets_matching": "^(Jan|Feb)$", "sheet_column": "sheet"}

        rows = _excel({**config, "columns": ["invoice", "amount"]})
        assert rows.rows() == [("INV-1", None, "Jan"), ("INV-2", 2.5, "Feb")]
        assert "cannot stack column 'note'" in _refused(ReadExcel(), config)
        message = _refused(ReadExcel(), {**config, "columns": ["invoice", "total"]})
        assert "the sheets of" in message and "'total'" in message

    def test_with_sheets_matching_a_column_no_sheet_has_is_filled_from_another_workbook(self, tmp_path: Path) -> None:
        _workbook(tmp_path / "a.xlsx", {"Jan": [["invoice"], ["INV-1"]]})
        _workbook(tmp_path / "b.xlsx", {"Jan": [["invoice", "amount"], ["INV-2", 3]]})
        config = {
            "paths_matching": str(tmp_path / "*.xlsx"),
            "file_column": "file",
            "sheets_matching": "Jan",
            "sheet_column": "sheet",
            "columns": ["invoice", "amount"],
            "missing_columns": "fill_blank",
        }

        rows = _excel(config)

        assert rows.rows() == [("INV-1", None, "Jan", "a.xlsx"), ("INV-2", 3, "Jan", "b.xlsx")]


# ---------------------------------------------------------------------------
# JSON: 'fields' is the list
# ---------------------------------------------------------------------------


class TestJsonFields:
    @pytest.fixture
    def exports(self, tmp_path: Path) -> Path:
        _write(tmp_path / "a.json", b'[{"invoice": "INV-1", "amount": 1234.56, "note": "x"}]')
        _write(tmp_path / "b.json", b'[{"invoice": "INV-2"}, {"invoice": "INV-3", "amount": 5.5}]')
        return tmp_path

    def _config(self, folder: Path, **config: Any) -> dict[str, Any]:
        return {"paths_matching": str(folder / "*.json"), "file_column": "file", "fields": ["invoice", "amount"], **config}

    def test_a_field_a_record_lacks_is_refused_by_default(self, exports: Path) -> None:
        message = _refused(ReadJson(), self._config(exports))

        assert "found no 'amount' (fields) in record 1" in message and "b.json" in message

    def test_with_fill_blank_it_is_null_in_that_row(self, exports: Path) -> None:
        rows = run_tool(ReadJson(), Ports(), self._config(exports, missing_columns="fill_blank"))["rows"]

        assert rows.rows() == [("INV-1", 1234.56, "a.json"), ("INV-2", None, "b.json"), ("INV-3", 5.5, "b.json")]

    def test_a_file_whose_records_all_lack_it_takes_the_others_type(self, tmp_path: Path) -> None:
        _write(tmp_path / "a.json", b'[{"invoice": "INV-1"}]')
        _write(tmp_path / "b.json", b'[{"invoice": "INV-2", "amount": 7}]')

        rows = run_tool(ReadJson(), Ports(), self._config(tmp_path, missing_columns="fill_blank"))["rows"]

        assert rows["amount"].to_list() == [None, 7] and rows.schema["amount"] == pl.Int64

    @pytest.mark.parametrize("missing", ["refuse", "fill_blank"])
    def test_a_field_no_record_of_any_file_has_is_refused(self, exports: Path, missing: str) -> None:
        message = _refused(ReadJson(), self._config(exports, fields=["invoice", "amout"], missing_columns=missing))

        assert "'amout'" in message
        if missing == "fill_blank":
            assert "in any record of the 2 file(s)" in message

    def test_no_records_at_all_is_not_taken_for_a_typo(self, tmp_path: Path) -> None:
        _write(tmp_path / "a.json", b"[]")

        rows = run_tool(
            ReadJson(),
            Ports(),
            {
                "path": str(tmp_path / "a.json"),
                "fields": ["invoice"],
                "missing_columns": "fill_blank",
                "allow_empty": True,
                "column_types": [{"column": "invoice", "type": "String"}],
            },
        )["rows"]

        assert rows.height == 0 and rows.columns == ["invoice"]

    def test_fill_blank_without_fields_is_refused(self, exports: Path) -> None:
        message = _refused(ReadJson(), {"path": str(exports / "a.json"), "missing_columns": "fill_blank"})

        assert "only used with 'fields'" in message
