"""package_files with on_existing: move_aside: the old bundle is kept beside, the new one takes its name.

The rules pinned here, each with its mirror:

- A bundle already there is moved, whole, into '<parent>/_replaced_<UTC time>/<name>', and the new one
  takes its place; nothing of the old one is deleted or changed. Nothing there: no '_replaced_' folder.
- One part or several: the folder alone, or the folder and its zip, all under one '_replaced_' folder.
  A zip left there with zip: false is not touched. A zip there with no folder is moved too.
- A failure before anything moves (a file refused, a '_replaced_' folder of the same second already
  there) leaves the old bundle where it was and makes nothing. A failure after the first move (moving
  the zip, moving the new bundle into place, writing the zip, measuring) puts every old part back,
  takes the new bundle away and removes the empty '_replaced_' folder: the old bundle or the new one,
  never neither and never a mix. If an old part cannot be put back, the step stops saying where it is.
- The 'bundled' receipt has the same columns as with the other settings, and lists the new bundle.
- The other settings are as they were: 'refuse' is refused at load, 'new_version' makes '_v2'.
- The help says a bundle is never deleted or overwritten, and where move_aside puts it.
"""

import os
import stat
import zipfile
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, ExecutionError, Ports, run_tool
from dantron_etl.tools import package_files
from dantron_etl.tools.package_files import PackageFiles

STAMP = "20261201T091500Z"
NAME = "Monthly_2026-11"


@pytest.fixture
def made(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A new file to bundle, and an old bundle (folder and zip) already in 'bundles'."""
    monkeypatch.setattr(package_files, "_utc_stamp", lambda: STAMP)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "pay_2026-11.csv").write_bytes(b"partner,amount\nPartner A,1234.56\n")
    old = tmp_path / "bundles" / NAME
    (old / "Sub").mkdir(parents=True)
    (old / "pay_2026-11.csv").write_bytes(b"old figures\n")
    (old / "Sub" / "note.txt").write_bytes(b"old note\n")
    (tmp_path / "bundles" / f"{NAME}.zip").write_bytes(b"old zip bytes")
    return tmp_path


def files(made: Path) -> pl.DataFrame:
    return pl.DataFrame({"path": [str(made / "out" / "pay_2026-11.csv")], "status": ["written"]})


def bundle(made: Path, frame: pl.DataFrame | None = None, **config: Any) -> pl.DataFrame:
    settings = {"folder": str(made / "bundles" / NAME), "on_existing": "move_aside", **config}
    return run_tool(PackageFiles(), Ports({"files": files(made) if frame is None else frame}), settings)["bundled"]


def tree(folder: Path) -> dict[str, bytes | None]:
    """Every path under ``folder`` with its bytes (None for a folder), to compare a bundle before and after."""
    return {
        path.relative_to(folder).as_posix(): (None if path.is_dir() else path.read_bytes())
        for path in sorted(folder.rglob("*"))
    }


def old_state(made: Path) -> dict[str, bytes | None]:
    return tree(made / "bundles")


class TestTheOldBundleIsMovedAside:
    def test_the_folder_moves_whole_into_a_replaced_folder_and_the_new_one_takes_its_place(self, made: Path) -> None:
        before = tree(made / "bundles" / NAME)
        bundle(made)
        kept = made / "bundles" / f"_replaced_{STAMP}" / NAME
        assert tree(kept) == before
        assert tree(made / "bundles" / NAME) == {"pay_2026-11.csv": b"partner,amount\nPartner A,1234.56\n"}

    def test_with_zip_the_folder_and_its_zip_move_under_one_replaced_folder(self, made: Path) -> None:
        bundle(made, zip=True)
        holder = made / "bundles" / f"_replaced_{STAMP}"
        assert sorted(path.name for path in holder.iterdir()) == [NAME, f"{NAME}.zip"]
        assert (holder / f"{NAME}.zip").read_bytes() == b"old zip bytes"
        with zipfile.ZipFile(made / "bundles" / f"{NAME}.zip") as opened:
            assert opened.namelist() == ["pay_2026-11.csv"]
        assert [path.name for path in (made / "bundles").iterdir() if path.name.startswith("_replaced_")] == [holder.name]

    def test_without_zip_an_old_zip_is_left_where_it_is(self, made: Path) -> None:
        bundle(made)
        assert (made / "bundles" / f"{NAME}.zip").read_bytes() == b"old zip bytes"
        assert not (made / "bundles" / f"_replaced_{STAMP}" / f"{NAME}.zip").exists()

    def test_a_zip_there_with_no_folder_is_moved_aside_too(self, made: Path) -> None:
        for path in sorted((made / "bundles" / NAME).rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
        (made / "bundles" / NAME).rmdir()
        bundle(made, zip=True)
        holder = made / "bundles" / f"_replaced_{STAMP}"
        assert [path.name for path in holder.iterdir()] == [f"{NAME}.zip"]

    def test_with_nothing_there_no_replaced_folder_is_made(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(package_files, "_utc_stamp", lambda: STAMP)
        (tmp_path / "out").mkdir()
        (tmp_path / "out" / "pay_2026-11.csv").write_bytes(b"a\n")
        (tmp_path / "bundles").mkdir()
        bundle(tmp_path, zip=True)
        assert sorted(path.name for path in (tmp_path / "bundles").iterdir()) == [NAME, f"{NAME}.zip"]

    def test_a_second_run_moves_the_first_new_bundle_aside_under_its_own_time(self, made: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        bundle(made)
        monkeypatch.setattr(package_files, "_utc_stamp", lambda: "20261201T091501Z")
        bundle(made)
        assert (made / "bundles" / f"_replaced_{STAMP}" / NAME / "Sub" / "note.txt").read_bytes() == b"old note\n"
        assert (made / "bundles" / "_replaced_20261201T091501Z" / NAME / "pay_2026-11.csv").read_bytes().startswith(b"partner")

    def test_a_bundle_named_from_data_is_moved_aside_the_same_way(self, made: Path) -> None:
        settings = {"folder": str(made / "bundles" / "Monthly_*"), "folder_name_from": "name", "on_existing": "move_aside"}
        inputs = Ports({"files": files(made), "folder_name": pl.DataFrame({"name": ["2026-11"]})})
        run_tool(PackageFiles(), inputs, settings)
        assert (made / "bundles" / f"_replaced_{STAMP}" / NAME / "pay_2026-11.csv").read_bytes() == b"old figures\n"

    def test_the_receipt_has_the_same_columns_and_lists_the_new_bundle(self, made: Path) -> None:
        receipt = bundle(made)
        assert receipt.columns == ["source", "bundled", "bytes", "sha256"]
        assert receipt["bundled"].to_list() == ["pay_2026-11.csv"]

    def test_the_time_is_utc_written_as_a_folder_name_can_hold_it(self) -> None:
        stamp = package_files._utc_stamp()
        assert len(stamp) == 16 and stamp[8] == "T" and stamp.endswith("Z") and stamp.replace("T", "").rstrip("Z").isdigit()

    @pytest.mark.skipif(os.name == "nt", reason="Windows has no owner-only setting")
    def test_owner_only_closes_the_replaced_folder_too(self, made: Path) -> None:
        bundle(made, permissions="owner_only")
        holder = made / "bundles" / f"_replaced_{STAMP}"
        assert stat.S_IMODE(holder.stat().st_mode) == 0o700


class TestAFailureBeforeTheMove:
    def test_a_replaced_folder_of_the_same_second_is_refused_and_nothing_moves(self, made: Path) -> None:
        (made / "bundles" / f"_replaced_{STAMP}").mkdir()
        before = old_state(made)
        with pytest.raises(ConfigError) as caught:
            bundle(made, zip=True)
        assert f"_replaced_{STAMP}" in str(caught.value) and "Nothing was moved" in str(caught.value)
        assert old_state(made) == before

    def test_a_replaced_folder_there_with_nothing_to_move_is_not_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(package_files, "_utc_stamp", lambda: STAMP)
        (tmp_path / "out").mkdir()
        (tmp_path / "out" / "pay_2026-11.csv").write_bytes(b"a\n")
        (tmp_path / "bundles" / f"_replaced_{STAMP}").mkdir(parents=True)
        bundle(tmp_path)
        assert (tmp_path / "bundles" / NAME / "pay_2026-11.csv").is_file()

    def test_a_refused_file_leaves_the_old_bundle_where_it_was(self, made: Path) -> None:
        before = old_state(made)
        frame = pl.DataFrame({"path": [str(made / "out" / "missing.csv")], "status": ["written"]})
        with pytest.raises(DataError):
            bundle(made, frame, zip=True)
        assert old_state(made) == before


class TestAFailureAfterTheFirstMove:
    """Each failure after the old bundle began to move leaves the old bundle exactly where and as it was."""

    def _check_put_back(self, made: Path, before: dict[str, bytes | None]) -> None:
        assert old_state(made) == before
        leftovers = [path.name for path in (made / "bundles").iterdir() if path.name.startswith(".")]
        assert leftovers == []

    def test_moving_the_zip_fails_and_the_folder_is_put_back(self, made: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        before = old_state(made)
        real = os.replace
        calls: list[str] = []

        def replace(source: Any, target: Any) -> None:
            calls.append(Path(source).name)
            if len(calls) == 2:
                raise OSError("the disk said no")
            real(source, target)

        monkeypatch.setattr(package_files.os, "replace", replace)
        with pytest.raises(ExecutionError, match="the disk said no"):
            bundle(made, zip=True)
        assert calls[:2] == [NAME, f"{NAME}.zip"]
        self._check_put_back(made, before)

    def test_moving_the_new_bundle_into_place_fails_and_the_old_one_is_put_back(
        self, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = old_state(made)
        real = Path.rename

        def rename(self: Path, target: Any) -> Any:
            if Path(target).name == NAME:
                raise OSError("in use")
            return real(self, target)

        monkeypatch.setattr(Path, "rename", rename)
        with pytest.raises(ExecutionError, match="in use"):
            bundle(made, zip=True)
        self._check_put_back(made, before)

    def test_writing_the_zip_fails_and_the_new_bundle_is_taken_away(self, made: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        before = old_state(made)

        def broken(*_: Any) -> None:
            raise DataError("package_files wrote the zip but it does not read back whole", offending=None, total=1)

        monkeypatch.setattr(package_files, "_write_zip", broken)
        with pytest.raises(DataError):
            bundle(made, zip=True)
        self._check_put_back(made, before)

    def test_measuring_fails_after_the_zip_is_placed_and_both_new_parts_are_taken_away(
        self, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = old_state(made)

        def broken(_: Path) -> tuple[int, str | None]:
            raise OSError("cannot read")

        monkeypatch.setattr(package_files, "_measure", broken)
        with pytest.raises(ExecutionError, match="cannot read"):
            bundle(made, zip=True)
        self._check_put_back(made, before)

    def test_a_new_zip_with_no_old_zip_is_taken_away_too(self, made: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (made / "bundles" / f"{NAME}.zip").unlink()
        before = old_state(made)
        monkeypatch.setattr(package_files, "_measure", lambda _: (_ for _ in ()).throw(OSError("cannot read")))
        with pytest.raises(ExecutionError, match="cannot read"):
            bundle(made, zip=True)
        self._check_put_back(made, before)

    def test_one_part_moved_mirror_a_failure_with_the_folder_alone(self, made: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        before = old_state(made)
        monkeypatch.setattr(package_files, "_measure", lambda _: (_ for _ in ()).throw(OSError("cannot read")))
        with pytest.raises(ExecutionError, match="cannot read"):
            bundle(made)
        self._check_put_back(made, before)

    def test_an_old_part_that_cannot_be_put_back_is_named_and_kept(self, made: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        real = os.replace
        calls: list[str] = []

        def replace(source: Any, target: Any) -> None:
            calls.append(Path(source).name)
            if len(calls) >= 2:
                raise OSError("the disk said no")
            real(source, target)

        monkeypatch.setattr(package_files.os, "replace", replace)
        with pytest.raises(ExecutionError) as caught:
            bundle(made, zip=True)
        kept = made / "bundles" / f"_replaced_{STAMP}" / NAME
        message = str(caught.value)
        assert str(kept) in message and "by hand" in message and "Nothing was deleted" in message
        assert (kept / "Sub" / "note.txt").read_bytes() == b"old note\n"
        assert not (made / "bundles" / NAME).exists()


class TestTheOtherSettingsAreAsTheyWere:
    def test_refuse_still_stops_at_load_and_move_aside_does_not(self, made: Path) -> None:
        tool = PackageFiles()
        base = {"folder": str(made / "bundles" / NAME), "folder_name_from": None, "make_folders": False, "zip": False}
        with pytest.raises(ConfigError):
            tool.validate_config({**base, "on_existing": "refuse"})
        tool.validate_config({**base, "on_existing": "move_aside"})

    def test_new_version_still_makes_v2_and_moves_nothing(self, made: Path) -> None:
        bundle(made, on_existing="new_version")
        assert (made / "bundles" / f"{NAME}_v2" / "pay_2026-11.csv").is_file()
        assert not any(path.name.startswith("_replaced_") for path in (made / "bundles").iterdir())

    def test_the_help_says_a_bundle_is_never_deleted_or_overwritten_and_where_move_aside_puts_it(self) -> None:
        tool = PackageFiles()
        field = tool.config_template()["on_existing"]
        assert field.enum is not None and "move_aside" in field.enum
        assert "never deleted or overwritten" in field.description
        notes = " ".join(tool.help().notes)
        assert "_replaced_<UTC time>" in notes and "never replaced" not in notes
