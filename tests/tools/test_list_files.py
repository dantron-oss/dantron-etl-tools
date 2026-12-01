"""list_files: one row per file a pattern matches, without reading any.

The rules pinned here, each with its mirror:

- Each matching file is a row, in name order; a file that does not match, and a folder, is not.
- 'path' is the pattern's folder as written, then the file; 'folder' is the folder under the
  pattern's own, empty for a file directly in it.
- 'bytes' is the file's size and 'modified' when it last changed, in UTC, to the second.
- A pattern that matches nothing stops the run; with allow_empty it gives no rows, every column there.
- A spreadsheet's lock file beside the files stops the run.
- The step reads no file: an unreadable one is listed all the same.
"""

import os
from datetime import datetime, timezone
from pathlib import Path

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.list_files import ListFiles

WHEN = 1796117400  # 2026-12-01 09:30:00 UTC


def make(root: Path, name: str, data: bytes = b"x") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (WHEN + 0.75, WHEN + 0.75))
    return path


def listed(pattern: str, **config: object) -> pl.DataFrame:
    return run_tool(ListFiles(), Ports({}), {"paths_matching": pattern, **config})["rows"]


@pytest.fixture
def out(tmp_path: Path) -> Path:
    make(tmp_path, "out/b.pdf", b"bb")
    make(tmp_path, "out/a.pdf", b"a")
    make(tmp_path, "out/notes.txt")
    make(tmp_path, "out/sub/c.pdf", b"ccc")
    (tmp_path / "out" / "folder.pdf").mkdir()
    return tmp_path / "out"


class TestTheListing:
    def test_each_matching_file_in_name_order_and_nothing_else(self, out: Path) -> None:
        assert listed(f"{out}/*.pdf")["name"].to_list() == ["a.pdf", "b.pdf"]

    def test_path_is_the_pattern_folder_as_written_and_folder_what_is_under_it(self, out: Path) -> None:
        rows = listed(f"{out}/./*/*.pdf")
        assert rows.select("path", "folder").rows() == [(f"{out}/./sub/c.pdf", "sub")]
        assert listed(f"{out}/*.pdf")["folder"].to_list() == [None, None]

    def test_size_and_time_changed_to_the_second(self, out: Path) -> None:
        rows = listed(f"{out}/*.pdf")
        assert rows["bytes"].to_list() == [1, 2]
        assert rows["modified"].to_list() == [datetime.fromtimestamp(WHEN, tz=timezone.utc)] * 2
        assert rows.schema["modified"] == pl.Datetime("us", "UTC")

    def test_a_pattern_with_no_folder_lists_by_name(self, out: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(out)
        assert listed("*.pdf")[["path", "folder"]].rows() == [("a.pdf", None), ("b.pdf", None)]

    def test_no_file_is_read(self, out: Path) -> None:
        if os.name == "nt" or os.geteuid() == 0:
            pytest.skip("a file cannot be made unreadable here")
        (out / "a.pdf").chmod(0)
        assert listed(f"{out}/a.pdf")["bytes"].to_list() == [1]


class TestNothingMatches:
    def test_it_stops_the_run(self, out: Path) -> None:
        with pytest.raises(ConfigError, match="found no file matching"):
            listed(f"{out}/*.xlsx")

    def test_with_allow_empty_it_gives_no_rows_and_every_column(self, out: Path) -> None:
        rows = listed(f"{out}/*.xlsx", allow_empty=True)
        assert (rows.height, rows.columns) == (0, ["path", "name", "folder", "bytes", "modified"])

    def test_with_allow_empty_a_match_is_still_listed(self, out: Path) -> None:
        assert listed(f"{out}/*.pdf", allow_empty=True).height == 2


def test_a_lock_file_beside_the_files_stops_the_run(out: Path) -> None:
    make(out, "~$a.pdf")
    with pytest.raises(ConfigError, match="lock file"):
        listed(f"{out}/*.pdf")
