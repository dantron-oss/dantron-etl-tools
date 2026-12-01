"""write_excel saves each formula's figure in its cell whichever XML writer openpyxl uses.

openpyxl writes through lxml when lxml is installed and through its own writer otherwise, and the
two write an empty value differently (<v></v> and <v/>). The same workbook is written once with
each, in a fresh interpreter, since openpyxl picks its writer when it is first imported, and both
files must hold the same figures. A workbook written onto a template keeps the template's date
made, and its properties stay readable XML. A formula cell whose figure cannot be saved stops the save.
"""

import json
import os
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

import pytest

from dantron_etl.tools._workbook_file import _with_saved_values

_WRITE = """
import json, sys
import openpyxl, openpyxl.xml
import polars as pl
from dantron_etl.authoring import Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

path, template = sys.argv[1], sys.argv[2] or None
lines = pl.DataFrame({"code": ["A1", "B2", "Total"], "amount": [1.5, 2.0, 3.5], "segment": ["Retail", "Trade", "Retail"], "is_total": [False, False, True]})
accounts = pl.DataFrame({"code": ["A1", "B2"], "segment": ["Retail", "Trade"]})
run_tool(WriteExcel(), Ports({"lines": lines, "accounts": accounts}), {"path": path, "template": template, "sheets": [
    {"port": "lines", "sheet": "Lines", "formulas": [
        {"column": "amount", "when": "is_total", "total": "sum"},
        {"column": "segment", "lookup": {"port": "accounts", "match": "code", "column": "segment", "default_text": "Retail"}},
    ]},
    {"port": "accounts", "sheet": "Accounts"},
]})
sheet = openpyxl.load_workbook(path, data_only=True)["Lines"]
print(json.dumps({"lxml": openpyxl.xml.LXML, "cells": [[cell.value for cell in row] for row in sheet.iter_rows()]}))
"""


def written_with(lxml: bool, path: Path, template: Path | None = None) -> dict:
    environment = {**os.environ, "OPENPYXL_LXML": str(lxml)}
    done = subprocess.run([sys.executable, "-c", _WRITE, str(path), str(template or "")], env=environment, capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


def test_both_writers_save_every_formulas_figure(tmp_path: Path) -> None:
    pytest.importorskip("lxml")
    with_lxml, without = written_with(True, tmp_path / "lxml.xlsx"), written_with(False, tmp_path / "plain.xlsx")
    assert (with_lxml["lxml"], without["lxml"]) == (True, False)
    expected = [["code", "amount", "segment"], ["A1", 1.5, "Retail"], ["B2", 2.0, "Trade"], ["Total", 3.5, "Retail"]]
    assert with_lxml["cells"] == without["cells"] == expected


@pytest.mark.parametrize("lxml", [True, False])
def test_onto_a_template_the_date_made_is_the_templates_and_the_properties_are_readable(tmp_path: Path, lxml: bool) -> None:
    import openpyxl

    if lxml:
        pytest.importorskip("lxml")
    template, book = tmp_path / "template.xlsx", openpyxl.Workbook()
    book.active.title = "Cover"
    book.properties.created = datetime(2020, 1, 2, 3, 4, 5)
    book.save(template)
    written_with(lxml, tmp_path / "out.xlsx", template)
    names = {"dcterms": "http://purl.org/dc/terms/"}
    created = [
        ElementTree.fromstring(zipfile.ZipFile(path).read("docProps/core.xml")).findtext("dcterms:created", namespaces=names)
        for path in (template, tmp_path / "out.xlsx")
    ]
    assert created == ["2020-01-02T03:04:05Z", "2020-01-02T03:04:05Z"]


@pytest.mark.parametrize("empty", [b"<v/>", b"<v />", b"<v></v>"])
def test_each_way_of_writing_an_empty_value_is_filled(empty: bytes) -> None:
    sheet = b'<row r="2"><c r="B2" s="1"><f>A2*2</f>' + empty + b'</c><c r="C2"><f>A2</f>' + empty + b"</c></row>"
    assert _with_saved_values(sheet, {"B2": 3.0, "C2": "a&b"}) == (
        b'<row r="2"><c r="B2" s="1"><f>A2*2</f><v>3.0</v></c><c t="str" r="C2"><f>A2</f><v>a&amp;b</v></c></row>'
    )


def test_a_figure_that_cannot_be_saved_stops_the_save() -> None:
    with pytest.raises(RuntimeError, match="B3"):
        _with_saved_values(b'<c r="B2"><f>A2</f><v></v></c>', {"B2": 1.0, "B3": 2.0})
