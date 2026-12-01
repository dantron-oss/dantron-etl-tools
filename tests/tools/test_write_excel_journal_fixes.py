"""write_excel: what a real journal workbook needed after its first rebuild.

The rules pinned here, each with its mirror:

- 'blank_headings' leaves a column's heading cell empty and fits the column without it; refused
  with a spreadsheet table, on a column not written, and on a column an 'across' formula matches.
- 'sum_from' matches differently named columns with 'match_this' and 'match_other'.
- A notes tab takes blocks under its paragraphs, which move down when there are more paragraphs.
- A block placed 'gap_after_previous' rows down starts in its own 'column', under its own 'title'
  rows, and moves with the table before it.
- A width states the characters a column shows; the stored width carries the spreadsheet's padding.
- 'text_styles' changes a named style for the whole workbook and leaves the others alone.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools._workbook_layout import stored_width
from dantron_etl.tools.write_excel import WriteExcel


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def sheet(path: Path, name: str) -> Any:
    return openpyxl.load_workbook(path)[name]


RATES = pl.DataFrame({"rate_name": ["card", "second"], "rate": [0.03, 0.5]})


class TestBlankHeadings:
    def test_the_heading_cell_is_empty_and_the_column_is_fitted_without_it(self, tmp_path: Path) -> None:
        rates = pl.DataFrame({"rate_name": ["card"], "a_long_heading_nobody_sees": [0.5]})
        write({"r": rates}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "r", "sheet": "R", "blank_headings": ["a_long_heading_nobody_sees"], "fit_widths": True}]})
        write({"r": rates}, {"path": str(tmp_path / "b.xlsx"), "sheets": [{"port": "r", "sheet": "R", "fit_widths": True}]})
        blank, plain = sheet(tmp_path / "a.xlsx", "R"), sheet(tmp_path / "b.xlsx", "R")
        assert (blank["A1"].value, blank["B1"].value, blank["B2"].value) == ("rate_name", None, 0.5)
        assert plain["B1"].value == "a_long_heading_nobody_sees"
        assert blank.column_dimensions["B"].width < plain.column_dimensions["B"].width

    @pytest.mark.parametrize(
        ("entry", "says"),
        [
            pytest.param({"blank_headings": ["rate"], "table": {}}, "needs a heading", id="with_a_spreadsheet_table"),
            pytest.param({"blank_headings": ["nothing"]}, "does not write", id="a_column_not_written"),
        ],
    )
    def test_a_blank_heading_that_cannot_work_is_refused(self, tmp_path: Path, entry: dict[str, Any], says: str) -> None:
        assert says in refusal(ConfigError, {"r": RATES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "r", "sheet": "R", **entry}]})

    def test_a_blank_heading_an_across_formula_matches_is_refused(self, tmp_path: Path) -> None:
        summary = pl.DataFrame({"measure": ["x"], "2026 Q1": [1.0]})
        rule = {"columns": ["2026 Q1"], "across": {"port": "r", "heading_match": "rate_name", "sum": "rate"}}
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "s", "sheet": "S", "formulas": [rule], "blank_headings": ["2026 Q1"]}, {"port": "r", "sheet": "R"}]}
        assert "match nothing" in refusal(ConfigError, {"s": summary, "r": RATES}, config)


LINES = pl.DataFrame({"Debit": ["1000", "1100", "1000"], "Credit": ["4000", "4000", "4100"], "amount": [100.0, 50.0, 25.0]})
BY_ACCOUNT = pl.DataFrame({"account": ["1000", "4000"], "debits": [125.0, 0.0], "credits": [0.0, 150.0]})


class TestSumFromAcrossNames:
    def config(self, path: Path, **sum_from: Any) -> dict[str, Any]:
        rules = [
            {"column": "debits", "sum_from": {"port": "lines", "column": "amount", "match_this": ["account"], "match_other": ["Debit"], **sum_from}},
            {"column": "credits", "sum_from": {"port": "lines", "column": "amount", "match_this": ["account"], "match_other": ["Credit"]}},
        ]
        return {"path": str(path), "sheets": [{"port": "lines", "sheet": "Journal", "blocks": [{"port": "by_account", "gap_after_previous": 2, "formulas": rules}]}]}

    def test_debits_match_the_debit_column_and_credits_the_credit_column(self, tmp_path: Path) -> None:
        write({"lines": LINES, "by_account": BY_ACCOUNT}, self.config(tmp_path / "a.xlsx"))
        je = sheet(tmp_path / "a.xlsx", "Journal")
        assert je["B8"].value == "=SUMIFS('Journal'!$C$2:$C$4,'Journal'!$A$2:$A$4,A8)"
        assert je["C8"].value == "=SUMIFS('Journal'!$C$2:$C$4,'Journal'!$B$2:$B$4,A8)"
        saved = openpyxl.load_workbook(tmp_path / "a.xlsx", data_only=True)["Journal"]
        assert [(saved[f"B{row}"].value, saved[f"C{row}"].value) for row in (8, 9)] == [(125.0, 0.0), (0.0, 150.0)]

    @pytest.mark.parametrize(
        ("change", "says"),
        [
            pytest.param({"match": ["account"]}, "never both forms", id="both_forms"),
            pytest.param({"match_other": ["Debit", "Credit"]}, "different lengths", id="unequal_lengths"),
        ],
    )
    def test_a_match_that_cannot_pair_is_refused(self, tmp_path: Path, change: dict[str, Any], says: str) -> None:
        assert says in refusal(ConfigError, {"lines": LINES, "by_account": BY_ACCOUNT}, self.config(tmp_path / "a.xlsx", **change))


NOTES = pl.DataFrame({"text": ["What this is", "The balance check below must be zero."], "style": ["h2", None]})
BALANCE = pl.DataFrame({"check": ["Debits less credits"], "difference": [0.0]})


class TestANotesTabWithATable:
    def config(self, path: Path) -> dict[str, Any]:
        return {"path": str(path), "sheets": [{"port": "notes", "sheet": "Summary", "kind": "notes", "blocks": [{"port": "balance", "gap_after_previous": 1}]}]}

    def test_the_table_sits_under_the_paragraphs_and_moves_with_them(self, tmp_path: Path) -> None:
        write({"notes": NOTES, "balance": BALANCE}, self.config(tmp_path / "a.xlsx"))
        longer = pl.concat([NOTES, pl.DataFrame({"text": ["One more paragraph."], "style": [None]})])
        write({"notes": longer, "balance": BALANCE}, self.config(tmp_path / "b.xlsx"))
        short, long = sheet(tmp_path / "a.xlsx", "Summary"), sheet(tmp_path / "b.xlsx", "Summary")
        assert [short[f"A{row}"].value for row in range(1, 6)] == ["What this is", "The balance check below must be zero.", None, "check", "Debits less credits"]
        assert long["A5"].value == "check" and long["A4"].value is None

    def test_the_paragraphs_and_a_block_on_one_row_are_refused(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "notes", "sheet": "Summary", "kind": "notes", "blocks": [{"port": "balance", "at": "A2"}]}]}
        assert "the paragraphs" in refusal(Exception, {"notes": NOTES, "balance": BALANCE}, config)


class TestABlockUnderAGrowingTable:
    def config(self, path: Path) -> dict[str, Any]:
        block = {"port": "by_account", "gap_after_previous": 1, "column": "B", "title": [{"text": "By account", "style": "h2"}]}
        return {"path": str(path), "sheets": [{"port": "lines", "sheet": "Journal", "blocks": [block]}]}

    def test_the_block_starts_in_its_column_under_its_title_and_moves_with_the_lines(self, tmp_path: Path) -> None:
        write({"lines": LINES, "by_account": BY_ACCOUNT}, self.config(tmp_path / "a.xlsx"))
        write({"lines": pl.concat([LINES, LINES]), "by_account": BY_ACCOUNT}, self.config(tmp_path / "b.xlsx"))
        short, long = sheet(tmp_path / "a.xlsx", "Journal"), sheet(tmp_path / "b.xlsx", "Journal")
        # Lines take rows 1-4; one blank row; the title on row 6, in column B; the headings on row 7.
        assert (short["B6"].value, short["B7"].value, short["B8"].value, short["A7"].value) == ("By account", "account", "1000", None)
        assert short["B6"].font.b
        assert (long["B9"].value, long["B10"].value) == ("By account", "account")

    def test_a_column_with_at_is_refused(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "lines", "sheet": "Journal", "blocks": [{"port": "by_account", "at": "B9", "column": "C"}]}]}
        assert "already names the column" in refusal(ConfigError, {"lines": LINES, "by_account": BY_ACCOUNT}, config)

    def test_a_blocks_title_rows_count_as_its_cells(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "lines", "sheet": "Journal", "blocks": [{"port": "by_account", "at": "B4", "title": [{"text": "x"}]}]}]}
        assert "same cells" in refusal(Exception, {"lines": LINES, "by_account": BY_ACCOUNT}, config)


class TestWidthsAreCharactersShown:
    def test_a_stated_width_is_stored_with_the_spreadsheets_padding(self, tmp_path: Path) -> None:
        write({"lines": LINES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "lines", "sheet": "Journal", "widths": [{"column": "Debit", "width": 14}]}]})
        assert sheet(tmp_path / "a.xlsx", "Journal").column_dimensions["A"].width == pytest.approx(14.7109375)
        assert stored_width(14) == pytest.approx(14.71, abs=0.01), "the width xlsxwriter and pandas store for 14"


class TestTextStyles:
    def test_a_change_reaches_every_use_of_that_style_and_no_other(self, tmp_path: Path) -> None:
        config = {
            "path": str(tmp_path / "a.xlsx"),
            "text_styles": {"note": {"font_colour": "#404040"}, "h2": {"size": 11}},
            "sheets": [
                {"port": "lines", "sheet": "Journal", "title": [{"text": "Journal", "style": "h1"}, {"text": "From the run", "style": "note"}], "cells": [{"at": "E5", "text": "By account", "style": "h2"}]},
                {"port": "notes", "sheet": "Summary", "kind": "notes"},
            ],
        }
        write({"lines": LINES, "notes": NOTES}, config)
        je, summary = sheet(tmp_path / "a.xlsx", "Journal"), sheet(tmp_path / "a.xlsx", "Summary")
        assert je["A2"].font.color.rgb == "FF404040" and je["A2"].font.i, "the note keeps its italics"
        assert je["E5"].font.sz == 11 and je["E5"].font.b and summary["A1"].font.sz == 11
        assert je["A1"].font.sz == 14, "h1 is unchanged"

    def test_a_bad_colour_is_refused(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "text_styles": {"note": {"font_colour": "grey"}}, "sheets": [{"port": "lines", "sheet": "Journal"}]}
        assert "'#DDEBF7'" in refusal(ConfigError, {"lines": LINES}, config)


class TestNarrowWidths:
    def test_a_width_below_thirteen_is_written_as_given(self, tmp_path: Path) -> None:
        widths = [{"column": "Debit", "width": 7}, {"column": "Credit", "width": 10}]
        write({"lines": LINES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "lines", "sheet": "Journal", "widths": widths}]})
        je = sheet(tmp_path / "a.xlsx", "Journal")
        assert (je.column_dimensions["A"].width, je.column_dimensions["B"].width) == (stored_width(7), stored_width(10))

    def test_a_narrow_block_column_does_not_widen_the_table_above(self, tmp_path: Path) -> None:
        config = {
            "path": str(tmp_path / "a.xlsx"),
            "sheets": [{"port": "lines", "sheet": "Journal", "widths": [{"column": "Debit", "width": 7}], "blocks": [{"port": "by_account", "gap_after_previous": 1, "widths": [{"column": "account", "width": 5}]}]}],
        }
        write({"lines": LINES, "by_account": BY_ACCOUNT}, config)
        assert sheet(tmp_path / "a.xlsx", "Journal").column_dimensions["A"].width == stored_width(7)


PARAMETERS = pl.DataFrame(
    {
        "label": ["Partner", "Share rate", "Contract months", "Start"],
        "text": ["Partner A", None, None, None],
        "number": [None, 0.3, 12.0, None],
        "date": [None, None, None, pl.Series([None]).cast(pl.Date)[0]],
        "format": [None, "0.0%", "0", None],
    },
    schema={"label": pl.String, "text": pl.String, "number": pl.Float64, "date": pl.Date, "format": pl.String},
).with_columns(pl.when(pl.col("label") == "Start").then(pl.lit("2026-07-01").str.to_date()).otherwise(pl.col("date")).alias("date"))


class TestAFieldsList:
    def config(self, path: Path, **entry: Any) -> dict[str, Any]:
        return {"path": str(path), "sheets": [{"port": "parameters", "sheet": "Parameters", "kind": "fields", "label_style": "label", "title": [{"text": "Parameters", "style": "h1"}], **entry}]}

    def test_each_row_is_a_label_and_a_value_of_its_own_type_and_format(self, tmp_path: Path) -> None:
        write({"parameters": PARAMETERS}, self.config(tmp_path / "a.xlsx"))
        tab = sheet(tmp_path / "a.xlsx", "Parameters")
        assert [(tab[f"A{row}"].value, tab[f"B{row}"].value) for row in (2, 3, 4)] == [("Partner", "Partner A"), ("Share rate", 0.3), ("Contract months", 12.0)]
        assert tab["B5"].value.date().isoformat() == "2026-07-01" and tab["B5"].number_format == "yyyy-mm-dd"
        assert (tab["B3"].number_format, tab["B4"].number_format) == ("0.0%", "0")
        assert tab["A2"].font.b, "the label preset is bold"

    def test_a_formula_elsewhere_can_name_one_of_its_values(self, tmp_path: Path) -> None:
        fees = pl.DataFrame({"gross": [100.0], "share": [30.0]})
        rule = {"column": "share", "value": "[gross] * [rate]", "refs": [{"name": "rate", "port": "parameters", "where": {"label": "Share rate"}, "column": "number"}]}
        config = self.config(tmp_path / "a.xlsx")
        config["sheets"].append({"port": "fees", "sheet": "Fees", "formulas": [rule]})
        write({"parameters": PARAMETERS, "fees": fees}, config)
        assert sheet(tmp_path / "a.xlsx", "Fees")["B2"].value == "=A2*'Parameters'!$B$3"

    def test_a_row_filling_two_values_or_none_is_refused(self, tmp_path: Path) -> None:
        both = PARAMETERS.with_columns(pl.lit("x").alias("text"))
        assert "exactly one" in refusal(Exception, {"parameters": both}, self.config(tmp_path / "a.xlsx"))
        none = PARAMETERS.with_columns(pl.when(pl.col("label") == "Partner").then(None).otherwise(pl.col("text")).alias("text"))
        assert "exactly one" in refusal(Exception, {"parameters": none}, self.config(tmp_path / "b.xlsx"))

    def test_a_table_setting_on_a_fields_list_is_refused(self, tmp_path: Path) -> None:
        assert "fields list" in refusal(ConfigError, {"parameters": PARAMETERS}, self.config(tmp_path / "a.xlsx", formats=[{"type": "Float64", "format": "0"}]))


class TestNotesWithoutWrapping:
    def test_wrap_paragraphs_false_leaves_each_on_one_line_and_left_out_wraps(self, tmp_path: Path) -> None:
        for name, extra in (("a", {"wrap_paragraphs": False}), ("b", {})):
            write({"notes": NOTES}, {"path": str(tmp_path / f"{name}.xlsx"), "sheets": [{"port": "notes", "sheet": "N", "kind": "notes", **extra}]})
        assert not sheet(tmp_path / "a.xlsx", "N")["A2"].alignment.wrap_text
        assert sheet(tmp_path / "b.xlsx", "N")["A2"].alignment.wrap_text


class TestATotalOfAnotherTablesRow:
    def test_a_cell_sums_one_row_of_another_table(self, tmp_path: Path) -> None:
        summary = pl.DataFrame({"measure": ["Revenue", "Share"], "Q1": [100.0, 30.0], "Q2": [50.0, 15.0]})
        totals = pl.DataFrame({"what": ["Cycle share"], "amount": [45.0]})
        rule = {"column": "amount", "row_total": {"port": "summary", "where": {"measure": "Share"}, "columns": ["Q1", "Q2"]}}
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "summary", "sheet": "S", "blocks": [{"port": "totals", "gap_after_previous": 1, "formulas": [rule]}]}]}
        write({"summary": summary, "totals": totals}, config)
        assert sheet(tmp_path / "a.xlsx", "S")["B6"].value == "=SUM('S'!$B$3:$C$3)"
        wrong = totals.with_columns(pl.lit(44.0).alias("amount"))
        assert "gives 45.0" in refusal(Exception, {"summary": summary, "totals": wrong}, {**config, "overwrite": True})


class TestTheLastLayoutPoints:
    def test_a_block_title_goes_in_its_own_column_and_left_out_in_the_blocks_first(self, tmp_path: Path) -> None:
        def config(line: dict[str, Any]) -> dict[str, Any]:
            block = {"port": "by_account", "gap_after_previous": 1, "column": "B", "title": [{"text": "By account", "style": "h2", **line}]}
            return {"path": str(tmp_path / "x.xlsx"), "overwrite": True, "sheets": [{"port": "lines", "sheet": "Journal", "blocks": [block]}]}

        write({"lines": LINES, "by_account": BY_ACCOUNT}, config({"column": "C"}))
        moved = sheet(tmp_path / "x.xlsx", "Journal")
        assert (moved["B6"].value, moved["C6"].value) == (None, "By account")
        write({"lines": LINES, "by_account": BY_ACCOUNT}, config({}))
        assert sheet(tmp_path / "x.xlsx", "Journal")["B6"].value == "By account"

    def test_a_title_column_that_is_not_a_column_is_refused_at_load(self, tmp_path: Path) -> None:
        # An empty port would be refused when the rows arrive, so only a check at load gives this refusal.
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "lines", "sheet": "Journal", "title": [{"text": "x", "column": "c"}]}]}
        assert "name one cell" in refusal(ConfigError, {"lines": LINES.head(0)}, config)

    def test_a_blank_heading_has_none_of_the_headings_look_and_the_others_keep_it(self, tmp_path: Path) -> None:
        entry = {"port": "lines", "sheet": "Journal", "blank_headings": ["Credit"], "header": {"bold": True, "fill": "#DDE5EE", "border": "thin"}}
        write({"lines": LINES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [entry]})
        je = sheet(tmp_path / "a.xlsx", "Journal")
        assert je["B1"].value is None and je["B1"].fill.fill_type is None and je["B1"].border.left.style is None and not je["B1"].font.b
        assert je["A1"].fill.fgColor.rgb == "FFDDE5EE" and je["A1"].border.left.style == "thin" and je["A1"].font.b

    def test_a_fields_list_takes_its_two_widths(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "parameters", "sheet": "P", "kind": "fields", "label_width": 34, "value_width": 18}]}
        write({"parameters": PARAMETERS}, config)
        tab = sheet(tmp_path / "a.xlsx", "P")
        assert (tab.column_dimensions["A"].width, tab.column_dimensions["B"].width) == (stored_width(34), stored_width(18))
        assert "at most 255" in refusal(ConfigError, {"parameters": PARAMETERS}, {**config, "sheets": [{**config["sheets"][0], "label_width": 300}]})
