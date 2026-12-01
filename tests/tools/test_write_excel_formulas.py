"""write_excel: formulas in cells that show how each figure is reached, checked against the flow's figures.

The rules pinned here, each with its mirror:

- An expression becomes the spreadsheet formula a reader would write, with the same order of
  operations: a formula evaluated as a spreadsheet does gives what the expression gives.
- Only what a spreadsheet works out the same way is allowed; anything else is refused, named.
- 'value', 'total' and 'sum_from' write a formula on the rows they pick and leave every other cell a
  value. Each cell is saved with the flow's figure, so a program reading it sees the figure.
- A formula that gives another figure than the flow's, reads an empty cell, divides by zero,
  totals nothing or matches a key a spreadsheet would read as a pattern is refused before anything
  is written.
"""

import ast
import math
from decimal import ROUND_HALF_UP, Decimal
import re
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, compile_for, run_tool
from dantron_etl.tools._workbook_formulas import to_formula
from dantron_etl.tools.write_excel import WriteExcel


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def one_tab(path: Path, **entry: Any) -> dict[str, Any]:
    return {"path": str(path), "sheets": [{"port": "p", "sheet": "Fees", **entry}]}


def formulas(path: Path, sheet: str = "Fees") -> list[list[Any]]:
    return [[cell.value for cell in row] for row in openpyxl.load_workbook(path)[sheet].iter_rows()]


def saved(path: Path, sheet: str = "Fees") -> list[list[Any]]:
    return [[cell.value for cell in row] for row in openpyxl.load_workbook(path, data_only=True)[sheet].iter_rows()]


def spreadsheet_round(value: float, places: int) -> float:
    """ROUND as a spreadsheet does it: halves away from zero, on the number read to 15 digits, so 1.005 gives 1.01."""
    read = Decimal(f"{abs(value):.15g}")
    return math.copysign(float(read.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)), value)


def evaluate(formula: str, cells: dict[str, float]) -> float:
    """A formula worked out as a spreadsheet does, for the functions a formula may use."""
    python = re.sub(r"\b([A-Z]{1,3}[0-9]+)\b", lambda found: repr(cells[found.group(1)]), formula)
    python = python.replace("ROUND(", "R(").replace("ABS(", "abs(").replace("MIN(", "min(").replace("MAX(", "max(")
    tree = ast.parse(python, mode="eval")
    return eval(compile(tree, "<formula>", "eval"), {"__builtins__": {}, "R": spreadsheet_round, "abs": abs, "min": min, "max": max})


ROWS = pl.DataFrame(
    {"a": [7.0, -2.5, 1.005, 100.0], "b": [3.0, 4.0, 2.0, -0.5], "c": [2.0, 0.25, 8.0, 3.0]}
)


class TestAnExpressionBecomesTheFormulaAReaderWouldWrite:
    @pytest.mark.parametrize(
        ("text", "formula"),
        [
            ("[a] - ([b] - [c])", "A5-(B5-C5)"),
            ("[a] - [b] - [c]", "A5-B5-C5"),
            ("([a] + [b]) * [c]", "(A5+B5)*C5"),
            ("[a] / ([b] * [c])", "A5/(B5*C5)"),
            ("[a] / [b] * [c]", "A5/B5*C5"),
            ("-[a] * 2", "-A5*2"),
            ("-([a] + [b])", "-(A5+B5)"),
            ("round([a] * [b], 2)", "ROUND(A5*B5,2)"),
            ("abs([a]) + least([a], [b], 1.5) - greatest([b], [c])", "ABS(A5)+MIN(A5,B5,1.5)-MAX(B5,C5)"),
            ("[a] * 1.0725", "A5*1.0725"),
        ],
    )
    def test_the_formula_text(self, text: str, formula: str) -> None:
        assert to_formula(text, lambda name: f"{name.upper()}5") == formula

    @pytest.mark.parametrize(
        "text",
        [
            "[a] - ([b] - [c])", "[a] - [b] - [c]", "([a] + [b]) * [c]", "[a] / ([b] * [c])", "[a] / [b] * [c]",
            "-[a] * 2 - -[b]", "round([a] * [b] / [c], 2)", "abs([a] - [b]) / least([b], [c])", "round([a], 2)",
        ],
    )
    def test_a_formula_worked_out_as_a_spreadsheet_does_gives_what_the_expression_gives(self, text: str) -> None:
        expected = ROWS.select(compile_for(ROWS, text, "test").alias("x"))["x"].to_list()
        for row, want in zip(ROWS.iter_rows(named=True), expected, strict=True):
            cells = {f"{name.upper()}5": value for name, value in row.items()}
            assert evaluate(to_formula(text, lambda name: f"{name.upper()}5"), cells) == pytest.approx(want, abs=1e-12)

    @pytest.mark.parametrize(
        ("text", "says"),
        [
            ("[a] > 0", "comparisons"),
            ("coalesce([a], 0)", "coalesce()"),
            ("[a] * date'2026-01-01'", "is a date"),
            ("round([a], [b])", "whole number"),
        ],
    )
    def test_what_a_spreadsheet_works_out_differently_is_refused(self, tmp_path: Path, text: str, says: str) -> None:
        config = one_tab(tmp_path / "a.xlsx", formulas=[{"column": "c", "value": text}])
        assert says in refusal(ConfigError, {"p": ROWS}, config)


FEES = pl.DataFrame({"partner": ["A", "B", "C"], "gross": [4200.0, 1000.0, 333.33], "rate": [0.3, 0.25, 0.3], "fee": [1260.0, 250.0, 100.0]})


class TestValueFormulas:
    def test_each_row_gets_its_formula_and_is_saved_with_the_flows_figure(self, tmp_path: Path) -> None:
        config = one_tab(tmp_path / "a.xlsx", formulas=[{"column": "fee", "value": "round([gross] * [rate], 2)"}], formats=[{"column": "fee", "format": "#,##0.00"}])
        write({"p": FEES}, config)
        assert [row[3] for row in formulas(tmp_path / "a.xlsx")[1:]] == ["=ROUND(B2*C2,2)", "=ROUND(B3*C3,2)", "=ROUND(B4*C4,2)"]
        assert [row[3] for row in saved(tmp_path / "a.xlsx")[1:]] == [1260.0, 250.0, 100.0]
        assert openpyxl.load_workbook(tmp_path / "a.xlsx")["Fees"]["D2"].number_format == "#,##0.00"

    def test_read_excel_reads_the_saved_figures(self, tmp_path: Path) -> None:
        write({"p": FEES}, one_tab(tmp_path / "a.xlsx", formulas=[{"column": "fee", "value": "round([gross] * [rate], 2)"}]))
        assert pl.read_excel(tmp_path / "a.xlsx", sheet_name="Fees")["fee"].to_list() == [1260.0, 250.0, 100.0]

    def test_when_puts_the_formula_only_on_the_rows_it_picks_and_is_not_written(self, tmp_path: Path) -> None:
        frame = FEES.with_columns(pl.Series("computed", [True, False, True]), pl.Series("fee", [1260.0, 7.0, 100.0]))
        write({"p": frame}, one_tab(tmp_path / "a.xlsx", formulas=[{"column": "fee", "when": "computed", "value": "round([gross] * [rate], 2)"}]))
        rows = formulas(tmp_path / "a.xlsx")
        assert rows[0] == ["partner", "gross", "rate", "fee"]
        assert [row[3] for row in rows[1:]] == ["=ROUND(B2*C2,2)", 7.0, "=ROUND(B4*C4,2)"]

    def test_a_formula_that_gives_another_figure_is_refused_naming_the_row(self, tmp_path: Path) -> None:
        wrong = FEES.with_columns(pl.Series("fee", [1260.0, 250.0, 99.99]))
        message = refusal(DataError, {"p": wrong}, one_tab(tmp_path / "a.xlsx", formulas=[{"column": "fee", "value": "round([gross] * [rate], 2)"}]))
        assert "=ROUND(B4*C4,2)" in message and "99.99" in message and "row 4" in message
        assert not (tmp_path / "a.xlsx").exists()

    def test_a_difference_within_the_tolerance_passes_and_with_none_it_is_refused(self, tmp_path: Path) -> None:
        close = FEES.with_columns(pl.Series("fee", [1260.0000001, 250.0, 100.0]))
        rule = [{"column": "fee", "value": "round([gross] * [rate], 2)"}]
        write({"p": close}, one_tab(tmp_path / "a.xlsx", formulas=rule))
        refusal(DataError, {"p": close}, one_tab(tmp_path / "b.xlsx", formulas=rule, formula_tolerance=0))

    def test_an_empty_cell_the_formula_reads_is_refused(self, tmp_path: Path) -> None:
        frame = FEES.with_columns(pl.Series("rate", [0.3, None, 0.3]))
        assert "is empty" in refusal(DataError, {"p": frame}, one_tab(tmp_path / "a.xlsx", formulas=[{"column": "fee", "value": "[gross] * [rate]"}]))

    def test_dividing_by_zero_is_refused(self, tmp_path: Path) -> None:
        frame = FEES.with_columns(pl.Series("rate", [0.3, 0.0, 0.3]))
        refusal(DataError, {"p": frame}, one_tab(tmp_path / "a.xlsx", formulas=[{"column": "fee", "value": "[gross] / [rate]"}]))

    def test_a_flow_figure_that_is_empty_is_refused(self, tmp_path: Path) -> None:
        frame = FEES.with_columns(pl.Series("fee", [1260.0, None, 100.0]))
        refusal(DataError, {"p": frame}, one_tab(tmp_path / "a.xlsx", formulas=[{"column": "fee", "value": "round([gross] * [rate], 2)"}]))

    def test_the_same_rows_give_the_same_bytes(self, tmp_path: Path) -> None:
        rule = [{"column": "fee", "value": "round([gross] * [rate], 2)"}]
        write({"p": FEES}, one_tab(tmp_path / "a.xlsx", formulas=rule))
        write({"p": FEES}, one_tab(tmp_path / "b.xlsx", formulas=rule))
        assert (tmp_path / "a.xlsx").read_bytes() == (tmp_path / "b.xlsx").read_bytes()


SECTIONS = pl.DataFrame(
    {
        "line": ["a", "b", "Subtotal", "c", "d", "Subtotal"],
        "amount": [1.5, 2.0, 3.5, 4.0, None, 4.0],
        "units": [1.0, 3.0, 4.0, 2.0, 2.0, 4.0],
        "is_total": [False, False, True, False, False, True],
    }
)


class TestTotals:
    def test_a_sum_totals_the_rows_above_back_to_the_previous_total_row(self, tmp_path: Path) -> None:
        write({"p": SECTIONS}, one_tab(tmp_path / "a.xlsx", formulas=[{"column": "amount", "when": "is_total", "total": "sum"}]))
        rows = formulas(tmp_path / "a.xlsx")
        assert rows[3][1] == "=SUM(B2:B3)" and rows[6][1] == "=SUM(B5:B6)"
        assert rows[1][1] == 1.5 and rows[0] == ["line", "amount", "units"]
        assert [row[1] for row in saved(tmp_path / "a.xlsx")[1:]] == [1.5, 2.0, 3.5, 4.0, None, 4.0]

    def test_a_total_that_is_not_the_sum_above_is_refused(self, tmp_path: Path) -> None:
        wrong = SECTIONS.with_columns(pl.Series("amount", [1.5, 2.0, 3.5, 4.0, None, 9.0]))
        assert "=SUM(B5:B6)" in refusal(DataError, {"p": wrong}, one_tab(tmp_path / "a.xlsx", formulas=[{"column": "amount", "when": "is_total", "total": "sum"}]))

    def test_a_total_with_nothing_above_it_is_refused(self, tmp_path: Path) -> None:
        frame = SECTIONS.with_columns(pl.Series("is_total", [True, False, True, False, False, True]))
        assert "no rows" in refusal(DataError, {"p": frame}, one_tab(tmp_path / "a.xlsx", formulas=[{"column": "amount", "when": "is_total", "total": "sum"}]))

    def test_a_weighted_average_and_its_round(self, tmp_path: Path) -> None:
        rates = pl.DataFrame({"rate": [0.1, 0.3, 0.25], "volume": [100.0, 300.0, 400.0], "is_total": [False, False, True]})
        rule = {"column": "rate", "when": "is_total", "total": "weighted_average", "weight": "volume", "round": 2}
        write({"p": rates}, one_tab(tmp_path / "a.xlsx", formulas=[rule]))
        assert formulas(tmp_path / "a.xlsx")[3][0] == "=ROUND(SUMPRODUCT(A2:A3,B2:B3)/SUM(B2:B3),2)"
        assert saved(tmp_path / "a.xlsx")[3][0] == 0.25

    def test_a_weighted_average_over_weights_adding_to_zero_is_refused(self, tmp_path: Path) -> None:
        rates = pl.DataFrame({"rate": [0.1, 0.3, 0.0], "volume": [0.0, 0.0, 0.0], "is_total": [False, False, True]})
        rule = {"column": "rate", "when": "is_total", "total": "weighted_average", "weight": "volume"}
        assert "divide by zero" in refusal(DataError, {"p": rates}, one_tab(tmp_path / "a.xlsx", formulas=[rule]))


REPAYMENTS = pl.DataFrame({"entity": ["E1", "E2", "E1", "e2"], "value": [10.0, 5.0, 2.5, 1.0]})
SUMMARY = pl.DataFrame({"entity": ["E1", "E2", "E3"], "repaid": [12.5, 6.0, 0.0]})


def two_tabs(path: Path, rule: dict[str, Any], **summary: Any) -> dict[str, Any]:
    return {
        "path": str(path),
        "sheets": [{"port": "summary", "sheet": "Summary", "formulas": [rule], **summary}, {"port": "repayments", "sheet": "Repay ments"}],
    }


SUM_FROM = {"column": "repaid", "sum_from": {"port": "repayments", "column": "value", "match": ["entity"]}}


class TestSumFrom:
    def test_each_row_sums_the_other_tables_matching_rows_as_a_spreadsheet_matches_them(self, tmp_path: Path) -> None:
        write({"summary": SUMMARY, "repayments": REPAYMENTS}, two_tabs(tmp_path / "a.xlsx", SUM_FROM))
        rows = formulas(tmp_path / "a.xlsx", "Summary")
        assert rows[1][1] == "=SUMIFS('Repay ments'!$B$2:$B$5,'Repay ments'!$A$2:$A$5,A2)"
        assert [row[1] for row in saved(tmp_path / "a.xlsx", "Summary")[1:]] == [12.5, 6.0, 0.0]

    def test_a_figure_that_ignores_capitals_differently_from_a_spreadsheet_is_refused(self, tmp_path: Path) -> None:
        case_sensitive = SUMMARY.with_columns(pl.Series("repaid", [12.5, 5.0, 0.0]))
        message = refusal(DataError, {"summary": case_sensitive, "repayments": REPAYMENTS}, two_tabs(tmp_path / "a.xlsx", SUM_FROM))
        assert "gives 6.0" in message and "5.0" in message

    def test_no_match_gives_zero_and_an_empty_figure_is_refused(self, tmp_path: Path) -> None:
        empty = SUMMARY.with_columns(pl.Series("repaid", [12.5, 6.0, None]))
        refusal(DataError, {"summary": empty, "repayments": REPAYMENTS}, two_tabs(tmp_path / "a.xlsx", SUM_FROM))

    def test_round_wraps_the_sum(self, tmp_path: Path) -> None:
        repayments = REPAYMENTS.with_columns(pl.Series("value", [10.004, 5.0, 2.5, 1.0]))
        write({"summary": SUMMARY, "repayments": repayments}, two_tabs(tmp_path / "a.xlsx", {**SUM_FROM, "round": 2}))
        assert formulas(tmp_path / "a.xlsx", "Summary")[1][1].startswith("=ROUND(SUMIFS(")

    @pytest.mark.parametrize("key", ["E*", "<5", "?1", None])
    def test_a_key_a_spreadsheet_reads_as_a_pattern_or_an_empty_key_is_refused(self, tmp_path: Path, key: str | None) -> None:
        summary = SUMMARY.with_columns(pl.Series("entity", ["E1", key, "E3"]))
        assert "pattern" in refusal(DataError, {"summary": summary, "repayments": REPAYMENTS}, two_tabs(tmp_path / "a.xlsx", SUM_FROM))

    def test_keys_of_different_types_are_refused(self, tmp_path: Path) -> None:
        repayments = REPAYMENTS.with_columns(pl.Series("entity", [1, 2, 1, 2]))
        assert "one type" in refusal(ConfigError, {"summary": SUMMARY, "repayments": repayments}, two_tabs(tmp_path / "a.xlsx", SUM_FROM))

    def test_a_port_that_is_not_a_table_is_refused(self, tmp_path: Path) -> None:
        rule = {"column": "repaid", "sum_from": {"port": "nowhere", "column": "value", "match": ["entity"]}}
        assert "not a table" in refusal(ConfigError, {"summary": SUMMARY, "repayments": REPAYMENTS}, two_tabs(tmp_path / "a.xlsx", rule))

    def test_a_port_written_to_several_tabs_is_refused(self, tmp_path: Path) -> None:
        config = two_tabs(tmp_path / "a.xlsx", SUM_FROM)
        config["sheets"][1] = {"port": "repayments", "sheet": "R *", "sheet_name_from": "entity"}
        repayments = REPAYMENTS.with_columns(pl.Series("entity", ["E1", "E2", "E1", "E2"]))
        assert "one per value" in refusal(ConfigError, {"summary": SUMMARY, "repayments": repayments}, config)


class TestRulesThatCannotWork:
    @pytest.mark.parametrize(
        ("rule", "says"),
        [
            pytest.param({"column": "fee"}, "give exactly one", id="no_kind"),
            pytest.param({"column": "fee", "value": "[gross]", "total": "sum", "when": "x"}, "give exactly one", id="two_kinds"),
            pytest.param({"column": "fee", "total": "sum"}, "no 'when'", id="a_total_without_when"),
            pytest.param({"column": "fee", "total": "sum", "when": "x", "weight": "gross"}, "'weight' goes with", id="weight_without_weighted_average"),
            pytest.param({"column": "fee", "value": "[gross]", "round": 2}, "inside the value", id="round_with_value"),
            pytest.param({"column": "fee", "total": "sum", "when": "x", "round": 16}, "0 to 15", id="round_out_of_range"),
        ],
    )
    def test_a_rule_that_is_not_one_kind_or_lacks_what_it_needs_is_refused(self, tmp_path: Path, rule: dict[str, Any], says: str) -> None:
        assert says in refusal(ConfigError, {"p": FEES}, one_tab(tmp_path / "a.xlsx", formulas=[rule]))

    @pytest.mark.parametrize(
        ("rule", "says"),
        [
            pytest.param({"column": "partner", "value": "[gross]"}, "not numbers", id="a_text_column"),
            pytest.param({"column": "fee", "value": "[fee] * 2"}, "itself", id="reading_itself"),
            pytest.param({"column": "fee", "value": "[missing] * 2"}, "not written there", id="reading_a_missing_column"),
        ],
    )
    def test_a_rule_over_columns_it_cannot_use_is_refused_whatever_the_rows(self, tmp_path: Path, rule: dict[str, Any], says: str) -> None:
        for rows in (FEES, FEES.head(0)):
            assert says in refusal(ConfigError, {"p": rows}, one_tab(tmp_path / "a.xlsx", formulas=[rule], allow_empty=True))

    def test_a_formula_reading_a_column_that_only_picks_rows_is_refused(self, tmp_path: Path) -> None:
        frame = FEES.with_columns(pl.lit(1.0).alias("weight"), pl.lit(True).alias("computed"))
        rules = [{"column": "fee", "value": "[gross] * [weight]"}]
        config = one_tab(tmp_path / "a.xlsx", formulas=rules, row_styles=[{"when": "computed", "bold": True}])
        write({"p": frame.with_columns(pl.col("gross").alias("fee"))}, config)
        config["sheets"][0]["formulas"] = [{"column": "fee", "value": "[gross] * [computed]"}]
        assert "not written there" in refusal(ConfigError, {"p": frame}, {**config, "overwrite": True})

    def test_two_formulas_on_one_cell_are_refused(self, tmp_path: Path) -> None:
        frame = FEES.with_columns(pl.Series("x", [True, True, False]), pl.Series("y", [False, True, False]))
        rules = [{"column": "fee", "when": "x", "value": "round([gross] * [rate], 2)"}, {"column": "fee", "when": "y", "value": "round([gross] * [rate], 2)"}]
        assert "two formulas" in refusal(DataError, {"p": frame}, one_tab(tmp_path / "a.xlsx", formulas=rules))

    def test_a_negative_tolerance_is_refused(self, tmp_path: Path) -> None:
        assert "0 or more" in refusal(ConfigError, {"p": FEES}, one_tab(tmp_path / "a.xlsx", formula_tolerance=-1))


class TestAFormulaOfNumbersOnly:
    def test_it_is_written_and_checked_like_any_other(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"x": [6.0, 6.0]})
        write({"p": frame}, one_tab(tmp_path / "a.xlsx", formulas=[{"column": "x", "value": "2 * 3"}]))
        assert [row[0] for row in formulas(tmp_path / "a.xlsx")[1:]] == ["=2*3", "=2*3"]
        refusal(DataError, {"p": pl.DataFrame({"x": [6.0, 7.0]})}, one_tab(tmp_path / "b.xlsx", formulas=[{"column": "x", "value": "2 * 3"}]))
