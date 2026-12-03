"""The 'reads_under' setting: the folders a step's files can be in, when its patterns or paths come in rows.

The rules pinned here, each with its mirror:

- Settings: 'reads_under' is allowed only with list_files' 'patterns_from' and a reader's
  'paths_from'; with 'paths_matching' or 'path' it is refused, naming it. An empty list, a blank
  folder, a folder holding a wildcard and an 's3://' folder with no bucket are refused.
- As it runs, before anything is listed or read: a pattern or path under a listed folder, or in a
  folder below it, goes ahead; one elsewhere stops the run with a DataError naming the setting, the
  row number, the value and the folders, and nothing is listed or read. Without 'reads_under', the
  same row goes ahead.
- '..' that climbs out of the folder is outside (before a wildcard and after one); a folder whose name
  only starts the same ('inbox2/' beside 'inbox/') is outside, with or without the trailing '/'; a
  pattern with no folder ('*.csv') is outside 'inbox/' but inside '.'; a wildcard in the first
  folder's name ('inbox*/a.csv') is outside.
- A relative pattern under an absolute folder, and an absolute pattern under a relative folder, are
  compared in full.
- Capitals: compared as this computer compares paths (os.path.normcase): the same folder on Windows,
  a different one elsewhere.
- Inside a zip archive, the archive's path is what is checked, never the path inside: '..' after
  the '!' neither lets an archive elsewhere in nor shuts one under the folder out.
- An 's3://' folder is the start of an address, matched up to its '/': 'archive2/' is not under
  'archive/', and a local folder never holds an address.
- No rows: nothing to check.
- Each of read_csv, read_excel and read_json checks its 'paths_from' rows the same way.
"""

import io
import os
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools import list_files as list_files_module
from dantron_etl.tools import read_csv as read_csv_module
from dantron_etl.tools.list_files import ListFiles
from dantron_etl.tools.read_csv import ReadCsv
from dantron_etl.tools.read_excel import ReadExcel
from dantron_etl.tools.read_json import ReadJson

BUCKET = "example-bucket"


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A folder the run starts in, with files in 'inbox', 'inbox/2026', 'inbox2' and 'secret'."""
    for name in ("inbox/a.csv", "inbox/2026/b.csv", "inbox2/c.csv", "secret/d.csv"):
        _write(tmp_path / name, b"invoice,amount\nINV-1,1234.56\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _patterns(*patterns: str) -> Ports:
    return Ports({"plan": pl.DataFrame({"pattern": list(patterns)}, schema={"pattern": pl.String})})


def _listed(inputs: Ports, **config: Any) -> pl.DataFrame:
    return run_tool(ListFiles(), inputs, {"patterns_from": "plan", **config})["rows"]


def _refused_listing(inputs: Ports, monkeypatch: pytest.MonkeyPatch, **config: Any) -> str:
    """The refusal of a listing, having made sure no folder was listed."""
    listed: list[str] = []
    monkeypatch.setattr(list_files_module, "_files", lambda pattern, *rest: listed.append(pattern) or [])
    with pytest.raises(DataError) as caught:
        run_tool(ListFiles(), inputs, {"patterns_from": "plan", **config})
    assert listed == []
    return str(caught.value)


def _refused_config(tool: Any, inputs: Ports, config: dict[str, Any]) -> str:
    with pytest.raises(ConfigError) as caught:
        run_tool(tool, inputs, config)
    return str(caught.value)


class TestTheSetting:
    def test_with_paths_matching_it_is_refused_naming_it(self) -> None:
        message = _refused_config(ListFiles(), Ports(), {"paths_matching": "inbox/*.csv", "reads_under": ["inbox/"]})

        assert "'reads_under'" in message and "only used with 'patterns_from'" in message

    @pytest.mark.parametrize(
        ("tool", "config"),
        [
            (ReadCsv(), {"path": "inbox/a.csv"}),
            (ReadCsv(), {"paths_matching": "inbox/*.csv"}),
            (ReadExcel(), {"path": "inbox/a.xlsx", "sheet": "Data"}),
            (ReadJson(), {"path": "inbox/a.json"}),
        ],
        ids=["read_csv path", "read_csv paths_matching", "read_excel", "read_json"],
    )
    def test_a_reader_without_paths_from_is_refused_naming_it(self, tool: Any, config: dict[str, Any]) -> None:
        message = _refused_config(tool, Ports(), {**config, "reads_under": ["inbox/"]})

        assert "'reads_under'" in message and "only used with 'paths_from'" in message

    @pytest.mark.parametrize(
        ("folders", "said"),
        [
            ([], "reads_under"),
            ([""], "reads_under"),
            (["inbox/*/"], "holds a wildcard"),
            (["s3:///archive/"], "names no bucket"),
        ],
    )
    def test_a_folder_that_cannot_be_one_is_refused(self, folders: list[str], said: str) -> None:
        message = _refused_config(ListFiles(), _patterns("inbox/*.csv"), {"patterns_from": "plan", "reads_under": folders})

        assert said in message


class TestListFiles:
    def test_a_pattern_under_a_folder_is_listed(self, project: Path) -> None:
        rows = _listed(_patterns("inbox/*.csv", "inbox/**/*.csv"), reads_under=["inbox/"])

        assert sorted(Path(path).name for path in rows["path"]) == ["a.csv", "a.csv", "b.csv"]

    def test_a_pattern_in_a_folder_below_is_listed(self, project: Path) -> None:
        assert _listed(_patterns("inbox/2026/*.csv"), reads_under=["inbox"])["name"].to_list() == ["b.csv"]

    def test_a_pattern_elsewhere_is_refused_naming_the_setting_row_value_and_folders(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        message = _refused_listing(
            _patterns("inbox/*.csv", "secret/*.csv"), monkeypatch, reads_under=["inbox/", f"s3://{BUCKET}/archive/"]
        )

        assert "'patterns_from'" in message and "row 2" in message and "'secret/*.csv'" in message
        assert "'reads_under'" in message and "'inbox/'" in message and f"'s3://{BUCKET}/archive/'" in message
        assert "1 of 2 row(s)" in message

    def test_without_reads_under_the_same_pattern_is_listed(self, project: Path) -> None:
        assert _listed(_patterns("secret/*.csv"))["name"].to_list() == ["d.csv"]

    @pytest.mark.parametrize(
        "pattern",
        ["inbox/../secret/*.csv", "inbox/*/../../secret/*.csv", "inbox/**/../../secret/*.csv", "inbox/../secret/d.csv"],
    )
    def test_dot_dot_out_of_the_folder_is_refused(self, project: Path, monkeypatch: pytest.MonkeyPatch, pattern: str) -> None:
        assert "row 1" in _refused_listing(_patterns(pattern), monkeypatch, reads_under=["inbox/"])

    def test_dot_dot_that_stays_inside_the_folder_is_listed(self, project: Path) -> None:
        assert _listed(_patterns("inbox/2026/../*.csv"), reads_under=["inbox/"])["name"].to_list() == ["a.csv"]

    @pytest.mark.parametrize("folder", ["inbox/", "inbox"])
    @pytest.mark.parametrize("pattern", ["inbox2/*.csv", "inbox*/c.csv", "inbox2/c.csv"])
    def test_a_folder_whose_name_only_starts_the_same_is_outside(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, folder: str, pattern: str
    ) -> None:
        assert repr(pattern) in _refused_listing(_patterns(pattern), monkeypatch, reads_under=[folder])

    def test_a_lookalike_folder_deeper_down_is_outside(self, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write(project / "data" / "inbox2" / "c.csv", b"a\n1\n")

        assert "row 1" in _refused_listing(_patterns("data/inbox*/c.csv"), monkeypatch, reads_under=["data/inbox"])

    def test_a_pattern_with_no_folder_is_outside_a_folder(self, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write(project / "top.csv", b"a\n1\n")

        assert "'*.csv'" in _refused_listing(_patterns("*.csv"), monkeypatch, reads_under=["inbox/"])

    def test_a_pattern_with_no_folder_is_inside_the_folder_the_run_starts_in(self, project: Path) -> None:
        _write(project / "top.csv", b"a\n1\n")

        assert _listed(_patterns("*.csv"), reads_under=["."])["name"].to_list() == ["top.csv"]

    def test_relative_and_absolute_are_compared_in_full(self, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert _listed(_patterns(str(project / "inbox" / "*.csv")), reads_under=["inbox/"]).height == 1
        assert _listed(_patterns("inbox/*.csv"), reads_under=[str(project / "inbox")]).height == 1
        assert "row 1" in _refused_listing(_patterns(str(project / "secret" / "*.csv")), monkeypatch, reads_under=["inbox/"])

    def test_capitals_are_compared_as_this_computer_compares_paths(self, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        if os.path.normcase("A") == "a":
            assert _listed(_patterns("inbox/*.csv"), reads_under=["INBOX/"]).height == 1
        else:
            assert "row 1" in _refused_listing(_patterns("inbox/*.csv"), monkeypatch, reads_under=["INBOX/"])

    def test_no_rows_is_nothing_to_check(self, project: Path) -> None:
        assert _listed(_patterns(), reads_under=["inbox/"], allow_empty=True).height == 0

    def test_inside_an_archive_the_archive_is_what_is_checked(self, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as archive:
            archive.writestr("ledger.csv", b"invoice\nINV-1\n")
        _write(project / "inbox" / "2026-01.zip", packed.getvalue())
        _write(project / "secret" / "2026-01.zip", packed.getvalue())

        assert _listed(_patterns("inbox/*.zip!*.csv"), reads_under=["inbox/"])["name"].to_list() == ["ledger.csv"]
        assert "row 1" in _refused_listing(_patterns("secret/2026-01.zip!inbox/*.csv"), monkeypatch, reads_under=["inbox/"])
        # '..' inside the archive never leaves it, so only the archive's own folder counts.
        assert "row 1" in _refused_listing(_patterns("secret/2026-01.zip!x/../../inbox/*.csv"), monkeypatch, reads_under=["inbox/"])
        assert _listed(_patterns("inbox/2026-01.zip!x/../../secret/*.csv"), reads_under=["inbox/"], allow_empty=True).height == 0

    @pytest.mark.parametrize(
        "pattern",
        [f"s3://{BUCKET}/archive2/*.csv", f"s3://{BUCKET}/*.csv", f"s3://{BUCKET}/archive*/a.csv", "s3://other-bucket/archive/*.csv"],
    )
    def test_an_address_outside_the_s3_folder_is_refused(self, project: Path, monkeypatch: pytest.MonkeyPatch, pattern: str) -> None:
        assert repr(pattern) in _refused_listing(_patterns(pattern), monkeypatch, reads_under=[f"s3://{BUCKET}/archive"])

    def test_a_local_folder_never_holds_an_address_nor_an_s3_folder_a_file(self, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert "row 1" in _refused_listing(_patterns(f"s3://{BUCKET}/inbox/*.csv"), monkeypatch, reads_under=["inbox/"])
        assert "row 1" in _refused_listing(_patterns("inbox/*.csv"), monkeypatch, reads_under=[f"s3://{BUCKET}/inbox/"])

    def test_dot_dot_in_an_address_is_refused(self, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        pattern = f"s3://{BUCKET}/archive/../secret/*.csv"
        assert "row 1" in _refused_listing(_patterns(pattern), monkeypatch, reads_under=[f"s3://{BUCKET}/archive/"])


class TestReaders:
    @staticmethod
    def _paths(*paths: str) -> Ports:
        return Ports({"paths": pl.DataFrame({"path": list(paths)})})

    @staticmethod
    def _config(**config: Any) -> dict[str, Any]:
        return {"paths_from": {"port": "paths", "column": "path"}, "file_column": "file", **config}

    def test_paths_under_the_folder_are_read(self, project: Path) -> None:
        rows = run_tool(ReadCsv(), self._paths("inbox/a.csv", "inbox/2026/b.csv"), self._config(reads_under=["inbox/"]))["rows"]

        assert rows["file"].to_list() == ["inbox/a.csv", "inbox/2026/b.csv"]

    @pytest.mark.parametrize("path", ["secret/d.csv", "inbox/../secret/d.csv", "inbox2/c.csv"])
    def test_a_path_outside_is_refused_and_nothing_is_read(self, project: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
        monkeypatch.setattr(read_csv_module, "path_bytes", lambda *args: pytest.fail("a file was read"))
        with pytest.raises(DataError) as caught:
            run_tool(ReadCsv(), self._paths("inbox/a.csv", path), self._config(reads_under=["inbox/"]))
        message = str(caught.value)

        assert "'paths_from'" in message and "row 2" in message and repr(path) in message and "'inbox/'" in message

    def test_without_reads_under_the_same_path_is_read(self, project: Path) -> None:
        assert run_tool(ReadCsv(), self._paths("secret/d.csv"), self._config())["rows"].height == 1

    @pytest.mark.parametrize(
        ("tool", "name", "more"),
        [(ReadExcel(), "secret/d.xlsx", {"sheet": "Data"}), (ReadJson(), "secret/d.json", {})],
        ids=["read_excel", "read_json"],
    )
    def test_read_excel_and_read_json_check_the_same_way(self, project: Path, tool: Any, name: str, more: dict[str, Any]) -> None:
        with pytest.raises(DataError) as caught:
            run_tool(tool, self._paths(name), self._config(reads_under=["inbox/"], **more))

        assert "'reads_under'" in str(caught.value) and repr(name) in str(caught.value)


@pytest.fixture
def aws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """An empty bucket in moto's S3, with every AWS setting of this machine out of reach."""
    boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
    moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")
    config = tmp_path / "aws_config"
    config.write_bytes(b"[profile reporting]\nregion = us-east-1\n")
    credentials = tmp_path / "aws_credentials"
    credentials.write_bytes(b"[reporting]\naws_access_key_id = testing\naws_secret_access_key = testing\n")
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("HOME", str(tmp_path))
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        for key in ("archive/2026/a.csv", "archive2/b.csv"):
            client.put_object(Bucket=BUCKET, Key=key, Body=b"invoice,amount\nINV-1,1234.56\n")
        yield client


class TestStorage:
    @pytest.mark.parametrize("folder", [f"s3://{BUCKET}/archive", f"s3://{BUCKET}/archive/", f"S3://{BUCKET}/archive/"])
    def test_an_address_under_the_s3_folder_is_listed(self, aws: Any, folder: str) -> None:
        rows = _listed(_patterns(f"s3://{BUCKET}/archive/**/*.csv"), reads_under=[folder])

        assert rows["name"].to_list() == ["a.csv"]

    def test_an_address_beside_it_is_refused(self, aws: Any) -> None:
        with pytest.raises(DataError) as caught:
            _listed(_patterns(f"s3://{BUCKET}/archive2/*.csv"), reads_under=[f"s3://{BUCKET}/archive/"])

        assert "row 1" in str(caught.value)

    def test_a_reader_reads_an_address_under_it(self, aws: Any) -> None:
        paths = Ports({"paths": pl.DataFrame({"path": [f"s3://{BUCKET}/archive/2026/a.csv"]})})
        config = {"paths_from": {"port": "paths", "column": "path"}, "file_column": "file", "reads_under": [f"s3://{BUCKET}/archive/"]}

        assert run_tool(ReadCsv(), paths, config)["rows"].height == 1
        with pytest.raises(DataError):
            run_tool(ReadCsv(), paths, {**config, "reads_under": [f"s3://{BUCKET}/archive2/"]})
