"""write_excel: 'date_headings' writes headings that read as ISO dates as real date cells.

The rules pinned here, each with its mirror:

- With 'date_headings: {format}', a heading that reads YYYY-MM-DD is a date cell in that number
  format; a heading that does not ('line', '2026-02-30') stays text. Without the setting, the same
  heading is text. The column keeps its name: a format rule and a formula naming it still apply.
- 'columns' limits it to those listed: a listed heading is a date, an unlisted ISO heading stays
  text. A listed column the table does not write, or one that does not read as a date, is refused,
  with rows and with none. Without 'columns', a table with no heading that reads as a date is
  refused; with one, it is not.
- A label from 'heading_labels' or 'heading_labels_from' wins: that heading is its label, as text,
  while an unlabelled neighbour is a date. A blank heading stays blank.
- Refused with 'table' (needs text headings), with 'headings: false', with 'orientation: columns',
  on a column an 'across' formula fills (by name or by type), and on a tab a template's pivot
  reads. The mirror of each: without that setting, or on a column the formula does not fill, it is
  written.
- On a block it changes the block's heading row, not the table's before it.
- A streamed tab gives the same heading cells as the normal writer.
"""

from datetime import date, datetime
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

GRID = pl.DataFrame({"line": ["Sales", "Fees"], "2026-01-31": [1234.56, 123.46], "2026-02-28": [1000.0, 100.0]})
MONTHS = {"format": "mmm yy"}
PIVOT_TEMPLATE = Path(__file__).parent.parent / "fixtures" / "pivot_saved_by_excel.xlsx"


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(ConfigError) as caught:
        write(frames, config)
    return str(caught.value)


def one_tab(tmp_path: Path, **entry: Any) -> dict[str, Any]:
    return {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "grid", "sheet": "S", **entry}]}


def headings(path: Path, cells: str = "A1:C1", sheet: str = "S") -> list[tuple[Any, str]]:
    return [(cell.value, cell.number_format) for row in openpyxl.load_workbook(path)[sheet][cells] for cell in row]


JAN, FEB = datetime(2026, 1, 31), datetime(2026, 2, 28)


class TestDateCells:
    def test_each_iso_heading_is_a_date_in_the_format(self, tmp_path: Path) -> None:
        write({"grid": GRID}, one_tab(tmp_path, date_headings=MONTHS))
        assert headings(tmp_path / "a.xlsx") == [("line", "General"), (JAN, "mmm yy"), (FEB, "mmm yy")]

    def test_without_the_setting_the_headings_are_text(self, tmp_path: Path) -> None:
        write({"grid": GRID}, one_tab(tmp_path))
        assert headings(tmp_path / "a.xlsx") == [("line", "General"), ("2026-01-31", "General"), ("2026-02-28", "General")]

    def test_a_heading_naming_no_real_date_stays_text(self, tmp_path: Path) -> None:
        frame = GRID.rename({"2026-02-28": "2026-02-30"})
        write({"grid": frame}, one_tab(tmp_path, date_headings=MONTHS))
        assert headings(tmp_path / "a.xlsx") == [("line", "General"), (JAN, "mmm yy"), ("2026-02-30", "General")]

    def test_the_column_keeps_its_name_for_formats_and_formulas(self, tmp_path: Path) -> None:
        frame = GRID.with_columns(pl.col("2026-01-31").alias("units"), (pl.col("2026-01-31") * 2).alias("2026-03-31"))
        entry = {
            "date_headings": MONTHS,
            "formats": [{"column": "2026-01-31", "format": "#,##0.00"}],
            "formulas": [{"column": "2026-03-31", "value": "[units] * 2"}],
        }
        write({"grid": frame}, one_tab(tmp_path, **entry))
        sheet = openpyxl.load_workbook(tmp_path / "a.xlsx")["S"]
        assert (sheet["B2"].value, sheet["B2"].number_format) == (1234.56, "#,##0.00")
        assert sheet["E2"].value == "=D2*2"
        assert (sheet["E1"].value, sheet["E1"].number_format) == (datetime(2026, 3, 31), "mmm yy")


class TestColumns:
    def test_only_the_listed_headings_are_dates(self, tmp_path: Path) -> None:
        write({"grid": GRID}, one_tab(tmp_path, date_headings={**MONTHS, "columns": ["2026-02-28"]}))
        assert headings(tmp_path / "a.xlsx") == [("line", "General"), ("2026-01-31", "General"), (FEB, "mmm yy")]

    @pytest.mark.parametrize("rows", [2, 0], ids=["rows", "no_rows"])
    def test_a_listed_column_not_written_is_refused(self, tmp_path: Path, rows: int) -> None:
        config = one_tab(tmp_path, date_headings={**MONTHS, "columns": ["2026-03-31"]}, allow_empty=True)
        assert "['2026-03-31']" in refusal({"grid": GRID.head(rows)}, config)

    @pytest.mark.parametrize("rows", [2, 0], ids=["rows", "no_rows"])
    @pytest.mark.parametrize("name", ["line", "2026-02-30", "31/01/2026"])
    def test_a_listed_column_that_does_not_read_as_a_date_is_refused(self, tmp_path: Path, rows: int, name: str) -> None:
        frame = GRID.with_columns(pl.lit("x").alias(name)) if name not in GRID.columns else GRID
        config = one_tab(tmp_path, date_headings={**MONTHS, "columns": ["2026-01-31", name]}, allow_empty=True)
        message = refusal({"grid": frame.head(rows)}, config)
        assert f"[{name!r}]" in message and "do not read as a date" in message
        assert not (tmp_path / "a.xlsx").exists()

    @pytest.mark.parametrize("rows", [2, 0], ids=["rows", "no_rows"])
    def test_no_heading_reading_as_a_date_is_refused(self, tmp_path: Path, rows: int) -> None:
        frame = pl.DataFrame({"line": ["Sales", "Fees"], "Q1": [1.0, 2.0]}).head(rows)
        message = refusal({"grid": frame}, one_tab(tmp_path, date_headings=MONTHS, allow_empty=True))
        assert "none of its headings reads as a date" in message

    def test_a_column_listed_twice_is_refused(self, tmp_path: Path) -> None:
        assert "twice" in refusal({"grid": GRID}, one_tab(tmp_path, date_headings={**MONTHS, "columns": ["2026-01-31", "2026-01-31"]}))


class TestLabelsAndBlanksWin:
    def test_a_labelled_heading_is_its_label_as_text(self, tmp_path: Path) -> None:
        write({"grid": GRID}, one_tab(tmp_path, date_headings=MONTHS, heading_labels=[{"column": "2026-01-31", "label": "Opening"}]))
        assert headings(tmp_path / "a.xlsx") == [("line", "General"), ("Opening", "General"), (FEB, "mmm yy")]

    def test_a_label_from_a_port_wins_too(self, tmp_path: Path) -> None:
        labels = pl.DataFrame({"column": ["2026-02-28"], "label": ["Closing"]})
        write({"grid": GRID, "labels": labels}, one_tab(tmp_path, date_headings=MONTHS, heading_labels_from="labels"))
        assert headings(tmp_path / "a.xlsx") == [("line", "General"), (JAN, "mmm yy"), ("Closing", "General")]

    def test_a_listed_column_with_a_label_is_its_label(self, tmp_path: Path) -> None:
        entry = {"date_headings": {**MONTHS, "columns": ["2026-01-31"]}, "heading_labels": [{"column": "2026-01-31", "label": "Opening"}]}
        write({"grid": GRID}, one_tab(tmp_path, **entry))
        assert headings(tmp_path / "a.xlsx")[1] == ("Opening", "General")

    def test_a_blank_heading_stays_blank(self, tmp_path: Path) -> None:
        write({"grid": GRID}, one_tab(tmp_path, date_headings=MONTHS, blank_headings=["2026-01-31"]))
        assert headings(tmp_path / "a.xlsx") == [("line", "General"), (None, "General"), (FEB, "mmm yy")]


class TestRefusedWith:
    @pytest.mark.parametrize(
        ("entry", "words"),
        [
            pytest.param({"table": {}}, "with 'table'", id="table"),
            pytest.param({"headings": False}, "headings: false", id="no_heading_row"),
            pytest.param({"orientation": "columns"}, "orientation: columns", id="turned"),
        ],
    )
    def test_a_setting_that_needs_text_headings_or_none(self, tmp_path: Path, entry: dict[str, Any], words: str) -> None:
        assert words in refusal({"grid": GRID}, one_tab(tmp_path, date_headings=MONTHS, **entry))
        write({"grid": GRID}, one_tab(tmp_path, **entry))

    @pytest.mark.parametrize(
        "rule",
        [
            pytest.param({"column": "2026-01-31"}, id="by_name"),
            pytest.param({"column_type": "Float64"}, id="by_type"),
        ],
    )
    def test_a_column_an_across_formula_fills(self, tmp_path: Path, rule: dict[str, Any]) -> None:
        source = pl.DataFrame({"period": ["2026-01-31", "2026-02-28"], "amount": [1234.56, 1000.0]})
        frame = GRID.head(1)
        formulas = [{**rule, "across": {"port": "src", "heading_match": "period", "sum": "amount"}}]
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "grid", "sheet": "S", "formulas": formulas, "date_headings": MONTHS}, {"port": "src", "sheet": "Src"}]}
        message = refusal({"grid": frame, "src": source}, config)
        assert "'across' formulas" in message and "2026-01-31" in message

    def test_a_column_the_across_formula_does_not_fill_is_a_date(self, tmp_path: Path) -> None:
        source = pl.DataFrame({"period": ["2026-01-31"], "amount": [1234.56]})
        formulas = [{"column": "2026-01-31", "across": {"port": "src", "heading_match": "period", "sum": "amount"}}]
        entry = {"port": "grid", "sheet": "S", "formulas": formulas, "date_headings": {**MONTHS, "columns": ["2026-02-28"]}}
        write({"grid": GRID.head(1), "src": source}, {"path": str(tmp_path / "a.xlsx"), "sheets": [entry, {"port": "src", "sheet": "Src"}]})
        assert headings(tmp_path / "a.xlsx") == [("line", "General"), ("2026-01-31", "General"), (FEB, "mmm yy")]

    def test_a_tab_a_template_pivot_reads(self, tmp_path: Path) -> None:
        rows = pl.DataFrame(
            {"Date": [date(2026, 4, 2)], "Region": ["East"], "Product": ["Widget"], "Amount": [10.0], "2026-04-30": [10.0]}
        )

        def config(**entry: Any) -> dict[str, Any]:
            sheet = {"port": "rows", "sheet": "Data", **entry}
            return {"path": str(tmp_path / "out.xlsx"), "template": str(PIVOT_TEMPLATE), "overwrite": True, "pivots": {"refresh_on_open": True}, "sheets": [sheet]}

        assert "pivot table" in refusal({"rows": rows}, config(date_headings=MONTHS))
        assert not (tmp_path / "out.xlsx").exists()
        write({"rows": rows}, config())
        assert (tmp_path / "out.xlsx").exists()


def test_on_a_block_it_changes_the_blocks_headings_only(tmp_path: Path) -> None:
    config = {
        "path": str(tmp_path / "a.xlsx"),
        "sheets": [{"port": "first", "sheet": "S", "blocks": [{"port": "grid", "gap_after_previous": 1, "date_headings": MONTHS}]}],
    }
    write({"first": GRID, "grid": GRID}, config)
    assert headings(tmp_path / "a.xlsx", "A1:C1") == [("line", "General"), ("2026-01-31", "General"), ("2026-02-28", "General")]
    assert headings(tmp_path / "a.xlsx", "A5:C5") == [("line", "General"), (JAN, "mmm yy"), (FEB, "mmm yy")]


def test_a_streamed_tab_has_the_same_heading_cells(tmp_path: Path) -> None:
    found = []
    for streaming in (False, True):
        path = tmp_path / f"{streaming}.xlsx"
        entry = {"port": "grid", "sheet": "S", "title": [{"text": "Sales by month", "style": "h1"}], "date_headings": MONTHS, "header": {"bold": True}}
        write({"grid": GRID}, {"path": str(path), "streaming": streaming, "sheets": [entry]})
        sheet = openpyxl.load_workbook(path)["S"]
        found.append([(cell.value, cell.data_type, cell.number_format, cell.font.b) for row in sheet["A2:C2"] for cell in row])
    assert found[0] == found[1]
    assert found[1][1] == (JAN, "d", "mmm yy", True)
