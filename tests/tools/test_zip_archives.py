"""A file inside a zip archive, named 'sent/2026-03.zip!reports/ledger.xlsx', is read where it sits.

Every archive here is built by the test, with synthetic rows. The rules pinned here, each with its mirror:

- The path splits at the first '.zip!', in any capitals; a path without one is a plain path, '!' or not.
- read_csv, read_excel and read_json read a file inside an archive to the same frame as the same bytes
  on disk: a file at the archive's top and one in a folder inside it; '.zip' and '.ZIP'. Nothing is
  unpacked: the archive's folder holds only the archive afterwards.
- A header-only csv inside an archive gives no rows and its columns; one with rows gives the rows. An
  empty file inside is refused, as an empty file on disk is.
- A pattern 'sent/*.zip!*.csv' reads every matching file in every matching archive, in name order;
  file_column holds the archive's name, '!', and the path inside, and the saved run records the same
  name with the SHA-256 of the file's own bytes. One archive or several. A pattern matching no archive
  and one matching archives but no file inside are both refused, each saying which.
- Refused, naming the archive and the file: the archive missing; a file that is not a zip; a damaged
  archive; the file missing inside (listing what is there); a folder inside named as a file; an
  encrypted file; a zip inside a zip. The last is refused from the settings alone, before any file
  is read, and so are a blank part inside, a '\\' in it, and a leading '/'.
- Every writer refuses a path inside an archive, and a template or logo inside one; a reader does not.
- list_files lists the files inside matching archives: path as written, the entry's name, the archive
  (and folder inside) as 'folder', its unpacked size, the date the archive stores. Folders inside are
  not listed. One archive or several; a file at the top or in a folder; none matching goes to
  `unmatched` (or stops the run); with 'patterns_from', a missing archive is unmatched and the run goes on.
- The loader's one-file-per-value claim compares a file inside an archive as the archive: a reader of
  'out/x.zip!A.csv' is not taken for a file 'out/*.csv' writes, while a reader of 'out/A.csv' still is.
- A chain's hand-off reads the archive: 'x.zip!y' is a read of 'x.zip'; 'sent/*.zip!*.csv' of what
  'sent/*.zip' matches, and it no longer meets a writer of 'sent/*.csv'.
"""

import hashlib
import io
import json
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import xlsxwriter
from polars.testing import assert_frame_equal

from dantron_etl import PipelineError, load_pipeline
from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.chains.handoffs import _targets
from dantron_etl.registry import get_tool
from dantron_etl.tools._archives import split_archive

CSV = b"account,amount,region\n4000,1234.56,North\n1000,-1234.56,South\n"
WHEN = (2026, 3, 31, 17, 45, 10)


def zipped(path: Path, members: dict[str, bytes], *, deflate: bool = False) -> Path:
    """An archive at ``path`` holding ``members``; a name ending '/' is a folder. Each dated ``WHEN``."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED) as archive:
        for name, data in members.items():
            info = zipfile.ZipInfo(name, date_time=WHEN)
            info.compress_type = zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED
            archive.writestr(info, data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(packed.getvalue())
    return path


def encrypted(path: Path, name: str, data: bytes) -> Path:
    """An archive whose one file is marked encrypted, as a password-protected archive marks it."""
    zipped(path, {name: data})
    raw = bytearray(path.read_bytes())
    raw[6] |= 0x1  # the file's own header
    central = raw.index(b"PK\x01\x02")
    raw[central + 8] |= 0x1  # the archive's list of files
    path.write_bytes(bytes(raw))
    return path


def workbook(rows: list[list[Any]], *, error: bool = False) -> bytes:
    packed = io.BytesIO()
    with xlsxwriter.Workbook(packed, {"in_memory": True}) as book:
        tab = book.add_worksheet("Ledger")
        tab.write_row(0, 0, ["account", "amount", "label"])
        for index, row in enumerate(rows, start=1):
            tab.write_row(index, 0, row)
        if error:
            tab.write_formula(len(rows) + 1, 0, "=NA()", None, "#N/A")
            tab.write_row(len(rows) + 1, 1, [5.5, "South"])
    return packed.getvalue()


def run(tool: str, inputs: Ports | None = None, **config: Any) -> Ports:
    return run_tool(get_tool(tool), inputs or Ports({}), config)


def refused(tool: str, inputs: Ports | None = None, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        run(tool, inputs, **config)
    return str(caught.value)


# ---------------------------------------------------------------------------
# The path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "split"),
    [
        ("sent/2026-03.zip!reports/ledger.xlsx", ("sent/2026-03.zip", "reports/ledger.xlsx")),
        ("sent/2026-03.ZIP!ledger.csv", ("sent/2026-03.ZIP", "ledger.csv")),
        ("a.zip!b.zip!c.csv", ("a.zip", "b.zip!c.csv")),
        ("sent/2026-03.zip", None),
        ("sent/note!.csv", None),
        ("sent/a.zipx!b.csv", None),
    ],
)
def test_a_path_splits_at_the_first_zip_mark_in_any_capitals(path: str, split: tuple[str, str] | None) -> None:
    assert split_archive(path) == split


# ---------------------------------------------------------------------------
# One file inside an archive
# ---------------------------------------------------------------------------


class TestOneFile:
    @pytest.mark.parametrize("inside", ["ledger.csv", "reports/2026-03/ledger.csv"])
    @pytest.mark.parametrize("ending", [".zip", ".ZIP"])
    def test_read_csv_reads_the_same_frame_as_the_file_on_disk(self, tmp_path: Path, inside: str, ending: str) -> None:
        (tmp_path / "ledger.csv").write_bytes(CSV)
        archive = zipped(tmp_path / "sent" / f"2026-03{ending}", {inside: CSV}, deflate=True)
        from_disk = run("read_csv", path=str(tmp_path / "ledger.csv"))["rows"]
        from_zip = run("read_csv", path=f"{archive}!{inside}")["rows"]
        assert_frame_equal(from_zip, from_disk)
        assert from_zip.height == 2
        # Nothing was unpacked beside the archive.
        assert os.listdir(archive.parent) == [archive.name]

    def test_a_header_only_file_gives_its_columns_and_no_rows(self, tmp_path: Path) -> None:
        archive = zipped(tmp_path / "a.zip", {"none.csv": b"account,amount\n", "some.csv": b"account,amount\n4000,1.5\n"})
        empty = run("read_csv", path=f"{archive}!none.csv")["rows"]
        assert (empty.columns, empty.height) == (["account", "amount"], 0)
        assert run("read_csv", path=f"{archive}!some.csv")["rows"].height == 1

    def test_an_empty_file_inside_is_refused_as_on_disk(self, tmp_path: Path) -> None:
        archive = zipped(tmp_path / "a.zip", {"empty.csv": b""})
        assert "found no bytes in" in refused("read_csv", path=f"{archive}!empty.csv")

    def test_read_excel_reads_the_same_frame_as_the_workbook_on_disk(self, tmp_path: Path) -> None:
        data = workbook([[4000, 1234.56, "North"], [1000, -1234.56, "South"]])
        (tmp_path / "ledger.xlsx").write_bytes(data)
        archive = zipped(tmp_path / "sent.zip", {"reports/ledger.xlsx": data})
        from_disk = run("read_excel", path=str(tmp_path / "ledger.xlsx"), sheet="Ledger")["rows"]
        assert_frame_equal(run("read_excel", path=f"{archive}!reports/ledger.xlsx", sheet="Ledger")["rows"], from_disk)

    def test_read_excel_says_a_file_inside_holds_text_not_a_workbook(self, tmp_path: Path) -> None:
        archive = zipped(tmp_path / "sent.zip", {"ledger.xlsx": b"account,amount\n4000,1.5\n"})
        assert "holds text, not a workbook" in refused("read_excel", path=f"{archive}!ledger.xlsx", sheet="Ledger")

    @pytest.mark.parametrize("handling", ["empty", "text"])
    def test_read_excel_finds_error_cells_in_a_workbook_inside_an_archive(self, tmp_path: Path, handling: str) -> None:
        data = workbook([["4000", 1234.56, "North"]], error=True)
        (tmp_path / "ledger.xlsx").write_bytes(data)
        archive = zipped(tmp_path / "sent.zip", {"ledger.xlsx": data})
        from_disk = run("read_excel", path=str(tmp_path / "ledger.xlsx"), sheet="Ledger", error_cells=handling)
        from_zip = run("read_excel", path=f"{archive}!ledger.xlsx", sheet="Ledger", error_cells=handling)
        assert_frame_equal(from_zip["rows"], from_disk["rows"])
        if handling == "text":
            assert from_zip["rows"]["account"].to_list() == ["4000", "#N/A"]
        else:
            assert "of 'sent.zip!ledger.xlsx'" in from_zip.notes[0]

    def test_read_json_reads_the_same_frame_and_records_the_full_path(self, tmp_path: Path) -> None:
        data = json.dumps([{"account": 4000, "amount": 1234.56}]).encode()
        (tmp_path / "rows.json").write_bytes(data)
        archive = zipped(tmp_path / "a.zip", {"in/rows.json": data})
        from_zip = run("read_json", path=f"{archive}!in/rows.json")
        assert_frame_equal(from_zip["rows"], run("read_json", path=str(tmp_path / "rows.json"))["rows"])
        (read,) = from_zip.files_read
        assert (read.name, read.sha256) == (f"{archive}!in/rows.json", hashlib.sha256(data).hexdigest())


class TestRefusals:
    def test_a_missing_archive_is_refused_naming_it(self, tmp_path: Path) -> None:
        message = refused("read_csv", path=f"{tmp_path}/sent/2026-03.zip!ledger.csv")
        assert "found no archive at" in message and "2026-03.zip'" in message

    def test_a_file_that_is_not_a_zip_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "a.zip").write_bytes(b"account,amount\n")
        assert "as a zip archive" in refused("read_csv", path=f"{tmp_path}/a.zip!ledger.csv")

    def test_a_damaged_archive_is_refused_naming_the_file(self, tmp_path: Path) -> None:
        archive = zipped(tmp_path / "a.zip", {"ledger.csv": CSV})
        raw = bytearray(archive.read_bytes())
        raw[raw.index(b"4000")] ^= 0xFF  # the stored bytes no longer match their checksum
        archive.write_bytes(bytes(raw))
        message = refused("read_csv", path=f"{archive}!ledger.csv")
        assert "cannot read 'ledger.csv' inside the archive" in message and "damaged" in message

    def test_a_missing_file_inside_is_refused_listing_what_is_there(self, tmp_path: Path) -> None:
        names = {f"f{index}.csv": CSV for index in range(7)} | {"reports/": b""}
        archive = zipped(tmp_path / "a.zip", names)
        message = refused("read_csv", path=f"{archive}!Ledger.csv")
        assert "found no file 'Ledger.csv' inside the archive" in message
        assert "'f0.csv', 'f1.csv', 'f2.csv', 'f3.csv', 'f4.csv', and 2 more" in message
        assert "reports/" not in message

    def test_a_folder_inside_named_as_a_file_is_refused(self, tmp_path: Path) -> None:
        archive = zipped(tmp_path / "a.zip", {"reports.csv/": b"", "reports.csv/x.csv": CSV})
        assert "which is a folder there" in refused("read_csv", path=f"{archive}!reports.csv")

    def test_an_encrypted_file_is_refused(self, tmp_path: Path) -> None:
        archive = encrypted(tmp_path / "a.zip", "ledger.csv", CSV)
        assert "it is encrypted" in refused("read_csv", path=f"{archive}!ledger.csv")

    @pytest.mark.parametrize(
        ("inside", "said"),
        [
            ("inner.zip!ledger.csv", "zip inside a zip"),
            ("inner.ZIP!ledger.csv", "zip inside a zip"),
            ("", "but no file inside it"),
            ("reports\\ledger.csv", "never '\\'"),
            ("/ledger.csv", "with no '/' before it"),
        ],
    )
    def test_a_path_that_cannot_name_one_file_inside_is_refused_from_the_settings(self, inside: str, said: str) -> None:
        # No file exists at all: the refusal comes from the settings, before anything is read.
        tool = get_tool("read_csv")
        with pytest.raises(ConfigError, match="config field 'path'") as caught:
            tool.validate_config({**_defaults("read_csv"), "path": f"nowhere/a.zip!{inside}" if inside else "nowhere/a.zip!"})
        assert said in str(caught.value)

    def test_a_nested_archive_in_a_pattern_is_refused_from_the_settings(self) -> None:
        tool = get_tool("read_excel")
        config = {**_defaults("read_excel"), "paths_matching": "sent/*.zip!inner.zip!*.xlsx", "file_column": "file", "sheet": "S"}
        with pytest.raises(ConfigError, match="zip inside a zip"):
            tool.validate_config(config)

    def test_the_same_path_without_a_zip_mark_is_a_plain_path(self, tmp_path: Path) -> None:
        (tmp_path / "a!b.csv").write_bytes(CSV)
        assert run("read_csv", path=str(tmp_path / "a!b.csv"))["rows"].height == 2


def _defaults(tool: str) -> dict[str, Any]:
    from dantron_etl.config import apply_defaults

    return apply_defaults(get_tool(tool).config_template(), {})


class TestWriters:
    ROWS = Ports({"rows": pl.DataFrame({"account": [4000], "amount": [1234.56]})})

    @pytest.mark.parametrize(
        ("tool", "config"),
        [
            ("write_csv", {"path": "out/2026-03.zip!ledger.csv"}),
            ("write_excel", {"path": "out/2026-03.ZIP!ledger.xlsx", "sheets": [{"port": "rows", "sheet": "Ledger"}]}),
            ("write_pdf", {"path": "out/a.zip!ledger.pdf", "blocks": [{"kind": "table", "port": "rows"}]}),
            ("package_files", {"folder": "out/a.zip!bundle"}),
            ("land_files", {"folder": "landed/a.zip!in"}),
            ("get_api", {"url": "https://example.invalid/rows", "land_to": "landed/a.zip!in"}),
        ],
    )
    def test_a_writer_is_refused_a_path_inside_an_archive(self, tool: str, config: dict[str, Any]) -> None:
        template = get_tool(tool).config_template()
        from dantron_etl.config import apply_defaults

        with pytest.raises(ConfigError, match="inside the zip archive") as caught:
            get_tool(tool).validate_config(apply_defaults(template, config))
        assert "a.zip" in str(caught.value) or "2026-03" in str(caught.value)

    @pytest.mark.parametrize(
        ("tool", "config"),
        [
            ("write_excel", {"path": "out/ledger.xlsx", "template": "in/a.zip!template.xlsx", "sheets": [{"port": "rows", "sheet": "Ledger"}]}),
            ("write_pdf", {"path": "out/ledger.pdf", "logo": "in/a.zip!logo.png", "blocks": [{"kind": "table", "port": "rows"}]}),
        ],
    )
    def test_a_template_or_logo_inside_an_archive_is_refused(self, tool: str, config: dict[str, Any]) -> None:
        from dantron_etl.config import apply_defaults

        with pytest.raises(ConfigError, match="Only the readers and list_files look inside an archive"):
            get_tool(tool).validate_config(apply_defaults(get_tool(tool).config_template(), config))

    def test_a_writer_given_a_plain_path_is_not_refused_for_it(self, tmp_path: Path) -> None:
        run("write_csv", self.ROWS, path=str(tmp_path / "2026-03.zip.csv"))
        assert (tmp_path / "2026-03.zip.csv").is_file()


# ---------------------------------------------------------------------------
# Several files, by a pattern
# ---------------------------------------------------------------------------


class TestPatterns:
    def months(self, folder: Path) -> None:
        zipped(folder / "sent" / "2026-01.zip", {"ledger.csv": b"account,amount\n4000,1.5\n", "notes.txt": b"x"})
        zipped(folder / "sent" / "2026-02.zip", {"ledger.csv": b"account,amount\n1000,2.5\n4000,3.5\n", "old/ledger.csv": b"account,amount\n9,9\n"})

    def test_every_matching_file_in_every_archive_is_read_in_name_order(self, tmp_path: Path) -> None:
        self.months(tmp_path)
        out = run("read_csv", paths_matching=f"{tmp_path}/sent/*.zip!*.csv", file_column="file")
        assert out["rows"]["file"].to_list() == ["2026-01.zip!ledger.csv", "2026-02.zip!ledger.csv", "2026-02.zip!ledger.csv"]
        assert out["rows"]["amount"].to_list() == [1.5, 2.5, 3.5]
        assert [(read.name, read.rows) for read in out.files_read] == [("2026-01.zip!ledger.csv", 1), ("2026-02.zip!ledger.csv", 2)]
        assert out.files_read[0].sha256 == hashlib.sha256(b"account,amount\n4000,1.5\n").hexdigest()

    def test_one_archive_by_name_with_a_pattern_inside(self, tmp_path: Path) -> None:
        self.months(tmp_path)
        out = run("read_csv", paths_matching=f"{tmp_path}/sent/2026-02.zip!*/*.csv", file_column="file")
        assert out["rows"]["file"].to_list() == ["2026-02.zip!old/ledger.csv"]

    def test_a_pattern_matching_no_archive_is_refused_saying_so(self, tmp_path: Path) -> None:
        self.months(tmp_path)
        message = refused("read_csv", paths_matching=f"{tmp_path}/other/*.zip!*.csv", file_column="file")
        assert "found no archive matching" in message
        message = refused("read_csv", paths_matching=f"{tmp_path}/sent/2026-09.zip!*.csv", file_column="file")
        assert "found no archive at" in message

    def test_archives_holding_no_matching_file_are_refused_naming_them(self, tmp_path: Path) -> None:
        self.months(tmp_path)
        message = refused("read_csv", paths_matching=f"{tmp_path}/sent/*.zip!*.tsv", file_column="file")
        assert "found no file matching '*.tsv' inside the archive(s)" in message and "'2026-01.zip'" in message

    def test_a_matched_archive_that_is_not_a_zip_is_refused(self, tmp_path: Path) -> None:
        self.months(tmp_path)
        (tmp_path / "sent" / "2026-03.zip").write_bytes(b"not an archive")
        assert "2026-03.zip' as a zip archive" in refused("read_csv", paths_matching=f"{tmp_path}/sent/*.zip!*.csv", file_column="file")

    def test_an_encrypted_matched_file_is_refused_before_any_is_read(self, tmp_path: Path) -> None:
        encrypted(tmp_path / "sent" / "a.zip", "ledger.csv", CSV)
        tool = get_tool("read_csv")
        config = {**_defaults("read_csv"), "paths_matching": f"{tmp_path}/sent/*.zip!*.csv", "file_column": "file"}
        with pytest.raises(ConfigError, match="it is encrypted"):
            tool.validate_inputs(Ports({}), config)

    def test_read_excel_stacks_workbooks_from_several_archives(self, tmp_path: Path) -> None:
        zipped(tmp_path / "a.zip", {"x.xlsx": workbook([[4000, 1.5, "North"]])})
        zipped(tmp_path / "b.zip", {"y/x.xlsx": workbook([[1000, 2.5, "South"]])})
        # '*' stays within one folder: the workbook in b.zip's folder 'y' is not matched.
        out = run("read_excel", paths_matching=f"{tmp_path}/*.zip!*.xlsx", file_column="file", sheet="Ledger")
        assert out["rows"]["file"].to_list() == ["a.zip!x.xlsx"]
        zipped(tmp_path / "b.zip", {"x.xlsx": workbook([[1000, 2.5, "South"]])})
        out = run("read_excel", paths_matching=f"{tmp_path}/*.zip!*.xlsx", file_column="file", sheet="Ledger")
        assert out["rows"]["file"].to_list() == ["a.zip!x.xlsx", "b.zip!x.xlsx"]
        assert out["rows"]["account"].to_list() == [4000, 1000]

    def test_read_json_reads_a_pattern_inside_archives(self, tmp_path: Path) -> None:
        zipped(tmp_path / "a.zip", {"rows.json": b'[{"amount": 1.5}]', "skip.txt": b"x"})
        out = run("read_json", paths_matching=f"{tmp_path}/*.zip!*.json", file_column="file")
        assert out["rows"].to_dicts() == [{"amount": 1.5, "file": "a.zip!rows.json"}]

    def test_a_lock_file_beside_a_matched_workbook_is_refused(self, tmp_path: Path) -> None:
        zipped(tmp_path / "a.zip", {"x.xlsx": workbook([[4000, 1.5, "North"]]), "~$x.xlsx": b"lock"})
        assert "lock file" in refused("read_excel", paths_matching=f"{tmp_path}/*.zip!*.xlsx", file_column="file", sheet="Ledger")


# ---------------------------------------------------------------------------
# list_files
# ---------------------------------------------------------------------------


STAMP = datetime(*WHEN, tzinfo=timezone.utc)


class TestListFiles:
    def test_lists_files_at_the_top_and_in_folders_of_several_archives(self, tmp_path: Path) -> None:
        zipped(tmp_path / "sent" / "2026-01.zip", {"ledger.xlsx": b"12345", "reports/": b"", "reports/b.xlsx": b"123"}, deflate=True)
        zipped(tmp_path / "sent" / "2026-02.zip", {"ledger.xlsx": b"1", "notes.txt": b"x"})
        rows = run("list_files", paths_matching=f"{tmp_path}/sent/*.zip!**/*.xlsx")["rows"]
        assert rows.select("path", "name", "folder", "bytes").rows() == [
            (f"{tmp_path}/sent/2026-01.zip!ledger.xlsx", "ledger.xlsx", "2026-01.zip", 5),
            (f"{tmp_path}/sent/2026-01.zip!reports/b.xlsx", "b.xlsx", "2026-01.zip!reports", 3),
            (f"{tmp_path}/sent/2026-02.zip!ledger.xlsx", "ledger.xlsx", "2026-02.zip", 1),
        ]
        assert rows["modified"].to_list() == [STAMP, STAMP, STAMP]

    def test_one_archive_lists_only_its_own_files(self, tmp_path: Path) -> None:
        zipped(tmp_path / "sent" / "2026-01.zip", {"ledger.xlsx": b"12345"})
        zipped(tmp_path / "sent" / "2026-02.zip", {"ledger.xlsx": b"1"})
        rows = run("list_files", paths_matching=f"{tmp_path}/sent/2026-01.zip!*.xlsx")["rows"]
        assert rows.select("folder", "bytes").rows() == [("2026-01.zip", 5)]

    def test_one_archive_named_whole(self, tmp_path: Path) -> None:
        zipped(tmp_path / "sent" / "2026-02.ZIP", {"ledger.xlsx": b"1", "a/": b"", "a/b/": b"", "a/b/c.pdf": b"12"})
        rows = run("list_files", paths_matching=f"{tmp_path}/sent/2026-02.ZIP!*")["rows"]
        assert rows["path"].to_list() == [f"{tmp_path}/sent/2026-02.ZIP!ledger.xlsx"]
        # '**' takes in every folder inside, and still lists only files.
        rows = run("list_files", paths_matching=f"{tmp_path}/sent/2026-02.ZIP!**")["rows"]
        assert rows["path"].to_list() == [f"{tmp_path}/sent/2026-02.ZIP!a/b/c.pdf", f"{tmp_path}/sent/2026-02.ZIP!ledger.xlsx"]

    def test_a_folder_inside_a_named_archive_keeps_the_path_as_written(self, tmp_path: Path) -> None:
        zipped(tmp_path / "sent" / "2026-02.zip", {"reports/b.xlsx": b"1"})
        rows = run("list_files", paths_matching=f"{tmp_path}/sent/2026-02.zip!reports/*.xlsx")["rows"]
        assert rows.select("path", "folder").rows() == [(f"{tmp_path}/sent/2026-02.zip!reports/b.xlsx", "2026-02.zip!reports")]

    def test_a_pattern_matching_no_file_inside_stops_the_run_or_is_unmatched(self, tmp_path: Path) -> None:
        zipped(tmp_path / "a.zip", {"ledger.xlsx": b"1"})
        pattern = f"{tmp_path}/*.zip!*.pdf"
        assert "found no file matching '*.pdf'" in refused("list_files", paths_matching=pattern)
        out = run("list_files", paths_matching=pattern, allow_empty=True)
        assert (out["rows"].height, out["unmatched"]["pattern"].to_list()) == (0, [pattern])

    def test_patterns_in_rows_put_a_missing_archive_on_unmatched(self, tmp_path: Path) -> None:
        zipped(tmp_path / "a.zip", {"ledger.xlsx": b"1"})
        patterns = pl.DataFrame({"pattern": [f"{tmp_path}/a.zip!*.xlsx", f"{tmp_path}/b.zip!*.xlsx"], "partner": ["Partner A", "Partner B"]})
        out = run("list_files", Ports({"patterns": patterns}), patterns_from="patterns")
        assert out["rows"].select("name", "partner").rows() == [("ledger.xlsx", "Partner A")]
        assert out["unmatched"]["partner"].to_list() == ["Partner B"]

    def test_a_nested_archive_in_a_row_pattern_is_refused(self, tmp_path: Path) -> None:
        patterns = pl.DataFrame({"pattern": [f"{tmp_path}/a.zip!b.zip!*.xlsx"]})
        assert "zip inside a zip" in refused("list_files", Ports({"patterns": patterns}), patterns_from="patterns")


# ---------------------------------------------------------------------------
# The loader and a chain's hand-offs
# ---------------------------------------------------------------------------


def _claiming_flow(tmp_path: Path, read: str) -> dict[str, Any]:
    (tmp_path / "out").mkdir(exist_ok=True)
    (tmp_path / "data.csv").write_bytes(b"k,amount\nA,1\n")
    return {
        "name": "claims",
        "steps": [
            {"id": "read", "tool": "read_csv", "config": {"path": str(tmp_path / "data.csv")}},
            {"id": "each", "tool": "write_csv", "config": {"path": str(tmp_path / "out" / "*.csv"), "file_name_from": "k"}, "inputs": {"rows": "read.rows"}},
            {"id": "again", "tool": "read_csv", "config": {"path": read}},
            {"id": "keep", "tool": "write_csv", "config": {"path": str(tmp_path / "copy.csv")}, "inputs": {"rows": "again.rows"}},
        ],
    }


def test_a_file_inside_an_archive_is_not_taken_for_a_file_a_pattern_writes(tmp_path: Path) -> None:
    load_pipeline(_claiming_flow(tmp_path, str(tmp_path / "out" / "x.zip!A.csv")))
    with pytest.raises(PipelineError, match="fits"):
        load_pipeline(_claiming_flow(tmp_path, str(tmp_path / "out" / "A.csv")))


class TestHandOffs:
    def test_a_file_inside_an_archive_is_a_read_of_the_archive(self) -> None:
        (target,) = _targets({"path": "sent/2026-03.zip!reports/ledger.xlsx"}, Path("/project"))
        assert (target.shown, target.pattern) == ("sent/2026-03.zip", False)

    def test_a_pattern_inside_archives_is_a_read_of_the_archives(self) -> None:
        (target,) = _targets({"paths_matching": "sent/*.zip!*.xlsx"}, Path("/project"))
        assert (target.shown, target.pattern) == ("sent/*.zip", True)
        (one,) = _targets({"paths_matching": "sent/2026-03.zip!*.xlsx"}, Path("/project"))
        assert (one.shown, one.pattern) == ("sent/2026-03.zip", False)

    def test_it_meets_the_archive_and_not_files_written_beside_it(self) -> None:
        root = Path("/project")
        (archives,) = _targets({"paths_matching": "sent/*.zip!*.csv"}, root)
        (zip_written,) = _targets({"path": "sent/2026-03.zip"}, root)
        (csv_written,) = _targets({"path": "sent/*.csv"}, root)
        assert archives.matches(zip_written)
        assert not archives.matches(csv_written)
        (plain,) = _targets({"paths_matching": "sent/*.csv"}, root)
        assert plain.matches(csv_written)
