"""write_excel formulas: an 'across' grid keyed on the row as well as the column heading, and a fixed
'where' criterion on 'sum_from', 'average_from' and 'count_from'.

Each formula written is worked out again from the cells it points at in the saved file, by the small
spreadsheet in test_write_excel_formula_additions.py (SUMIFS, COUNTIFS, AVERAGEIFS and SUMPRODUCT,
reading * ? ~ and a leading < > = as a spreadsheet does, and TRUE and FALSE), and must give the figure
saved in its cell.

The rules pinned here, each with its mirror:

- 'across' with 'match' (or 'match_this' and 'match_other') adds one criterion per key: the row's own
  cell, column fixed and row free ($A5), beside the heading's (B$1). One key and two keys; a row and
  heading nothing matches gives 0; text matches ignoring capitals; a key with * ? ~ or a leading
  < > = is escaped as 'sum_from' escapes it, and a plain key column is the cell alone. With 'weight'
  the SUMPRODUCT compares each key with = (no pattern) and the SUMIFS under it takes the same keys;
  'zero_weight: blank' blanks a cell whose row's weights add up to 0. With 'sum_from' each row adds
  up its own column. The flow's figure is checked with the keys: a figure right only without them is
  refused. An empty key is refused. Keys of different types, or missing on either table, are refused
  with no rows as with many. Two forms, half a pair and pairs of different lengths are refused.
  Without 'match' the formulas are as before, character for character.
- 'where' on 'sum_from', 'average_from' and 'count_from' adds one fixed criterion per entry: text in
  quotes, a whole number as it is, true/false as TRUE or FALSE. With 'match' or alone; alone it is one
  figure, as on a total row 'when' picks. Text matches ignoring capitals; * ? ~ are escaped with ~, a
  leading < > = gets "=" in front, and " is doubled. A wrong figure is refused. An empty 'where', a
  float, a value that is not text, a whole number or true/false, empty text, and text longer than 255
  characters as written are refused at load; 255 is written. A 'where' column the other table does
  not write, or whose type does not fit the value, is refused with no rows as with many. Neither
  'match' nor 'where' is still refused. A 'where' column 'drop_empty_columns' leaves out of one
  workbook is refused, naming it, and so is an 'across' key column.
"""

from pathlib import Path
from typing import Any

import polars as pl
import pytest
from test_write_excel_formula_additions import ESCAPED, every_formula_gives_its_saved_figure, formula_at, saved_at

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def row_of(path: Path, sheet: str, row: int, letters: str) -> list[Any]:
    return [formula_at(path, sheet, f"{letter}{row}") for letter in letters]


def saved_row(path: Path, sheet: str, row: int, letters: str) -> list[Any]:
    return [saved_at(path, sheet, f"{letter}{row}") for letter in letters]


# ---------------------------------------------------------------------------
# 'across' keyed on the row: a grid of SUMIFS
# ---------------------------------------------------------------------------

# On tab 'Data': partner A, region B, month C, amount D, fee E, units F, rows 2 to 7.
LINES = pl.DataFrame(
    {
        "partner": ["Partner A", "PARTNER A", "Partner B", "Partner A", "Partner B", "Partner D"],
        "region": ["North", "South", "North", "North", "South", "North"],
        "month": ["2026-01", "2026-01", "2026-01", "2026-02", "2026-02", "2026-02"],
        "amount": [1234.56, 100.0, 40.0, 10.0, 7.5, 3.0],
        "fee": [12.0, 1.0, 0.4, 0.1, 0.075, 0.03],
        "units": [2.0, 1.0, 4.0, 0.0, 3.0, 1.0],
    }
)
MONTHS = ["2026-01", "2026-02", "2026-03"]
#: Each partner's amount per month: Partner A in two capitals, Partner C never, 2026-03 never.
GRID = pl.DataFrame(
    {"partner": ["Partner A", "Partner B", "Partner C"], "2026-01": [1334.56, 40.0, 0.0], "2026-02": [10.0, 7.5, 0.0], "2026-03": [0.0, 0.0, 0.0]}
)
SUMMED = "'Data'!$D$2:$D$7"
MONTH_RANGE = "'Data'!$C$2:$C$7"
PARTNER_RANGE = "'Data'!$A$2:$A$7"


def grid_config(path: Path, entry: dict[str, Any] | None = None, columns: list[str] | None = None, **across: Any) -> dict[str, Any]:
    setting = {"port": "lines", "heading_match": "month", "sum": "amount", "match": ["partner"], **across}
    setting = {name: value for name, value in setting.items() if value is not None}
    rule = {"columns": columns or MONTHS, "across": setting}
    return {
        "path": str(path),
        "sheets": [{"port": "grid", "sheet": "Grid", "formulas": [rule], **(entry or {})}, {"port": "lines", "sheet": "Data", "allow_empty": bool((entry or {}).get("allow_empty"))}],
    }


class TestAcrossKeyedOnTheRow:
    def test_one_key_adds_up_each_rows_own_rows_under_each_heading(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        write({"grid": GRID, "lines": LINES}, grid_config(path))
        assert formula_at(path, "Grid", "B2") == f"=SUMIFS({SUMMED},{MONTH_RANGE},B$1,{PARTNER_RANGE},$A2)"
        assert formula_at(path, "Grid", "D3") == f"=SUMIFS({SUMMED},{MONTH_RANGE},D$1,{PARTNER_RANGE},$A3)"
        assert saved_row(path, "Grid", 2, "BCD") == [pytest.approx(1334.56), 10, 0], "PARTNER A counts, as a spreadsheet counts it"
        assert saved_row(path, "Grid", 4, "BCD") == [0, 0, 0], "a row nothing matches gives 0"
        assert every_formula_gives_its_saved_figure(path) == 9

    def test_two_keys_are_two_criteria_and_all_must_match(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        grid = pl.DataFrame(
            {"partner": ["Partner A", "partner a", "Partner B"], "region": ["North", "South", "South"], "2026-01": [1234.56, 100.0, 0.0], "2026-02": [10.0, 0.0, 7.5]}
        )
        write({"grid": grid, "lines": LINES}, grid_config(path, columns=MONTHS[:2], match=["partner", "region"]))
        assert formula_at(path, "Grid", "C2") == f"=SUMIFS({SUMMED},{MONTH_RANGE},C$1,{PARTNER_RANGE},$A2,'Data'!$B$2:$B$7,$B2)"
        assert every_formula_gives_its_saved_figure(path) == 6

    def test_match_this_and_match_other_pair_columns_of_different_names(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        write({"grid": GRID.rename({"partner": "name"}), "lines": LINES}, grid_config(path, match=None, match_this=["name"], match_other=["partner"]))
        assert formula_at(path, "Grid", "B2") == f"=SUMIFS({SUMMED},{MONTH_RANGE},B$1,{PARTNER_RANGE},$A2)"
        assert every_formula_gives_its_saved_figure(path) == 9

    def test_without_match_the_formulas_are_as_before_character_for_character(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        totals = pl.DataFrame({"measure": ["All partners"], "2026-01": [1374.56], "2026-02": [20.5], "2026-03": [0.0]})
        write({"grid": totals, "lines": LINES}, grid_config(path, match=None))
        assert row_of(path, "Grid", 2, "BCD") == [f"=SUMIFS({SUMMED},{MONTH_RANGE},{letter}$1)" for letter in "BCD"]
        assert every_formula_gives_its_saved_figure(path) == 3

    def test_a_figure_right_only_without_the_keys_is_refused(self, tmp_path: Path) -> None:
        all_partners = GRID.with_columns(pl.Series("2026-01", [1374.56, 40.0, 0.0]))
        message = refusal(DataError, {"grid": all_partners, "lines": LINES}, grid_config(tmp_path / "g.xlsx"))
        assert f"=SUMIFS({SUMMED},{MONTH_RANGE},B$1,{PARTNER_RANGE},$A2)" in message and "gives 1334.56 where the flow's figure is 1374.56" in message
        assert not (tmp_path / "g.xlsx").exists()

    def test_a_figure_that_misses_the_other_capitals_is_refused(self, tmp_path: Path) -> None:
        exact_case_only = GRID.with_columns(pl.Series("2026-01", [1234.56, 40.0, 0.0]))
        assert "gives 1334.56" in refusal(DataError, {"grid": exact_case_only, "lines": LINES}, grid_config(tmp_path / "g.xlsx"))

    def test_sum_from_names_each_rows_own_column_and_the_keys_still_apply(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        grid = pl.DataFrame(
            {"partner": ["Partner A", "Partner B", "Partner A"], "source": ["amount", "fee", None], "2026-01": [1334.56, 0.4, 99.0], "2026-02": [10.0, 0.075, 98.0]}
        )
        write({"grid": grid, "lines": LINES}, grid_config(path, columns=MONTHS[:2], sum=None, sum_from="source"))
        assert formula_at(path, "Grid", "B2") == f"=SUMIFS({SUMMED},{MONTH_RANGE},B$1,{PARTNER_RANGE},$A2)"
        assert formula_at(path, "Grid", "B3") == f"=SUMIFS('Data'!$E$2:$E$7,{MONTH_RANGE},B$1,{PARTNER_RANGE},$A3)"
        assert row_of(path, "Grid", 4, "BC") == [99, 98], "a row with no source keeps its plain value"
        assert every_formula_gives_its_saved_figure(path) == 4

    def test_keys_a_spreadsheet_would_read_as_a_pattern_match_only_themselves(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        lines = pl.DataFrame(
            {"partner": ["E*", "E1", "=x", "x", "a?b", "acb", "plain", "PLAIN"], "month": ["2026-01"] * 8, "amount": [1.0, 100.0, 2.0, 100.0, 4.0, 100.0, 8.0, 16.0]}
        )
        grid = pl.DataFrame({"partner": ["E*", "=x", "a?b", "plain"], "2026-01": [1.0, 2.0, 4.0, 24.0]})
        write({"grid": grid, "lines": lines}, grid_config(path, columns=["2026-01"]))
        assert formula_at(path, "Grid", "B2") == "=SUMIFS('Data'!$C$2:$C$9,'Data'!$B$2:$B$9,B$1,'Data'!$A$2:$A$9," + ESCAPED.format("$A2") + ")"
        assert every_formula_gives_its_saved_figure(path) == 4

    def test_a_plain_key_column_is_the_cell_alone(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        write({"grid": GRID, "lines": LINES}, grid_config(path))
        assert "SUBSTITUTE" not in formula_at(path, "Grid", "B2")

    def test_whole_number_keys_match(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        lines = pl.DataFrame({"account": [4000, 1000, 4000], "month": ["2026-01", "2026-01", "2026-02"], "amount": [1234.56, 99.0, 7.5]})
        grid = pl.DataFrame({"account": [4000, 1000, 2000], "2026-01": [1234.56, 99.0, 0.0], "2026-02": [7.5, 0.0, 0.0]})
        write({"grid": grid, "lines": lines}, grid_config(path, columns=MONTHS[:2], match=["account"]))
        assert formula_at(path, "Grid", "B2") == "=SUMIFS('Data'!$C$2:$C$4,'Data'!$B$2:$B$4,B$1,'Data'!$A$2:$A$4,$A2)"
        assert every_formula_gives_its_saved_figure(path) == 6

    @pytest.mark.parametrize("lines_rows", [6, 0], ids=["other_table_with_rows", "other_table_empty"])
    def test_an_empty_key_is_refused(self, tmp_path: Path, lines_rows: int) -> None:
        grid = GRID.with_columns(pl.Series("partner", ["Partner A", None, "Partner C"]))
        message = refusal(DataError, {"grid": grid, "lines": LINES.head(lines_rows)}, grid_config(tmp_path / "g.xlsx", {"allow_empty": True}))
        assert "an empty key" in message and "'across'" in message

    @pytest.mark.parametrize("height", [0, 3], ids=["no_rows", "rows"])
    @pytest.mark.parametrize(
        ("grid", "lines", "words"),
        [
            pytest.param(GRID, LINES.with_columns(pl.Series("partner", [1, 1, 2, 1, 2, 4])), "which hold String here and Int64", id="types_differ"),
            pytest.param(GRID.with_columns(pl.Series("partner", [1, 2, 3])), LINES, "which hold Int64 here and String", id="types_differ_the_other_way"),
            pytest.param(GRID.rename({"partner": "name"}), LINES, "matching on 'partner', which tab 'Grid' does not write", id="missing_here"),
            pytest.param(GRID, LINES.rename({"partner": "name"}), "matching on 'partner', which port 'lines' does not write", id="missing_there"),
        ],
    )
    def test_keys_that_cannot_match_are_refused_with_no_rows_as_with_many(
        self, tmp_path: Path, grid: pl.DataFrame, lines: pl.DataFrame, words: str, height: int
    ) -> None:
        message = refusal(ConfigError, {"grid": grid.head(height), "lines": lines}, grid_config(tmp_path / "g.xlsx", {"allow_empty": True}))
        assert words in message and "'across'" in message
        assert not (tmp_path / "g.xlsx").exists()

    @pytest.mark.parametrize(
        ("forms", "words"),
        [
            pytest.param({"match_this": ["partner"], "match_other": ["partner"]}, "never both forms", id="both_forms"),
            pytest.param({"match": None, "match_this": ["partner"]}, "never both forms", id="half_a_pair"),
            pytest.param({"match": None, "match_this": ["partner"], "match_other": ["partner", "region"]}, "different lengths", id="pairs_of_different_lengths"),
        ],
    )
    def test_match_forms_that_cannot_work_are_refused_at_load(self, tmp_path: Path, forms: dict[str, Any], words: str) -> None:
        assert words in refusal(ConfigError, {"grid": GRID, "lines": LINES}, grid_config(tmp_path / "g.xlsx", **forms))

    def test_a_key_column_left_out_of_one_workbook_is_refused_naming_it(self, tmp_path: Path) -> None:
        lines = pl.DataFrame({"book": ["X", "Y"], "code": ["c1", None], "month": ["2026-01", "2026-01"], "amount": [1.0, 2.0]})
        grid = pl.DataFrame({"book": ["X", "Y"], "code": ["c1", "c2"], "2026-01": [1.0, 0.0]})
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "book",
            "sheets": [
                {"port": "grid", "sheet": "Grid", "formulas": [{"columns": ["2026-01"], "across": {"port": "lines", "heading_match": "month", "sum": "amount", "match": ["code"]}}]},
                {"port": "lines", "sheet": "Data", "drop_empty_columns": [{"column": "code"}]},
            ],
        }
        message = refusal(DataError, {"grid": grid, "lines": lines}, config)
        assert "column 'code' of port 'lines'" in message and "'Y.xlsx'" in message
        assert list(tmp_path.iterdir()) == []


#: Each partner's fee weighted by units, per month. Partner A's 2026-02 units add up to 0; Partner C has none.
WEIGHTED = pl.DataFrame(
    {"partner": ["Partner A", "Partner B", "Partner C"], "2026-01": [25.0 / 3, 0.4, None], "2026-02": [None, 0.075, None]},
    schema={"partner": pl.String, "2026-01": pl.Float64, "2026-02": pl.Float64},
)


def weighted_text(letter: str, row: int) -> str:
    keyed = f"{PARTNER_RANGE},$A{row}"
    return (
        f"SUMPRODUCT(({MONTH_RANGE}={letter}$1)*({PARTNER_RANGE}=$A{row})*'Data'!$E$2:$E$7*'Data'!$F$2:$F$7)"
        f"/SUMIFS('Data'!$F$2:$F$7,{MONTH_RANGE},{letter}$1,{keyed})"
    )


class TestWeightedAcrossKeyedOnTheRow:
    def test_the_sumproduct_and_the_sumifs_under_it_both_take_the_keys(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        write({"grid": WEIGHTED, "lines": LINES}, grid_config(path, columns=MONTHS[:2], sum="fee", weight="units", zero_weight="blank"))
        assert formula_at(path, "Grid", "B2") == "=" + weighted_text("B", 2)
        assert formula_at(path, "Grid", "C3") == "=" + weighted_text("C", 3)
        assert saved_at(path, "Grid", "B2") == pytest.approx(25.0 / 3)
        assert every_formula_gives_its_saved_figure(path) == 6

    def test_a_rows_weights_adding_up_to_0_blank_its_cell(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        write({"grid": WEIGHTED, "lines": LINES}, grid_config(path, columns=MONTHS[:2], sum="fee", weight="units", zero_weight="blank"))
        total = f"SUMIFS('Data'!$F$2:$F$7,{MONTH_RANGE},C$1,{PARTNER_RANGE},$A2)"
        assert formula_at(path, "Grid", "C2") == f'=IF({total}=0,"",{weighted_text("C", 2)})'
        assert saved_at(path, "Grid", "C2") in (None, "")
        assert formula_at(path, "Grid", "B4").startswith("=IF("), "a row nothing matches has no weights"

    def test_without_blank_a_rows_weights_adding_up_to_0_are_refused(self, tmp_path: Path) -> None:
        message = refusal(DataError, {"grid": WEIGHTED, "lines": LINES}, grid_config(tmp_path / "g.xlsx", columns=MONTHS[:2], sum="fee", weight="units"))
        assert "add up to 0" in message

    def test_a_figure_where_a_rows_weights_add_up_to_0_is_refused(self, tmp_path: Path) -> None:
        figured = WEIGHTED.with_columns(pl.Series("2026-02", [0.1, 0.075, None]))
        message = refusal(DataError, {"grid": figured, "lines": LINES}, grid_config(tmp_path / "g.xlsx", columns=MONTHS[:2], sum="fee", weight="units", zero_weight="blank"))
        assert "add up to 0" in message and "row 2" in message

    def test_the_weighted_figure_of_every_partner_together_is_refused(self, tmp_path: Path) -> None:
        # Every partner's 2026-01 fee weighted together is (24 + 1 + 1.6) / 7 = 3.8.
        together = WEIGHTED.with_columns(pl.Series("2026-01", [3.8, 0.4, None]))
        message = refusal(DataError, {"grid": together, "lines": LINES}, grid_config(tmp_path / "g.xlsx", columns=MONTHS[:2], sum="fee", weight="units", zero_weight="blank"))
        assert "where the flow's figure is 3.8" in message

    def test_the_sumproduct_compares_a_key_as_itself_not_as_a_pattern(self, tmp_path: Path) -> None:
        path = tmp_path / "g.xlsx"
        lines = pl.DataFrame({"partner": ["E*", "E1", "=x", "x"], "month": ["2026-01"] * 4, "fee": [1.0, 100.0, 2.0, 100.0], "units": [1.0, 1.0, 1.0, 1.0]})
        grid = pl.DataFrame({"partner": ["E*", "=x"], "2026-01": [1.0, 2.0]})
        write({"grid": grid, "lines": lines}, grid_config(path, columns=["2026-01"], sum="fee", weight="units"))
        assert "('Data'!$A$2:$A$5=$A2)" in formula_at(path, "Grid", "B2")
        assert every_formula_gives_its_saved_figure(path) == 2


# ---------------------------------------------------------------------------
# 'where': a fixed criterion on 'sum_from', 'average_from' and 'count_from'
# ---------------------------------------------------------------------------

# On tab 'Ledger': partner A, region B, account C, settled D, amount E, rows 2 to 6.
LEDGER = pl.DataFrame(
    {
        "partner": ["Partner A", "PARTNER A", "Partner B", "Partner A", "Partner B"],
        "region": ["North", "South", "North", "North", "South"],
        "account": [4000, 4000, 1000, 1000, 4000],
        "settled": [True, False, True, None, True],
        "amount": [1234.56, 99.0, 40.0, 10.0, 7.5],
    }
)
AMOUNTS = "'Ledger'!$E$2:$E$6"


def ledger_config(path: Path, *rules: dict[str, Any], **entry: Any) -> dict[str, Any]:
    return {
        "path": str(path),
        "sheets": [{"port": "summary", "sheet": "Summary", "formulas": list(rules), **entry}, {"port": "ledger", "sheet": "Ledger", "allow_empty": bool(entry.get("allow_empty"))}],
    }


#: A detail row with a plain figure, then the total row a 'when' picks.
TOTALS = pl.DataFrame({"label": ["Partner A detail", "Partner A"], "amount": [5.0, 1343.56], "is_total": [False, True]})


def total_rule(where: dict[str, Any], kind: str = "sum_from") -> dict[str, Any]:
    source = {"port": "ledger", "where": where}
    if kind != "count_from":
        source["column"] = "amount"
    return {"column": "amount", "when": "is_total", kind: source}


class TestWhere:
    def test_where_with_match_adds_a_fixed_criterion_to_every_row(self, tmp_path: Path) -> None:
        path = tmp_path / "w.xlsx"
        summary = pl.DataFrame({"partner": ["Partner A", "Partner B", "Partner C"], "north": [1244.56, 40.0, 0.0]})
        rule = {"column": "north", "sum_from": {"port": "ledger", "column": "amount", "match": ["partner"], "where": {"region": "North"}}}
        write({"summary": summary, "ledger": LEDGER}, ledger_config(path, rule))
        assert formula_at(path, "Summary", "B2") == f"=SUMIFS({AMOUNTS},'Ledger'!$A$2:$A$6,A2,'Ledger'!$B$2:$B$6,\"North\")"
        assert every_formula_gives_its_saved_figure(path) == 3

    def test_where_alone_is_one_total_on_the_row_when_picks(self, tmp_path: Path) -> None:
        path = tmp_path / "w.xlsx"
        write({"summary": TOTALS, "ledger": LEDGER}, ledger_config(path, total_rule({"partner": "Partner A"})))
        assert formula_at(path, "Summary", "B3") == f"=SUMIFS({AMOUNTS},'Ledger'!$A$2:$A$6,\"Partner A\")"
        assert formula_at(path, "Summary", "B2") == 5, "a row 'when' does not pick keeps its plain figure"
        assert every_formula_gives_its_saved_figure(path) == 1

    def test_text_differing_only_in_capitals_matches_as_a_spreadsheet_does(self, tmp_path: Path) -> None:
        path = tmp_path / "w.xlsx"
        write({"summary": TOTALS, "ledger": LEDGER}, ledger_config(path, total_rule({"partner": "partner a"})))
        assert formula_at(path, "Summary", "B3") == f"=SUMIFS({AMOUNTS},'Ledger'!$A$2:$A$6,\"partner a\")"
        assert every_formula_gives_its_saved_figure(path) == 1

    def test_two_entries_are_two_criteria(self, tmp_path: Path) -> None:
        path = tmp_path / "w.xlsx"
        totals = TOTALS.with_columns(pl.Series("amount", [5.0, 1244.56]))
        write({"summary": totals, "ledger": LEDGER}, ledger_config(path, total_rule({"partner": "Partner A", "region": "North"})))
        assert formula_at(path, "Summary", "B3") == f"=SUMIFS({AMOUNTS},'Ledger'!$A$2:$A$6,\"Partner A\",'Ledger'!$B$2:$B$6,\"North\")"
        assert every_formula_gives_its_saved_figure(path) == 1

    def test_a_whole_number_is_written_as_it_is(self, tmp_path: Path) -> None:
        path = tmp_path / "w.xlsx"
        totals = TOTALS.with_columns(pl.Series("amount", [5.0, 1341.06]))
        write({"summary": totals, "ledger": LEDGER}, ledger_config(path, total_rule({"account": 4000})))
        assert formula_at(path, "Summary", "B3") == f"=SUMIFS({AMOUNTS},'Ledger'!$C$2:$C$6,4000)"
        assert every_formula_gives_its_saved_figure(path) == 1

    @pytest.mark.parametrize(("value", "written", "figure"), [(True, "TRUE", 1282.06), (False, "FALSE", 99.0)], ids=["true", "false"])
    def test_true_or_false_matches_a_true_false_column_and_never_an_empty_cell(self, tmp_path: Path, value: bool, written: str, figure: float) -> None:
        path = tmp_path / "w.xlsx"
        totals = TOTALS.with_columns(pl.Series("amount", [5.0, figure]))
        write({"summary": totals, "ledger": LEDGER}, ledger_config(path, total_rule({"settled": value})))
        assert formula_at(path, "Summary", "B3") == f"=SUMIFS({AMOUNTS},'Ledger'!$D$2:$D$6,{written})"
        assert every_formula_gives_its_saved_figure(path) == 1

    def test_count_from_with_where_alone_and_with_match(self, tmp_path: Path) -> None:
        path = tmp_path / "w.xlsx"
        summary = pl.DataFrame({"partner": ["Partner A", "Partner B", "Partner C"], "of_4000": [2, 1, 0], "partner_b": [2, 2, 2]})
        rules = [
            {"column": "of_4000", "count_from": {"port": "ledger", "match": ["partner"], "where": {"account": 4000}}},
            {"column": "partner_b", "count_from": {"port": "ledger", "where": {"partner": "Partner B"}}},
        ]
        write({"summary": summary, "ledger": LEDGER}, ledger_config(path, *rules))
        assert formula_at(path, "Summary", "B2") == "=COUNTIFS('Ledger'!$A$2:$A$6,A2,'Ledger'!$C$2:$C$6,4000)"
        assert formula_at(path, "Summary", "C4") == "=COUNTIFS('Ledger'!$A$2:$A$6,\"Partner B\")"
        assert every_formula_gives_its_saved_figure(path) == 6

    def test_count_from_with_where_over_an_empty_table_is_0(self, tmp_path: Path) -> None:
        path = tmp_path / "w.xlsx"
        totals = TOTALS.with_columns(pl.Series("amount", [5, 0]))
        write({"summary": totals, "ledger": LEDGER.head(0)}, ledger_config(path, total_rule({"partner": "Partner B"}, "count_from"), allow_empty=True))
        assert formula_at(path, "Summary", "B3") == "=0"

    def test_average_from_with_where(self, tmp_path: Path) -> None:
        path = tmp_path / "w.xlsx"
        summary = pl.DataFrame({"partner": ["Partner A", "Partner B"], "north": [622.28, 40.0]})
        rule = {"column": "north", "average_from": {"port": "ledger", "column": "amount", "match": ["partner"], "where": {"region": "North"}}}
        write({"summary": summary, "ledger": LEDGER}, ledger_config(path, rule))
        assert formula_at(path, "Summary", "B2") == f"=AVERAGEIFS({AMOUNTS},'Ledger'!$A$2:$A$6,A2,'Ledger'!$B$2:$B$6,\"North\")"
        assert every_formula_gives_its_saved_figure(path) == 2

    def test_an_average_where_no_row_holds_the_value_is_refused(self, tmp_path: Path) -> None:
        message = refusal(DataError, {"summary": TOTALS, "ledger": LEDGER}, ledger_config(tmp_path / "w.xlsx", total_rule({"partner": "Partner C"}, "average_from")))
        assert "#DIV/0!" in message

    def test_a_wrong_figure_is_refused_and_nothing_is_written(self, tmp_path: Path) -> None:
        wrong = TOTALS.with_columns(pl.Series("amount", [5.0, 1234.56]))
        message = refusal(DataError, {"summary": wrong, "ledger": LEDGER}, ledger_config(tmp_path / "w.xlsx", total_rule({"partner": "Partner A"})))
        assert "gives 1343.56 where the flow's figure is 1234.56" in message
        assert not (tmp_path / "w.xlsx").exists()

    def test_text_a_spreadsheet_would_read_as_a_pattern_matches_only_itself(self, tmp_path: Path) -> None:
        path = tmp_path / "w.xlsx"
        log = pl.DataFrame({"entity": ["E*", "E1", "=x", "x", 'say "hi"', "a~?b", "a~xb"], "amount": [1.0, 100.0, 2.0, 100.0, 4.0, 8.0, 100.0]})
        summary = pl.DataFrame({"label": ["star", "equals", "quoted", "tilde"], "amount": [1.0, 2.0, 4.0, 8.0], "is_total": [True] * 4})
        rules = [
            {"column": "amount", "when": "is_total", "sum_from": {"port": "ledger", "column": "amount", "where": {"entity": "E*"}}},
        ]
        frames = {"summary": summary.head(1), "ledger": log}
        write(frames, ledger_config(path, *rules))
        assert formula_at(path, "Summary", "B2") == "=SUMIFS('Ledger'!$B$2:$B$8,'Ledger'!$A$2:$A$8,\"E~*\")"
        assert every_formula_gives_its_saved_figure(path) == 1
        for value, written, figure in (("=x", '"==x"', 2.0), ('say "hi"', '"say ""hi"""', 4.0), ("a~?b", '"a~~~?b"', 8.0)):
            rule = {"column": "amount", "when": "is_total", "sum_from": {"port": "ledger", "column": "amount", "where": {"entity": value}}}
            one = pl.DataFrame({"label": [value], "amount": [figure], "is_total": [True]})
            write({"summary": one, "ledger": log}, {**ledger_config(path, rule), "overwrite": True})
            assert formula_at(path, "Summary", "B2") == f"=SUMIFS('Ledger'!$B$2:$B$8,'Ledger'!$A$2:$A$8,{written})"
            assert every_formula_gives_its_saved_figure(path) == 1

    def test_255_characters_as_written_is_written(self, tmp_path: Path) -> None:
        path = tmp_path / "w.xlsx"
        totals = TOTALS.with_columns(pl.Series("amount", [5.0, 0.0]))
        write({"summary": totals, "ledger": LEDGER}, ledger_config(path, total_rule({"partner": "p" * 255})))
        assert formula_at(path, "Summary", "B3") == f"=SUMIFS({AMOUNTS},'Ledger'!$A$2:$A$6,\"{'p' * 255}\")"

    @pytest.mark.parametrize(
        ("where", "words"),
        [
            pytest.param({}, "an empty 'where'", id="empty"),
            pytest.param({"account": 4000.0}, "'where' entry 'account': 4000.0", id="a_float_named"),
            pytest.param({"account": 4000.0}, "a figure with a fraction", id="a_float"),
            pytest.param({"partner": None}, "give text, a whole number or true/false", id="nothing"),
            pytest.param({"partner": ["Partner A"]}, "give text, a whole number or true/false", id="a_list"),
            pytest.param({"partner": ""}, "empty text", id="empty_text"),
            pytest.param({"partner": "p" * 256}, "it is 256 characters", id="longer_than_255"),
            pytest.param({"partner": "p" * 254 + "*"}, "it is 256 characters", id="longer_than_255_once_escaped"),
        ],
    )
    @pytest.mark.parametrize("kind", ["sum_from", "average_from", "count_from"])
    def test_a_where_that_cannot_work_is_refused_at_load(self, tmp_path: Path, where: dict[str, Any], words: str, kind: str) -> None:
        message = refusal(ConfigError, {"summary": TOTALS, "ledger": LEDGER}, ledger_config(tmp_path / "w.xlsx", total_rule(where, kind)))
        assert words in message and repr(kind) in message

    @pytest.mark.parametrize("kind", ["sum_from", "count_from"])
    def test_neither_match_nor_where_is_still_refused(self, tmp_path: Path, kind: str) -> None:
        rule = total_rule({}, kind)
        del rule[kind]["where"]
        assert "never both forms" in refusal(ConfigError, {"summary": TOTALS, "ledger": LEDGER}, ledger_config(tmp_path / "w.xlsx", rule))

    @pytest.mark.parametrize("height", [0, 2], ids=["no_rows", "rows"])
    @pytest.mark.parametrize(
        ("where", "words"),
        [
            pytest.param({"customer": "Partner A"}, "'where' on 'customer', which port 'ledger' does not write", id="not_written"),
            pytest.param({"account": "4000"}, "needs a text column, and 'account' holds Int64", id="text_on_whole_numbers"),
            pytest.param({"partner": 4000}, "needs a column of whole numbers, and 'partner' holds String", id="whole_number_on_text"),
            pytest.param({"account": True}, "needs a true/false column, and 'account' holds Int64", id="true_on_whole_numbers"),
            pytest.param({"settled": 1}, "needs a column of whole numbers, and 'settled' holds Boolean", id="whole_number_on_true_false"),
            pytest.param({"amount": 1}, "needs a column of whole numbers, and 'amount' holds Float64", id="whole_number_on_floats"),
        ],
    )
    @pytest.mark.parametrize("kind", ["sum_from", "count_from"])
    def test_a_where_column_that_cannot_work_is_refused_with_no_rows_as_with_many(
        self, tmp_path: Path, where: dict[str, Any], words: str, height: int, kind: str
    ) -> None:
        frames = {"summary": TOTALS.head(height), "ledger": LEDGER}
        message = refusal(ConfigError, frames, ledger_config(tmp_path / "w.xlsx", total_rule(where, kind), allow_empty=True))
        assert words in message and repr(kind) in message
        assert not (tmp_path / "w.xlsx").exists()

    def test_a_where_column_left_out_of_one_workbook_is_refused_naming_it(self, tmp_path: Path) -> None:
        ledger = pl.DataFrame({"book": ["X", "Y"], "code": ["c1", None], "amount": [1.0, 2.0]})
        summary = pl.DataFrame({"book": ["X", "Y"], "amount": [1.0, 0.0]})
        config = {
            "path": str(tmp_path / "*.xlsx"),
            "file_name_from": "book",
            "sheets": [
                {"port": "summary", "sheet": "Summary", "formulas": [{"column": "amount", "sum_from": {"port": "ledger", "column": "amount", "where": {"code": "c1"}}}]},
                {"port": "ledger", "sheet": "Ledger", "drop_empty_columns": [{"column": "code"}]},
            ],
        }
        message = refusal(DataError, {"summary": summary, "ledger": ledger}, config)
        assert "column 'code' of port 'ledger'" in message and "'Y.xlsx'" in message
        assert list(tmp_path.iterdir()) == []


def test_a_lookup_key_left_out_of_one_workbook_is_refused_naming_it(tmp_path: Path) -> None:
    """A lookup's 'match' is one column name, read whole, not letter by letter."""
    ledger = pl.DataFrame({"book": ["X", "Y"], "code": ["c1", None], "amount": [1.0, 2.0]})
    summary = pl.DataFrame({"book": ["X", "Y"], "code": ["c1", "c1"], "amount": [1.0, 0.0]})
    config = {
        "path": str(tmp_path / "*.xlsx"),
        "file_name_from": "book",
        "sheets": [
            {"port": "summary", "sheet": "Summary", "formulas": [{"column": "amount", "lookup": {"port": "ledger", "match": "code", "column": "amount", "default_number": 0}}]},
            {"port": "ledger", "sheet": "Ledger", "drop_empty_columns": [{"column": "code"}]},
        ],
    }
    message = refusal(DataError, {"summary": summary, "ledger": ledger}, config)
    assert "column 'code' of port 'ledger'" in message and "'Y.xlsx'" in message
    assert list(tmp_path.iterdir()) == []
