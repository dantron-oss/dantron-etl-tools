"""write_excel formulas: lookup, average_from, count and total: subtotal.

Each formula written is worked out again here from the cells it points at in the saved file, as a
spreadsheet does (INDEX, MATCH, IFNA, AVERAGEIFS, ROWS, SUBTOTAL), and must give its saved figure.

The rules pinned here, each with its mirror:

- A lookup returns the other table's column for the one row whose key equals this row's, text or
  numbers, matching text ignoring capitals; with a default a missing key gives it, without one it is
  refused. A key the other table holds twice is refused.
- An average is AVERAGEIFS over the matching rows; a row nothing matches is refused.
- A count is the other table's rows, =ROWS(...), or 0 written as 0 when it has none.
- A subtotal is a sum written =SUBTOTAL(9, ...).
"""

import re
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

_NA = object()
_RANGE = re.compile(r"(?:'((?:[^']|'')+)'!)?\$?([A-Z]+)\$?(\d+):\$?([A-Z]+)\$?(\d+)")
_CELL = re.compile(r"(?:'((?:[^']|'')+)'!)?\$?([A-Z]+)\$?(\d+)")


def evaluate(book: Any, sheet: str, formula: str) -> Any:
    from openpyxl.utils import column_index_from_string

    held: dict[str, Any] = {}

    def hold(value: Any) -> str:
        name = f"_v{len(held)}"
        held[name] = value
        return name

    def cells(tab: str | None, first: str, top: str, last: str, bottom: str) -> str:
        source = book[(tab or sheet).replace("''", "'")]
        return hold([
            source.cell(row=row, column=column).value
            for row in range(int(top), int(bottom) + 1)
            for column in range(column_index_from_string(first), column_index_from_string(last) + 1)
        ])

    text = formula.lstrip("=")
    text = re.sub(r'"((?:[^"]|"")*)"', lambda found: hold(found.group(1).replace('""', '"')), text)
    text = _RANGE.sub(lambda found: cells(*found.groups()), text)
    text = _CELL.sub(lambda found: hold(book[(found.group(1) or sheet).replace("''", "'")][f"{found.group(2)}{found.group(3)}"].value), text)
    names = {"INDEX": _index, "MATCH": _match, "IFNA": _ifna, "AVERAGEIFS": _averageifs, "ROWS": len, "SUBTOTAL": _subtotal, "SUMIFS": _sumifs}
    return eval(text, {"__builtins__": {}, **names, **held})


def _same(cell: Any, wanted: Any) -> bool:
    if isinstance(wanted, str):
        return isinstance(cell, str) and cell.lower() == wanted.lower()
    return cell == wanted


def _match(value: Any, values: list[Any], kind: int) -> Any:
    assert kind == 0
    return next((position for position, cell in enumerate(values, start=1) if _same(cell, value)), _NA)


def _index(values: list[Any], position: Any) -> Any:
    return _NA if position is _NA else values[position - 1]


def _ifna(value: Any, default: Any) -> Any:
    return default if value is _NA else value


def _picked(values: list[Any], pairs: tuple[Any, ...]) -> list[Any]:
    return [value for index, value in enumerate(values) if all(_same(pairs[at][index], pairs[at + 1]) for at in range(0, len(pairs), 2))]


def _averageifs(values: list[Any], *pairs: Any) -> float:
    picked = [value for value in _picked(values, pairs) if value is not None]
    return sum(picked) / len(picked)


def _sumifs(values: list[Any], *pairs: Any) -> float:
    return sum(value or 0 for value in _picked(values, pairs))


def _subtotal(function: int, values: list[Any]) -> float:
    assert function == 9
    return sum(value or 0 for value in values)


def every_formula_gives_its_saved_value(path: Path) -> int:
    formulas, saved = openpyxl.load_workbook(path), openpyxl.load_workbook(path, data_only=True)
    count = 0
    for sheet in formulas.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    expected = saved[sheet.title][cell.coordinate].value
                    got = evaluate(saved, sheet.title, cell.value)
                    assert (got == pytest.approx(expected) if isinstance(expected, float) else got == expected), (sheet.title, cell.coordinate, cell.value, got, expected)
                    count += 1
    return count


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


ACCOUNTS = pl.DataFrame({"code": ["A1", "B2", "C3"], "segment": ["Retail", "Trade", "Retail"], "limit": [100.0, 250.0, 75.0]})
ORDERS = pl.DataFrame(
    {"code": ["a1", "B2", "Z9"], "segment": ["Retail", "Trade", "none"], "limit": [100.0, 250.0, 0.0], "average_size": [15.0, 40.0, 0.0]}
)
SALES = pl.DataFrame({"code": ["A1", "A1", "B2"], "size": [10.0, 20.0, 40.0]})


def config(path: Path, *rules: dict[str, Any], **orders: Any) -> dict[str, Any]:
    return {
        "path": str(path),
        "sheets": [
            {"port": "orders", "sheet": "Orders", "formulas": list(rules), **orders},
            {"port": "accounts", "sheet": "Accounts"},
            {"port": "sales", "sheet": "Sales"},
        ],
    }


TEXT_LOOKUP = {"column": "segment", "lookup": {"port": "accounts", "match": "code", "column": "segment", "default_text": "none"}}
NUMBER_LOOKUP = {"column": "limit", "lookup": {"port": "accounts", "match": "code", "column": "limit", "default_number": 0}}


class TestLookup:
    def test_text_and_numbers_come_from_the_matching_row_ignoring_capitals_and_a_default_where_none(self, tmp_path: Path) -> None:
        write({"orders": ORDERS.drop("average_size"), "accounts": ACCOUNTS, "sales": SALES}, config(tmp_path / "a.xlsx", TEXT_LOOKUP, NUMBER_LOOKUP))
        sheet = openpyxl.load_workbook(tmp_path / "a.xlsx")["Orders"]
        assert sheet["B2"].value == "=IFNA(INDEX('Accounts'!$B$2:$B$4,MATCH(A2,'Accounts'!$A$2:$A$4,0)),\"none\")"
        assert sheet["C4"].value == "=IFNA(INDEX('Accounts'!$C$2:$C$4,MATCH(A4,'Accounts'!$A$2:$A$4,0)),0)"
        assert every_formula_gives_its_saved_value(tmp_path / "a.xlsx") == 6
        saved = openpyxl.load_workbook(tmp_path / "a.xlsx", data_only=True)["Orders"]
        assert (saved["B2"].value, saved["B4"].value, saved["C3"].value) == ("Retail", "none", 250.0)

    def test_a_figure_the_lookup_does_not_give_is_refused(self, tmp_path: Path) -> None:
        wrong = ORDERS.drop("average_size").with_columns(pl.Series("segment", ["Retail", "Retail", "none"]))
        assert "Trade" in refusal(DataError, {"orders": wrong, "accounts": ACCOUNTS, "sales": SALES}, config(tmp_path / "a.xlsx", TEXT_LOOKUP))

    def test_a_missing_key_without_a_default_is_refused(self, tmp_path: Path) -> None:
        rule = {"column": "limit", "lookup": {"port": "accounts", "match": "code", "column": "limit"}}
        assert "#N/A" in refusal(DataError, {"orders": ORDERS.drop("average_size"), "accounts": ACCOUNTS, "sales": SALES}, config(tmp_path / "a.xlsx", rule))

    def test_a_key_held_twice_is_refused(self, tmp_path: Path) -> None:
        twice = ACCOUNTS.with_columns(pl.Series("code", ["A1", "a1", "C3"]))
        assert "twice" in refusal(DataError, {"orders": ORDERS.drop("average_size"), "accounts": twice, "sales": SALES}, config(tmp_path / "a.xlsx", NUMBER_LOOKUP))

    @pytest.mark.parametrize(
        ("rule", "error", "says"),
        [
            pytest.param({"column": "limit", "lookup": {"port": "accounts", "match": "code", "column": "segment", "default_text": "x"}}, ConfigError, "both must be text", id="text_into_numbers"),
            pytest.param({"column": "limit", "lookup": {"port": "accounts", "column": "limit"}}, ConfigError, "give 'match'", id="no_key"),
            pytest.param({"column": "limit", "lookup": {"port": "accounts", "match": "code", "column": "limit", "default_number": 0, "default_text": "x"}}, ConfigError, "give one", id="two_defaults"),
        ],
    )
    def test_a_lookup_that_cannot_work_is_refused(self, tmp_path: Path, rule: dict[str, Any], error: type[Exception], says: str) -> None:
        assert says in refusal(error, {"orders": ORDERS.drop("average_size"), "accounts": ACCOUNTS, "sales": SALES}, config(tmp_path / "a.xlsx", rule))


class TestAverageCountSubtotal:
    def test_an_average_over_the_matching_rows(self, tmp_path: Path) -> None:
        rule = {"column": "average_size", "when": "has_sales", "average_from": {"port": "sales", "column": "size", "match": ["code"]}}
        orders = ORDERS.with_columns(pl.Series("has_sales", [True, True, False]))
        write({"orders": orders, "accounts": ACCOUNTS, "sales": SALES}, config(tmp_path / "a.xlsx", rule))
        assert openpyxl.load_workbook(tmp_path / "a.xlsx")["Orders"]["D2"].value == "=AVERAGEIFS('Sales'!$B$2:$B$4,'Sales'!$A$2:$A$4,A2)"
        assert every_formula_gives_its_saved_value(tmp_path / "a.xlsx") == 2

    def test_an_average_nothing_matches_is_refused(self, tmp_path: Path) -> None:
        rule = {"column": "average_size", "average_from": {"port": "sales", "column": "size", "match": ["code"]}}
        assert "#DIV/0!" in refusal(DataError, {"orders": ORDERS, "accounts": ACCOUNTS, "sales": SALES}, config(tmp_path / "a.xlsx", rule))

    def test_a_count_of_another_tables_rows_and_zero_when_it_has_none(self, tmp_path: Path) -> None:
        summary = pl.DataFrame({"what": ["Accounts"], "how_many": [3.0]})
        cfg = {"path": str(tmp_path / "a.xlsx"), "sheets": [
            {"port": "summary", "sheet": "Summary", "formulas": [{"column": "how_many", "count": {"port": "accounts"}}]},
            {"port": "accounts", "sheet": "Accounts", "allow_empty": True},
        ]}
        write({"summary": summary, "accounts": ACCOUNTS}, cfg)
        assert openpyxl.load_workbook(tmp_path / "a.xlsx")["Summary"]["B2"].value == "=ROWS('Accounts'!$A$2:$A$4)"
        assert every_formula_gives_its_saved_value(tmp_path / "a.xlsx") == 1
        write({"summary": summary.with_columns(pl.lit(0.0).alias("how_many")), "accounts": ACCOUNTS.head(0)}, {**cfg, "overwrite": True})
        assert openpyxl.load_workbook(tmp_path / "a.xlsx")["Summary"]["B2"].value == "=0"
        assert "gives 3.0" in refusal(DataError, {"summary": summary.with_columns(pl.lit(2.0).alias("how_many")), "accounts": ACCOUNTS}, {**cfg, "overwrite": True})

    def test_a_subtotal_is_a_sum_written_with_subtotal(self, tmp_path: Path) -> None:
        lines = pl.DataFrame({"line": ["a", "b", "Total"], "amount": [1.5, 2.0, 3.5], "is_total": [False, False, True]})
        cfg = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "lines", "sheet": "L", "formulas": [{"column": "amount", "when": "is_total", "total": "subtotal"}]}]}
        write({"lines": lines}, cfg)
        assert openpyxl.load_workbook(tmp_path / "a.xlsx")["L"]["B4"].value == "=SUBTOTAL(9,B2:B3)"
        assert every_formula_gives_its_saved_value(tmp_path / "a.xlsx") == 1
