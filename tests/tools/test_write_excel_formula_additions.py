"""write_excel formulas: a blank weighted average where the weights add up to 0, text functions in a
'value', columns written beside a spreadsheet table, 'sum_of', and 'sum_from' keys a spreadsheet
would read as a pattern.

Each formula written is worked out again here from the cells it points at in the saved file, by a
small spreadsheet of its own (IF, SUMIFS, AVERAGEIFS, COUNTIFS, SUMPRODUCT over arrays, SUM, ROUND,
LEN, LEFT, RIGHT, SUBSTITUTE and &, counting characters as a spreadsheet does), and must give the
figure saved in its cell. SUMIFS, AVERAGEIFS and COUNTIFS read each criterion as a spreadsheet
does: * and ? as wildcards,
~ as their escape, and a leading < > = <= >= <> as a comparison.

The rules pinned here, each with its mirror:

- 'zero_weight: blank': a cell whose weights add up to 0 is =IF(<weights>=0,"",<weighted average>)
  and its figure must be empty; a figure there is refused, naming the row and column. Left out, or
  'refuse', such a cell is refused as before. Weights that add up to more than 0 are written as
  before, and an empty figure there is still refused. 'round' goes inside the IF.
  'zero_weight' without 'weight' is refused.
- A 'value' may use len, left, right and concat: LEN, LEFT, RIGHT and &. Text goes in a text column,
  a count in a number column, and each way round is refused. A negative count is refused; a count of
  0 is written. Under len, left or right a character past U+FFFF is refused; under concat it is
  written. Text such as _x0041_ is refused under every text function. Text outside a text function
  is refused. An empty text cell is refused; an empty text is written.
- 'exclude_columns' leaves the right-most columns outside the table; columns that are not the
  right-most, not written, named twice or every column are refused. Without it the table covers
  every written column.
- 'sum_of' is =SUM over a whole column of another table, 0 when it has no rows; the column defaults
  to the formula's own. A port that is not one table, a column that is not numbers, and a sum of its
  own cell are refused; another column of its own table is not.
- A 'sum_from' or 'average_from' text key holding * ? or ~ is written through SUBSTITUTE, escaping
  each with ~, and one starting with < > = gets "=" in front, so the criterion matches only that
  key: worked out as a spreadsheet does, each gives the flow's figure. Its mirror: a key column with
  neither is written as the cell alone, as before, and only the key column that needs it is
  escaped. An empty key is still refused.
- 'count_from' is =COUNTIFS over another table's rows whose 'match' columns equal this row's, text
  ignoring capitals, with 'match' or with 'match_this' and 'match_other', one criterion per key; a
  row nothing matches gives 0. Its keys are escaped as 'sum_from's are, and a plain key column is
  the cell alone. A figure the count does not give is refused. Where the other table has no rows
  the cell is =0 and the figure must be 0; a 'sum_from' over that table is refused. An empty key is
  refused, with rows on the other table or none. Keys of different types, or of a type a spreadsheet
  does not match as the flow does, and a key either table does not write, are refused, the same with
  no rows on this table as with many. 'when' and 'round' work as for every kind. A port that is not
  a table, a port written to several tabs, two kinds, two match forms, half a pair, pairs of
  different lengths and a 'column' setting are refused. A key column 'drop_empty_columns' leaves out
  of one workbook is refused, naming it.
"""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


# ---------------------------------------------------------------------------
# A small spreadsheet: reads a formula, and works it out over the saved cells
# ---------------------------------------------------------------------------

_TOKEN = re.compile(
    r"""\s*(?:
    (?P<string>"(?:[^"]|"")*")
    |(?P<logical>TRUE|FALSE)(?![A-Z0-9(])
    |(?P<range>(?:'(?:[^']|'')+'!)?\$?[A-Z]+\$?\d+:\$?[A-Z]+\$?\d+)
    |(?P<cell>(?:'(?:[^']|'')+'!)?\$?[A-Z]+\$?\d+(?![A-Z(]))
    |(?P<function>[A-Z]+)\(
    |(?P<number>\d+(?:\.\d+)?(?:E[+-]?\d+)?)
    |(?P<operator><>|<=|>=|[-+*/&=<>(),])
    )""",
    re.VERBOSE,
)
_ADDRESS = re.compile(r"(?:'((?:[^']|'')+)'!)?\$?([A-Z]+)\$?(\d+)")


class Spreadsheet:
    """Works out one formula over a saved workbook, as a spreadsheet does, for the functions written here."""

    def __init__(self, book: Any, sheet: str) -> None:
        self.book, self.sheet = book, sheet

    def evaluate(self, formula: str) -> Any:
        self.tokens = self._tokens(formula.lstrip("="))
        self.at = 0
        value = self._comparison()
        assert self.at == len(self.tokens), (formula, self.tokens[self.at :])
        return value

    def _tokens(self, text: str) -> list[tuple[str, str]]:
        tokens, at = [], 0
        while at < len(text):
            found = _TOKEN.match(text, at)
            assert found is not None, (text, at)
            kind = found.lastgroup
            assert kind is not None
            tokens.append((kind, found.group(kind)))
            at = found.end()
        return tokens

    def _peek(self) -> str | None:
        return self.tokens[self.at][1] if self.at < len(self.tokens) and self.tokens[self.at][0] == "operator" else None

    def _take(self, symbol: str) -> None:
        assert self._peek() == symbol, (symbol, self.tokens[self.at :])
        self.at += 1

    def _comparison(self) -> Any:
        left = self._joined()
        while self._peek() in ("=", "<>"):
            symbol = self._peek()
            self.at += 1
            right = self._joined()
            same = _each(left, right, _equal)
            left = same if symbol == "=" else _each(same, None, lambda a, _: not a)
        return left

    def _joined(self) -> Any:
        left = self._sum()
        while self._peek() == "&":
            self.at += 1
            left = _each(left, self._sum(), lambda a, b: _text(a) + _text(b))
        return left

    def _sum(self) -> Any:
        left = self._product()
        while self._peek() in ("+", "-"):
            symbol = self._peek()
            self.at += 1
            right = self._product()
            left = _each(left, right, (lambda a, b: _number(a) + _number(b)) if symbol == "+" else (lambda a, b: _number(a) - _number(b)))
        return left

    def _product(self) -> Any:
        left = self._unary()
        while self._peek() in ("*", "/"):
            symbol = self._peek()
            self.at += 1
            right = self._unary()
            left = _each(left, right, (lambda a, b: _number(a) * _number(b)) if symbol == "*" else _divide)
        return left

    def _unary(self) -> Any:
        if self._peek() == "-":
            self.at += 1
            return _each(self._unary(), None, lambda a, _: -_number(a))
        return self._atom()

    def _atom(self) -> Any:
        kind, text = self.tokens[self.at]
        self.at += 1
        if kind == "string":
            return text[1:-1].replace('""', '"')
        if kind == "number":
            return float(text)
        if kind == "logical":
            return text == "TRUE"
        if kind == "cell":
            return self._cell(text)
        if kind == "range":
            first, last = text.rsplit(":", 1)
            tab = first.split("!")[0] + "!" if "!" in first else ""
            return self._range(first, tab + last)
        if kind == "function":
            arguments = []
            while self._peek() != ")":
                arguments.append(self._comparison())
                if self._peek() == ",":
                    self.at += 1
            self._take(")")
            return _FUNCTIONS[text](*arguments)
        assert text == "(", text
        value = self._comparison()
        self._take(")")
        return value

    def _place(self, address: str) -> tuple[Any, int, int]:
        from openpyxl.utils import column_index_from_string

        found = _ADDRESS.fullmatch(address)
        assert found is not None, address
        tab, letter, row = found.groups()
        return self.book[(tab or self.sheet).replace("''", "'")], int(row), column_index_from_string(letter)

    def _cell(self, address: str) -> Any:
        sheet, row, column = self._place(address)
        value = sheet.cell(row=row, column=column).value
        return None if value == "" else value

    def _range(self, first: str, last: str) -> list[Any]:
        sheet, top, left = self._place(first)
        _, bottom, right = self._place(last)
        return [sheet.cell(row=row, column=column).value for row in range(top, bottom + 1) for column in range(left, right + 1)]


def _each(left: Any, right: Any, operation: Any) -> Any:
    """An operation over two values, element by element where either is an array."""
    if isinstance(left, list) or isinstance(right, list):
        size = len(left) if isinstance(left, list) else len(right)
        lefts = left if isinstance(left, list) else [left] * size
        rights = right if isinstance(right, list) else [right] * size
        return [operation(a, b) for a, b in zip(lefts, rights, strict=True)]
    return operation(left, right)


def _divide(left: Any, right: Any) -> float:
    """A division; by zero it gives not-a-number, as #DIV/0!, which equals no figure."""
    return _number(left) / _number(right) if _number(right) else float("nan")


def _number(value: Any) -> float:
    if value is None:
        return 0.0
    assert not isinstance(value, str), f"a spreadsheet gives #VALUE! for {value!r} in arithmetic"
    return float(value)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _equal(left: Any, right: Any) -> bool:
    if isinstance(left, str) or isinstance(right, str):
        return _text(left).lower() == _text(right).lower()
    return _number(left) == _number(right)


def _units(text: str) -> bytes:
    """Text as a spreadsheet counts it: two bytes per UTF-16 unit, so a character past U+FFFF counts twice."""
    return text.encode("utf-16-le")


def _len(value: Any) -> float:
    return float(len(_units(_text(value))) // 2)


def _left(value: Any, count: float) -> str:
    assert count >= 0, "a spreadsheet gives #VALUE! for a negative count"
    return _units(_text(value))[: 2 * int(count)].decode("utf-16-le", errors="replace")


def _right(value: Any, count: float) -> str:
    assert count >= 0, "a spreadsheet gives #VALUE! for a negative count"
    units = _units(_text(value))
    return units[len(units) - 2 * int(count) :].decode("utf-16-le", errors="replace") if count else ""


def _sum(*parts: Any) -> float:
    total = 0.0
    for part in parts:
        for value in part if isinstance(part, list) else [part]:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total += value
    return total


_COMPARISONS = ("<=", ">=", "<>", "<", ">", "=")


def _pattern(text: str) -> re.Pattern[str]:
    """A criterion's text as a spreadsheet matches it: * any run, ? any one character, ~ before * ? or ~ the character itself."""
    parts, at = [], 0
    while at < len(text):
        char = text[at]
        if char == "~" and at + 1 < len(text) and text[at + 1] in "*?~":
            parts.append(re.escape(text[at + 1]))
            at += 2
            continue
        parts.append(".*" if char == "*" else "." if char == "?" else re.escape(char))
        at += 1
    return re.compile("".join(parts), re.IGNORECASE | re.DOTALL)


def _as_number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _meets(cell: Any, criterion: Any) -> bool:
    """Whether a cell meets a SUMIFS criterion, read as a spreadsheet reads it."""
    if isinstance(criterion, bool):
        # TRUE or FALSE matches a true/false cell holding it, never an empty cell or a number.
        return isinstance(cell, bool) and cell is criterion
    if not isinstance(criterion, str):
        return isinstance(cell, (int, float)) and not isinstance(cell, bool) and cell == criterion
    operator = next((one for one in _COMPARISONS if criterion.startswith(one)), "")
    operand = criterion[len(operator) :]
    number = _as_number(operand)
    numeric_cell = isinstance(cell, (int, float)) and not isinstance(cell, bool)
    if operator in ("", "=", "<>"):
        if operand == "":
            same = cell is None or cell == ""
        elif number is not None and numeric_cell:
            same = cell == number
        else:
            same = isinstance(cell, str) and _pattern(operand).fullmatch(cell) is not None
        return not same if operator == "<>" else same
    if number is not None:
        if not numeric_cell:
            return False
        left, right = float(cell), number
    else:
        if not isinstance(cell, str):
            return False
        left, right = cell.lower(), operand.lower()
    return {"<": left < right, ">": left > right, "<=": left <= right, ">=": left >= right}[operator]


def _matching(values: list[Any], pairs: tuple[Any, ...]) -> list[Any]:
    return [value for index, value in enumerate(values) if all(_meets(pairs[at][index], pairs[at + 1]) for at in range(0, len(pairs), 2))]


def _sumifs(values: list[Any], *pairs: Any) -> float:
    return _sum(_matching(values, pairs))


def _averageifs(values: list[Any], *pairs: Any) -> float:
    numbers = [value for value in _matching(values, pairs) if isinstance(value, (int, float)) and not isinstance(value, bool)]
    assert numbers, "a spreadsheet gives #DIV/0! for an AVERAGEIFS that matches nothing"
    return sum(numbers) / len(numbers)


def _countifs(*pairs: Any) -> float:
    return float(len(_matching(list(range(len(pairs[0]))), pairs)))


def _substitute(text: Any, old: Any, new: Any) -> str:
    return _text(text).replace(_text(old), _text(new))


def _sumproduct(values: list[Any]) -> float:
    return sum(_number(value) for value in values)


def _if(condition: Any, then: Any, otherwise: Any) -> Any:
    return then if condition else otherwise


def _round(value: Any, places: float) -> float:
    number = _number(value)
    read = Decimal(f"{abs(number):.15g}").quantize(Decimal(1).scaleb(-int(places)), rounding=ROUND_HALF_UP)
    return float(read) if number >= 0 else -float(read)


_FUNCTIONS = {
    "SUM": _sum, "SUMIFS": _sumifs, "SUMPRODUCT": _sumproduct, "IF": _if, "ROUND": _round,
    "LEN": _len, "LEFT": _left, "RIGHT": _right, "AVERAGEIFS": _averageifs, "SUBSTITUTE": _substitute,
    "COUNTIFS": _countifs,
}


def every_formula_gives_its_saved_figure(path: Path) -> int:
    """Work out every formula cell of the workbook and compare it with the figure saved in it; return how many."""
    formulas, saved = openpyxl.load_workbook(path), openpyxl.load_workbook(path, data_only=True)
    count = 0
    for sheet in formulas.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    expected = saved[sheet.title][cell.coordinate].value
                    got = Spreadsheet(saved, sheet.title).evaluate(cell.value)
                    if isinstance(got, float):
                        assert got == pytest.approx(expected, abs=1e-9), (sheet.title, cell.coordinate, cell.value, got, expected)
                    else:
                        assert (got or None) == (expected or None), (sheet.title, cell.coordinate, cell.value, got, expected)
                    count += 1
    return count


def formula_at(path: Path, sheet: str, cell: str) -> Any:
    return openpyxl.load_workbook(path)[sheet][cell].value


def saved_at(path: Path, sheet: str, cell: str) -> Any:
    return openpyxl.load_workbook(path, data_only=True)[sheet][cell].value


class TestTheSpreadsheetHere:
    """The small spreadsheet must itself tell a right formula from a wrong one, or it proves nothing."""

    def test_it_counts_and_compares_as_a_spreadsheet_does(self) -> None:
        book = openpyxl.Workbook()
        book.active.title = "T"
        book["T"]["A1"], book["T"]["A2"], book["T"]["B1"], book["T"]["B2"] = "q1", "Q2", 2.0, 4.0
        assert Spreadsheet(book, "T").evaluate('=LEN("a\U0001F600")') == 3.0
        assert Spreadsheet(book, "T").evaluate('=LEFT("abc",2)&RIGHT("xyz",1)') == "abz"
        assert Spreadsheet(book, "T").evaluate("=SUMPRODUCT((A1:A2=\"Q1\")*B1:B2*B1:B2)/SUMIFS(B1:B2,A1:A2,\"q1\")") == 2.0
        assert Spreadsheet(book, "T").evaluate('=IF(SUM(C1:C2)=0,"",1)') == ""
        assert Spreadsheet(book, "T").evaluate("=ROUND(B1/3,2)") == 0.67
        assert Spreadsheet(book, "T").evaluate('=COUNTIFS(A1:A2,"q*")') == 2.0
        assert Spreadsheet(book, "T").evaluate('=COUNTIFS(A1:A2,"q2",B1:B2,2)') == 0.0
        book["T"]["C1"], book["T"]["C2"] = True, False
        assert Spreadsheet(book, "T").evaluate("=SUMIFS(B1:B2,C1:C2,TRUE)") == 2.0
        assert Spreadsheet(book, "T").evaluate("=SUMIFS(B1:B2,C1:C2,FALSE,A$1:A$2,$A2)") == 4.0
        assert Spreadsheet(book, "T").evaluate("=SUMIFS(B1:B2,B1:B2,TRUE)") == 0.0, "TRUE matches no number"


# ---------------------------------------------------------------------------
# 'zero_weight' on a weighted 'across'
# ---------------------------------------------------------------------------

QUARTERS = ["2026-Q1", "2026-Q2", "2026-Q3"]
REVENUE = pl.DataFrame(
    {
        "quarter": ["2026-Q1", "2026-Q1", "2026-Q2", "2026-Q2"],
        "partner": ["Partner A", "Partner B", "Partner A", "Partner B"],
        "revenue": [0.0, 0.0, 1000.0, 3000.0],
        "rate": [0.1, 0.3, 0.1, 0.3],
    }
)
#: 2026-Q1's revenue adds up to 0, and no row of the revenue port is in 2026-Q3.
SHARES = pl.DataFrame(
    {"measure": ["Share rate"], "2026-Q1": [None], "2026-Q2": [0.25], "2026-Q3": [None]},
    schema={"measure": pl.String, "2026-Q1": pl.Float64, "2026-Q2": pl.Float64, "2026-Q3": pl.Float64},
)
TODAY = (
    "SUMPRODUCT(('Revenue'!$A$2:$A$5={h}$1)*'Revenue'!$D$2:$D$5*'Revenue'!$C$2:$C$5)"
    "/SUMIFS('Revenue'!$C$2:$C$5,'Revenue'!$A$2:$A$5,{h}$1)"
)


def shares_config(path: Path, **across: Any) -> dict[str, Any]:
    rule = {"columns": QUARTERS, "across": {"port": "revenue", "heading_match": "quarter", "sum": "rate", "weight": "revenue", **across}}
    return {
        "path": str(path),
        "sheets": [{"port": "shares", "sheet": "Shares", "formulas": [rule]}, {"port": "revenue", "sheet": "Revenue"}],
    }


class TestZeroWeight:
    def test_a_cell_whose_weights_add_up_to_0_is_blank_and_the_others_are_as_today(self, tmp_path: Path) -> None:
        path = tmp_path / "s.xlsx"
        write({"shares": SHARES, "revenue": REVENUE}, shares_config(path, zero_weight="blank"))
        assert formula_at(path, "Shares", "B2") == "=IF(SUMIFS('Revenue'!$C$2:$C$5,'Revenue'!$A$2:$A$5,B$1)=0,\"\"," + TODAY.format(h="B") + ")"
        assert formula_at(path, "Shares", "C2") == "=" + TODAY.format(h="C"), "weights above 0 are written as before"
        assert formula_at(path, "Shares", "D2").startswith("=IF("), "no row in the quarter: the weights add up to 0"
        assert saved_at(path, "Shares", "B2") in (None, "")
        assert saved_at(path, "Shares", "C2") == pytest.approx(0.25)
        assert every_formula_gives_its_saved_figure(path) == 3

    def test_round_goes_inside_the_if(self, tmp_path: Path) -> None:
        path = tmp_path / "s.xlsx"
        config = shares_config(path, zero_weight="blank")
        config["sheets"][0]["formulas"][0]["round"] = 4
        write({"shares": SHARES, "revenue": REVENUE}, config)
        assert formula_at(path, "Shares", "B2") == "=IF(SUMIFS('Revenue'!$C$2:$C$5,'Revenue'!$A$2:$A$5,B$1)=0,\"\",ROUND(" + TODAY.format(h="B") + ",4))"
        assert formula_at(path, "Shares", "C2") == "=ROUND(" + TODAY.format(h="C") + ",4)"
        assert every_formula_gives_its_saved_figure(path) == 3

    @pytest.mark.parametrize("setting", [{}, {"zero_weight": "refuse"}], ids=["left_out", "refuse"])
    def test_without_blank_weights_that_add_up_to_0_are_refused(self, tmp_path: Path, setting: dict[str, Any]) -> None:
        assert "add up to 0" in refusal(DataError, {"shares": SHARES, "revenue": REVENUE}, shares_config(tmp_path / "s.xlsx", **setting))
        assert not (tmp_path / "s.xlsx").exists()

    def test_a_figure_where_the_weights_add_up_to_0_is_refused_naming_the_row_and_column(self, tmp_path: Path) -> None:
        figured = SHARES.with_columns(pl.lit(0.0).alias("2026-Q1"))
        said = refusal(DataError, {"shares": figured, "revenue": REVENUE}, shares_config(tmp_path / "s.xlsx", zero_weight="blank"))
        assert "'2026-Q1'" in said and "row 2" in said and "0.0" in said and "add up to 0" in said

    def test_an_empty_figure_where_the_weights_add_up_to_more_than_0_is_still_refused(self, tmp_path: Path) -> None:
        empty = SHARES.with_columns(pl.lit(None, dtype=pl.Float64).alias("2026-Q2"))
        assert "gives 0.25" in refusal(DataError, {"shares": empty, "revenue": REVENUE}, shares_config(tmp_path / "s.xlsx", zero_weight="blank"))

    def test_a_wrong_figure_where_the_weights_add_up_to_more_than_0_is_refused(self, tmp_path: Path) -> None:
        wrong = SHARES.with_columns(pl.lit(0.5).alias("2026-Q2"))
        assert "gives 0.25" in refusal(DataError, {"shares": wrong, "revenue": REVENUE}, shares_config(tmp_path / "s.xlsx", zero_weight="blank"))

    def test_zero_weight_without_weight_is_refused(self, tmp_path: Path) -> None:
        config = shares_config(tmp_path / "s.xlsx", zero_weight="blank")
        del config["sheets"][0]["formulas"][0]["across"]["weight"]
        assert "without 'weight'" in refusal(ConfigError, {"shares": SHARES, "revenue": REVENUE}, config)


# ---------------------------------------------------------------------------
# Text functions in a 'value'
# ---------------------------------------------------------------------------

INVOICES = pl.DataFrame(
    {
        "partner": ["Partner A", "Partner B", "Partner A"],
        "invoice_ref": ["INV-2026-01-000123", "INV-2026-01-000124", ""],
        "region": ["North", "South", "North"],
        "amount": [1234.56, 99.0, 10.0],
        "ref_length": [18, 18, 0],
        "prefix": ["INV", "INV", ""],
        "last_four": ["0123", "0124", ""],
        "label": ['Partner A "North"', 'Partner B "South"', 'Partner A "North"'],
    }
)
TEXT_RULES = [
    {"column": "ref_length", "value": "len([invoice_ref])"},
    {"column": "prefix", "value": "left([invoice_ref], 3)"},
    {"column": "last_four", "value": "right([invoice_ref], 4)"},
    {"column": "label", "value": "concat([partner], ' \"', [region], '\"')"},
]


def invoices_config(path: Path, *rules: dict[str, Any], **entry: Any) -> dict[str, Any]:
    return {"path": str(path), "sheets": [{"port": "invoices", "sheet": "Invoices", "formulas": list(rules or TEXT_RULES), **entry}]}


class TestTextFunctions:
    def test_len_left_right_and_concat_are_written_and_give_the_flows_figures(self, tmp_path: Path) -> None:
        path = tmp_path / "i.xlsx"
        write({"invoices": INVOICES}, invoices_config(path))
        assert formula_at(path, "Invoices", "E2") == "=LEN(B2)"
        assert formula_at(path, "Invoices", "F2") == "=LEFT(B2,3)"
        assert formula_at(path, "Invoices", "G3") == "=RIGHT(B3,4)"
        assert formula_at(path, "Invoices", "H2") == '=A2&" """&C2&""""'
        assert saved_at(path, "Invoices", "E2") == 18
        assert saved_at(path, "Invoices", "H3") == 'Partner B "South"'
        assert every_formula_gives_its_saved_figure(path) == 12, "an empty text is a blank cell: LEN gives 0, LEFT and RIGHT ''"

    def test_nested_text_functions_and_a_count_of_0(self, tmp_path: Path) -> None:
        frame = INVOICES.select("partner", "region", length=pl.lit(14, dtype=pl.Int64), nothing=pl.lit(""))
        frame = frame.with_columns(pl.Series("length", [14, 14, 14]))
        rules = [
            {"column": "length", "value": "len(concat([partner], left([region], 5)))"},
            {"column": "nothing", "value": "left([partner], 0)"},
        ]
        path = tmp_path / "n.xlsx"
        write({"invoices": frame}, invoices_config(path, *rules))
        assert formula_at(path, "Invoices", "C2") == "=LEN(A2&LEFT(B2,5))"
        assert formula_at(path, "Invoices", "D2") == "=LEFT(A2,0)"
        assert every_formula_gives_its_saved_figure(path) == 6

    @pytest.mark.parametrize(
        ("column", "wrong"),
        [
            pytest.param("ref_length", pl.Series("ref_length", [18, 17, 0]), id="a_count"),
            pytest.param("prefix", pl.Series("prefix", ["INV", "inv", ""]), id="text_differs_in_capitals"),
            pytest.param("label", pl.Series("label", ['Partner A "North"', "Partner B", 'Partner A "North"']), id="joined_text"),
        ],
    )
    def test_a_figure_the_formula_does_not_give_is_refused(self, tmp_path: Path, column: str, wrong: pl.Series) -> None:
        said = refusal(DataError, {"invoices": INVOICES.with_columns(wrong)}, invoices_config(tmp_path / "i.xlsx"))
        assert f"column {column!r}" in said and "row 3" in said

    @pytest.mark.parametrize("function", ["left", "right"])
    def test_a_negative_count_is_refused(self, tmp_path: Path, function: str) -> None:
        rule = {"column": "prefix", "value": f"{function}([invoice_ref], -2)"}
        assert "negative count" in refusal(ConfigError, {"invoices": INVOICES}, invoices_config(tmp_path / "i.xlsx", rule))

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("len([invoice_ref])", id="len"),
            pytest.param("len(concat([invoice_ref], 'x'))", id="len_of_concat"),
            pytest.param("len(left([invoice_ref], 30))", id="len_of_left"),
        ],
    )
    def test_a_character_past_ffff_under_a_counting_function_is_refused(self, tmp_path: Path, value: str) -> None:
        frame = INVOICES.with_columns(pl.Series("invoice_ref", ["INV-1", "INV-\U0001F600", "INV-3"]), pl.Series("ref_length", [5, 5, 5]))
        said = refusal(DataError, {"invoices": frame}, invoices_config(tmp_path / "i.xlsx", {"column": "ref_length", "value": value}))
        assert "U+FFFF" in said

    def test_a_character_past_ffff_under_concat_alone_is_written(self, tmp_path: Path) -> None:
        frame = INVOICES.with_columns(pl.Series("region", ["North \U0001F600", "South", "North"]))
        frame = frame.with_columns(label=pl.concat_str("partner", "region"))
        path = tmp_path / "i.xlsx"
        write({"invoices": frame}, invoices_config(path, {"column": "label", "value": "concat([partner], [region])"}))
        assert saved_at(path, "Invoices", "H2") == "Partner ANorth \U0001F600"
        assert every_formula_gives_its_saved_figure(path) == 3

    def test_text_a_spreadsheet_reads_as_one_character_is_refused_under_concat_too(self, tmp_path: Path) -> None:
        frame = INVOICES.with_columns(pl.Series("region", ["North_x0041_", "South", "North"]))
        frame = frame.with_columns(label=pl.concat_str("partner", "region"))
        said = refusal(DataError, {"invoices": frame}, invoices_config(tmp_path / "i.xlsx", {"column": "label", "value": "concat([partner], [region])"}))
        assert "_x0041_" in said

    @pytest.mark.parametrize(
        ("rule", "says"),
        [
            pytest.param({"column": "ref_length", "value": "left([invoice_ref], 3)"}, "gives text", id="text_into_a_number_column"),
            pytest.param({"column": "prefix", "value": "len([invoice_ref])"}, "not numbers", id="a_count_into_a_text_column"),
            pytest.param({"column": "prefix", "value": "[invoice_ref]"}, "not numbers", id="text_outside_a_text_function"),
            pytest.param({"column": "ref_length", "value": "len([amount])"}, "not text", id="a_number_read_as_text"),
            pytest.param({"column": "label", "value": "concat([partner], [nowhere])"}, "not written", id="a_column_not_written"),
        ],
    )
    def test_a_text_formula_on_the_wrong_columns_is_refused(self, tmp_path: Path, rule: dict[str, Any], says: str) -> None:
        assert says in refusal(ConfigError, {"invoices": INVOICES}, invoices_config(tmp_path / "i.xlsx", rule))

    @pytest.mark.parametrize(
        ("value", "says"),
        [
            pytest.param("'INV'", "only inside", id="a_text_alone"),
            pytest.param("concat([partner], '" + "x" * 256 + "')", "longer than 255", id="a_text_too_long"),
            pytest.param("concat([partner], '_x0041_')", "_x0041_", id="a_text_read_as_one_character"),
            pytest.param("len(concat([partner], '\U0001F600'))", "U+FFFF", id="a_counted_character_past_ffff"),
            pytest.param("upper([partner])", "cannot use upper()", id="another_text_function"),
            # fill() is a text function of the language, and a spreadsheet has no function that does the same.
            pytest.param("fill('{p}', 'p', [partner])", "cannot use fill()", id="fill_has_no_spreadsheet_function"),
        ],
    )
    def test_text_written_into_a_formula_that_cannot_hold_it_is_refused(self, tmp_path: Path, value: str, says: str) -> None:
        assert says in refusal(ConfigError, {"invoices": INVOICES}, invoices_config(tmp_path / "i.xlsx", {"column": "label", "value": value}))

    def test_a_text_concat_holds_without_counting_writes_a_character_past_ffff(self, tmp_path: Path) -> None:
        frame = INVOICES.with_columns(label=pl.concat_str("partner", pl.lit("\U0001F600")))
        path = tmp_path / "i.xlsx"
        write({"invoices": frame}, invoices_config(path, {"column": "label", "value": "concat([partner], '\U0001F600')"}))
        assert formula_at(path, "Invoices", "H2") == '=A2&"\U0001F600"'
        assert every_formula_gives_its_saved_figure(path) == 3

    def test_an_empty_text_cell_is_refused_and_an_empty_text_is_not(self, tmp_path: Path) -> None:
        empty = INVOICES.with_columns(pl.Series("invoice_ref", ["INV-2026-01-000123", None, ""]))
        said = refusal(DataError, {"invoices": empty}, invoices_config(tmp_path / "i.xlsx", TEXT_RULES[0]))
        assert "empty" in said
        write({"invoices": INVOICES}, invoices_config(tmp_path / "ok.xlsx", TEXT_RULES[0]))
        assert saved_at(tmp_path / "ok.xlsx", "Invoices", "E4") == 0


# ---------------------------------------------------------------------------
# 'exclude_columns' on a spreadsheet table
# ---------------------------------------------------------------------------


def table_ref(path: Path, sheet: str) -> str:
    tables = openpyxl.load_workbook(path)[sheet].tables
    assert len(tables) == 1
    return next(iter(tables.values())).ref


LINES = INVOICES.select("partner", "invoice_ref", "amount", "ref_length")


class TestExcludeColumns:
    def test_the_right_most_columns_are_written_beside_the_table(self, tmp_path: Path) -> None:
        path = tmp_path / "t.xlsx"
        config = invoices_config(path, TEXT_RULES[0], table={"exclude_columns": ["ref_length"]})
        write({"invoices": LINES}, config)
        assert table_ref(path, "Invoices") == "A1:C4"
        sheet = openpyxl.load_workbook(path)["Invoices"]
        assert (sheet["D1"].value, sheet["D2"].value) == ("ref_length", "=LEN(B2)")
        assert every_formula_gives_its_saved_figure(path) == 3

    def test_without_it_the_table_covers_every_written_column(self, tmp_path: Path) -> None:
        write({"invoices": LINES}, invoices_config(tmp_path / "t.xlsx", TEXT_RULES[0], table={}))
        assert table_ref(tmp_path / "t.xlsx", "Invoices") == "A1:D4"

    def test_two_right_most_columns_in_any_order_a_placed_table_and_no_rows(self, tmp_path: Path) -> None:
        config = invoices_config(tmp_path / "t.xlsx", TEXT_RULES[0], at="B3", table={"exclude_columns": ["ref_length", "amount"]})
        write({"invoices": LINES}, config)
        assert table_ref(tmp_path / "t.xlsx", "Invoices") == "B3:C6"
        write({"invoices": LINES.head(0)}, {**config, "path": str(tmp_path / "e.xlsx"), "sheets": [{**config["sheets"][0], "allow_empty": True}]})
        assert table_ref(tmp_path / "e.xlsx", "Invoices") == "B3:C4"

    def test_a_column_that_only_picks_rows_is_not_counted_as_written(self, tmp_path: Path) -> None:
        flagged = LINES.with_columns(is_check=pl.lit(True))
        config = invoices_config(tmp_path / "t.xlsx", {**TEXT_RULES[0], "when": "is_check"}, table={"exclude_columns": ["ref_length"]})
        write({"invoices": flagged}, config)
        assert table_ref(tmp_path / "t.xlsx", "Invoices") == "A1:C4"

    @pytest.mark.parametrize(
        ("excluded", "says"),
        [
            pytest.param(["amount"], "right-most", id="not_the_right_most"),
            pytest.param(["partner", "ref_length"], "right-most", id="not_side_by_side_at_the_edge"),
            pytest.param(["nowhere"], "does not write", id="not_written"),
            pytest.param(["ref_length", "ref_length"], "twice", id="named_twice"),
            pytest.param(["partner", "invoice_ref", "amount", "ref_length"], "no column", id="every_column"),
        ],
    )
    def test_columns_that_cannot_sit_beside_the_table_are_refused_by_name(self, tmp_path: Path, excluded: list[str], says: str) -> None:
        said = refusal(ConfigError, {"invoices": LINES}, invoices_config(tmp_path / "t.xlsx", TEXT_RULES[0], table={"exclude_columns": excluded}))
        assert says in said and repr(excluded[0]) in said
        assert not (tmp_path / "t.xlsx").exists()


# ---------------------------------------------------------------------------
# 'sum_of'
# ---------------------------------------------------------------------------

PAYMENTS = pl.DataFrame({"partner": ["Partner A", "Partner B", "Partner C"], "region": ["North", "South", "North"], "amount": [1234.56, 99.0, None]})
TOTAL = pl.DataFrame({"partner": ["Total"], "region": [None], "amount": [1333.56]}, schema=PAYMENTS.schema)


def total_config(path: Path, rule: dict[str, Any] | None = None, **lines: Any) -> dict[str, Any]:
    total = {"port": "total", "gap_after_previous": 1, "headings": False, "formulas": [rule or {"column": "amount", "sum_of": {"port": "lines"}}]}
    return {"path": str(path), "sheets": [{"port": "lines", "sheet": "Payments", "table": {}, "blocks": [total], **lines}]}


class TestSumOf:
    def test_a_total_under_the_table_after_a_blank_row_sums_its_column(self, tmp_path: Path) -> None:
        path = tmp_path / "p.xlsx"
        write({"lines": PAYMENTS, "total": TOTAL}, total_config(path))
        assert formula_at(path, "Payments", "C6") == "=SUM('Payments'!$C$2:$C$4)"
        assert formula_at(path, "Payments", "A5") is None, "one blank row between the table and its total"
        assert saved_at(path, "Payments", "C6") == pytest.approx(1333.56)
        assert every_formula_gives_its_saved_figure(path) == 1

    def test_a_named_column_of_a_table_on_another_tab(self, tmp_path: Path) -> None:
        summary = pl.DataFrame({"what": ["Paid"], "paid": [1333.56]})
        config = {"path": str(tmp_path / "s.xlsx"), "sheets": [
            {"port": "summary", "sheet": "Summary", "formulas": [{"column": "paid", "sum_of": {"port": "lines", "column": "amount"}}]},
            {"port": "lines", "sheet": "Partner's payments"},
        ]}
        write({"summary": summary, "lines": PAYMENTS}, config)
        assert formula_at(tmp_path / "s.xlsx", "Summary", "B2") == "=SUM('Partner''s payments'!$C$2:$C$4)"
        assert every_formula_gives_its_saved_figure(tmp_path / "s.xlsx") == 1

    def test_another_figure_is_refused(self, tmp_path: Path) -> None:
        wrong = TOTAL.with_columns(pl.lit(1234.56).alias("amount"))
        assert "gives 1333.56" in refusal(DataError, {"lines": PAYMENTS, "total": wrong}, total_config(tmp_path / "p.xlsx"))

    def test_a_table_with_no_rows_gives_0(self, tmp_path: Path) -> None:
        path = tmp_path / "p.xlsx"
        zero = TOTAL.with_columns(pl.lit(0.0).alias("amount"))
        write({"lines": PAYMENTS.head(0), "total": zero}, total_config(path, allow_empty=True))
        assert formula_at(path, "Payments", "C4") == "=0", "the empty table keeps one empty row, then the blank row"
        assert every_formula_gives_its_saved_figure(path) == 1
        assert "gives 0.0" in refusal(DataError, {"lines": PAYMENTS.head(0), "total": TOTAL}, total_config(tmp_path / "q.xlsx", allow_empty=True))

    def test_another_column_of_its_own_table_is_summed_and_its_own_cell_is_refused(self, tmp_path: Path) -> None:
        both = pl.DataFrame({"amount": [1.0, 2.0], "total": [3.0, 3.0]})
        own = {"path": str(tmp_path / "o.xlsx"), "sheets": [{"port": "both", "sheet": "Both", "formulas": [{"column": "total", "sum_of": {"port": "both", "column": "amount"}}]}]}
        write({"both": both}, own)
        assert every_formula_gives_its_saved_figure(tmp_path / "o.xlsx") == 2
        own["sheets"][0]["formulas"][0]["sum_of"] = {"port": "both"}
        assert "hold itself" in refusal(ConfigError, {"both": both}, {**own, "overwrite": True})

    @pytest.mark.parametrize(
        ("rule", "says"),
        [
            pytest.param({"column": "amount", "sum_of": {"port": "nowhere"}}, "not a table this step writes", id="not_a_table"),
            pytest.param({"column": "amount", "sum_of": {"port": "lines", "column": "region"}}, "not a written column of numbers", id="text"),
            pytest.param({"column": "amount", "sum_of": {"port": "lines", "column": "nothing"}}, "not a written column of numbers", id="no_column"),
        ],
    )
    def test_a_sum_that_cannot_be_written_is_refused(self, tmp_path: Path, rule: dict[str, Any], says: str) -> None:
        assert says in refusal(ConfigError, {"lines": PAYMENTS, "total": TOTAL}, total_config(tmp_path / "p.xlsx", rule))

    def test_a_port_written_to_several_tabs_is_refused(self, tmp_path: Path) -> None:
        summary = pl.DataFrame({"what": ["Paid"], "paid": [1333.56]})
        config = {"path": str(tmp_path / "s.xlsx"), "sheets": [
            {"port": "summary", "sheet": "Summary", "formulas": [{"column": "paid", "sum_of": {"port": "lines", "column": "amount"}}]},
            {"port": "lines", "sheet": "Lines *", "sheet_name_from": "region"},
        ]}
        assert "2 tabs" in refusal(ConfigError, {"summary": summary, "lines": PAYMENTS}, config)

    def test_a_fields_list_is_refused(self, tmp_path: Path) -> None:
        summary = pl.DataFrame({"what": ["Paid"], "paid": [0.5]})
        parameters = pl.DataFrame({"label": ["Share rate"], "number": [0.5]})
        config = {"path": str(tmp_path / "s.xlsx"), "sheets": [
            {"port": "summary", "sheet": "Summary", "formulas": [{"column": "paid", "sum_of": {"port": "parameters", "column": "number"}}]},
            {"port": "parameters", "sheet": "Parameters", "kind": "fields"},
        ]}
        assert "fields list" in refusal(ConfigError, {"summary": summary, "parameters": parameters}, config)


class TestTheWorkedExample:
    def test_it_writes_what_its_explanation_says(self, tmp_path: Path) -> None:
        from dantron_etl.authoring import SCRATCH_TOKEN
        from dantron_etl.tools._workbook_examples import total_under_table_example

        example = total_under_table_example()
        path = tmp_path / "invoices.xlsx"
        config = {**example.configuration, "path": str(example.configuration["path"]).replace(SCRATCH_TOKEN, str(tmp_path))}
        write({port: example.inputs[port] for port in ("invoices", "total")}, config)
        assert table_ref(path, "Invoices") == "A1:C3"
        assert formula_at(path, "Invoices", "D2") == "=LEN(B2)"
        assert formula_at(path, "Invoices", "A4") is None
        assert formula_at(path, "Invoices", "C5") == "=SUM('Invoices'!$C$2:$C$3)"
        assert saved_at(path, "Invoices", "C5") == pytest.approx(1333.56)
        assert every_formula_gives_its_saved_figure(path) == 3


# ---------------------------------------------------------------------------
# 'sum_from' and 'average_from' keys a spreadsheet would read as a pattern or a comparison
# ---------------------------------------------------------------------------

# Each key a spreadsheet would read as something else, beside rows a criterion read that way would
# match instead: E1 and Eb for 'E*', 4 for '<5', x for '=x', acb for 'a?b', a*b for 'a~*b'.
MARKED_SUMMARY = pl.DataFrame({"entity": ["E*", "<5", "=x", "a?b", "a~*b", "plain"], "repaid": [1.0, 2.0, 4.0, 8.0, 16.0, 32.0]})
MARKED_LOG = pl.DataFrame(
    {
        "entity": ["E*", "E1", "Eb", "<5", "4", "=x", "x", "a?b", "acb", "a~*b", "a*b", "plain", "PLAIN"],
        "value": [1.0, 100.0, 100.0, 2.0, 100.0, 4.0, 100.0, 8.0, 100.0, 16.0, 100.0, 12.0, 20.0],
        "region": ["North"] * 13,
    }
)
ESCAPED = '"="&SUBSTITUTE(SUBSTITUTE(SUBSTITUTE({},"~","~~"),"*","~*"),"?","~?")'


def marked_config(path: Path, rule: dict[str, Any]) -> dict[str, Any]:
    return {"path": str(path), "sheets": [{"port": "summary", "sheet": "Summary", "formulas": [rule]}, {"port": "log", "sheet": "Log"}]}


class TestSumFromKeysAPatternWouldRead:
    def test_each_key_matches_only_itself_as_a_spreadsheet_works_it_out(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        write({"summary": MARKED_SUMMARY, "log": MARKED_LOG}, marked_config(path, {"column": "repaid", "sum_from": {"port": "log", "column": "value", "match": ["entity"]}}))
        assert formula_at(path, "Summary", "B2") == "=SUMIFS('Log'!$B$2:$B$14,'Log'!$A$2:$A$14," + ESCAPED.format("A2") + ")"
        assert every_formula_gives_its_saved_figure(path) == 6

    def test_an_average_escapes_its_keys_too(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        summary = MARKED_SUMMARY.with_columns(pl.Series("repaid", [1.0, 2.0, 4.0, 8.0, 16.0, 16.0]))
        write({"summary": summary, "log": MARKED_LOG}, marked_config(path, {"column": "repaid", "average_from": {"port": "log", "column": "value", "match": ["entity"]}}))
        assert formula_at(path, "Summary", "B7") == "=AVERAGEIFS('Log'!$B$2:$B$14,'Log'!$A$2:$A$14," + ESCAPED.format("A7") + ")"
        assert every_formula_gives_its_saved_figure(path) == 6

    @pytest.mark.parametrize(
        ("keys", "criterion"),
        [
            (["E*", "plain"], 'SUBSTITUTE(SUBSTITUTE(SUBSTITUTE(A2,"~","~~"),"*","~*"),"?","~?")'),
            (["<5", "plain"], '"="&A2'),
            (["E1", "plain"], "A2"),
        ],
        ids=["a-wildcard-alone-is-escaped", "a-comparison-alone-gets-equals", "neither-is-the-cell-as-before"],
    )
    def test_only_what_a_key_column_needs_is_written(self, tmp_path: Path, keys: list[str], criterion: str) -> None:
        path = tmp_path / "a.xlsx"
        summary = pl.DataFrame({"entity": keys, "repaid": [MARKED_LOG.filter(pl.col("entity") == key)["value"].sum() for key in keys]})
        summary = summary.with_columns(pl.when(pl.col("entity") == "plain").then(32.0).otherwise(pl.col("repaid")).alias("repaid"))
        write({"summary": summary, "log": MARKED_LOG}, marked_config(path, {"column": "repaid", "sum_from": {"port": "log", "column": "value", "match": ["entity"]}}))
        assert formula_at(path, "Summary", "B2") == f"=SUMIFS('Log'!$B$2:$B$14,'Log'!$A$2:$A$14,{criterion})"
        assert every_formula_gives_its_saved_figure(path) == 2

    def test_only_the_key_column_that_needs_it_is_escaped(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        summary = MARKED_SUMMARY.with_columns(pl.lit("North").alias("region"))
        rule = {"column": "repaid", "sum_from": {"port": "log", "column": "value", "match": ["region", "entity"]}}
        write({"summary": summary.select("region", "entity", "repaid"), "log": MARKED_LOG.select("region", "entity", "value")}, marked_config(path, rule))
        assert formula_at(path, "Summary", "C2") == "=SUMIFS('Log'!$C$2:$C$14,'Log'!$A$2:$A$14,A2,'Log'!$B$2:$B$14," + ESCAPED.format("B2") + ")"
        assert every_formula_gives_its_saved_figure(path) == 6

    def test_a_figure_the_escaped_formula_does_not_give_is_refused(self, tmp_path: Path) -> None:
        wrong = MARKED_SUMMARY.with_columns(pl.Series("repaid", [201.0, 2.0, 4.0, 8.0, 16.0, 32.0]))
        message = refusal(DataError, {"summary": wrong, "log": MARKED_LOG}, marked_config(tmp_path / "a.xlsx", {"column": "repaid", "sum_from": {"port": "log", "column": "value", "match": ["entity"]}}))
        assert "201.0" in message and not (tmp_path / "a.xlsx").exists()

    def test_an_empty_key_is_still_refused(self, tmp_path: Path) -> None:
        empty = MARKED_SUMMARY.with_columns(pl.Series("entity", ["E*", None, "=x", "a?b", "a~*b", "plain"]))
        message = refusal(DataError, {"summary": empty, "log": MARKED_LOG}, marked_config(tmp_path / "a.xlsx", {"column": "repaid", "sum_from": {"port": "log", "column": "value", "match": ["entity"]}}))
        assert "an empty key" in message


class TestTheSmallSpreadsheetReadsCriteriaAsASpreadsheetDoes:
    @pytest.mark.parametrize(
        ("cell", "criterion", "meets"),
        [
            ("E1", "E*", True), ("Eb", "E?", True), ("E*", "E~*", True), ("E1", "E~*", False), ("a~b", "a~~b", True),
            ("4", "<5", False), (4.0, "<5", True), ("x", "=x", True), ("=x", "=x", False), ("=x", "==x", True),
            ("<5", "=<5", True), ("North", "north", True), ("North", "<>North", False), (3.0, 3.0, True),
        ],
    )
    def test_a_criterion(self, cell: Any, criterion: Any, meets: bool) -> None:
        assert _meets(cell, criterion) is meets


# ---------------------------------------------------------------------------
# 'count_from': how many rows of another table match this row's keys
# ---------------------------------------------------------------------------

# Partner A twice in other capitals, Partner B once, Partner C never.
LEDGER = pl.DataFrame(
    {"partner": ["Partner A", "PARTNER A", "Partner B", "Partner D"], "region": ["North", "South", "North", "North"], "amount": [1234.56, 99.0, 40.0, 7.5]}
)
COUNTED = pl.DataFrame({"partner": ["partner a", "Partner B", "Partner C"], "lines": [2, 1, 0]})
COUNT_FROM = {"column": "lines", "count_from": {"port": "ledger", "match": ["partner"]}}


def counted_config(path: Path, rule: dict[str, Any], summary_entry: dict[str, Any] | None = None, **ledger_entry: Any) -> dict[str, Any]:
    return {
        "path": str(path),
        "sheets": [
            {"port": "counted", "sheet": "Summary", "formulas": [rule], **(summary_entry or {})},
            {"port": "ledger", "sheet": "Ledger", **ledger_entry},
        ],
    }


def formulas_in(path: Path, sheet: str, column: str, rows: range) -> list[Any]:
    tab = openpyxl.load_workbook(path)[sheet]
    return [tab[f"{column}{row}"].value for row in rows]


def saved_in(path: Path, sheet: str, column: str, rows: range) -> list[Any]:
    tab = openpyxl.load_workbook(path, data_only=True)[sheet]
    return [tab[f"{column}{row}"].value for row in rows]


class TestCountFrom:
    def test_counts_the_matching_rows_ignoring_capitals_and_a_row_nothing_matches_is_0(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        write({"counted": COUNTED, "ledger": LEDGER}, counted_config(path, COUNT_FROM))
        assert formulas_in(path, "Summary", "B", range(2, 5)) == [f"=COUNTIFS('Ledger'!$A$2:$A$5,A{row})" for row in range(2, 5)]
        assert saved_in(path, "Summary", "B", range(2, 5)) == [2, 1, 0]
        assert every_formula_gives_its_saved_figure(path) == 3

    def test_match_this_and_match_other_pair_columns_of_different_names(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        rule = {"column": "lines", "count_from": {"port": "ledger", "match_this": ["name"], "match_other": ["partner"]}}
        write({"counted": COUNTED.rename({"partner": "name"}), "ledger": LEDGER}, counted_config(path, rule))
        assert formula_at(path, "Summary", "B2") == "=COUNTIFS('Ledger'!$A$2:$A$5,A2)"
        assert every_formula_gives_its_saved_figure(path) == 3

    def test_each_key_is_a_criterion_and_all_of_them_must_match(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        counted = pl.DataFrame({"region": ["North", "North", "South"], "partner": ["partner a", "Partner B", "Partner B"], "lines": [1, 1, 0]})
        rule = {"column": "lines", "count_from": {"port": "ledger", "match": ["region", "partner"]}}
        write({"counted": counted, "ledger": LEDGER}, counted_config(path, rule))
        assert formula_at(path, "Summary", "C2") == "=COUNTIFS('Ledger'!$B$2:$B$5,A2,'Ledger'!$A$2:$A$5,B2)"
        assert every_formula_gives_its_saved_figure(path) == 3

    def test_a_figure_the_count_does_not_give_is_refused_and_nothing_is_written(self, tmp_path: Path) -> None:
        wrong = COUNTED.with_columns(pl.Series("lines", [3, 1, 0]))
        message = refusal(DataError, {"counted": wrong, "ledger": LEDGER}, counted_config(tmp_path / "a.xlsx", COUNT_FROM))
        assert "=COUNTIFS('Ledger'!$A$2:$A$5,A2)" in message and "gives 2.0 where the flow's figure is 3.0" in message
        assert not (tmp_path / "a.xlsx").exists()

    def test_keys_a_spreadsheet_would_read_as_a_pattern_count_only_themselves(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        summary = MARKED_SUMMARY.with_columns(pl.Series("repaid", [1, 1, 1, 1, 1, 2]))
        write({"summary": summary, "log": MARKED_LOG}, marked_config(path, {"column": "repaid", "count_from": {"port": "log", "match": ["entity"]}}))
        assert formula_at(path, "Summary", "B2") == "=COUNTIFS('Log'!$A$2:$A$14," + ESCAPED.format("A2") + ")"
        assert saved_at(path, "Summary", "B7") == 2, "plain and PLAIN, as a spreadsheet counts them"
        assert every_formula_gives_its_saved_figure(path) == 6

    def test_a_plain_key_column_is_the_cell_alone(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        summary = pl.DataFrame({"entity": ["E1", "plain"], "repaid": [1, 2]})
        write({"summary": summary, "log": MARKED_LOG}, marked_config(path, {"column": "repaid", "count_from": {"port": "log", "match": ["entity"]}}))
        assert formula_at(path, "Summary", "B2") == "=COUNTIFS('Log'!$A$2:$A$14,A2)"
        assert every_formula_gives_its_saved_figure(path) == 2

    def test_whole_number_and_date_keys_count(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        ledger = pl.DataFrame({"account": [4000, 1000, 4000], "month": [date(2026, 1, 31), date(2026, 1, 31), date(2026, 2, 28)]})
        counted = pl.DataFrame({"account": [4000, 1000], "month": [date(2026, 1, 31), date(2026, 2, 28)], "lines": [1, 0]})
        write({"counted": counted, "ledger": ledger}, counted_config(path, {"column": "lines", "count_from": {"port": "ledger", "match": ["account", "month"]}}))
        assert formula_at(path, "Summary", "C2") == "=COUNTIFS('Ledger'!$A$2:$A$4,A2,'Ledger'!$B$2:$B$4,B2)"
        assert saved_in(path, "Summary", "C", range(2, 4)) == [1, 0]

    def test_an_empty_other_table_gives_the_figure_0(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        write({"counted": COUNTED.with_columns(pl.lit(0).alias("lines")), "ledger": LEDGER.head(0)}, counted_config(path, COUNT_FROM, allow_empty=True))
        assert formulas_in(path, "Summary", "B", range(2, 5)) == ["=0", "=0", "=0"]
        assert saved_in(path, "Summary", "B", range(2, 5)) == [0, 0, 0]

    def test_a_figure_other_than_0_over_an_empty_table_is_refused(self, tmp_path: Path) -> None:
        message = refusal(DataError, {"counted": COUNTED, "ledger": LEDGER.head(0)}, counted_config(tmp_path / "a.xlsx", COUNT_FROM, allow_empty=True))
        assert "would write =0" in message and "the flow's figure is 2.0" in message

    def test_a_sum_over_the_same_empty_table_is_refused(self, tmp_path: Path) -> None:
        rule = {"column": "lines", "sum_from": {"port": "ledger", "column": "amount", "match": ["partner"]}}
        frames = {"counted": COUNTED.with_columns(pl.lit(0.0).alias("lines")), "ledger": LEDGER.head(0)}
        assert "has no rows to add up" in refusal(DataError, frames, counted_config(tmp_path / "a.xlsx", rule, allow_empty=True))

    @pytest.mark.parametrize("ledger_rows", [4, 0], ids=["other_table_with_rows", "other_table_empty"])
    def test_an_empty_key_is_refused(self, tmp_path: Path, ledger_rows: int) -> None:
        counted = COUNTED.with_columns(pl.Series("partner", ["partner a", None, "Partner C"]))
        frames = {"counted": counted, "ledger": LEDGER.head(ledger_rows)}
        message = refusal(DataError, frames, counted_config(tmp_path / "a.xlsx", COUNT_FROM, allow_empty=True))
        assert "an empty key" in message and "'count_from'" in message

    @pytest.mark.parametrize("height", [0, 3], ids=["no_rows", "rows"])
    @pytest.mark.parametrize(
        ("counted", "ledger", "words"),
        [
            pytest.param(COUNTED, LEDGER.with_columns(pl.Series("partner", [1, 2, 1, 3])), "which hold String here and Int64", id="types_differ"),
            pytest.param(
                COUNTED.with_columns(pl.Series("partner", [1.5, 2.5, 3.5])),
                LEDGER.with_columns(pl.Series("partner", [1.5, 1.5, 2.5, 4.5])),
                "which hold Float64 here and Float64",
                id="a_type_not_matched_exactly",
            ),
            pytest.param(COUNTED.rename({"partner": "name"}), LEDGER, "matching on 'partner', which tab 'Summary' does not write", id="missing_here"),
            pytest.param(COUNTED, LEDGER.rename({"partner": "name"}), "matching on 'partner', which port 'ledger' does not write", id="missing_there"),
        ],
    )
    def test_keys_that_cannot_match_are_refused_with_no_rows_as_with_many(
        self, tmp_path: Path, counted: pl.DataFrame, ledger: pl.DataFrame, words: str, height: int
    ) -> None:
        frames = {"counted": counted.head(height), "ledger": ledger}
        message = refusal(ConfigError, frames, counted_config(tmp_path / "a.xlsx", COUNT_FROM, {"allow_empty": True}))
        assert words in message and "'count_from'" in message
        assert not (tmp_path / "a.xlsx").exists()

    @pytest.mark.parametrize("height", [0, 3], ids=["no_rows", "rows"])
    @pytest.mark.parametrize("kind", ["sum_from", "average_from"])
    def test_a_sum_or_average_whose_keys_cannot_match_is_refused_with_no_rows_as_with_many(self, tmp_path: Path, kind: str, height: int) -> None:
        rule = {"column": "lines", kind: {"port": "ledger", "column": "amount", "match": ["partner"]}}
        ledger = LEDGER.with_columns(pl.Series("partner", [1, 2, 1, 3]))
        frames = {"counted": COUNTED.with_columns(pl.col("lines").cast(pl.Float64)).head(height), "ledger": ledger}
        message = refusal(ConfigError, frames, counted_config(tmp_path / "a.xlsx", rule, {"allow_empty": True}))
        assert "which hold String here and Int64" in message and repr(kind) in message
        assert not (tmp_path / "a.xlsx").exists()

    def test_when_puts_the_count_only_on_the_rows_it_picks(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        counted = COUNTED.with_columns(pl.Series("is_counted", [True, False, True]), pl.Series("lines", [2, 7, 0]))
        write({"counted": counted, "ledger": LEDGER}, counted_config(path, {**COUNT_FROM, "when": "is_counted"}))
        assert formulas_in(path, "Summary", "B", range(2, 5)) == ["=COUNTIFS('Ledger'!$A$2:$A$5,A2)", 7, "=COUNTIFS('Ledger'!$A$2:$A$5,A4)"]

    def test_round_wraps_the_count(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        write({"counted": COUNTED, "ledger": LEDGER}, counted_config(path, {**COUNT_FROM, "round": 0}))
        assert formula_at(path, "Summary", "B2") == "=ROUND(COUNTIFS('Ledger'!$A$2:$A$5,A2),0)"
        assert every_formula_gives_its_saved_figure(path) == 3

    @pytest.mark.parametrize(
        ("count_from", "words"),
        [
            pytest.param({"port": "nowhere", "match": ["partner"]}, "'count_from' port 'nowhere' in 'formulas' rule 1 on tab 'Summary', which is not a table this step writes", id="a_port_that_is_not_a_table"),
            pytest.param({"port": "ledger", "match": ["partner"], "match_this": ["partner"], "match_other": ["partner"]}, "never both forms", id="both_forms"),
            pytest.param({"port": "ledger", "match_this": ["partner"]}, "never both forms", id="half_a_pair"),
            pytest.param({"port": "ledger"}, "never both forms", id="no_match"),
            pytest.param({"port": "ledger", "match_this": ["partner"], "match_other": ["partner", "region"]}, "different lengths", id="pairs_of_different_lengths"),
            pytest.param({"port": "ledger", "match": ["partner"], "column": "amount"}, "count_from.column", id="a_column_to_add_up"),
        ],
    )
    def test_a_rule_that_cannot_work_is_refused_at_load(self, tmp_path: Path, count_from: dict[str, Any], words: str) -> None:
        message = refusal(ConfigError, {"counted": COUNTED, "ledger": LEDGER}, counted_config(tmp_path / "a.xlsx", {"column": "lines", "count_from": count_from}))
        assert words in message

    def test_two_kinds_in_one_rule_are_refused(self, tmp_path: Path) -> None:
        rule = {**COUNT_FROM, "sum_from": {"port": "ledger", "column": "amount", "match": ["partner"]}}
        assert "give exactly one" in refusal(ConfigError, {"counted": COUNTED, "ledger": LEDGER}, counted_config(tmp_path / "a.xlsx", rule))

    def test_a_port_written_to_several_tabs_is_refused(self, tmp_path: Path) -> None:
        config = counted_config(tmp_path / "a.xlsx", COUNT_FROM, sheet="L *", sheet_name_from="region")
        assert "one per value" in refusal(ConfigError, {"counted": COUNTED, "ledger": LEDGER}, config)

    def test_a_key_column_left_out_of_one_workbook_is_refused_naming_it(self, tmp_path: Path) -> None:
        ledger = pl.DataFrame({"book": ["X", "Y"], "partner": ["Partner A", "Partner A"], "code": ["c1", None]})
        counted = pl.DataFrame({"book": ["X", "Y"], "code": ["c1", "c2"], "lines": [1, 0]})
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "book",
            "sheets": [
                {"port": "counted", "sheet": "Summary", "formulas": [{"column": "lines", "count_from": {"port": "ledger", "match": ["code"]}}]},
                {"port": "ledger", "sheet": "Ledger", "drop_empty_columns": [{"column": "code"}]},
            ],
        }
        message = refusal(DataError, {"counted": counted, "ledger": ledger}, config)
        assert "column 'code' of port 'ledger'" in message and "'Y.xlsx'" in message
        assert list(tmp_path.iterdir()) == []
