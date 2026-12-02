"""write_excel on a template: 'keep_template_tabs' and 'template_values_only'.

The rules pinned here, each with its mirror:

- 'keep_template_tabs' keeps the listed template tabs and leaves out the others the step does not
  write; left out, every template tab stays. A tab the step writes is written whether listed or not.
- A listed tab the template does not have is refused at load, naming the tabs it has.
- 'template_values_only' writes each formula on a template tab that stays as its saved result, a
  plain value; without it the formula stays a formula.
- A formula with no saved result, or an error, is refused before any file is written, naming it;
  one on a tab the step replaces, or one left out, does not matter.
- A formula whose saved result is empty text (its cell marked 't="str"', 's' or 'inlineStr', with an
  empty value, '<v/>', '<v></v>' or none) has a result: it is written as an empty cell, and is not
  counted as an error. Its mirror, a formula with no 't' and an empty or missing value, is still
  refused as having no saved result.
- Either setting with no template is refused.
"""

import io
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest
import xlsxwriter

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

ROWS = pl.DataFrame({"code": ["A1"], "amount": [1.5]})


def template(path: Path, *, broken: str | None = None) -> Path:
    """Cover (a formula with a saved result), Rates (one too), Old (no formula); `broken` a tab whose formula has no result."""
    with xlsxwriter.Workbook(str(path)) as book:
        for name, saved in (("Cover", 30), ("Rates", 0.25), ("Old", None)):
            sheet = book.add_worksheet(name)
            sheet.write_string(0, 0, f"{name} label")
            if saved is not None:
                sheet.write_formula(1, 1, "=SUM(10,20)" if name == "Cover" else "=1/4", None, saved)
        if broken is not None:
            sheet = book.add_worksheet(broken)
            sheet.write_formula(0, 0, "=1+1", None, "")
    return path


def write(tmp_path: Path, made: Path, **extra: Any) -> Any:
    out = tmp_path / "out.xlsx"
    run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(out), "template": str(made), "sheets": [{"port": "rows", "sheet": "Figures"}], **extra})
    return openpyxl.load_workbook(out)


class TestKeepTemplateTabs:
    def test_the_listed_tabs_stay_and_the_others_go_and_without_it_all_stay(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx")
        assert write(tmp_path, made, keep_template_tabs=["Cover"]).sheetnames == ["Cover", "Figures"]
        assert write(tmp_path, made, overwrite=True).sheetnames == ["Cover", "Rates", "Old", "Figures"]

    def test_a_tab_the_step_writes_is_written_whether_listed_or_not(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx")
        out = tmp_path / "out.xlsx"
        run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(out), "template": str(made), "overwrite": True, "keep_template_tabs": ["Cover"], "sheets": [{"port": "rows", "sheet": "Old"}]})
        book = openpyxl.load_workbook(out)
        assert book.sheetnames == ["Cover", "Old"]
        assert book["Old"]["A2"].value == "A1"

    def test_a_tab_the_template_does_not_have_is_refused_at_load(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx")
        with pytest.raises(ConfigError, match="'Summary'.*Cover, Rates, Old"):
            WriteExcel().validate_config({"path": str(tmp_path / "o.xlsx"), "template": str(made), "keep_template_tabs": ["Summary"], "sheets": [], "overwrite": False})


class TestTemplateValuesOnly:
    def test_each_formula_that_stays_is_its_saved_value_and_without_it_a_formula(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx")
        book = write(tmp_path, made, template_values_only=True)
        assert (book["Cover"]["B2"].value, book["Rates"]["B2"].value, book["Cover"]["A1"].value) == (30, 0.25, "Cover label")
        assert write(tmp_path, made, overwrite=True)["Cover"]["B2"].value == "=SUM(10,20)"

    def test_a_formula_with_no_saved_result_is_refused_before_any_file(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx", broken="Draft")
        with pytest.raises(DataError, match="cell A1 on template tab 'Draft'.*no saved result"):
            write(tmp_path, made, template_values_only=True)
        assert not (tmp_path / "out.xlsx").exists()

    def test_with_a_file_per_value_it_is_refused_before_the_first_file(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx", broken="Draft")
        rows = pl.DataFrame({"partner": ["A", "B"], "tab": ["Draft", "Other"], "amount": [1.0, 2.0]})
        config = {
            "path": str(tmp_path / "p_*.xlsx"), "file_name_from": "partner", "template": str(made), "template_values_only": True,
            "sheets": [{"port": "rows", "sheet": "*", "sheet_name_from": "tab"}],
        }
        with pytest.raises(DataError, match="'Draft'"):
            run_tool(WriteExcel(), Ports({"rows": rows}), config)
        assert sorted(path.name for path in tmp_path.glob("p_*")) == []

    def test_a_saved_error_is_refused(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            book.add_worksheet("Cover").write_formula(0, 0, "=NA()", None, "#N/A")
        with pytest.raises(DataError, match="the error #N/A"):
            write(tmp_path, made, template_values_only=True)

    def test_a_broken_formula_on_a_tab_left_out_or_replaced_does_not_matter(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx", broken="Draft")
        assert "Draft" not in write(tmp_path, made, template_values_only=True, keep_template_tabs=["Cover", "Rates"]).sheetnames
        out = tmp_path / "replaced.xlsx"
        run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(out), "template": str(made), "overwrite": True, "template_values_only": True, "sheets": [{"port": "rows", "sheet": "Draft"}]})
        assert openpyxl.load_workbook(out)["Draft"]["A2"].value == "A1"


def _with_cell(path: Path, cell: bytes) -> Path:
    """A template whose tab 'Cover' holds, at B2, the cell XML given, written into the sheet by hand.

    The workbook is made by xlsxwriter with a placeholder formula at B2; its XML is then swapped for
    `cell`, so the test states exactly what a spreadsheet saved."""
    made = io.BytesIO()
    with xlsxwriter.Workbook(made) as book:
        sheet = book.add_worksheet("Cover")
        sheet.write_string(0, 0, "Cover label")
        sheet.write_formula(1, 1, "=1+1", None, 2)
    parts = {}
    with zipfile.ZipFile(made) as source:
        for name in source.namelist():
            parts[name] = source.read(name)
    placeholder = b'<c r="B2"><f>1+1</f><v>2</v></c>'
    assert placeholder in parts["xl/worksheets/sheet1.xml"]
    parts["xl/worksheets/sheet1.xml"] = parts["xl/worksheets/sheet1.xml"].replace(placeholder, cell)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in parts.items():
            target.writestr(name, data)
    path.write_bytes(out.getvalue())
    return path


_FORMULA = b'<f>IF(1&gt;0,"",1)</f>'


class TestAFormulaThatSavedEmptyText:
    @pytest.mark.parametrize(
        "cell",
        [
            b'<c r="B2" t="str">' + _FORMULA + b"<v></v></c>",
            b'<c r="B2" t="str">' + _FORMULA + b"<v/></c>",
            b'<c r="B2" t="str">' + _FORMULA + b"</c>",
            b'<c r="B2" t="inlineStr">' + _FORMULA + b"</c>",
            b'<c r="B2" t="s">' + _FORMULA + b"</c>",
        ],
        ids=["str, v pair", "str, v alone", "str, no v", "inlineStr", "shared string"],
    )
    def test_it_is_written_as_an_empty_cell_and_not_counted_as_an_error(self, tmp_path: Path, cell: bytes) -> None:
        made = _with_cell(tmp_path / "t.xlsx", cell)
        out = tmp_path / "out.xlsx"
        result = run_tool(
            WriteExcel(),
            Ports({"rows": ROWS}),
            {"path": str(out), "template": str(made), "template_values_only": True, "template_formula_errors": "blank", "sheets": [{"port": "rows", "sheet": "Figures"}]},
        )
        book = openpyxl.load_workbook(out)
        assert (book["Cover"]["B2"].value, book["Cover"]["A1"].value) == (None, "Cover label")
        assert result.notes == ()

    @pytest.mark.parametrize(
        "cell",
        [b'<c r="B2">' + _FORMULA + b"<v></v></c>", b'<c r="B2">' + _FORMULA + b"<v/></c>", b'<c r="B2">' + _FORMULA + b"</c>"],
        ids=["v pair", "v alone", "no v"],
    )
    def test_a_formula_not_marked_as_text_with_no_value_is_still_refused(self, tmp_path: Path, cell: bytes) -> None:
        made = _with_cell(tmp_path / "t.xlsx", cell)
        with pytest.raises(DataError, match="cell B2 on template tab 'Cover'.*no saved result"):
            write(tmp_path, made, template_values_only=True)
        assert not (tmp_path / "out.xlsx").exists()

    def test_a_text_result_that_is_not_empty_is_written_as_that_text(self, tmp_path: Path) -> None:
        made = _with_cell(tmp_path / "t.xlsx", b'<c r="B2" t="str">' + _FORMULA + b"<v>North</v></c>")
        assert write(tmp_path, made, template_values_only=True)["Cover"]["B2"].value == "North"


@pytest.mark.parametrize("setting", [{"keep_template_tabs": ["Cover"]}, {"template_values_only": True}], ids=["keep", "values_only"])
def test_either_setting_with_no_template_is_refused(tmp_path: Path, setting: dict[str, Any]) -> None:
    with pytest.raises(ConfigError, match="no 'template'"):
        run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(tmp_path / "o.xlsx"), "sheets": [{"port": "rows", "sheet": "Figures"}], **setting})
