"""package_files: a row with no 'path' and a 'folder' makes that folder in the bundle, empty.

The rules pinned here, each with its mirror:

- A row with no path (null or blank) and a folder makes the folder, empty; a row with neither is
  still refused, and so is one with a path whose file is missing.
- Its 'bundled' row has no source, the folder ending in '/', 0 bytes and no checksum; a file's row
  keeps its source, size and checksum.
- The zip holds it as a folder entry with no bytes; without the zip there is no zip.
- Its 'status' may be empty, while a file's empty status is still refused; 'skipped' leaves it out.
- A file or another folder inside it is refused, and so is the same folder twice (capitals
  ignored), or a file at its name; a file beside it is fine.
- Such a row may not have a 'name' or a 'must_contain'.
- A folder climbing out of the bundle is refused, as for a file.
- Rows that only make folders are not files: with no file the run stops unless allow_empty.
"""

import stat
import zipfile
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import DataError, Ports, run_tool
from dantron_etl.tools.package_files import PackageFiles


@pytest.fixture
def made(tmp_path: Path) -> Path:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "pay_2026-11.csv").write_text("a,b\n1,2\n", encoding="utf8")
    (tmp_path / "bundles").mkdir()
    return tmp_path


def rows(made: Path, *extra: dict[str, Any]) -> pl.DataFrame:
    first = {"path": str(made / "out" / "pay_2026-11.csv"), "folder": None, "name": None, "must_contain": None, "status": "written"}
    return pl.DataFrame([first, *[{**dict.fromkeys(first), **one} for one in extra]], schema=dict.fromkeys(first, pl.String))


def bundle(made: Path, frame: pl.DataFrame, **config: Any) -> pl.DataFrame:
    settings = {"folder": str(made / "bundles" / "Monthly_2026-11"), **config}
    return run_tool(PackageFiles(), Ports({"files": frame}), settings)["bundled"]


def refused(made: Path, frame: pl.DataFrame, **config: Any) -> str:
    with pytest.raises(DataError) as caught:
        bundle(made, frame, **config)
    assert not (made / "bundles" / "Monthly_2026-11").exists()
    return str(caught.value)


BUNDLE = "bundles/Monthly_2026-11"


class TestTheFolder:
    @pytest.mark.parametrize("path", [None, "", "  "])
    def test_a_row_with_no_path_and_a_folder_makes_it_empty(self, made: Path, path: str | None) -> None:
        bundle(made, rows(made, {"path": path, "folder": "Late notices"}))
        made_folder = made / BUNDLE / "Late notices"
        assert made_folder.is_dir() and list(made_folder.iterdir()) == []
        assert (made / BUNDLE / "pay_2026-11.csv").is_file()

    def test_a_nested_folder_is_made_with_its_parents(self, made: Path) -> None:
        bundle(made, rows(made, {"folder": "Sections/Late notices"}))
        assert (made / BUNDLE / "Sections" / "Late notices").is_dir()

    def test_its_receipt_has_no_source_a_slash_no_bytes_and_no_checksum_and_a_files_keeps_them(self, made: Path) -> None:
        receipt = bundle(made, rows(made, {"folder": "Late notices"}))
        assert receipt.rows()[1] == (None, "Late notices/", 0, None)
        source, bundled, size, checksum = receipt.rows()[0]
        assert (bundled, size, len(checksum)) == ("pay_2026-11.csv", 8, 64) and source.endswith("pay_2026-11.csv")
        assert receipt.schema == pl.Schema({"source": pl.String, "bundled": pl.String, "bytes": pl.Int64, "sha256": pl.String})

    def test_the_zip_holds_it_as_a_folder_with_no_bytes(self, made: Path) -> None:
        bundle(made, rows(made, {"folder": "Late notices"}), zip=True)
        with zipfile.ZipFile(made / f"{BUNDLE}.zip") as opened:
            assert opened.namelist() == ["Late notices/", "pay_2026-11.csv"]
            entry = opened.getinfo("Late notices/")
            assert entry.is_dir() and entry.file_size == 0
            # Marked as a folder for both kinds of unzip program: the DOS folder flag and a Unix folder mode.
            assert entry.external_attr & 0x10 and stat.S_ISDIR(entry.external_attr >> 16)
            assert not opened.getinfo("pay_2026-11.csv").is_dir()

    def test_the_same_rows_give_the_same_zip(self, made: Path) -> None:
        bundle(made, rows(made, {"folder": "Late notices"}), zip=True)
        bundle(made, rows(made, {"folder": "Late notices"}), zip=True, folder=str(made / "bundles" / "again"))
        assert (made / f"{BUNDLE}.zip").read_bytes() == (made / "bundles" / "again.zip").read_bytes()


class TestStatus:
    def test_its_status_may_be_empty_while_a_files_may_not(self, made: Path) -> None:
        bundle(made, rows(made, {"folder": "Late notices"}), folder=str(made / "bundles" / "first"))
        frame = rows(made, {"path": str(made / "out" / "pay_2026-11.csv"), "name": "again.csv"})
        assert "'status' of None" in refused(made, frame)

    def test_skipped_leaves_it_out(self, made: Path) -> None:
        receipt = bundle(made, rows(made, {"folder": "Late notices", "status": "skipped"}))
        assert receipt["bundled"].to_list() == ["pay_2026-11.csv"]
        assert not (made / BUNDLE / "Late notices").exists()


class TestRefused:
    def test_a_row_with_neither_path_nor_folder_is_refused(self, made: Path) -> None:
        assert "no 'path'" in refused(made, rows(made, {"folder": "  ", "status": "written"}))

    @pytest.mark.parametrize(
        "inside",
        [
            pytest.param({"path": "pay", "folder": "Late notices"}, id="a_file"),
            pytest.param({"folder": "Late notices/2026"}, id="a_folder"),
        ],
    )
    def test_anything_inside_it_is_refused(self, made: Path, inside: dict[str, Any]) -> None:
        if inside.get("path"):
            inside = {**inside, "path": str(made / "out" / "pay_2026-11.csv"), "name": "copy.csv", "status": "written"}
        message = refused(made, rows(made, {"folder": "Late notices"}, inside))
        assert "make the folder 'Late notices/' empty" in message

    def test_a_file_beside_it_is_fine(self, made: Path) -> None:
        sibling = {"path": str(made / "out" / "pay_2026-11.csv"), "folder": "Late notices 2", "status": "written"}
        bundle(made, rows(made, {"folder": "Late notices"}, sibling))
        assert list((made / BUNDLE / "Late notices").iterdir()) == []

    @pytest.mark.parametrize(
        "second",
        [
            pytest.param({"folder": "late NOTICES"}, id="the_same_folder_twice"),
            pytest.param({"path": "x", "name": "Late notices"}, id="a_file_at_its_name"),
        ],
    )
    def test_two_things_at_one_place_are_refused(self, made: Path, second: dict[str, Any]) -> None:
        if second.get("path"):
            second = {**second, "path": str(made / "out" / "pay_2026-11.csv"), "status": "written"}
        assert "two things at" in refused(made, rows(made, {"folder": "Late notices"}, second))

    @pytest.mark.parametrize("field", ["name", "must_contain"])
    def test_a_files_setting_on_its_row_is_refused(self, made: Path, field: str) -> None:
        message = refused(made, rows(made, {"folder": "Late notices", field: "2026-11"}))
        assert f"{field!r} '2026-11'" in message and "describes a file" in message

    @pytest.mark.parametrize("folder", ["../outside", "/root", "a/../../b", "bad:name"])
    def test_a_folder_outside_the_bundle_or_with_a_refused_character_is_refused(self, made: Path, folder: str) -> None:
        assert "cannot place" in refused(made, rows(made, {"folder": folder}))

    def test_only_folders_and_no_file_stops_the_run_unless_allowed(self, made: Path) -> None:
        only = rows(made, {"folder": "Late notices"}).slice(1)
        assert "no file to bundle" in refused(made, only)
        assert bundle(made, only, allow_empty=True).rows() == [(None, "Late notices/", 0, None)]
