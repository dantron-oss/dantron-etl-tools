"""write_excel: no formula reads a table whose tab has 'overflow'.

With 'overflow', a streamed tab's rows may run on to new tabs, so no one range holds them. A formula
over such a table would add up the first tab's rows only, while its saved figure covers them all.

The rules pinned here, each with its mirror:

- A 'terms' row whose tab, the value in the terms' 'tab' column, is a tab with 'overflow' is refused
  before any file is written, naming the formula's column, the tab, the terms port and its column.
  It is refused whether the rows run on or not, and with the tab named in other capitals. Mirrors: a
  term naming another tab of the same workbook is written, its figure the flow's; a terms column
  whose name is the overflowing tab's, holding another tab, is not refused; no terms row at all is
  not refused.
- Every other kind that names a table by its port is refused at load when that table's tab has
  'overflow': sum_from, average_from, count_from, lookup, count, sum_of, across, a ref, row_total with 'port',
  the rates of 'terms', and a rule in a block. Each loads once 'overflow' is taken out.
- A formula on the overflowing tab itself, of a kind streaming allows ('value'), is not refused.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.config import apply_defaults, validate_against_template
from dantron_etl.tools import write_excel as write_excel_module
from dantron_etl.tools.write_excel import WriteExcel

OVERFLOW = {"sheet": "Ledger *"}


@pytest.fixture(autouse=True)
def five_rows_a_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(write_excel_module, "MAX_DATA_ROWS", 5)


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def at_load(config: dict[str, Any]) -> None:
    tool = WriteExcel()
    validate_against_template(tool.config_template(), config)
    tool.validate_config(apply_defaults(tool.config_template(), config))


def ledger(rows: int = 7) -> pl.DataFrame:
    partners = [f"Partner {chr(ord('A') + index % 3)}" for index in range(rows)]
    return pl.DataFrame({"partner": partners, "amount": [1234.56, 100.0, 40.0, 7.5, 12.25, 300.0, 500.0][:rows]})


def other() -> pl.DataFrame:
    return pl.DataFrame({"partner": ["Partner A", "Partner B"], "amount": [10.0, 20.0]})


def summary(total: float) -> pl.DataFrame:
    return pl.DataFrame({"key": ["all"], "amount": [total]})


def terms_sheets(tab_column: str = "tab") -> list[dict[str, Any]]:
    return [
        {"port": "summary", "sheet": "Summary", "formulas": [{"column": "amount", "terms": {"port": "terms", "match": "key", "tab": tab_column, "sum": "sum"}}]},
        {"port": "ledger", "sheet": "Ledger", "streaming": True, "overflow": OVERFLOW},
        {"port": "other", "sheet": "Other"},
    ]


class TestTermsNamingATabThatOverflows:
    @pytest.mark.parametrize(("rows", "named"), [(7, "Ledger"), (3, "Ledger"), (7, "LEDGER")], ids=["rows_run_on", "rows_fit", "other_capitals"])
    def test_a_term_naming_the_tab_is_refused_before_any_file(self, tmp_path: Path, rows: int, named: str) -> None:
        frame = ledger(rows)
        terms = pl.DataFrame({"key": ["all", "all"], "tab": ["Other", named], "sum": ["amount", "amount"]})
        path = tmp_path / "pack.xlsx"
        total = float(frame["amount"].sum()) + 30.0
        with pytest.raises(DataError) as caught:
            write({"summary": summary(total), "terms": terms, "ledger": frame, "other": other()}, {"path": str(path), "sheets": terms_sheets()})
        message = str(caught.value)
        assert "'terms' in the formula for column 'amount' on tab 'Summary'" in message
        assert "whose port 'terms' names tab 'Ledger' in column 'tab'; that tab has 'overflow'" in message and "1 of 2 row(s) offend" in message
        assert caught.value.offending_rows == 1 and [row["tab"] for row in caught.value.examples] == [named]
        assert not path.exists()

    def test_a_term_naming_another_tab_is_written_with_the_flows_figure(self, tmp_path: Path) -> None:
        terms = pl.DataFrame({"key": ["all"], "tab": ["Other"], "sum": ["amount"]})
        path = tmp_path / "pack.xlsx"
        write({"summary": summary(30.0), "terms": terms, "ledger": ledger(), "other": other()}, {"path": str(path), "sheets": terms_sheets()})
        assert openpyxl.load_workbook(path)["Summary"]["B2"].value == "=SUM('Other'!$B$2:$B$3)"
        assert openpyxl.load_workbook(path, data_only=True)["Summary"]["B2"].value == 30.0

    def test_a_terms_column_named_like_the_tab_is_not_refused_for_its_name(self, tmp_path: Path) -> None:
        terms = pl.DataFrame({"key": ["all"], "Ledger": ["Other"], "sum": ["amount"]})
        path = tmp_path / "pack.xlsx"
        at_load({"path": str(path), "sheets": terms_sheets("Ledger")})
        write({"summary": summary(30.0), "terms": terms, "ledger": ledger(), "other": other()}, {"path": str(path), "sheets": terms_sheets("Ledger")})
        assert openpyxl.load_workbook(path, data_only=True)["Summary"]["B2"].value == 30.0

    def test_no_terms_rows_at_all_is_not_refused_for_overflow(self, tmp_path: Path) -> None:
        terms = pl.DataFrame({"key": [], "tab": [], "sum": []}, schema={"key": pl.String, "tab": pl.String, "sum": pl.String})
        # The summary row then has no terms, which is refused for that reason, not for 'overflow'.
        with pytest.raises(DataError, match="no terms in port 'terms'"):
            write({"summary": summary(0.0), "terms": terms, "ledger": ledger(), "other": other()}, {"path": str(tmp_path / "pack.xlsx"), "sheets": terms_sheets()})


#: Each formula rule naming the table on 'Ledger' (port 'p'), from the tab 'Summary'.
_NAMING_THE_TABLE: list[Any] = [
    pytest.param({"column": "amount", "sum_from": {"port": "p", "column": "amount", "match": ["partner"]}}, "'sum_from'", id="sum_from"),
    pytest.param({"column": "amount", "average_from": {"port": "p", "column": "amount", "match": ["partner"]}}, "'average_from'", id="average_from"),
    pytest.param({"column": "amount", "lookup": {"port": "p", "match": "partner", "column": "amount"}}, "'lookup'", id="lookup"),
    pytest.param({"column": "amount", "count": {"port": "p"}}, "'count'", id="count"),
    pytest.param({"column": "amount", "count_from": {"port": "p", "match": ["partner"]}}, "'count_from'", id="count_from"),
    pytest.param({"column": "amount", "sum_of": {"port": "p", "column": "amount"}}, "'sum_of'", id="sum_of"),
    pytest.param({"column_type": "Float64", "across": {"port": "p", "heading_match": "partner", "sum": "amount"}}, "'across'", id="across"),
    pytest.param(
        {"column": "amount", "value": "[first]", "refs": [{"name": "first", "port": "p", "where": {"partner": "Partner A"}, "column": "amount"}]},
        "'refs'",
        id="a_ref",
    ),
    pytest.param({"column": "amount", "row_total": {"port": "p", "where": {"partner": "Partner A"}, "columns": ["amount"]}}, "'row_total'", id="row_total_with_port"),
    pytest.param(
        {"column": "amount", "terms": {"port": "t", "match": "partner", "tab": "tab", "sum": "sum", "rate": "rate", "rates": {"port": "p", "name": "partner", "value": "amount"}}},
        "'terms'",
        id="the_rates_of_terms",
    ),
]


class TestOtherKindsNamingATableThatOverflows:
    def config(self, tmp_path: Path, rule: dict[str, Any], **ledger_entry: Any) -> dict[str, Any]:
        return {
            "path": str(tmp_path / "pack.xlsx"),
            "sheets": [
                {"port": "s", "sheet": "Summary", "formulas": [rule]},
                {"port": "p", "sheet": "Ledger", "streaming": True, **ledger_entry},
            ],
        }

    @pytest.mark.parametrize(("rule", "kind"), _NAMING_THE_TABLE)
    def test_refused_at_load_and_loaded_without_overflow(self, tmp_path: Path, rule: dict[str, Any], kind: str) -> None:
        with pytest.raises(ConfigError) as caught:
            at_load(self.config(tmp_path, rule, overflow=OVERFLOW))
        assert f"{kind} on tab 'Summary' naming port 'p', whose tab 'Ledger' has 'overflow'" in str(caught.value)
        at_load(self.config(tmp_path, rule))

    def test_a_rule_in_a_block_is_refused_and_loaded_without_overflow(self, tmp_path: Path) -> None:
        block = {"port": "b", "gap_after_previous": 1, "formulas": [{"column": "amount", "sum_of": {"port": "p", "column": "amount"}}]}
        config = self.config(tmp_path, {"column": "amount", "value": "[amount]"}, overflow=OVERFLOW)
        config["sheets"][0]["blocks"] = [block]
        with pytest.raises(ConfigError, match="'sum_of' on tab 'Summary' naming port 'p', whose tab 'Ledger' has 'overflow'"):
            at_load(config)
        del config["sheets"][1]["overflow"]
        at_load(config)

    def test_a_value_formula_on_the_overflowing_tab_itself_is_not_refused(self, tmp_path: Path) -> None:
        frame = ledger().with_columns((pl.col("amount") * 2).alias("double"))
        config = self.config(tmp_path, {"column": "amount", "value": "[amount]"}, overflow=OVERFLOW, formulas=[{"column": "double", "value": "[amount] * 2"}])
        config["sheets"] = config["sheets"][1:]
        at_load(config)
        write({"p": frame}, config)
        book = openpyxl.load_workbook(tmp_path / "pack.xlsx")
        assert book.sheetnames == ["Ledger", "Ledger 2"]
        assert book["Ledger 2"]["C2"].value == "=B2*2"
