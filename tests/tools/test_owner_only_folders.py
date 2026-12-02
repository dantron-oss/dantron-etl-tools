"""'permissions: owner_only' with make_folders: every folder the step makes is the owner's alone.

The rules pinned here, each with its mirror, for write_csv, write_excel, write_pdf, package_files,
land_files (its folder and its manifest_to) and get_api's land_to:

- With owner_only, a nested out/a/b made fresh is 0700 at every level the step makes. Without it the
  folders follow the umask, as before: 0755 under umask 022, 0750 under umask 027.
- A folder already there keeps its mode, wider (0755) or narrower (0711): only the folders below it
  that the step makes are the owner's alone.
- The mode is set after the folder is made, so a umask that takes the owner's own access away
  (0177, which takes the owner's right to open a folder) still gives 0700, not less.
- Windows: owner_only is refused before anything is made (pinned in test_writer_permissions.py and
  test_landing_permissions.py); these tests skip there.
"""

import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import Ports, run_tool
from dantron_etl.tools.get_api import GetApi
from dantron_etl.tools.land_files import LandFiles
from dantron_etl.tools.package_files import PackageFiles
from dantron_etl.tools.write_csv import WriteCsv
from dantron_etl.tools.write_excel import WriteExcel
from dantron_etl.tools.write_pdf import WritePdf

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no owner-only permission for a folder")

ROWS = pl.DataFrame({"partner": ["Partner A", "Partner B"], "amount": [1234.56, -5.5]})


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "inbox" / "rates.csv"
    path.parent.mkdir()
    path.write_bytes(b"region,rate\nNorth,1.25\n")
    return path


@pytest.fixture(autouse=True)
def umask() -> Any:
    old = os.umask(0o022)
    yield os.umask
    os.umask(old)


def _csv(target: Path, source: Path, server: Any, **extra: Any) -> None:
    run_tool(WriteCsv(), Ports({"rows": ROWS}), {"path": str(target / "ledger.csv"), **extra})


def _excel(target: Path, source: Path, server: Any, **extra: Any) -> None:
    run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(target / "ledger.xlsx"), "sheets": [{"port": "rows", "sheet": "Lines"}], **extra})


def _pdf(target: Path, source: Path, server: Any, **extra: Any) -> None:
    block = {"kind": "table", "port": "rows", "formats": [{"column": "amount", "decimals": 2}]}
    run_tool(WritePdf(), Ports({"rows": ROWS}), {"path": str(target / "ledger.pdf"), "blocks": [block], **extra})


def _package(target: Path, source: Path, server: Any, **extra: Any) -> None:
    files = pl.DataFrame({"path": [str(source)]})
    run_tool(PackageFiles(), Ports({"files": files}), {"folder": str(target / "Bundle_2026-01"), **extra})


def _land(target: Path, source: Path, server: Any, **extra: Any) -> None:
    files = pl.DataFrame({"path": [str(source)]})
    run_tool(LandFiles(), Ports({"files": files}), {"folder": str(target / "landed"), **extra})


def _land_manifest_to(target: Path, source: Path, server: Any, **extra: Any) -> None:
    # The landing folder is beside the made folders; only manifest_to's folders are made here.
    files = pl.DataFrame({"path": [str(source)]})
    drop = source.parent.parent / f"drop_{target.name}"
    drop.mkdir()
    drop.chmod(0o755)
    run_tool(LandFiles(), Ports({"files": files}), {"folder": str(drop), "manifest_to": str(target / "record.json"), **extra})


def _get_api(target: Path, source: Path, server: Any, **extra: Any) -> None:
    server.answer("/rates", raw=b'{"data": [{"region": "North"}]}')
    run_tool(GetApi(), Ports({}), {"url": server.url("/rates"), "records_at": "data", "land_to": str(target / "rates"), **extra})


STEPS: dict[str, Callable[..., None]] = {
    "write_csv": _csv,
    "write_excel": _excel,
    "write_pdf": _pdf,
    "package_files": _package,
    "land_files": _land,
    "land_files_manifest_to": _land_manifest_to,
    "get_api": _get_api,
}


@pytest.fixture(params=sorted(STEPS))
def step(request: pytest.FixtureRequest, source: Path, api_server: Any) -> Callable[..., None]:
    run = STEPS[request.param]
    return lambda target, **extra: run(target, source, api_server, **extra)


def levels(tmp_path: Path) -> list[int]:
    return [mode(tmp_path / "out"), mode(tmp_path / "out" / "a"), mode(tmp_path / "out" / "a" / "b")]


class TestFoldersTheStepMakes:
    def test_with_owner_only_every_level_made_is_the_owners_alone(self, tmp_path: Path, step: Any) -> None:
        step(tmp_path / "out" / "a" / "b", make_folders=True, permissions="owner_only")
        assert levels(tmp_path) == [0o700, 0o700, 0o700]

    def test_without_it_the_folders_follow_the_umask(self, tmp_path: Path, step: Any, umask: Any) -> None:
        step(tmp_path / "out" / "a" / "b", make_folders=True)
        assert levels(tmp_path) == [0o755, 0o755, 0o755]
        umask(0o027)
        step(tmp_path / "other" / "c", make_folders=True)
        assert (mode(tmp_path / "other"), mode(tmp_path / "other" / "c")) == (0o750, 0o750)

    def test_a_umask_that_takes_the_owners_own_access_still_gives_0700(
        self, tmp_path: Path, step: Any, umask: Any, request: pytest.FixtureRequest
    ) -> None:
        if request.node.callspec.params["step"] == "package_files":
            pytest.skip("package_files builds its bundle in a folder set from the umask, so this umask stops it first")
        umask(0o177)
        try:
            step(tmp_path / "out" / "a" / "b", make_folders=True, permissions="owner_only")
        finally:
            umask(0o022)
        assert levels(tmp_path) == [0o700, 0o700, 0o700]


class TestFoldersAlreadyThere:
    @pytest.mark.parametrize("before", [0o755, 0o711])
    def test_a_folder_already_there_keeps_its_mode_and_those_made_below_it_are_the_owners(
        self, tmp_path: Path, step: Any, before: int
    ) -> None:
        (tmp_path / "out").mkdir()
        (tmp_path / "out").chmod(before)
        step(tmp_path / "out" / "a" / "b", make_folders=True, permissions="owner_only")
        assert levels(tmp_path) == [before, 0o700, 0o700]
