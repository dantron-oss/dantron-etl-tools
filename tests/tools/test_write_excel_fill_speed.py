"""write_excel 'template_tab: fill': how often the template is read, and the scan of a tab's cells.

The rules pinned here, each with its mirror:

- Filling a tab reads the template in full twice: once for the checks before anything is written,
  and once to write it. The checks before writing use the template just opened to write, not a
  copy read again, and so does the note on what 'accept_template_losses' dropped. Its mirror: a
  template with no tab filled and no template cell named is read in full once, to write.
- A cell holding a formula that spills (cm) or a picture in a cell (vm) is found, also in a tab
  written with a namespace prefix. Its mirror: the same characters inside a cell's text are not.
- A fill of 5,000 rows into a workbook holding a 5,000-row tab of formulas and a pivot finishes in
  well under a minute. The bound is loose on purpose: it catches a run that takes many times longer.
"""

import io
import re
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest
import xlsxwriter

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

PIVOT_TEMPLATE = Path(__file__).parent.parent / "fixtures" / "pivot_saved_by_excel.xlsx"
ROWS = pl.DataFrame({"account": ["4000", "1000"], "region": ["North", "South"], "amount": [1234.56, -5.5]})


def template(path: Path, cell_xml: bytes | None = None, prefixed: bool = False) -> Path:
    """Detail: headings and last month's rows, with `cell_xml` put in as cell H2, and every element of the tab, the cell's too, written with the prefix x: if asked."""
    made = io.BytesIO()
    with xlsxwriter.Workbook(made) as book:
        detail = book.add_worksheet("Detail")
        detail.write_row(0, 0, ["account", "region", "amount"])
        detail.write_row(1, 0, ["9999", "Old", 1.0])
        detail.write_string("I1", "Rate")
    out = io.BytesIO()
    with zipfile.ZipFile(made) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                if cell_xml is not None:
                    data = re.sub(rb"(<row r=\"2\"[^>]*>.*?)(</row>)", lambda found: found.group(1) + cell_xml + found.group(2), data, count=1, flags=re.DOTALL)
                    assert cell_xml in data
                if prefixed:
                    data = re.sub(rb"<(/?)([A-Za-z])", rb"<\1x:\2", data)
                    data = data.replace(b'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"', b'xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main"')
                    assert b"<x:sheetData>" in data
            target.writestr(item.filename, data)
    path.write_bytes(out.getvalue())
    return path


def fill(tmp_path: Path, made: Path, **extra: Any) -> Path:
    out = tmp_path / "out.xlsx"
    sheet = {"port": "rows", "sheet": "Detail", "template_tab": "fill", "clear": ["A2:C"]}
    run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(out), "template": str(made), "sheets": [sheet], **extra})
    return out


@pytest.fixture
def full_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each time a workbook is read in full, its path: not read only, and not for its saved values."""
    reads: list[str] = []
    real = openpyxl.load_workbook

    def counted(path: Any, *args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("read_only") and not kwargs.get("data_only"):
            reads.append(Path(path).name)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(openpyxl, "load_workbook", counted)
    return reads


class TestTheTemplateIsReadOnceToCheckAndOnceToWrite:
    def test_a_filled_tab(self, tmp_path: Path, full_reads: list[str]) -> None:
        out = fill(tmp_path, template(tmp_path / "t.xlsx"))
        assert full_reads == ["t.xlsx", "t.xlsx"]
        assert openpyxl.load_workbook(out)["Detail"]["A3"].value == "1000"

    def test_a_filled_tab_with_losses_accepted_and_a_note_on_what_was_dropped(self, tmp_path: Path, full_reads: list[str]) -> None:
        made = template(tmp_path / "t.xlsx")
        with zipfile.ZipFile(made) as source:
            parts = {name: source.read(name) for name in source.namelist()}
        parts["xl/worksheets/sheet1.xml"] = parts["xl/worksheets/sheet1.xml"].replace(b"</sheetData>", b'</sheetData><sortState ref="A2:C2"/>', 1)
        with zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as target:
            for name, data in parts.items():
                target.writestr(name, data)
        out = tmp_path / "out.xlsx"
        sheet = {"port": "rows", "sheet": "Detail", "template_tab": "fill", "clear": ["A2:C"]}
        result = run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(out), "template": str(made), "sheets": [sheet], "accept_template_losses": ["saved_sort"]})
        assert full_reads == ["t.xlsx", "t.xlsx"]
        assert result.notes == ("write_excel dropped from template tab 'Detail', as 'accept_template_losses' allows: a saved sort",)

    def test_the_mirror_no_tab_filled_reads_it_once_to_write(self, tmp_path: Path, full_reads: list[str]) -> None:
        made = template(tmp_path / "t.xlsx")
        run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(tmp_path / "out.xlsx"), "template": str(made), "sheets": [{"port": "rows", "sheet": "New"}]})
        assert full_reads == ["t.xlsx"]


class TestTheCellsAreScanned:
    @pytest.mark.parametrize("prefixed", [False, True], ids=["plain", "prefixed"])
    @pytest.mark.parametrize(
        ("cell", "says"),
        [
            (b'<c r="H2" cm="1"><f t="array" ref="H2:H3">I2:I3*2</f><v>0</v></c>', "a dynamic array\\), which cannot be accepted"),
            (b'<c r="H2" t="e" vm="1"><v>#VALUE!</v></c>', "a picture in a cell or a linked data type \\(list pictures_in_cells"),
        ],
        ids=["spilling", "picture-in-cell"],
    )
    def test_a_marked_cell_is_found(self, tmp_path: Path, cell: bytes, says: str, prefixed: bool) -> None:
        with pytest.raises(ConfigError, match=says):
            fill(tmp_path, template(tmp_path / "t.xlsx", cell, prefixed=prefixed))
        assert not (tmp_path / "out.xlsx").exists()

    @pytest.mark.parametrize("prefixed", [False, True], ids=["plain", "prefixed"])
    def test_the_mirror_the_same_characters_in_a_cells_text_are_not(self, tmp_path: Path, prefixed: bool) -> None:
        cell = b'<c r="H2" t="inlineStr"><is><t>&lt;c cm="1" vm="1"&gt; c cm="1"</t></is></c>'
        out = fill(tmp_path, template(tmp_path / "t.xlsx", cell, prefixed=prefixed))
        assert openpyxl.load_workbook(out)["Detail"]["H2"].value == '<c cm="1" vm="1"> c cm="1"'


def test_a_fill_of_5000_rows_beside_a_tab_of_formulas_and_a_pivot_is_quick(tmp_path: Path) -> None:
    book = openpyxl.load_workbook(PIVOT_TEMPLATE)
    calc = book.create_sheet("Calc")
    calc.append([f"c{column}" for column in range(15)])
    for row in range(2, 5002):
        calc.append([row, *(f"=Data!D{row % 20 + 2}*{column}+A{row}" for column in range(1, 15))])
    made = tmp_path / "t.xlsx"
    book.save(made)
    rows = pl.DataFrame(
        {
            "Date": [date(2026, 1, 1) + timedelta(days=index % 90) for index in range(5000)],
            "Region": ["North" if index % 2 else "South" for index in range(5000)],
            "Product": ["Widget" if index % 3 else "Gadget" for index in range(5000)],
            "Amount": [float(index % 97) + 0.25 for index in range(5000)],
        }
    )
    sheet = {"port": "rows", "sheet": "Data", "template_tab": "fill", "clear": ["A2:D"]}
    config = {"path": str(tmp_path / "out.xlsx"), "template": str(made), "pivots": {"refresh_on_open": True}, "sheets": [sheet]}
    began = time.perf_counter()
    run_tool(WriteExcel(), Ports({"rows": rows}), config)
    took = time.perf_counter() - began
    assert took < 60, f"a fill of 5,000 rows took {took:.1f}s"
    written = openpyxl.load_workbook(tmp_path / "out.xlsx")
    assert written["Data"]["D5001"].value == 4999 % 97 + 0.25 and written["Calc"]["B2"].value == "=Data!D4*1+A2"
