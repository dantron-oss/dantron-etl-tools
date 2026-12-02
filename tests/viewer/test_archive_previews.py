"""The viewer shows a file inside a zip archive as the step reads it: from the archive, never unpacked.

The rules pinned here, each with its mirror:

- A csv inside an archive previews as the same table as the same file on disk; a workbook inside one
  shows its sheets and first rows.
- What is known about it comes from the archive's list of files: there, with its size, or not there,
  saying whether the archive or the file inside is missing.
- Nothing is unpacked: the archive's folder holds only the archive afterwards.
- Opening it in a file manager opens the archive, not a path into it.
"""

import io
import os
import zipfile
from pathlib import Path

import xlsxwriter

from dantron_etl.viewer.files import NamedFile, facts, preview
from dantron_etl.viewer.server import _target

CSV = b"account,amount\n4000,1234.56\n1000,-1234.56\n"


def zipped(path: Path, members: dict[str, bytes]) -> Path:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    path.write_bytes(packed.getvalue())
    return path


def named(path: str) -> NamedFile:
    return NamedFile("read", "path", "read_csv", path, path, {"delimiter": ",", "has_header": True})


def test_a_csv_inside_an_archive_previews_as_the_file_on_disk(tmp_path: Path) -> None:
    (tmp_path / "ledger.csv").write_bytes(CSV)
    archive = zipped(tmp_path / "sent.zip", {"reports/ledger.csv": CSV})
    shown = preview(named(f"{archive}!reports/ledger.csv"))
    on_disk = preview(named(str(tmp_path / "ledger.csv")))
    assert shown["kind"] == on_disk["kind"] == "table"
    assert (shown["columns"], shown["rows"]) == (on_disk["columns"], on_disk["rows"]) == (
        ["account", "amount"],
        [["4000", "1234.56"], ["1000", "-1234.56"]],
    )
    assert sorted(os.listdir(tmp_path)) == ["ledger.csv", "sent.zip"]


def test_a_workbook_inside_an_archive_shows_its_sheets(tmp_path: Path) -> None:
    book = io.BytesIO()
    with xlsxwriter.Workbook(book, {"in_memory": True}) as workbook:
        workbook.add_worksheet("Ledger").write_row(0, 0, ["account", "amount"])
    archive = zipped(tmp_path / "sent.zip", {"ledger.xlsx": book.getvalue()})
    shown = preview(named(f"{archive}!ledger.xlsx"))
    assert (shown["kind"], shown["sheets"], shown["rows"]) == ("workbook", ["Ledger"], [["account", "amount"]])


def test_a_missing_file_inside_or_a_missing_archive_has_nothing_to_show(tmp_path: Path) -> None:
    archive = zipped(tmp_path / "sent.zip", {"ledger.csv": CSV})
    assert preview(named(f"{archive}!other.csv"))["note"] == "The archive holds no file other.csv to show."
    assert "no archive here" in preview(named(f"{tmp_path}/none.zip!ledger.csv"))["note"]


def test_facts_come_from_the_archive_list_of_files(tmp_path: Path) -> None:
    archive = zipped(tmp_path / "sent.zip", {"ledger.csv": CSV})
    there = facts(named(f"{archive}!ledger.csv"), tmp_path)
    assert (there["exists"], there["size"], there["can_preview"]) == (True, len(CSV), True)
    assert "inside the zip archive" in there["said"][0]
    missing = facts(named(f"{archive}!other.csv"), tmp_path)
    assert missing["exists"] is False and "holds no file other.csv" in missing["said"][0]
    nowhere = facts(named(f"{tmp_path}/none.zip!ledger.csv"), tmp_path)
    assert nowhere["exists"] is False and "There is no archive at" in nowhere["said"][0]


def test_opening_it_opens_the_archive(tmp_path: Path) -> None:
    archive = zipped(tmp_path / "sent.zip", {"ledger.csv": CSV})
    target = _target(named(f"{archive}!ledger.csv"))
    assert (target.path, target.exists) == (os.path.realpath(archive), True)


def test_a_damaged_archive_has_nothing_to_show_and_says_why(tmp_path: Path) -> None:
    archive = zipped(tmp_path / "sent.zip", {"ledger.csv": CSV * 50})
    raw = bytearray(archive.read_bytes())
    start = raw.index(b"PK\x03\x04") + 30 + len("ledger.csv")
    raw[start : start + 20] = bytes(20)  # the packed bytes no longer unpack
    archive.write_bytes(bytes(raw))
    assert "damaged" in preview(named(f"{archive}!ledger.csv"))["note"]
