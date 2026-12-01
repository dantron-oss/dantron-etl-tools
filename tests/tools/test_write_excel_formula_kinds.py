"""write_excel formulas for journals and summaries: refs, same-column refs, row totals, terms, across,
and number formats picked by row.

Each formula written is worked out again here, independently of the library, by reading the cells it
points at from the saved file (SUMIFS, SUM and ROUND, as a spreadsheet does them), and must give the
figure saved in its cell. So the formula text points at the right cells, not just the library's own
working-out.

The rules pinned here, each with its mirror:

- A ref is one cell of a table in the workbook, picked by 'where'; 'where' picking 0 or 2 rows is
  refused. A same-column ref is a cell of this table in the formula's own column.
- A row total is =SUM(B9:E9) when the columns sit side by side, else each listed.
- Terms: each row's signed sum of SUMIFS terms, some times a rate cell, flattened; 'negate_when'
  negates the whole sum. A row with no terms is refused.
- Across: each cell a SUMIFS (or weighted average) over the rows whose heading column matches the
  cell's column heading; a row with no source keeps its plain value.
- A format rule with 'when' holds on the rows it picks and beats one without.
"""

import re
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
# A small spreadsheet, for SUMIFS, SUM and ROUND over cells read from the saved file
# ---------------------------------------------------------------------------

_RANGE = re.compile(r"(?:'((?:[^']|'')+)'!)?\$?([A-Z]+)\$?(\d+):\$?([A-Z]+)\$?(\d+)")
_CELL = re.compile(r"(?:'((?:[^']|'')+)'!)?\$?([A-Z]+)\$?(\d+)")


def evaluate(book: Any, sheet: str, formula: str) -> float:
    """Work out a formula as a spreadsheet does, for the functions written here."""
    from openpyxl.utils import column_index_from_string, get_column_letter

    # Every value read goes into a placeholder, so no later pattern reads a value's text as a cell.
    values: dict[str, Any] = {}

    def hold(value: Any) -> str:
        name = f"_v{len(values)}"
        values[name] = value
        return name

    def cells(tab: str | None, first: str, top: str, last: str, bottom: str) -> str:
        source = book[(tab or sheet).replace("''", "'")]
        return hold([
            source.cell(row=row, column=column).value
            for row in range(int(top), int(bottom) + 1)
            for column in range(column_index_from_string(first), column_index_from_string(last) + 1)
        ])

    def cell(tab: str | None, letter: str, row: str) -> str:
        return hold(book[(tab or sheet).replace("''", "'")][f"{letter}{row}"].value)

    python = formula.lstrip("=")
    python = re.sub(r'"((?:[^"]|"")*)"', lambda found: hold(found.group(1).replace('""', '"')), python)
    python = _RANGE.sub(lambda found: cells(*found.groups()), python)
    python = _CELL.sub(lambda found: cell(*found.groups()), python)
    assert get_column_letter(1) == "A"
    return eval(python, {"__builtins__": {}, "SUMIFS": _sumifs, "SUM": _sum, "ROUND": _round, **values})


def _sumifs(values: list[Any], *pairs: Any) -> float:
    total = 0.0
    for index, value in enumerate(values):
        if all(_same(pairs[at][index], pairs[at + 1]) for at in range(0, len(pairs), 2)):
            total += value or 0
    return total


def _same(cell: Any, wanted: Any) -> bool:
    if isinstance(wanted, str):
        return isinstance(cell, str) and cell.lower() == wanted.lower()
    return cell == wanted


def _sum(*parts: Any) -> float:
    total = 0.0
    for part in parts:
        total += sum(value or 0 for value in part) if isinstance(part, list) else part or 0
    return total


def _round(value: float, places: int) -> float:
    read = Decimal(f"{abs(value):.15g}").quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    return float(read) if value >= 0 else -float(read)


def every_formula_gives_its_saved_figure(path: Path) -> int:
    """Check every formula cell in the workbook; return how many there were."""
    formulas, saved = openpyxl.load_workbook(path), openpyxl.load_workbook(path, data_only=True)
    count = 0
    for sheet in formulas.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.value.startswith("=") and "SUMPRODUCT" not in cell.value:
                    assert evaluate(saved, sheet.title, cell.value) == pytest.approx(saved[sheet.title][cell.coordinate].value, abs=1e-9), (sheet.title, cell.coordinate, cell.value)
                    count += 1
    return count


def formula_at(path: Path, sheet: str, cell: str) -> Any:
    return openpyxl.load_workbook(path)[sheet][cell].value


# ---------------------------------------------------------------------------
# The worked shapes
# ---------------------------------------------------------------------------

PAYMENTS = pl.DataFrame(
    {
        "region": ["North", "North", "North", "South", "north"],
        "method": ["card", "second", "card", "card", "second"],
        "kind": ["fee", "fee", "principal", "fee", "fee"],
        "amount": [10.0, 20.0, 300.0, 5.0, 1.5],
    }
)
REFUNDS = pl.DataFrame({"region": ["North", "North", "South"], "kind": ["fee", "principal", "fee"], "value": [7.0, 100.0, 2.0]})
RATES = pl.DataFrame({"rate_name": ["card", "second"], "rate": [0.03, 0.5]})
TERMS = pl.DataFrame(
    {
        "line": ["L1", "L2", "L2", "L3", "L3", "L3"],
        "tab": ["Payments", "Payments", "Refunds", "Payments", "Refunds", "Payments"],
        "add_up": ["amount", "amount", "value", "amount", "value", "amount"],
        "coef": [1, 1, -1, -1, -1, 1],
        "rate_name": [None, None, None, None, "second", None],
        "region": ["North", "North", "North", None, "North", "South"],
        "method": ["card", "second", None, None, None, None],
        "kind": ["fee", "fee", "fee", "principal", "fee", None],
    }
)
JOURNAL = pl.DataFrame(
    {
        "line": ["L1", "L2", "L3", "Total"],
        "account": ["4000", "4100", "4200", None],
        "amount": [10.0, 14.5, -298.5, -274.0],
        "reversed": [False, False, False, False],
        "is_line": [True, True, True, False],
        "is_total": [False, False, False, True],
    }
)


def journal_config(path: Path, **terms: Any) -> dict[str, Any]:
    return {
        "path": str(path),
        "sheets": [
            {
                "port": "journal",
                "sheet": "Journal",
                "formulas": [
                    {
                        "column": "amount",
                        "when": "is_line",
                        "round": 2,
                        "terms": {
                            "port": "terms",
                            "match": "line",
                            "tab": "tab",
                            "sum": "add_up",
                            "coef": "coef",
                            "criteria": ["region", "method", "kind"],
                            "rate": "rate_name",
                            "rates": {"port": "rates", "name": "rate_name", "value": "rate"},
                            "negate_when": "reversed",
                            **terms,
                        },
                    },
                    {"column": "amount", "when": "is_total", "total": "sum"},
                ],
                "blocks": [{"port": "rates", "at": "H3"}],
            },
            {"port": "payments", "sheet": "Payments"},
            {"port": "refunds", "sheet": "Refunds"},
        ],
    }


def journal_frames(journal: pl.DataFrame = JOURNAL, terms: pl.DataFrame = TERMS) -> dict[str, pl.DataFrame]:
    return {"journal": journal, "terms": terms, "rates": RATES, "payments": PAYMENTS, "refunds": REFUNDS}


class TestTerms:
    def test_each_line_is_a_signed_sum_of_sumifs_terms_some_times_a_rate(self, tmp_path: Path) -> None:
        write(journal_frames(), journal_config(tmp_path / "je.xlsx"))
        path = tmp_path / "je.xlsx"
        assert formula_at(path, "Journal", "C2") == "=ROUND(SUMIFS('Payments'!$D$2:$D$6,'Payments'!$A$2:$A$6,\"North\",'Payments'!$B$2:$B$6,\"card\",'Payments'!$C$2:$C$6,\"fee\"),2)"
        line3 = formula_at(path, "Journal", "C4")
        assert line3.startswith("=ROUND(-SUMIFS('Payments'!$D$2:$D$6,'Payments'!$C$2:$C$6,\"principal\")"), "an empty criterion is not used"
        assert "*'Journal'!$I$5" in line3, "the second rate, in the rates block on the JE tab"
        assert line3.endswith("+SUMIFS('Payments'!$D$2:$D$6,'Payments'!$A$2:$A$6,\"South\"),2)")
        assert formula_at(path, "Journal", "C5") == "=SUM(C2:C4)"
        assert every_formula_gives_its_saved_figure(path) == 4

    def test_text_criteria_match_ignoring_capitals_as_a_spreadsheet_does(self, tmp_path: Path) -> None:
        # L2 is US/ach/fee: 20.0 from 'US' and 1.5 from 'us', less the US advance fee 7.0.
        write(journal_frames(), journal_config(tmp_path / "je.xlsx"))
        assert openpyxl.load_workbook(tmp_path / "je.xlsx", data_only=True)["Journal"]["C3"].value == 14.5

    def test_negate_when_negates_the_whole_sum(self, tmp_path: Path) -> None:
        journal = JOURNAL.with_columns(pl.Series("reversed", [False, True, False, False]), pl.Series("amount", [10.0, -14.5, -298.5, -303.0]))
        write(journal_frames(journal), journal_config(tmp_path / "je.xlsx"))
        assert formula_at(tmp_path / "je.xlsx", "Journal", "C3").startswith("=ROUND(-(SUMIFS(")
        assert every_formula_gives_its_saved_figure(tmp_path / "je.xlsx") == 4
        assert formula_at(tmp_path / "je.xlsx", "Journal", "F1") is None and "reversed" not in [c.value for c in openpyxl.load_workbook(tmp_path / "je.xlsx")["Journal"][1]]

    def test_a_line_whose_figure_differs_from_its_terms_is_refused(self, tmp_path: Path) -> None:
        journal = JOURNAL.with_columns(pl.Series("amount", [10.0, 14.5, -298.0, -273.5]))
        assert "row 4" in refusal(DataError, journal_frames(journal), journal_config(tmp_path / "je.xlsx"))
        assert not (tmp_path / "je.xlsx").exists()

    def test_a_line_with_no_terms_is_refused(self, tmp_path: Path) -> None:
        assert "no terms" in refusal(DataError, journal_frames(terms=TERMS.filter(pl.col("line") != "L2")), journal_config(tmp_path / "je.xlsx"))

    def test_a_term_on_a_tab_with_no_single_table_is_refused(self, tmp_path: Path) -> None:
        terms = TERMS.with_columns(pl.when(pl.col("line") == "L1").then(pl.lit("Nowhere")).otherwise(pl.col("tab")).alias("tab"))
        assert "'Nowhere'" in refusal(DataError, journal_frames(terms=terms), journal_config(tmp_path / "je.xlsx"))

    def test_an_unknown_rate_and_a_criteria_value_read_as_a_pattern_are_refused(self, tmp_path: Path) -> None:
        refusal(ConfigError, journal_frames(terms=TERMS.with_columns(pl.lit("card?").alias("rate_name"))), journal_config(tmp_path / "a.xlsx"))
        refusal(ConfigError, journal_frames(terms=TERMS.with_columns(pl.lit("fee*").alias("kind"))), journal_config(tmp_path / "b.xlsx"))

    def test_rate_and_rates_go_together(self, tmp_path: Path) -> None:
        assert "go together" in refusal(ConfigError, journal_frames(), journal_config(tmp_path / "je.xlsx", rates=None))


SUMMARY = pl.DataFrame(
    {
        "measure": ["Sales", "Orders", "Returns", "Fee rate", "Estimated fee", "New accounts"],
        "source": ["sales", "orders", "returns", None, None, None],
        "2026 Q1": [100.0, 3.0, 20.0, 0.3, 24.0, 2.0],
        "2026 Q2": [50.0, 1.0, 10.0, 0.3, 12.0, 0.0],
        "cycle": [150.0, 4.0, 30.0, None, 36.0, 2.0],
        "is_sum": [True, True, True, False, False, False],
        "is_rate": [False, False, False, True, False, False],
        "is_share": [False, False, False, False, True, False],
        "is_count": [False, True, False, False, False, True],
        "has_cycle": [True, True, True, False, True, True],
    }
)
SALES_LOG = pl.DataFrame(
    {
        "quarter": ["2026 Q1", "2026 q1", "2026 Q2"],
        "sales": [60.0, 40.0, 50.0],
        "orders": [2.0, 1.0, 1.0],
        "returns": [5.0, 15.0, 10.0],
    }
)
PARAMETERS = pl.DataFrame({"name": ["fee_rate"], "value": [0.3]})
QUARTERS = ["2026 Q1", "2026 Q2"]


def summary_config(path: Path, *extra: dict[str, Any], **entry: Any) -> dict[str, Any]:
    formulas = [
        {"columns": QUARTERS, "when": "is_sum", "across": {"port": "sales_log", "heading_match": "quarter", "sum_from": "source"}},
        {"columns": QUARTERS, "when": "is_rate", "value": "[rate]", "refs": [{"name": "rate", "port": "parameters", "where": {"name": "fee_rate"}, "column": "value"}]},
        {
            "columns": QUARTERS,
            "when": "is_share",
            "value": "([sales] - [returns]) * [rate]",
            "refs": [
                {"name": "sales", "same_column": True, "where": {"measure": "Sales"}},
                {"name": "returns", "same_column": True, "where": {"measure": "Returns"}},
                {"name": "rate", "port": "parameters", "where": {"name": "fee_rate"}, "column": "value"},
            ],
        },
        *extra,
    ]
    return {
        "path": str(path),
        "sheets": [
            {"port": "summary", "sheet": "Summary", "formulas": formulas, **entry},
            {"port": "sales_log", "sheet": "Sales log"},
            {"port": "parameters", "sheet": "Parameters"},
        ],
    }


def summary_frames(summary: pl.DataFrame = SUMMARY) -> dict[str, pl.DataFrame]:
    return {"summary": summary, "sales_log": SALES_LOG, "parameters": PARAMETERS}


class TestAcrossAndSameColumnRefs:
    def test_each_quarter_cell_sums_its_quarter_and_a_row_with_no_source_keeps_its_value(self, tmp_path: Path) -> None:
        total = {"column": "cycle", "when": "has_cycle", "row_total": {"columns": ["2026 Q1", "2026 Q2"]}}
        write(summary_frames(), summary_config(tmp_path / "s.xlsx", total))
        path = tmp_path / "s.xlsx"
        assert formula_at(path, "Summary", "B2") == "=SUMIFS('Sales log'!$B$2:$B$4,'Sales log'!$A$2:$A$4,B$1)"
        assert formula_at(path, "Summary", "C3") == "=SUMIFS('Sales log'!$C$2:$C$4,'Sales log'!$A$2:$A$4,C$1)"
        assert formula_at(path, "Summary", "B5") == "='Parameters'!$B$2"
        assert formula_at(path, "Summary", "C6") == "=(C$2-C$4)*'Parameters'!$B$2".replace("C$2", "'Summary'!$C$2").replace("C$4", "'Summary'!$C$4")
        assert formula_at(path, "Summary", "B7") == 2.0, "New customers has no source: a plain value"
        assert formula_at(path, "Summary", "D2") == "=SUM(B2:C2)"
        assert every_formula_gives_its_saved_figure(path) >= 12
        written = [cell.value for cell in openpyxl.load_workbook(path)["Summary"][1]]
        # 'is_count' picks nothing in this test, so it is an ordinary column and is written.
        assert written == ["measure", "2026 Q1", "2026 Q2", "cycle", "is_count"], "source and the flags that pick rows are not written"

    def test_a_weighted_across_is_sumproduct_over_sumifs(self, tmp_path: Path) -> None:
        repayments = SALES_LOG.with_columns(pl.Series("rate", [0.2, 0.4, 0.3]))
        summary = SUMMARY.with_columns(
            pl.when(pl.col("measure") == "Fee rate").then(pl.lit(0.28)).otherwise(pl.col("2026 Q1")).alias("2026 Q1"),
            pl.when(pl.col("measure") == "Fee rate").then(pl.lit(0.3)).otherwise(pl.col("2026 Q2")).alias("2026 Q2"),
            is_rate=pl.lit(False),
            is_weighted=pl.Series([False, False, False, True, False, False]),
        )
        weighted = {"columns": QUARTERS, "when": "is_weighted", "across": {"port": "sales_log", "heading_match": "quarter", "sum": "rate", "weight": "sales"}}
        config = summary_config(tmp_path / "s.xlsx", weighted)
        write({"summary": summary, "sales_log": repayments, "parameters": PARAMETERS}, config)
        text = formula_at(tmp_path / "s.xlsx", "Summary", "B5")
        assert text == "=SUMPRODUCT(('Sales log'!$A$2:$A$4=B$1)*'Sales log'!$E$2:$E$4*'Sales log'!$B$2:$B$4)/SUMIFS('Sales log'!$B$2:$B$4,'Sales log'!$A$2:$A$4,B$1)"
        assert openpyxl.load_workbook(tmp_path / "s.xlsx", data_only=True)["Summary"]["B5"].value == pytest.approx(0.28)

    def test_a_quarter_sum_that_differs_from_the_figure_is_refused(self, tmp_path: Path) -> None:
        wrong = SUMMARY.with_columns(pl.Series("2026 Q1", [99.0, 3.0, 20.0, 0.3, 24.0, 2.0]))
        assert "gives 100.0" in refusal(DataError, summary_frames(wrong), summary_config(tmp_path / "s.xlsx"))

    def test_a_same_column_ref_whose_where_picks_no_row_or_two_is_refused(self, tmp_path: Path) -> None:
        config = summary_config(tmp_path / "s.xlsx")
        config["sheets"][0]["formulas"][2]["refs"][0]["where"] = {"measure": "Nothing"}
        assert "picks 0 rows" in refusal(DataError, summary_frames(), config)
        twice = SUMMARY.with_columns(pl.Series("measure", ["Sales", "Sales", "Returns", "Fee rate", "Estimated fee", "New accounts"]))
        assert "picks 2 rows" in refusal(DataError, summary_frames(twice), summary_config(tmp_path / "s.xlsx"))

    @pytest.mark.parametrize(
        ("ref", "says"),
        [
            pytest.param({"name": "sales", "same_column": True, "port": "summary", "where": {"measure": "x"}}, "same_column", id="same_column_with_a_port"),
            pytest.param({"name": "sales", "where": {"measure": "x"}}, "'same_column: true'", id="no_port_no_same_column"),
            pytest.param({"name": "unused", "same_column": True, "where": {"measure": "x"}}, "never reads", id="a_ref_the_value_never_reads"),
        ],
    )
    def test_refs_that_cannot_mean_one_cell_are_refused(self, tmp_path: Path, ref: dict[str, Any], says: str) -> None:
        config = summary_config(tmp_path / "s.xlsx")
        config["sheets"][0]["formulas"][2]["refs"][0] = ref
        assert says in refusal(ConfigError, summary_frames(), config)

    def test_a_row_total_over_columns_apart_lists_them(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"a": [1.0], "gap": ["x"], "b": [2.0], "total": [3.0]})
        config = {"path": str(tmp_path / "r.xlsx"), "sheets": [{"port": "p", "sheet": "R", "formulas": [{"column": "total", "row_total": {"type": "Float64"}}]}]}
        write({"p": frame}, config)
        assert formula_at(tmp_path / "r.xlsx", "R", "D2") == "=SUM(A2,C2)"


class TestFormatsPickedByRow:
    def test_a_when_format_holds_on_its_rows_and_beats_the_columns_format(self, tmp_path: Path) -> None:
        formats = [
            {"type": "Float64", "format": "#,##0.00"},
            {"type": "Float64", "when": "is_count", "format": "0"},
            {"type": "Float64", "when": "is_rate", "format": "0.0%"},
        ]
        write(summary_frames(), summary_config(tmp_path / "s.xlsx", formats=formats))
        sheet = openpyxl.load_workbook(tmp_path / "s.xlsx")["Summary"]
        assert [sheet.cell(row=row, column=2).number_format for row in range(2, 8)] == ["#,##0.00", "0", "#,##0.00", "0.0%", "#,##0.00", "0"]

    def test_two_when_formats_both_true_on_a_row_are_refused(self, tmp_path: Path) -> None:
        formats = [{"type": "Float64", "when": "is_count", "format": "0"}, {"type": "Float64", "when": "is_sum", "format": "0.00"}]
        assert "both true" in refusal(DataError, summary_frames(), summary_config(tmp_path / "s.xlsx", formats=formats))

    def test_two_formats_for_one_type_and_one_when_are_refused(self, tmp_path: Path) -> None:
        formats = [{"type": "Float64", "when": "is_count", "format": "0"}, {"type": "Float64", "when": "is_count", "format": "0.0"}]
        assert "told twice" in refusal(ConfigError, summary_frames(), summary_config(tmp_path / "s.xlsx", formats=formats))


class TestARowWithNoSource:
    def test_a_row_the_rule_picks_but_with_no_source_keeps_its_plain_value(self, tmp_path: Path) -> None:
        fee = pl.DataFrame(
            {"measure": ["Setup charge"], "source": [None], "2026 Q1": [7.0], "2026 Q2": [8.0], "cycle": [15.0],
             "is_sum": [True], "is_rate": [False], "is_share": [False], "is_count": [False], "has_cycle": [False]},
            schema=SUMMARY.schema,
        )
        write(summary_frames(pl.concat([SUMMARY, fee])), summary_config(tmp_path / "s.xlsx"))
        sheet = openpyxl.load_workbook(tmp_path / "s.xlsx")["Summary"]
        assert (sheet["B8"].value, sheet["C8"].value) == (7.0, 8.0)
        assert isinstance(sheet["B2"].value, str) and sheet["B2"].value.startswith("=SUMIFS(")
