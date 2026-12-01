"""write_excel: identical bytes on a rerun, and how a tab looks.

The rules pinned here, each with its mirror:

- The same rows and settings give the same bytes, seconds apart, with or without a template, one
  workbook or one per value. Different rows give different bytes. A template keeps its own record of
  when it was made; a new workbook has none.
- 'header', 'font', 'row_styles' and 'cell_styles' style the cells they name and no others. A
  'when' column picks rows where it is true (a null is not true) and is never written. A column
  rule beats a type rule, and a cell style beats a row style, for the property both set.
- 'freeze', 'autofilter', 'gridlines' and 'fit_max_width' do what they say; left out, nothing.
- 'omit_when_empty' leaves out a tab whose port is empty, and keeps it when the port has rows.
- No style changes a value or a number format.
- Everything a configuration or a schema can show is refused before a workbook is written.
"""

import re
import time
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools._workbook_layout import stored_width
from dantron_etl.tools.write_excel import WriteExcel


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def payments(rows: int = 3) -> pl.DataFrame:
    frame = pl.DataFrame(
        {
            "partner": ["Partner A", "Partner B", "Total"],
            "amount": [1250.0, -40.0, 1210.0],
            "count": [2, 1, 3],
            "is_total": [False, False, True],
            "is_negative": [False, True, None],
        }
    )
    return frame.head(rows)


def one_tab(path: Path, **entry: Any) -> dict[str, Any]:
    return {"path": str(path), "sheets": [{"port": "p", "sheet": "Payments", **entry}]}


def sheet(path: Path, name: str = "Payments") -> Any:
    return openpyxl.load_workbook(path)[name]


def digest(path: Path) -> bytes:
    return path.read_bytes()


class TestTheSameRowsGiveTheSameBytes:
    def test_a_rerun_seconds_later_writes_identical_files_and_changed_rows_do_not(self, tmp_path: Path) -> None:
        template = tmp_path / "template.xlsx"
        book = openpyxl.Workbook()
        book.active.title = "Notes"
        book.save(template)
        rows = {"p": payments()}
        cases = {
            "new": one_tab(tmp_path / "new.xlsx", fit_widths=True, header={"bold": True}),
            "templated": {**one_tab(tmp_path / "templated.xlsx", table={}), "template": str(template)},
            "per_value": {"path": str(tmp_path / "per_*.xlsx"), "file_name_from": "partner",
                          "sheets": [{"port": "p", "sheet": "Payments"}], "overwrite": True},
        }

        def run_all() -> dict[str, bytes]:
            for config in cases.values():
                write(rows, {**config, "overwrite": True})
            return {path.name: digest(path) for path in sorted(tmp_path.glob("*.xlsx")) if path != template}

        first = run_all()
        time.sleep(2.1)  # past the two-second steps a zip file records time in
        assert run_all() == first

        write({"p": payments().with_columns(pl.col("amount") + 1)}, {**cases["new"], "overwrite": True})
        assert digest(tmp_path / "new.xlsx") != first["new.xlsx"], "changed rows must change the file"

    def test_a_template_keeps_its_own_creation_date_and_a_new_workbook_has_none(self, tmp_path: Path) -> None:
        template = tmp_path / "template.xlsx"
        openpyxl.Workbook().save(template)
        write({"p": payments()}, {**one_tab(tmp_path / "from_template.xlsx"), "template": str(template)})
        write({"p": payments()}, one_tab(tmp_path / "new.xlsx"))

        def stamps(path: Path) -> list[bytes]:
            core = zipfile.ZipFile(path).read("docProps/core.xml")
            return re.findall(rb"<dcterms:(?:created|modified)\b[^>]*>[^<]*<", core)

        created_in_template = [stamp for stamp in stamps(template) if b"created" in stamp]
        assert stamps(tmp_path / "from_template.xlsx") == created_in_template
        assert stamps(tmp_path / "new.xlsx") == []

    def test_every_part_of_the_file_carries_the_same_fixed_time(self, tmp_path: Path) -> None:
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx"))
        times = {item.date_time for item in zipfile.ZipFile(tmp_path / "a.xlsx").infolist()}
        assert times == {(1980, 1, 1, 0, 0, 0)}


class TestHeadingAndFont:
    def test_the_heading_style_reaches_every_heading_and_no_data_cell(self, tmp_path: Path) -> None:
        header = {"bold": True, "fill": "#DDEBF7", "border": "thin", "align": "center", "wrap": True, "font_colour": "#1F4E78"}
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", header=header))
        tab = sheet(tmp_path / "a.xlsx")
        for cell in tab[1]:
            assert cell.font.b and cell.fill.fgColor.rgb == "FFDDEBF7" and cell.border.top.style == "thin"
            assert cell.border.left.style == "thin" and cell.alignment.horizontal == "center" and cell.alignment.wrap_text
            assert cell.font.color.rgb == "FF1F4E78"
        for row in tab.iter_rows(min_row=2):
            for cell in row:
                assert not cell.font.b and cell.fill.fill_type is None and cell.border.top.style is None

    def test_the_font_reaches_every_written_cell_and_a_heading_size_beats_it(self, tmp_path: Path) -> None:
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", font={"name": "Arial", "size": 10}, header={"size": 14}))
        tab = sheet(tmp_path / "a.xlsx")
        assert {cell.font.name for row in tab.iter_rows() for cell in row} == {"Arial"}
        assert {cell.font.sz for cell in tab[1]} == {14}
        assert {cell.font.sz for row in tab.iter_rows(min_row=2) for cell in row} == {10}


class TestRowAndCellStyles:
    def test_a_row_style_goes_on_every_cell_of_the_rows_where_its_column_is_true_and_no_other(self, tmp_path: Path) -> None:
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", row_styles=[{"when": "is_total", "bold": True, "top_border": "thin"}]))
        tab = sheet(tmp_path / "a.xlsx")
        # Only 'is_total' picks rows here, so 'is_negative' is an ordinary column and is written: four columns.
        assert [[cell.font.b for cell in row] for row in tab.iter_rows(min_row=2)] == [[False] * 4, [False] * 4, [True] * 4]
        assert [cell.border.top.style for cell in tab[4]] == ["thin"] * 4
        assert [cell.border.bottom.style for cell in tab[4]] == [None] * 4

    def test_the_when_columns_are_not_written(self, tmp_path: Path) -> None:
        write(
            {"p": payments()},
            one_tab(
                tmp_path / "a.xlsx",
                row_styles=[{"when": "is_total", "bold": True}],
                cell_styles=[{"column": "amount", "when": "is_negative", "italic": True}],
            ),
        )
        assert [cell.value for cell in sheet(tmp_path / "a.xlsx")[1]] == ["partner", "amount", "count"]

    def test_a_null_in_a_when_column_does_not_style_the_row(self, tmp_path: Path) -> None:
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", row_styles=[{"when": "is_negative", "italic": True}]))
        tab = sheet(tmp_path / "a.xlsx")
        assert [tab.cell(row=row, column=1).font.i for row in (2, 3, 4)] == [False, True, False]

    def test_a_cell_style_with_when_styles_only_those_cells_and_without_it_the_whole_column(self, tmp_path: Path) -> None:
        write(
            {"p": payments()},
            one_tab(
                tmp_path / "a.xlsx",
                cell_styles=[
                    {"column": "amount", "when": "is_negative", "font_colour": "#9C0006"},
                    {"column": "count", "italic": True},
                ],
            ),
        )
        tab = sheet(tmp_path / "a.xlsx")
        colours = [tab.cell(row=row, column=2).font.color.rgb if tab.cell(row=row, column=2).font.color else None for row in (2, 3, 4)]
        assert colours[1] == "FF9C0006" and colours[0] != "FF9C0006" and colours[2] != "FF9C0006"
        assert [tab.cell(row=row, column=3).font.i for row in (1, 2, 3, 4)] == [False, True, True, True]
        assert [tab.cell(row=row, column=1).font.i for row in (2, 3, 4)] == [False] * 3

    def test_a_type_rule_reaches_every_column_of_its_type_and_a_column_rule_beats_it(self, tmp_path: Path) -> None:
        frame = payments().with_columns(pl.col("amount").alias("fee"))
        rules = [{"column": "fee", "fill": "#FFFF00"}, {"type": "Float64", "fill": "#DDEBF7"}]
        write({"p": frame}, one_tab(tmp_path / "a.xlsx", cell_styles=rules))
        tab = sheet(tmp_path / "a.xlsx")
        header = [cell.value for cell in tab[1]]
        assert tab.cell(row=2, column=header.index("amount") + 1).fill.fgColor.rgb == "FFDDEBF7"
        assert tab.cell(row=2, column=header.index("fee") + 1).fill.fgColor.rgb == "FFFFFF00"
        assert tab.cell(row=2, column=header.index("partner") + 1).fill.fill_type is None

    def test_a_cell_style_beats_a_row_style_for_the_property_both_set(self, tmp_path: Path) -> None:
        write(
            {"p": payments()},
            one_tab(
                tmp_path / "a.xlsx",
                row_styles=[{"when": "is_total", "fill": "#DDDDDD", "bold": True}],
                cell_styles=[{"column": "amount", "fill": "#FFFF00"}],
            ),
        )
        tab = sheet(tmp_path / "a.xlsx")
        assert tab.cell(row=4, column=2).fill.fgColor.rgb == "FFFFFF00"
        assert tab.cell(row=4, column=2).font.b, "the row's other property stays"
        assert tab.cell(row=4, column=1).fill.fgColor.rgb == "FFDDDDDD"


class TestTabSettings:
    def test_freeze_autofilter_and_gridlines_are_set_and_left_out_are_not(self, tmp_path: Path) -> None:
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", freeze="B2", autofilter=True, gridlines=False))
        write({"p": payments()}, one_tab(tmp_path / "b.xlsx"))
        styled, plain = sheet(tmp_path / "a.xlsx"), sheet(tmp_path / "b.xlsx")
        assert (styled.freeze_panes, styled.auto_filter.ref, styled.sheet_view.showGridLines) == ("B2", "A1:E4", False)
        assert (plain.freeze_panes, plain.auto_filter.ref, plain.sheet_view.showGridLines) == (None, None, None)

    def test_an_autofilter_on_an_empty_port_covers_the_headings(self, tmp_path: Path) -> None:
        write({"p": payments(0)}, one_tab(tmp_path / "a.xlsx", autofilter=True, allow_empty=True))
        assert sheet(tmp_path / "a.xlsx").auto_filter.ref == "A1:E1"

    def test_fit_max_width_caps_fitted_columns_and_the_default_cap_is_60(self, tmp_path: Path) -> None:
        frame = pl.DataFrame({"note": ["x" * 200], "code": ["A"]})
        write({"p": frame}, one_tab(tmp_path / "a.xlsx", fit_widths=True, fit_max_width=20))
        write({"p": frame}, one_tab(tmp_path / "b.xlsx", fit_widths=True))
        assert sheet(tmp_path / "a.xlsx").column_dimensions["A"].width == stored_width(20)
        assert sheet(tmp_path / "b.xlsx").column_dimensions["A"].width == stored_width(60)
        assert sheet(tmp_path / "a.xlsx").column_dimensions["B"].width < stored_width(20)


class TestOmitWhenEmpty:
    def config(self, path: Path, **first: Any) -> dict[str, Any]:
        return {"path": str(path), "sheets": [{"port": "p", "sheet": "Payments", **first}, {"port": "q", "sheet": "Other"}]}

    def test_an_empty_port_leaves_its_tab_out_and_a_port_with_rows_keeps_it(self, tmp_path: Path) -> None:
        write({"p": payments(0), "q": payments()}, self.config(tmp_path / "a.xlsx", omit_when_empty=True))
        write({"p": payments(), "q": payments()}, self.config(tmp_path / "b.xlsx", omit_when_empty=True))
        assert openpyxl.load_workbook(tmp_path / "a.xlsx").sheetnames == ["Other"]
        assert openpyxl.load_workbook(tmp_path / "b.xlsx").sheetnames == ["Payments", "Other"]

    def test_by_default_an_empty_port_still_stops_the_run(self, tmp_path: Path) -> None:
        assert "allow_empty" in refusal(DataError, {"p": payments(0), "q": payments()}, self.config(tmp_path / "a.xlsx"))

    def test_a_template_tab_of_that_name_is_removed_not_left_with_old_figures(self, tmp_path: Path) -> None:
        template = tmp_path / "template.xlsx"
        book = openpyxl.Workbook()
        book.active.title = "Payments"
        book.active["A1"] = "last month"
        book.create_sheet("Notes")
        book.save(template)
        config = {**self.config(tmp_path / "a.xlsx", omit_when_empty=True), "template": str(template), "overwrite": True}
        write({"p": payments(0), "q": payments()}, config)
        assert openpyxl.load_workbook(tmp_path / "a.xlsx").sheetnames == ["Notes", "Other"]

    def test_every_tab_left_out_with_no_template_stops_the_run(self, tmp_path: Path) -> None:
        config = self.config(tmp_path / "a.xlsx", omit_when_empty=True)
        config["sheets"][1]["omit_when_empty"] = True
        assert "with no tabs" in refusal(DataError, {"p": payments(0), "q": payments(0)}, config)
        assert not (tmp_path / "a.xlsx").exists()

    def test_the_only_tab_of_a_workbook_with_no_template_is_refused_and_with_a_template_it_is_not(self, tmp_path: Path) -> None:
        assert "'allow_empty' instead" in refusal(ConfigError, {"p": payments()}, one_tab(tmp_path / "a.xlsx", omit_when_empty=True))
        template = tmp_path / "template.xlsx"
        openpyxl.Workbook().save(template)
        write({"p": payments(0)}, {**one_tab(tmp_path / "b.xlsx", omit_when_empty=True), "template": str(template)})
        assert openpyxl.load_workbook(tmp_path / "b.xlsx").sheetnames == ["Sheet"]

    def test_omit_with_allow_empty_is_refused(self, tmp_path: Path) -> None:
        config = self.config(tmp_path / "a.xlsx", omit_when_empty=True, allow_empty=True)
        assert "'omit_when_empty' and 'allow_empty'" in refusal(ConfigError, {"p": payments(), "q": payments()}, config)


class TestStylesNeverTouchAFigure:
    def test_every_value_and_number_format_is_what_it_is_without_styles(self, tmp_path: Path) -> None:
        formats = [{"column": "amount", "format": "#,##0.00"}]
        everything = {
            "font": {"name": "Arial", "size": 9},
            "body": {"border": "thin", "fill": "#F2F2F2"},
            "header_styles": [{"column": "count", "fill": "#FFFF00"}],
            "header": {"bold": True, "fill": "#DDEBF7", "border": "thick", "align": "right", "wrap": True},
            "freeze": "B2",
            "autofilter": True,
            "gridlines": False,
            "row_styles": [{"when": "is_total", "bold": True, "fill": "#EEEEEE", "bottom_border": "medium"}],
            "cell_styles": [{"type": "Float64", "italic": True, "align": "left"}, {"column": "partner", "when": "is_negative", "size": 12}],
        }
        written = payments().drop("is_total", "is_negative")
        write({"p": written}, one_tab(tmp_path / "plain.xlsx", formats=formats))
        write({"p": payments()}, one_tab(tmp_path / "styled.xlsx", formats=formats, **everything))

        def cells(path: Path) -> list[tuple[Any, str]]:
            return [(cell.value, cell.number_format) for row in sheet(path).iter_rows() for cell in row]

        assert cells(tmp_path / "styled.xlsx") == cells(tmp_path / "plain.xlsx")


def _schema_cases() -> list[Any]:
    return [
        pytest.param({"row_styles": [{"when": "flag", "bold": True}]}, "does not carry 'flag'", id="a_when_column_that_is_missing"),
        pytest.param({"row_styles": [{"when": "partner", "bold": True}]}, "not true/false", id="a_when_column_that_is_not_true_false"),
        pytest.param({"cell_styles": [{"column": "nope", "bold": True}]}, "is not on the port", id="a_cell_style_column_that_is_missing"),
        pytest.param(
            {"row_styles": [{"when": "is_total", "bold": True}], "cell_styles": [{"column": "is_total", "bold": True}]},
            "only used to pick styled rows",
            id="a_cell_style_on_a_when_column",
        ),
        pytest.param(
            {"row_styles": [{"when": "is_total", "bold": True}], "formats": [{"column": "is_total", "format": "0"}]},
            "does not carry",
            id="a_format_on_a_when_column",
        ),
        pytest.param({"freeze": "G2"}, "past the tab's", id="freezing_past_the_last_column"),
    ]


class TestRefusedFromTheSchema:
    @pytest.mark.parametrize(("entry", "says"), _schema_cases())
    @pytest.mark.parametrize("rows", [3, 0])
    def test_refused_whether_the_port_has_rows_or_not(self, tmp_path: Path, entry: dict[str, Any], says: str, rows: int) -> None:
        message = refusal(ConfigError, {"p": payments(rows)}, one_tab(tmp_path / "a.xlsx", allow_empty=True, **entry))
        assert says in message and "'Payments'" in message
        assert not (tmp_path / "a.xlsx").exists()

    def test_freezing_one_past_the_last_column_is_allowed(self, tmp_path: Path) -> None:
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", freeze="F2"))


def _config_cases() -> list[Any]:
    return [
        pytest.param({"freeze": "A1"}, "keeps nothing in view", id="freeze_at_A1"),
        pytest.param({"freeze": "b2"}, "in capitals", id="freeze_not_a_cell"),
        pytest.param({"autofilter": True, "table": {}}, "'autofilter' and 'table'", id="a_filter_and_a_table"),
        pytest.param({"header": {"bold": None}}, "styles nothing", id="a_heading_style_that_sets_nothing"),
        pytest.param({"header": {"fill": "blue"}}, "'#DDEBF7'", id="a_colour_not_written_as_hex"),
        pytest.param({"header": {"size": 500}}, "at most 409", id="a_size_too_big"),
        pytest.param({"font": {}}, "states nothing", id="a_font_that_states_nothing"),
        pytest.param({"fit_max_width": 30}, "without 'fit_widths: true'", id="a_cap_with_nothing_fitted"),
        pytest.param({"fit_widths": True, "fit_max_width": 0}, "more than 0", id="a_cap_of_zero"),
        pytest.param(
            {"row_styles": [{"when": "is_total", "fill": "#FFFF00"}, {"when": "is_total", "fill": "#FF0000"}]},
            "set 'fill'",
            id="two_row_styles_on_one_when_setting_one_property_two_ways",
        ),
        pytest.param(
            {"cell_styles": [{"column": "amount", "when": "is_total", "bold": True}, {"column": "amount", "when": "is_total", "bold": False}]},
            "set 'bold'",
            id="two_cell_styles_on_one_column_and_one_when_setting_one_property_two_ways",
        ),
        pytest.param({"cell_styles": [{"bold": True}]}, "neither 'type' and 'column'", id="a_cell_style_on_nothing"),
        pytest.param({"cell_styles": [{"type": "Float64", "column": "amount", "bold": True}]}, "both 'type' and 'column'", id="a_cell_style_on_both"),
        pytest.param({"row_styles": [{"when": "is_total"}]}, "styles nothing", id="a_row_style_that_sets_nothing"),
    ]


class TestRefusedFromTheConfiguration:
    @pytest.mark.parametrize(("entry", "says"), _config_cases())
    def test_refused_before_anything_is_written(self, tmp_path: Path, entry: dict[str, Any], says: str) -> None:
        assert says in refusal(ConfigError, {"p": payments()}, one_tab(tmp_path / "a.xlsx", **entry))
        assert not (tmp_path / "a.xlsx").exists()

    def test_two_rules_setting_one_property_the_same_way_are_allowed(self, tmp_path: Path) -> None:
        rules = [{"when": "is_total", "bold": True}, {"when": "is_negative", "bold": True, "italic": True}]
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", row_styles=rules))
        tab = sheet(tmp_path / "a.xlsx")
        assert [tab.cell(row=row, column=1).font.b for row in (2, 3, 4)] == [False, True, True]


class TestWithOneWorkbookPerValue:
    def test_each_workbook_styles_its_own_rows_and_writes_neither_the_file_nor_the_when_column(self, tmp_path: Path) -> None:
        frame = payments().with_columns(pl.Series("region", ["North", "South", "North"]))
        config = {
            "path": str(tmp_path / "pay_*.xlsx"),
            "file_name_from": "region",
            "sheets": [{"port": "p", "sheet": "Payments", "row_styles": [{"when": "is_total", "bold": True}]}],
        }
        write({"p": frame}, config)
        north, south = sheet(tmp_path / "pay_North.xlsx"), sheet(tmp_path / "pay_South.xlsx")
        assert [cell.value for cell in north[1]] == ["partner", "amount", "count", "is_negative"]
        assert [north.cell(row=row, column=1).font.b for row in (2, 3)] == [False, True]
        assert [south.cell(row=2, column=1).font.b] == [False]


def verdicts(pass_flags: list[bool | None], fail_flags: list[bool | None]) -> pl.DataFrame:
    return pl.DataFrame(
        {"check": [f"c{i}" for i in range(len(pass_flags))], "verdict": ["?"] * len(pass_flags), "is_pass": pass_flags, "is_fail": fail_flags},
        schema={"check": pl.String, "verdict": pl.String, "is_pass": pl.Boolean, "is_fail": pl.Boolean},
    )


GREEN_RED = [
    {"column": "verdict", "when": "is_pass", "font_colour": "#006100"},
    {"column": "verdict", "when": "is_fail", "font_colour": "#9C0006"},
]


class TestRulesPickedByDifferentColumns:
    """Two rules on one column, picked by different columns, clash only on a row where both are true."""

    def colour(self, tab: Any, row: int) -> str | None:
        colour = tab.cell(row=row, column=2).font.color
        return colour.rgb if colour is not None else None

    def test_green_where_one_column_is_true_and_red_where_the_other_is(self, tmp_path: Path) -> None:
        write({"p": verdicts([True, False, None], [False, True, None])}, one_tab(tmp_path / "a.xlsx", cell_styles=GREEN_RED))
        tab = sheet(tmp_path / "a.xlsx")
        assert [self.colour(tab, row) for row in (2, 3)] == ["FF006100", "FF9C0006"]
        assert self.colour(tab, 4) not in ("FF006100", "FF9C0006"), "a null picks no rule"

    def test_a_row_where_both_are_true_stops_the_run_naming_it_and_writes_nothing(self, tmp_path: Path) -> None:
        message = refusal(DataError, {"p": verdicts([True, True], [False, True])}, one_tab(tmp_path / "a.xlsx", cell_styles=GREEN_RED))
        assert "'is_pass'" in message and "'is_fail'" in message and "1 of 2 row(s)" in message and "c1" in message
        assert not (tmp_path / "a.xlsx").exists()

    def test_the_same_holds_for_row_styles(self, tmp_path: Path) -> None:
        rules = [{"when": "is_pass", "fill": "#C6EFCE"}, {"when": "is_fail", "fill": "#FFC7CE"}]
        write({"p": verdicts([True, False], [False, True])}, one_tab(tmp_path / "a.xlsx", row_styles=rules))
        assert "1 of 2 row(s)" in refusal(DataError, {"p": verdicts([True, True], [False, True])}, one_tab(tmp_path / "b.xlsx", row_styles=rules))

    def test_rules_that_set_different_properties_never_clash(self, tmp_path: Path) -> None:
        rules = [{"column": "verdict", "when": "is_pass", "bold": True}, {"column": "verdict", "when": "is_fail", "italic": True}]
        write({"p": verdicts([True], [True])}, one_tab(tmp_path / "a.xlsx", cell_styles=rules))
        cell = sheet(tmp_path / "a.xlsx").cell(row=2, column=2)
        assert cell.font.b and cell.font.i


class TestARuleWithWhenOverridesOneWithout:
    def test_the_rule_without_when_is_the_default_and_the_one_with_when_wins_on_its_rows(self, tmp_path: Path) -> None:
        rules = [
            {"column": "amount", "when": "is_negative", "font_colour": "#9C0006"},
            {"column": "amount", "font_colour": "#000000"},
        ]
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", cell_styles=rules))
        tab = sheet(tmp_path / "a.xlsx")
        assert [tab.cell(row=row, column=2).font.color.rgb for row in (2, 3, 4)] == ["FF000000", "FF9C0006", "FF000000"]

    def test_a_column_rule_still_beats_a_type_rule_with_when(self, tmp_path: Path) -> None:
        rules = [{"type": "Float64", "when": "is_negative", "fill": "#FF0000"}, {"column": "amount", "fill": "#FFFF00"}]
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", cell_styles=rules))
        assert sheet(tmp_path / "a.xlsx").cell(row=3, column=2).fill.fgColor.rgb == "FFFFFF00"


class TestBodyAndHeadingStyles:
    def test_body_styles_every_data_cell_and_no_heading(self, tmp_path: Path) -> None:
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", body={"border": "thin"}))
        tab = sheet(tmp_path / "a.xlsx")
        data = [cell for row in tab.iter_rows(min_row=2) for cell in row]
        assert len(data) == 15 and all(cell.border.left.style == "thin" and cell.border.bottom.style == "thin" for cell in data)
        assert all(cell.border.top.style is None for cell in tab[1])

    def test_an_empty_port_has_no_body_to_style(self, tmp_path: Path) -> None:
        write({"p": payments(0)}, one_tab(tmp_path / "a.xlsx", body={"fill": "#EEEEEE"}, allow_empty=True))
        tab = sheet(tmp_path / "a.xlsx")
        assert tab.max_row == 1 and all(cell.fill.fill_type is None for cell in tab[1])

    def test_a_row_style_beats_body_for_a_property_both_set_and_body_keeps_the_rest(self, tmp_path: Path) -> None:
        write(
            {"p": payments()},
            one_tab(tmp_path / "a.xlsx", body={"fill": "#EEEEEE", "border": "thin"}, row_styles=[{"when": "is_total", "fill": "#FFFF00"}]),
        )
        tab = sheet(tmp_path / "a.xlsx")
        assert tab.cell(row=4, column=1).fill.fgColor.rgb == "FFFFFF00"
        assert tab.cell(row=4, column=1).border.left.style == "thin"
        assert tab.cell(row=2, column=1).fill.fgColor.rgb == "FFEEEEEE"

    def test_a_heading_style_for_one_column_beats_header_there_and_nowhere_else(self, tmp_path: Path) -> None:
        config = one_tab(
            tmp_path / "a.xlsx",
            header={"bold": True, "fill": "#1F4E78", "font_colour": "#FFFFFF"},
            header_styles=[{"column": "count", "fill": "#FFFF00", "font_colour": "#000000"}],
        )
        write({"p": payments()}, config)
        tab = sheet(tmp_path / "a.xlsx")
        fills = {cell.value: cell.fill.fgColor.rgb for cell in tab[1]}
        assert fills == {"partner": "FF1F4E78", "amount": "FF1F4E78", "count": "FFFFFF00", "is_total": "FF1F4E78", "is_negative": "FF1F4E78"}
        assert tab.cell(row=1, column=3).font.b, "what the column's heading style does not set comes from 'header'"
        assert tab.cell(row=2, column=3).fill.fill_type is None, "a heading style never reaches a data cell"

    def test_a_column_heading_style_beats_a_type_heading_style(self, tmp_path: Path) -> None:
        rules = [{"column": "amount", "fill": "#FFFF00"}, {"type": "Float64", "fill": "#DDEBF7"}]
        frame = payments().with_columns(pl.col("amount").alias("fee"))
        write({"p": frame}, one_tab(tmp_path / "a.xlsx", header_styles=rules))
        fills = {cell.value: cell.fill.fgColor.rgb for cell in sheet(tmp_path / "a.xlsx")[1]}
        assert (fills["amount"], fills["fee"]) == ("FFFFFF00", "FFDDEBF7")

    @pytest.mark.parametrize(
        ("entry", "error", "says"),
        [
            pytest.param({"body": {}}, ConfigError, "styles nothing", id="a_body_that_styles_nothing"),
            pytest.param({"header_styles": [{"bold": True}]}, ConfigError, "neither 'type' and 'column'", id="a_heading_rule_on_nothing"),
            pytest.param(
                {"header_styles": [{"column": "count", "bold": True}, {"column": "count", "italic": True}]},
                ConfigError, "two 'header_styles' rules", id="two_heading_rules_for_one_column",
            ),
            pytest.param({"header_styles": [{"column": "nope", "bold": True}]}, ConfigError, "is not on the port", id="a_heading_rule_on_a_missing_column"),
            pytest.param(
                {"row_styles": [{"when": "is_total", "bold": True}], "header_styles": [{"column": "is_total", "bold": True}]},
                ConfigError, "only used to pick styled rows", id="a_heading_rule_on_a_when_column",
            ),
        ],
    )
    def test_refused_before_anything_is_written(self, tmp_path: Path, entry: dict[str, Any], error: type[Exception], says: str) -> None:
        assert says in refusal(error, {"p": payments()}, one_tab(tmp_path / "a.xlsx", **entry))
        assert not (tmp_path / "a.xlsx").exists()


class TestVerticalAlignment:
    def test_valign_sets_where_text_sits_up_and_down_and_left_out_leaves_it(self, tmp_path: Path) -> None:
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", header={"bold": True, "align": "center", "valign": "top"}))
        write({"p": payments()}, one_tab(tmp_path / "b.xlsx", header={"bold": True, "align": "center"}))
        topped, plain = sheet(tmp_path / "a.xlsx"), sheet(tmp_path / "b.xlsx")
        assert {(cell.alignment.horizontal, cell.alignment.vertical) for cell in topped[1]} == {("center", "top")}
        assert {(cell.alignment.horizontal, cell.alignment.vertical) for cell in plain[1]} == {("center", None)}
        assert {cell.alignment.vertical for row in topped.iter_rows(min_row=2) for cell in row} == {None}

    def test_valign_keeps_a_wrap_set_before_it(self, tmp_path: Path) -> None:
        write({"p": payments()}, one_tab(tmp_path / "a.xlsx", wrap=[{"column": "partner"}], cell_styles=[{"column": "partner", "valign": "center"}]))
        cell = sheet(tmp_path / "a.xlsx")["A2"]
        assert cell.alignment.wrap_text and cell.alignment.vertical == "center"
