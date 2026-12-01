"""package_files: the files a run wrote, into one checked deliverable folder with a README and a zip.

The rules pinned here, each with its mirror:

- Each listed file is copied byte for byte to its 'folder' and 'name' in the bundle, or its own
  name at the top; a row a writer skipped is left out. The 'bundled' port lists every file with
  its size and checksum.
- Every file is checked before anything is copied: missing, damaged, a name without its
  'must_contain' text, two files on one name (capitals ignored), a name climbing out of the bundle.
  A refusal leaves no folder behind.
- A bundle already there is refused, or with new_version the next free '_vN' is made; it is never
  replaced.
- The zip holds the same files, reads back whole, and the same files give the same zip.
- owner_only lets only the owner open the bundle; it is refused on Windows.
- An empty list stops the run unless allow_empty.
"""

import hashlib
import os
import stat
import time
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.package_files import PackageFiles


@pytest.fixture
def made(tmp_path: Path) -> Path:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "pay_2026-11.csv").write_text("a,b\n1,2\n", encoding="utf8")
    book = openpyxl.Workbook()
    book.active["A1"] = 1
    book.save(tmp_path / "out" / "summary_2026-11.xlsx")
    (tmp_path / "bundles").mkdir()
    return tmp_path


def files(root: Path, **columns: list[Any]) -> pl.DataFrame:
    paths = [str(root / "out" / "pay_2026-11.csv"), str(root / "out" / "summary_2026-11.xlsx")]
    return pl.DataFrame({"path": paths, **columns}, schema_overrides={name: pl.String for name in columns})


def bundle(root: Path, frame: pl.DataFrame, readme: pl.DataFrame | None = None, **config: Any) -> pl.DataFrame:
    ports = {"files": frame} if readme is None else {"files": frame, "readme": readme}
    settings = {"folder": str(root / "bundles" / "Monthly_2026-11"), **({"readme": True} if readme is not None else {}), **config}
    return run_tool(PackageFiles(), Ports(ports), settings)["bundled"]


def refusal(error: type[Exception], root: Path, frame: pl.DataFrame, **config: Any) -> str:
    with pytest.raises(error) as caught:
        bundle(root, frame, **config)
    return str(caught.value)


def contents(folder: Path) -> list[str]:
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file())


class TestTheBundle:
    def test_each_file_is_copied_byte_for_byte_to_its_place(self, made: Path) -> None:
        receipt = bundle(made, files(made, folder=["Partner files", None], name=[None, "Summary.xlsx"]))
        folder = made / "bundles" / "Monthly_2026-11"
        assert contents(folder) == ["Partner files/pay_2026-11.csv", "Summary.xlsx"]
        assert (folder / "Summary.xlsx").read_bytes() == (made / "out" / "summary_2026-11.xlsx").read_bytes()
        assert receipt["bundled"].to_list() == ["Partner files/pay_2026-11.csv", "Summary.xlsx"]
        data = (made / "out" / "pay_2026-11.csv").read_bytes()
        assert receipt.row(0) == (str(made / "out" / "pay_2026-11.csv"), "Partner files/pay_2026-11.csv", len(data), hashlib.sha256(data).hexdigest())

    def test_a_skipped_row_is_left_out_and_a_written_one_kept(self, made: Path) -> None:
        receipt = bundle(made, files(made, status=["written", "skipped"]))
        assert receipt["bundled"].to_list() == ["pay_2026-11.csv"]

    def test_the_readme_holds_one_line_per_row(self, made: Path) -> None:
        receipt = bundle(made, files(made), readme=pl.DataFrame({"text": ["Monthly bundle", None, "End"]}))
        # Read as bytes, so a carriage return Windows might add is seen.
        assert (made / "bundles" / "Monthly_2026-11" / "README.txt").read_bytes() == b"Monthly bundle\n\nEnd\n"
        assert receipt["bundled"].to_list()[-1] == "README.txt" and receipt["source"].to_list()[-1] is None

    def test_a_file_named_readme_beside_the_readme_is_refused(self, made: Path) -> None:
        with pytest.raises(DataError, match="two files at 'readme.txt'"):
            bundle(made, files(made, name=["readme.txt", None]), readme=pl.DataFrame({"text": ["x"]}))


class TestEveryFileIsCheckedFirst:
    @pytest.mark.parametrize(
        ("change", "says"),
        [
            pytest.param(lambda root: (root / "out" / "pay_2026-11.csv").unlink(), "no file there", id="a_missing_file"),
            pytest.param(lambda root: (root / "out" / "summary_2026-11.xlsx").write_bytes(b"PK\x03\x04 half"), "damaged", id="a_damaged_workbook"),
        ],
    )
    def test_a_file_that_is_not_there_or_is_damaged_is_refused_and_nothing_is_made(self, made: Path, change: Any, says: str) -> None:
        change(made)
        assert says in refusal(DataError, made, files(made))
        assert list((made / "bundles").iterdir()) == []

    def test_a_pdf_that_does_not_start_and_end_as_one_is_refused_and_one_that_does_is_not(self, made: Path) -> None:
        good, bad = made / "out" / "ok_2026-11.pdf", made / "out" / "bad_2026-11.pdf"
        good.write_bytes(b"%PDF-1.4\n...\n%%EOF\n")
        bad.write_bytes(b"%PDF-1.4\n...cut off")
        bundle(made, pl.DataFrame({"path": [str(good)]}), folder=str(made / "bundles" / "a"))
        assert "PDF" in refusal(DataError, made, pl.DataFrame({"path": [str(bad)]}), folder=str(made / "bundles" / "b"))

    def test_a_name_without_its_must_contain_text_is_refused_and_one_with_it_passes(self, made: Path) -> None:
        bundle(made, files(made, must_contain=["2026-11", "2026-11"]), folder=str(made / "bundles" / "a"))
        message = refusal(DataError, made, files(made, must_contain=["2026-10", None]), folder=str(made / "bundles" / "b"))
        assert "'2026-10'" in message and "another run" in message

    def test_two_files_on_one_name_capitals_ignored_are_refused(self, made: Path) -> None:
        assert "two files at" in refusal(DataError, made, files(made, name=["Pack.xlsx", "pack.xlsx"]))

    @pytest.mark.parametrize("folder", ["../outside", "/root", "a/../../b", "bad:name"])
    def test_a_place_outside_the_bundle_or_with_a_refused_character_is_refused(self, made: Path, folder: str) -> None:
        assert "cannot place" in refusal(DataError, made, files(made, folder=[folder, None]))

    def test_a_status_that_is_not_a_receipts_is_refused(self, made: Path) -> None:
        assert "'done'" in refusal(DataError, made, files(made, status=["written", "done"]))

    def test_an_empty_list_stops_the_run_unless_allowed(self, made: Path) -> None:
        empty = files(made).head(0)
        refusal(DataError, made, empty)
        bundle(made, empty, allow_empty=True)
        assert contents(made / "bundles" / "Monthly_2026-11") == []


class TestABundleAlreadyThere:
    def test_it_is_refused_and_left_as_it_was(self, made: Path) -> None:
        bundle(made, files(made))
        before = (made / "bundles" / "Monthly_2026-11" / "pay_2026-11.csv").read_bytes()
        (made / "out" / "pay_2026-11.csv").write_text("changed\n", encoding="utf8")
        assert "already there" in refusal(ConfigError, made, files(made))
        assert (made / "bundles" / "Monthly_2026-11" / "pay_2026-11.csv").read_bytes() == before

    def test_new_version_makes_the_next_free_folder_and_zip(self, made: Path) -> None:
        bundle(made, files(made), zip=True)
        bundle(made, files(made), zip=True, on_existing="new_version")
        bundle(made, files(made), zip=True, on_existing="new_version")
        assert sorted(path.name for path in (made / "bundles").iterdir()) == [
            "Monthly_2026-11", "Monthly_2026-11.zip", "Monthly_2026-11_v2", "Monthly_2026-11_v2.zip", "Monthly_2026-11_v3", "Monthly_2026-11_v3.zip",
        ]

    def test_a_zip_already_there_counts_as_the_bundle(self, made: Path) -> None:
        (made / "bundles" / "Monthly_2026-11.zip").write_bytes(b"sent")
        assert "already there" in refusal(ConfigError, made, files(made), zip=True)


class TestTheZip:
    def test_it_holds_the_bundles_files_and_the_same_files_give_the_same_zip(self, made: Path) -> None:
        bundle(made, files(made, folder=["Partner files", None]), readme=pl.DataFrame({"text": ["x"]}), zip=True)
        time.sleep(2.1)  # past the two-second steps a zip records time in
        bundle(made, files(made, folder=["Partner files", None]), readme=pl.DataFrame({"text": ["x"]}), zip=True, folder=str(made / "bundles" / "again"))
        first = made / "bundles" / "Monthly_2026-11.zip"
        with zipfile.ZipFile(first) as opened:
            assert sorted(opened.namelist()) == ["Partner files/pay_2026-11.csv", "README.txt", "summary_2026-11.xlsx"]
            assert opened.read("summary_2026-11.xlsx") == (made / "out" / "summary_2026-11.xlsx").read_bytes()
        assert first.read_bytes() == (made / "bundles" / "again.zip").read_bytes()

    def test_without_zip_there_is_none(self, made: Path) -> None:
        bundle(made, files(made))
        assert not (made / "bundles" / "Monthly_2026-11.zip").exists()


@pytest.mark.skipif(os.name == "nt", reason="owner-only permissions are refused on Windows")
class TestOwnerOnly:
    def test_only_the_owner_can_open_the_folder_its_files_and_the_zip(self, made: Path) -> None:
        bundle(made, files(made, folder=["Partner files", None]), zip=True, permissions="owner_only")
        folder = made / "bundles" / "Monthly_2026-11"
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert stat.S_IMODE((folder / "Partner files").stat().st_mode) == 0o700
        assert stat.S_IMODE((folder / "Partner files" / "pay_2026-11.csv").stat().st_mode) == 0o600
        assert stat.S_IMODE((made / "bundles" / "Monthly_2026-11.zip").stat().st_mode) == 0o600

    def test_without_it_the_folder_gets_the_usual_permissions(self, made: Path) -> None:
        bundle(made, files(made))
        usual = 0o777 & ~os.umask(0o022)
        os.umask(0o777 & ~usual)
        assert stat.S_IMODE((made / "bundles" / "Monthly_2026-11").stat().st_mode) == usual
        assert usual != 0o700, "the test shows nothing if the usual permissions are owner-only"


def test_owner_only_is_refused_on_windows(made: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "name", "nt")
    assert "Linux or macOS" in refusal(ConfigError, made, files(made), permissions="owner_only")


def test_a_folder_whose_parent_is_missing_is_refused(made: Path) -> None:
    assert "does not exist" in refusal(ConfigError, made, files(made), folder=str(made / "nowhere" / "bundle"))


def test_the_ports_follow_readme() -> None:
    assert PackageFiles().input_ports_for({"folder": "x"}) == ("files",)
    assert PackageFiles().input_ports_for({"folder": "x", "readme": True}) == ("files", "readme")
