"""'permissions: owner_only' on land_files and on get_api's land_to.

The rules pinned here, each with its mirror:

- With owner_only, the landing folder the step makes is the owner's alone (0700), and every file it
  writes there is too (0600): each landed file, the manifest, and get_api's landing.json. Without it
  the folder and files get the usual permissions, which here let others read them.
- A folder already there keeps its permissions, wider or narrower: the step never changes a folder
  it did not make. The files it writes there are still the owner's alone.
- A landed file already there, readable by anyone, is the owner's alone once landed again with
  overwrite and owner_only.
- Folders make_folders makes above the landing folder are the owner's alone too, as the landing
  folder is (tests/tools/test_owner_only_folders.py pins every level, for every step).
- On Windows the setting is refused before anything is landed or asked; with an 's3://' folder it is
  refused, as the writers refuse it. get_api refuses it without land_to.
"""

import os
import stat
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi
from dantron_etl.tools.land_files import LandFiles

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no owner-only permission for a file")

ANSWER = b'{"data": [{"region": "North", "rate": 1.25}]}'


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def modes(folder: Path) -> list[tuple[str, int]]:
    return sorted((path.name, mode(path)) for path in folder.iterdir())


@pytest.fixture(autouse=True)
def others_may_read() -> Any:
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "rates.csv"
    path.write_bytes(b"region,rate\nNorth,1.25\n")
    return path


def land_files(source: Path, folder: Path | str, **extra: Any) -> None:
    files = Ports({"files": pl.DataFrame({"path": [str(source)]}, schema={"path": pl.String})})
    run_tool(LandFiles(), files, {"folder": str(folder), **extra})


def get_api(server: Any, folder: Path, **extra: Any) -> None:
    server.answer("/rates", raw=ANSWER)
    run_tool(GetApi(), Ports({}), {"url": server.url("/rates"), "records_at": "data", "land_to": str(folder), **extra})


def on_windows(monkeypatch: pytest.MonkeyPatch, step: Any) -> str:
    """The refusal ``step`` gives as if on Windows, or '' when it gives none; os.name is put back before any assert."""
    with monkeypatch.context() as patched:
        patched.setattr(os, "name", "nt")
        try:
            step()
        except ConfigError as error:
            return str(error)
    return ""


class TestLandFiles:
    def test_owner_only_folder_and_files_are_the_owners_alone_and_without_it_others_may_read(self, tmp_path: Path, source: Path) -> None:
        land_files(source, tmp_path / "mine", permissions="owner_only")
        land_files(source, tmp_path / "shared")
        assert (mode(tmp_path / "mine"), modes(tmp_path / "mine")) == (0o700, [("manifest.json", 0o600), ("rates.csv", 0o600)])
        assert (mode(tmp_path / "shared"), modes(tmp_path / "shared")) == (0o755, [("manifest.json", 0o644), ("rates.csv", 0o644)])

    def test_a_folder_already_there_keeps_its_permissions_and_its_new_files_are_the_owners(self, tmp_path: Path, source: Path) -> None:
        (tmp_path / "wide").mkdir(mode=0o755)
        (tmp_path / "narrow").mkdir(mode=0o700)
        land_files(source, tmp_path / "wide", permissions="owner_only")
        land_files(source, tmp_path / "narrow")
        assert mode(tmp_path / "wide") == 0o755 and modes(tmp_path / "wide") == [("manifest.json", 0o600), ("rates.csv", 0o600)]
        assert mode(tmp_path / "narrow") == 0o700, "a folder is never loosened"

    def test_a_landed_file_others_could_read_is_the_owners_alone_once_landed_again(self, tmp_path: Path, source: Path) -> None:
        land_files(source, tmp_path / "landed")
        land_files(source, tmp_path / "landed", permissions="owner_only", overwrite=True)
        assert modes(tmp_path / "landed") == [("manifest.json", 0o600), ("rates.csv", 0o600)]
        assert not any(path.name.endswith(".partial") for path in (tmp_path / "landed").iterdir())

    def test_folders_made_above_it_are_the_owners_alone_too(self, tmp_path: Path, source: Path) -> None:
        land_files(source, tmp_path / "landed" / "2026-01" / "files", permissions="owner_only", make_folders=True)
        assert (mode(tmp_path / "landed"), mode(tmp_path / "landed" / "2026-01")) == (0o700, 0o700)
        assert mode(tmp_path / "landed" / "2026-01" / "files") == 0o700

    def test_a_umask_that_takes_the_owners_own_access_does_not_change_the_folder(self, tmp_path: Path, source: Path) -> None:
        os.umask(0o277)
        land_files(source, tmp_path / "landed", permissions="owner_only")
        assert mode(tmp_path / "landed") == 0o700

    def test_on_windows_it_is_refused_before_anything_is_landed(self, tmp_path: Path, source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        message = on_windows(monkeypatch, lambda: land_files(source, tmp_path / "landed", permissions="owner_only"))
        assert "cannot set 'permissions: owner_only' on Windows" in message
        assert not (tmp_path / "landed").exists()

    def test_an_s3_folder_is_refused(self, source: Path) -> None:
        with pytest.raises(ConfigError, match="who may open an object in a bucket is set by the bucket's own policy"):
            land_files(source, "s3://example-bucket/landed", permissions="owner_only")


class TestGetApiLandTo:
    def test_owner_only_folder_answers_settings_and_manifest_are_the_owners_alone(self, api_server: Any, tmp_path: Path) -> None:
        get_api(api_server, tmp_path / "mine", permissions="owner_only")
        get_api(api_server, tmp_path / "shared")
        assert mode(tmp_path / "mine") == 0o700
        assert modes(tmp_path / "mine") == [("landing.json", 0o600), ("manifest.json", 0o600), ("page-0001.json", 0o600)]
        assert mode(tmp_path / "shared") == 0o755
        assert modes(tmp_path / "shared") == [("landing.json", 0o644), ("manifest.json", 0o644), ("page-0001.json", 0o644)]

    def test_a_folder_already_there_keeps_its_permissions(self, api_server: Any, tmp_path: Path) -> None:
        (tmp_path / "landed").mkdir(mode=0o755)
        get_api(api_server, tmp_path / "landed", permissions="owner_only")
        assert mode(tmp_path / "landed") == 0o755
        assert {file_mode for _, file_mode in modes(tmp_path / "landed")} == {0o600}

    def test_answers_landed_again_are_the_owners_alone(self, api_server: Any, tmp_path: Path) -> None:
        get_api(api_server, tmp_path / "landed")
        get_api(api_server, tmp_path / "landed", permissions="owner_only", overwrite=True)
        assert {file_mode for _, file_mode in modes(tmp_path / "landed")} == {0o600}

    def test_folders_made_above_it_are_the_owners_alone_too(self, api_server: Any, tmp_path: Path) -> None:
        get_api(api_server, tmp_path / "landed" / "rates", permissions="owner_only", make_folders=True)
        assert (mode(tmp_path / "landed"), mode(tmp_path / "landed" / "rates")) == (0o700, 0o700)

    def test_without_land_to_it_is_refused(self, api_server: Any) -> None:
        with pytest.raises(ConfigError, match="'permissions' only with 'land_to'"):
            run_tool(GetApi(), Ports({}), {"url": api_server.url("/rates"), "permissions": "owner_only"})

    def test_on_windows_it_is_refused_before_any_request(self, api_server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        message = on_windows(monkeypatch, lambda: get_api(api_server, tmp_path / "landed", permissions="owner_only"))
        assert "cannot set 'permissions: owner_only' on Windows" in message
        assert api_server.requests == [] and not (tmp_path / "landed").exists()

    def test_an_s3_land_to_is_refused(self, api_server: Any) -> None:
        with pytest.raises(ConfigError, match="who may open an object in a bucket is set by the bucket's own policy"):
            run_tool(GetApi(), Ports({}), {"url": api_server.url("/rates"), "land_to": "s3://example-bucket/landed", "permissions": "owner_only"})
        assert api_server.requests == []
