"""write_excel 'accept_template_losses': what a filled template tab may lose, listed by name.

Every template here is synthetic, built by the test with xlsxwriter, and with threaded comments
written into the file's XML by hand.

The rules pinned here, each with its mirror:

- A tab to fill holding threaded comments is refused, and the refusal names 'threaded_comments' as
  the name to list. Listed in 'accept_template_losses', the tab is filled: the threaded comments are
  dropped, the old-style note on the same cell stays, and the run's note says what was dropped from
  which tab. Listing another name does not accept it.
- Each kind of loss refused today is refused with the name to list, and listing that name fills the
  tab. A tab holding two kinds is refused while either one is not listed, naming only that one.
- A listed kind the tab does not hold leaves no note.
- A formula that spills cannot be accepted: the refusal says so, and 'spilling_formulas' is not a
  name the setting takes. An unknown name is refused at load.
- The setting with no tab filled in place is refused at load; without the setting, a fill of a tab
  holding nothing lost runs as before, with no note.
"""

import io
import struct
import zipfile
import zlib
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest
import xlsxwriter

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.config import apply_defaults, validate_against_template
from dantron_etl.tools.write_excel import WriteExcel

ROWS = pl.DataFrame({"account": ["4000", "1000"], "region": ["North", "South"], "amount": [1234.56, -5.5]})

_THREADED = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    b'<ThreadedComments xmlns="http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments" '
    b'xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    b'<threadedComment ref="I1" dT="2026-01-05T10:00:00.00" personId="{00000000-0000-0000-0000-000000000001}" '
    b'id="{00000000-0000-0000-0000-000000000002}"><text>Agreed with Partner A</text></threadedComment>'
    b"</ThreadedComments>"
)
_PERSONS = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    b'<personList xmlns="http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments" '
    b'xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    b'<person displayName="Reviewer" id="{00000000-0000-0000-0000-000000000001}" userId="Reviewer" providerId="None"/>'
    b"</personList>"
)


def _png(path: Path) -> Path:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b""))
    return path


def template(path: Path, *extras: str) -> Path:
    """Detail: headings, last month's rows and a note on I1, with each of `extras` on it too.

    'threaded' adds a threaded comment on I1, written into the file's XML as a spreadsheet saves it."""
    logo = _png(path.parent / "logo.png")
    made = io.BytesIO()
    with xlsxwriter.Workbook(made) as book:
        detail = book.add_worksheet("Detail")
        detail.write_row(0, 0, ["account", "region", "amount"])
        detail.write_row(1, 0, ["9999", "Old", 1.0])
        detail.write_string("I1", "Rate")
        detail.write_comment("I1", "[Threaded comment] Agreed with Partner A")
        for extra in extras:
            if extra == "textbox":
                detail.insert_textbox("M20", "Read me")
            elif extra == "button":
                detail.insert_button("M30", {"caption": "Go"})
            elif extra == "sparkline":
                detail.add_sparkline("G2", {"range": "Detail!C2:C4"})
            elif extra == "header_picture":
                detail.set_header("&L&G", {"image_left": str(logo)})
            elif extra == "background":
                detail.set_background(str(logo))
            elif extra == "ignored_errors":
                detail.ignore_errors({"number_stored_as_text": "A1:A50"})
            elif extra == "spill":
                detail.write_dynamic_array_formula("H2:H3", "=I2:I3*2", None, 0.4)
    parts = {}
    with zipfile.ZipFile(made) as source:
        for name in source.namelist():
            parts[name] = source.read(name)
    if "threaded" in extras:
        parts["xl/threadedComments/threadedComment1.xml"] = _THREADED
        parts["xl/persons/person.xml"] = _PERSONS
        rels = "xl/worksheets/_rels/sheet1.xml.rels"
        parts[rels] = parts[rels].replace(
            b"</Relationships>",
            b'<Relationship Id="rId90" Type="http://schemas.microsoft.com/office/2017/10/relationships/threadedComment" '
            b'Target="../threadedComments/threadedComment1.xml"/></Relationships>',
        )
        book_rels = "xl/_rels/workbook.xml.rels"
        parts[book_rels] = parts[book_rels].replace(
            b"</Relationships>",
            b'<Relationship Id="rId91" Type="http://schemas.microsoft.com/office/2017/10/relationships/person" '
            b'Target="persons/person.xml"/></Relationships>',
        )
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            b"</Types>",
            b'<Override PartName="/xl/threadedComments/threadedComment1.xml" ContentType="application/vnd.ms-excel.threadedcomments+xml"/>'
            b'<Override PartName="/xl/persons/person.xml" ContentType="application/vnd.ms-excel.person+xml"/></Types>',
        )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in parts.items():
            target.writestr(name, data)
    path.write_bytes(out.getvalue())
    return path


def fill(tmp_path: Path, made: Path, **extra: Any) -> tuple[Path, Ports]:
    out = tmp_path / "out.xlsx"
    sheet = {"port": "rows", "sheet": "Detail", "template_tab": "fill", "clear": ["A2:C"]}
    result = run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(out), "template": str(made), "sheets": [sheet], **extra})
    return out, result


def at_load(config: dict[str, Any]) -> None:
    """Check a configuration as the loader does: against the template, then with validate_config."""
    tool = WriteExcel()
    validate_against_template(tool.config_template(), config)
    tool.validate_config(apply_defaults(tool.config_template(), config))


class TestThreadedComments:
    def test_refused_without_the_setting_naming_the_name_to_list(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx", "threaded")
        with pytest.raises(ConfigError, match="threaded comments, with replies \\(list threaded_comments in 'accept_template_losses'"):
            fill(tmp_path, made)
        assert not (tmp_path / "out.xlsx").exists()

    def test_accepted_they_are_dropped_the_note_stays_and_the_run_says_so(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx", "threaded")
        out, result = fill(tmp_path, made, accept_template_losses=["threaded_comments"])
        with zipfile.ZipFile(out) as written:
            assert not [name for name in written.namelist() if "threaded" in name.lower()]
        tab = openpyxl.load_workbook(out)["Detail"]
        assert [[cell.value for cell in row] for row in tab["A2:C3"]] == [["4000", "North", 1234.56], ["1000", "South", -5.5]]
        assert tab["I1"].comment.text == "[Threaded comment] Agreed with Partner A"
        assert result.notes == ("write_excel dropped from template tab 'Detail', as 'accept_template_losses' allows: threaded comments, with replies",)

    def test_listing_another_name_does_not_accept_them(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx", "threaded")
        with pytest.raises(ConfigError, match="list threaded_comments in"):
            fill(tmp_path, made, accept_template_losses=["ignored_errors"])
        assert not (tmp_path / "out.xlsx").exists()


@pytest.mark.parametrize(
    ("extra", "name"),
    [
        ("threaded", "threaded_comments"),
        ("textbox", "shapes"),
        ("button", "form_controls"),
        ("sparkline", "newer_features"),
        ("header_picture", "header_footer_pictures"),
        ("background", "background_picture"),
        ("ignored_errors", "ignored_errors"),
    ],
)
def test_each_refusal_names_its_kind_and_listing_it_fills_the_tab(tmp_path: Path, extra: str, name: str) -> None:
    made = template(tmp_path / "t.xlsx", extra)
    with pytest.raises(ConfigError, match=f"cannot fill template tab 'Detail'.*\\(list {name} in 'accept_template_losses' to drop it\\)"):
        fill(tmp_path, made)
    out, result = fill(tmp_path, made, accept_template_losses=[name])
    assert openpyxl.load_workbook(out)["Detail"]["A2"].value == "4000"
    assert len(result.notes) == 1 and "dropped from template tab 'Detail'" in result.notes[0]


class TestTwoKindsOnOneTab:
    def test_refused_while_either_is_not_listed_naming_only_that_one(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx", "threaded", "ignored_errors")
        for listed, missing, gone in (("threaded_comments", "ignored_errors", "threaded_comments"), ("ignored_errors", "threaded_comments", "ignored_errors")):
            with pytest.raises(ConfigError, match=f"list {missing} in") as refused:
                fill(tmp_path, made, accept_template_losses=[listed])
            assert f"list {gone} in" not in str(refused.value)
        out, result = fill(tmp_path, made, accept_template_losses=["ignored_errors", "threaded_comments"])
        assert out.exists()
        assert "threaded comments, with replies" in result.notes[0] and "error warnings" in result.notes[0]


def test_a_listed_kind_the_tab_does_not_hold_leaves_no_note(tmp_path: Path) -> None:
    out, result = fill(tmp_path, template(tmp_path / "t.xlsx"), accept_template_losses=["threaded_comments"])
    assert out.exists() and result.notes == ()


def test_without_the_setting_a_tab_holding_nothing_lost_fills_as_before(tmp_path: Path) -> None:
    out, result = fill(tmp_path, template(tmp_path / "t.xlsx"))
    assert openpyxl.load_workbook(out)["Detail"]["A3"].value == "1000" and result.notes == ()


class TestSpillingFormulas:
    def test_a_spilling_formula_is_refused_as_one_that_cannot_be_accepted(self, tmp_path: Path) -> None:
        made = template(tmp_path / "t.xlsx", "spill")
        with pytest.raises(ConfigError, match="a dynamic array\\), which cannot be accepted") as refused:
            fill(tmp_path, made, accept_template_losses=["threaded_comments"])
        assert "list spilling_formulas" not in str(refused.value)

    def test_spilling_formulas_is_not_a_name_the_setting_takes(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="accept_template_losses.*'spilling_formulas'"):
            at_load(_config(tmp_path, ["spilling_formulas"]))


def _config(tmp_path: Path, accepted: list[str], fill_entry: bool = True) -> dict[str, Any]:
    made = template(tmp_path / "t.xlsx")
    sheet = {"port": "rows", "sheet": "Detail", **({"template_tab": "fill"} if fill_entry else {})}
    return {"path": str(tmp_path / "o.xlsx"), "template": str(made), "overwrite": True, "sheets": [sheet], "accept_template_losses": accepted}


class TestRefusedAtLoad:
    def test_an_unknown_name_is_refused_and_a_known_one_is_not(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="'threaded_comment'.*must be one of"):
            at_load(_config(tmp_path, ["threaded_comment"]))
        at_load(_config(tmp_path, ["threaded_comments"]))

    def test_the_setting_with_no_tab_filled_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="'accept_template_losses' \\(threaded_comments\\) with no tab filled"):
            at_load(_config(tmp_path, ["threaded_comments"], fill_entry=False))
