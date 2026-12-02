"""write_excel: a formula rule whose 'when' picks no row of a workbook is skipped there.

The rules pinned here, each with its mirror:

- A rule naming a table that 'omit_when_empty' leaves out of a workbook is skipped in that workbook
  when its 'when' is false or empty on every row of its table there: the workbook is written, the
  cells keep their plain values, and the other workbooks get the formula.
- The same rule true on at least one row of that workbook is still refused, naming the file and the
  port, before any workbook is written. A rule without 'when' is still refused there too.
- The same holds for each kind that names a table (across, sum_from, count, count_from), and for a table of no
  rows, whose 'when' picks nothing.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

#: Detail lines for kind A only: kind B has none, so its Detail tab is left out.
DETAIL = pl.DataFrame({"kind": ["A", "A", "A"], "month": ["2026-01", "2026-01", "2026-02"], "account": ["4000", "1000", "4000"], "amount": [1234.56, 40.0, 7.5]})


#: What each kind of rule gives on kind A's 'Detail' row: the January lines' sum, no account named 'Detail', three lines.
FIGURES = {"across": 1274.56, "sum_from": 0.0, "count": 3.0, "count_from": 0.0}


def summary(b_detail: list[bool | None], kind: str = "across") -> pl.DataFrame:
    """Kind A: a row worked out from the detail and a row of plain figures. Kind B: plain figures, 'is_detail' as given."""
    a = pl.DataFrame({"kind": ["A", "A"], "measure": ["Detail", "Other"], "2026-01": [FIGURES[kind], 3.0], "is_detail": [True, False]})
    b = pl.DataFrame({"kind": ["B"] * len(b_detail), "measure": [f"Row {index}" for index in range(len(b_detail))], "2026-01": [float(index) for index in range(len(b_detail))], "is_detail": b_detail})
    return pl.concat([a, b.cast(a.schema)])


RULES = {
    "across": {"columns": ["2026-01"], "across": {"port": "detail", "heading_match": "month", "sum": "amount"}},
    "sum_from": {"column": "2026-01", "sum_from": {"port": "detail", "column": "amount", "match_this": ["measure"], "match_other": ["account"]}},
    "count": {"column": "2026-01", "count": {"port": "detail"}},
    "count_from": {"column": "2026-01", "count_from": {"port": "detail", "match_this": ["measure"], "match_other": ["account"]}},
}


def config(tmp_path: Path, rule: dict[str, Any], **summary_entry: Any) -> dict[str, Any]:
    return {
        "path": str(tmp_path / "*.xlsx"),
        "file_name_from": "kind",
        "sheets": [
            {"port": "summary", "sheet": "Summary", "formulas": [rule], **summary_entry},
            {"port": "detail", "sheet": "Detail", "omit_when_empty": True},
        ],
    }


def write(frames: dict[str, pl.DataFrame], settings: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), settings)


class TestARuleThatPicksNoRowIsSkipped:
    @pytest.mark.parametrize("b_detail", [[False, False], [False, None], [None, None]], ids=["false", "false_and_empty", "empty"])
    def test_the_workbook_without_the_table_is_written_and_the_other_gets_the_formula(self, tmp_path: Path, b_detail: list[bool | None]) -> None:
        write({"summary": summary(b_detail), "detail": DETAIL}, config(tmp_path, {**RULES["across"], "when": "is_detail"}))
        a, b = openpyxl.load_workbook(tmp_path / "A.xlsx"), openpyxl.load_workbook(tmp_path / "B.xlsx")
        assert (a.sheetnames, b.sheetnames) == (["Summary", "Detail"], ["Summary"])
        assert str(a["Summary"]["B2"].value).startswith("=SUMIFS('Detail'!")
        assert a["Summary"]["B3"].value == 3.0
        assert [b["Summary"].cell(row=row, column=2).value for row in (2, 3)] == [0.0, 1.0]

    def test_a_summary_with_no_rows_in_that_workbook_is_written_too(self, tmp_path: Path) -> None:
        # Kind B has a cover, but no summary rows and no detail.
        frames = {"summary": summary([]), "detail": DETAIL, "cover": pl.DataFrame({"kind": ["A", "B"], "note": ["Pack", "Pack"]})}
        settings = config(tmp_path, {**RULES["across"], "when": "is_detail"}, allow_empty=True)
        settings["sheets"].append({"port": "cover", "sheet": "Cover"})
        write(frames, settings)
        b = openpyxl.load_workbook(tmp_path / "B.xlsx")
        assert b.sheetnames == ["Summary", "Cover"]
        assert b["Summary"].max_row == 1

    @pytest.mark.parametrize("kind", sorted(RULES))
    def test_each_kind_that_names_a_table_is_skipped_alike(self, tmp_path: Path, kind: str) -> None:
        write({"summary": summary([False], kind), "detail": DETAIL}, config(tmp_path, {**RULES[kind], "when": "is_detail"}))
        assert openpyxl.load_workbook(tmp_path / "B.xlsx").sheetnames == ["Summary"]
        assert str(openpyxl.load_workbook(tmp_path / "A.xlsx")["Summary"]["B2"].value).startswith("=")


class TestARuleThatPicksARowIsStillRefused:
    @pytest.mark.parametrize("kind", sorted(RULES))
    def test_true_on_one_row_of_that_workbook_is_refused_naming_the_file_and_nothing_is_written(self, tmp_path: Path, kind: str) -> None:
        with pytest.raises(DataError) as caught:
            write({"summary": summary([False, True], kind), "detail": DETAIL}, config(tmp_path, {**RULES[kind], "when": "is_detail"}))
        assert "'B.xlsx'" in str(caught.value) and "port 'detail'" in str(caught.value)
        assert list(tmp_path.iterdir()) == []

    def test_a_rule_without_when_is_refused_as_before(self, tmp_path: Path) -> None:
        with pytest.raises(DataError) as caught:
            write({"summary": summary([False], "count"), "detail": DETAIL}, config(tmp_path, RULES["count"]))
        assert "'B.xlsx'" in str(caught.value) and "port 'detail'" in str(caught.value)
        assert list(tmp_path.iterdir()) == []
