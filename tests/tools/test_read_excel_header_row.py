"""read_excel's header_row_containing: the header is the first row holding every heading listed.

A client file's title block is a different height from file to file, so skip_rows cannot be fixed.
The header is found by what it holds instead. Rows above it are never read, so text in a title
block cannot change a column's type.
"""

import datetime as dt
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import xlsxwriter

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.read_excel import ReadExcel

HEADINGS = ["Client ID", "Client Name", "Employee ID", "Pay Date", "Deduction Code", "Deduction Amount"]
WANTED = ["Client Name", "Deduction Amount"]


def _workbook(path: Path, sheets: Mapping[str, Sequence[tuple[int, Sequence[Any]]]]) -> Path:
    """Each sheet as (row number from 1, cells) pairs, so blank rows are simply not written."""
    with xlsxwriter.Workbook(str(path)) as workbook:
        date_format = workbook.add_format({"num_format": "mm/dd/yyyy"})
        for name, rows in sheets.items():
            sheet = workbook.add_worksheet(name)
            for number, cells in rows:
                for column, value in enumerate(cells):
                    if value is None:
                        continue
                    if isinstance(value, dt.date):
                        sheet.write_datetime(number - 1, column, dt.datetime.combine(value, dt.time()), date_format)
                    else:
                        sheet.write(number - 1, column, value)
    return path


def _report(title_rows: Sequence[tuple[int, Sequence[Any]]], header_at: int, headings: Sequence[str] = HEADINGS) -> list[tuple[int, Sequence[Any]]]:
    """The client's layout: a title block, the header on row ``header_at``, two figures, a blank, a total."""
    order = list(headings)

    def row(values: Mapping[str, Any]) -> list[Any]:
        return [values.get(heading) for heading in order]

    first = {"Client ID": "C001", "Client Name": "First client", "Employee ID": "E1", "Pay Date": dt.date(2026, 6, 5),
             "Deduction Code": "ZZ", "Deduction Amount": 120}
    second = {"Client ID": "C002", "Client Name": "Second client", "Employee ID": "E2",
              "Pay Date": dt.date(2026, 6, 12), "Deduction Code": "ZZ", "Deduction Amount": 290}
    return [
        *title_rows,
        (header_at, order),
        (header_at + 1, row(first)),
        (header_at + 2, row(second)),
        (header_at + 4, row({"Deduction Amount": 410})),
    ]


def _read(path: Path, **config: Any) -> pl.DataFrame:
    return run_tool(ReadExcel(), Ports(), {"path": str(path), "sheet": "Report", **config})["rows"]


def _refused(path: Path, **config: Any) -> str:
    with pytest.raises(ConfigError) as raised:
        _read(path, **config)
    return str(raised.value)


EXPECTED = pl.DataFrame(
    {
        "Client ID": ["C001", "C002", None],
        "Client Name": ["First client", "Second client", None],
        "Employee ID": ["E1", "E2", None],
        "Pay Date": [dt.date(2026, 6, 5), dt.date(2026, 6, 12), None],
        "Deduction Code": ["ZZ", "ZZ", None],
        "Deduction Amount": [120, 290, 410],
    }
)

TITLE_BLOCKS = {
    "no title": ([], 1),
    "the client's title block": ([(1, ["EMPLOYEE DEDUCTION CODE REPORT"]), (3, ["Pay Date Range: 06/01/2026 through 06/30/2026"])], 5),
    "a taller title block": ([(1, ["REPORT"]), (2, ["Run on 2026-07-01"]), (3, ["Client: all"]), (7, ["Page 1"])], 9),
    "blank rows before the title": ([(4, ["REPORT"])], 6),
    "a title in a later column": ([(2, [None, None, "REPORT"])], 4),
}


class TestTheHeaderIsFound:
    @pytest.mark.parametrize("layout", list(TITLE_BLOCKS), ids=list(TITLE_BLOCKS))
    def test_the_same_table_comes_back_whatever_is_above_it(self, tmp_path: Path, layout: str) -> None:
        title, header_at = TITLE_BLOCKS[layout]
        path = _workbook(tmp_path / "report.xlsx", {"Report": _report(title, header_at)})

        frame = _read(path, header_row_containing=WANTED)

        assert frame.equals(EXPECTED), frame
        assert frame.schema["Pay Date"] == pl.Date and frame.schema["Deduction Amount"] == pl.Int64

    def test_the_headings_may_be_in_any_column_and_listed_in_any_order(self, tmp_path: Path) -> None:
        shuffled = ["Deduction Amount", "Pay Date", "Client ID", "Deduction Code", "Employee ID", "Client Name"]
        path = _workbook(tmp_path / "report.xlsx", {"Report": _report([(1, ["REPORT"])], 3, shuffled)})

        frame = _read(path, header_row_containing=["Deduction Amount", "Client Name"])

        assert frame.columns == shuffled
        assert frame.select(HEADINGS).equals(EXPECTED)

    def test_a_row_holding_only_some_of_the_headings_is_not_the_header(self, tmp_path: Path) -> None:
        """A title such as 'Client Name' alone, above the real header, must be passed over."""
        title = [(1, ["Client Name", "of the report"]), (2, [None, "Deduction Amount"])]
        path = _workbook(tmp_path / "report.xlsx", {"Report": _report(title, 4)})

        assert _read(path, header_row_containing=WANTED).equals(EXPECTED)

    def test_the_first_row_holding_every_heading_wins(self, tmp_path: Path) -> None:
        """The same headings repeated further down, as a printed report repeats them, are data."""
        rows = _report([], 2)
        rows.append((9, HEADINGS))
        path = _workbook(tmp_path / "report.xlsx", {"Report": rows})

        frame = _read(path, header_row_containing=WANTED, as_text=True)

        assert frame.height == 4 and frame["Client Name"].to_list()[-1] == "Client Name"

    def test_text_in_the_title_block_never_reaches_a_column(self, tmp_path: Path) -> None:
        """Title text above a column of figures would make it text if it were read."""
        title = [(1, [None, None, None, None, None, "Amounts in dollars"])]
        path = _workbook(tmp_path / "report.xlsx", {"Report": _report(title, 3)})

        assert _read(path, header_row_containing=WANTED).schema["Deduction Amount"] == pl.Int64

    def test_a_number_heading_is_matched_by_its_digits(self, tmp_path: Path) -> None:
        path = _workbook(tmp_path / "report.xlsx", {"Report": [(1, ["Title"]), (3, ["key", 2026]), (4, ["a", 5])]})

        frame = _read(path, header_row_containing=["2026", "key"])

        assert frame.columns == ["key", "2026"] and frame["2026"].to_list() == [5]

    def test_it_works_with_as_text(self, tmp_path: Path) -> None:
        path = _workbook(tmp_path / "report.xlsx", {"Report": _report([(1, ["REPORT"])], 4)})

        frame = _read(path, header_row_containing=WANTED, as_text=True)

        assert frame["Pay Date"].to_list() == ["2026-06-05", "2026-06-12", None]
        assert frame["Deduction Amount"].to_list() == ["120", "290", "410"]

    def test_each_matching_sheet_finds_its_own_header(self, tmp_path: Path) -> None:
        path = _workbook(
            tmp_path / "report.xlsx",
            {
                "June": _report([(1, ["JUNE"])], 3),
                "July": _report([(1, ["JULY"]), (2, ["second title line"]), (5, ["note"])], 7),
            },
        )

        frame = run_tool(
            ReadExcel(),
            Ports(),
            {"path": str(path), "sheets_matching": "^J", "sheet_column": "month", "header_row_containing": WANTED},
        )["rows"]

        assert frame.height == 6
        assert frame.filter(pl.col("month") == "July").drop("month").equals(EXPECTED)


class TestNoHeaderIsFound:
    def test_no_row_holding_every_heading_is_refused_naming_them(self, tmp_path: Path) -> None:
        path = _workbook(tmp_path / "report.xlsx", {"Report": _report([(1, ["REPORT"])], 3)})

        message = _refused(path, header_row_containing=["Client Name", "Gross Pay"])

        assert "'Client Name', 'Gross Pay'" in message and "no row" in message and "'Report'" in message
        assert "ignored" not in message

    def test_a_near_miss_in_capitals_or_spaces_names_the_row(self, tmp_path: Path) -> None:
        path = _workbook(tmp_path / "report.xlsx", {"Report": _report([(1, ["REPORT"])], 3)})

        message = _refused(path, header_row_containing=["client name", "Deduction Amount "])

        assert "Row 3 holds them once capitals and spaces are ignored" in message
        assert "'Client Name'" in message

    def test_an_empty_sheet_is_refused(self, tmp_path: Path) -> None:
        path = _workbook(tmp_path / "report.xlsx", {"Report": []})

        assert "found nothing on sheet 'Report'" in _refused(path, header_row_containing=WANTED)


class TestTheSettingIsChecked:
    @pytest.mark.parametrize(
        ("extra", "named"),
        [
            ({"skip_rows": 2}, "'skip_rows'"),
            ({"has_header": False}, "'has_header'"),
            ({"header_row_containing": ["Client Name", "Client Name"]}, "more than once"),
            ({"header_row_containing": []}, "header_row_containing"),
            ({"header_row_containing": ["Client Name", ""]}, "header_row_containing"),
        ],
    )
    def test_a_setting_that_cannot_work_is_refused_before_the_file_is_read(self, extra: Mapping[str, Any], named: str) -> None:
        config = {"path": "missing.xlsx", "sheet": "Report", "header_row_containing": WANTED, **extra}
        with pytest.raises(ConfigError) as raised:
            run_tool(ReadExcel(), Ports(), config)

        assert named in str(raised.value)
        assert "found no file" not in str(raised.value)

    def test_without_it_skip_rows_still_places_the_header(self, tmp_path: Path) -> None:
        path = _workbook(tmp_path / "report.xlsx", {"Report": _report([(1, ["REPORT"])], 3)})

        assert _read(path, skip_rows=2).equals(EXPECTED)
