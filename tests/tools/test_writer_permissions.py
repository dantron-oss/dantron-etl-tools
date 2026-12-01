"""'permissions: owner_only' on write_excel, write_csv and write_pdf.

The rules pinned here, each with its mirror:

- With owner_only each file is the owner's alone (read and write for the owner, nothing for anyone
  else); without it the file gets the usual permissions, which here let others read it.
- A file already there, readable by anyone, is the owner's alone once overwritten with owner_only.
- Per-value files are each the owner's alone.
- On Windows the setting is refused before anything is written; left out there, nothing is refused.
"""

import os
import stat
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.write_csv import WriteCsv
from dantron_etl.tools.write_excel import WriteExcel
from dantron_etl.tools.write_pdf import WritePdf

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no owner-only permission for a file")

ROWS = pl.DataFrame({"partner": ["A", "B"], "amount": [1.25, 2.5]})


def write(tool: str, path: Path, **extra: Any) -> None:
    if tool == "write_csv":
        run_tool(WriteCsv(), Ports({"rows": ROWS}), {"path": str(path) + ".csv", **extra})
    elif tool == "write_excel":
        run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(path) + ".xlsx", "sheets": [{"port": "rows", "sheet": "Rows"}], **extra})
    else:
        block = {"kind": "table", "port": "rows", "formats": [{"column": "amount", "decimals": 2}]}
        run_tool(WritePdf(), Ports({"rows": ROWS}), {"path": str(path) + ".pdf", "blocks": [block], **extra})


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


WRITERS = [pytest.param(name, suffix, id=name) for name, suffix in (("write_csv", ".csv"), ("write_excel", ".xlsx"), ("write_pdf", ".pdf"))]


@pytest.fixture(autouse=True)
def others_may_read() -> Any:
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.mark.parametrize(("tool", "suffix"), WRITERS)
class TestOwnerOnly:
    def test_owner_only_is_the_owners_alone_and_without_it_others_may_read(self, tmp_path: Path, tool: str, suffix: str) -> None:
        write(tool, tmp_path / "mine", permissions="owner_only")
        write(tool, tmp_path / "shared")
        assert (mode(tmp_path / f"mine{suffix}"), mode(tmp_path / f"shared{suffix}")) == (0o600, 0o644)

    def test_a_file_others_could_read_is_the_owners_alone_once_overwritten(self, tmp_path: Path, tool: str, suffix: str) -> None:
        write(tool, tmp_path / "out")
        write(tool, tmp_path / "out", permissions="owner_only", overwrite=True)
        assert mode(tmp_path / f"out{suffix}") == 0o600

    def test_each_file_per_value_is_the_owners_alone(self, tmp_path: Path, tool: str, suffix: str) -> None:
        write(tool, tmp_path / "p_*", permissions="owner_only", file_name_from="partner")
        assert sorted((path.name, mode(path)) for path in tmp_path.iterdir()) == [(f"p_A{suffix}", 0o600), (f"p_B{suffix}", 0o600)]

    def test_on_windows_it_is_refused_before_anything_is_written(self, tmp_path: Path, tool: str, suffix: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(os, "name", "nt")
        with pytest.raises(ConfigError, match="owner_only"):
            write(tool, tmp_path / "out", permissions="owner_only")
        assert list(tmp_path.iterdir()) == []

    def test_on_windows_without_the_setting_nothing_is_refused(self, tmp_path: Path, tool: str, suffix: str, monkeypatch: pytest.MonkeyPatch) -> None:
        from dantron_etl.tools._file_access import refuse_owner_only_on_windows

        monkeypatch.setattr(os, "name", "nt")
        refuse_owner_only_on_windows(tool, {"path": str(tmp_path / f"out{suffix}")})
