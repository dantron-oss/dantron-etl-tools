"""Tests for land_files: files copied byte for byte into a landing folder, with get_api's manifest.

The rules pinned here, each with its mirror:

- Each file lands byte for byte under its own name, or under the 'name' column's. 'landed' lists
  name, source, bytes and sha256 in the port's order.
- The manifest has get_api's fields in get_api's order. For a landed file: 'request' is the name
  given (null when the file kept its own), 'source' the path as given, 'method', 'status', 'rows'
  and 'page' null, 'received_at' the copy time in UTC, 'bytes' and 'sha256' the file's. read_json
  with key_column: file reads it with the same columns as a get_api manifest.
- Refused before anything is copied: a missing source and a folder as source; two rows landing on
  one name, exactly or in capitals only; an unsafe name and a blank one; a name a landing keeps for
  itself; a file already at a landed name without overwrite; a 'path' column that is missing or not
  text, on zero rows as on many; a blank path; no rows without allow_empty.
- A file that changes between the two reads is refused with nothing copied; a copy that does not
  match what was read is refused, its copies removed and no manifest written.
- One manifest per writer: this step's own manifest is refused without overwrite and replaced with
  it, a file it listed that is not landed again removed; a manifest another step wrote (get_api's,
  or one with a method) is refused even with overwrite; a folder with get_api's landing.json is
  refused for manifest.json and accepted for 'manifest: files.json', which leaves get_api's files as
  they were and refuses a name get_api's manifest lists, even with overwrite. get_api's overwrite in
  turn refuses a manifest land_files wrote.
- The 'manifest' setting must be a safe '.json' name and not landing.json; S3 encryption needs an
  's3://' folder; a folder whose parent is missing, or that is a file, is refused.
- A preview holds land_files back: it is an output step.
- Landing works in S3: to an 's3://' folder and from an 's3://' source (moto, in memory).
"""

import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl import load_pipeline
from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools import _api_landing, land_files
from dantron_etl.tools.get_api import GetApi
from dantron_etl.tools.land_files import LandFiles
from dantron_etl.tools.list_files import ListFiles
from dantron_etl.tools.read_json import ReadJson
from dantron_etl.viewer.runs import preview_plan

FIELDS = ["request", "source", "method", "status", "received_at", "bytes", "sha256", "rows", "page"]
RATES = b"region,rate\r\nNorth,1.25\r\nSouth,1.30\r\n"
BINARY = bytes(range(256)) * 3


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    folder = tmp_path / "inbox"
    folder.mkdir()
    (folder / "rates.csv").write_bytes(RATES)
    (folder / "scan.bin").write_bytes(BINARY)
    return folder


def files(*paths: Path | str, names: list[str | None] | None = None) -> Ports:
    data: dict[str, Any] = {"path": [str(path) for path in paths]}
    if names is not None:
        data["name"] = names
    return Ports({"files": pl.DataFrame(data, schema={column: pl.String for column in data})})


def run(inputs: Ports, folder: Path | str, **extra: Any) -> pl.DataFrame:
    return run_tool(LandFiles(), inputs, {"folder": str(folder), **extra})["landed"]


def refused(inputs: Ports, folder: Path | str, error: type[Exception] = ConfigError, **extra: Any) -> str:
    with pytest.raises(error) as caught:
        run(inputs, folder, **extra)
    return str(caught.value)


def manifest(folder: Path, name: str = "manifest.json") -> dict[str, Any]:
    return json.loads((folder / name).read_bytes())


def contents(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir())} if folder.exists() else {}


def get_api_landing(folder: Path) -> None:
    """A folder a get_api step finished landing one answer in."""
    answer = _api_landing.Answer(0, None, 1, "GET", "https://api.example.com/rates", 200, "2026-02-01T06:00:00Z", b'{"data": []}', 0)
    settings = _api_landing.landing_settings("get", "json", "data", [(None, None)])
    _api_landing.land("get_api", str(folder), [answer], ["page-0001.json"], settings, {})


class TestLanding:
    def test_each_file_lands_byte_for_byte_under_its_own_name(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        landed = run(files(inbox / "rates.csv", inbox / "scan.bin"), folder)
        assert contents(folder) == {"manifest.json": (folder / "manifest.json").read_bytes(), "rates.csv": RATES, "scan.bin": BINARY}
        assert landed.schema == {"name": pl.String, "source": pl.String, "bytes": pl.Int64, "sha256": pl.String}
        assert landed.rows() == [
            ("rates.csv", str(inbox / "rates.csv"), len(RATES), sha(RATES)),
            ("scan.bin", str(inbox / "scan.bin"), len(BINARY), sha(BINARY)),
        ]

    def test_the_manifest_has_get_apis_fields_with_a_files_meanings(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        run(files(inbox / "rates.csv"), folder)
        entry = manifest(folder)["rates.csv"]
        assert list(entry) == FIELDS
        assert entry["request"] is None and entry["source"] == str(inbox / "rates.csv")
        assert entry["method"] is None and entry["status"] is None and entry["rows"] is None and entry["page"] is None
        assert (entry["bytes"], entry["sha256"]) == (len(RATES), sha(RATES))
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", entry["received_at"])

    def test_the_name_column_names_the_landed_file_and_is_its_request(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        landed = run(files(inbox / "rates.csv", names=["partner_a_rates.csv"]), folder)
        assert (folder / "partner_a_rates.csv").read_bytes() == RATES and not (folder / "rates.csv").exists()
        assert manifest(folder)["partner_a_rates.csv"]["request"] == "partner_a_rates.csv"
        assert landed["name"].to_list() == ["partner_a_rates.csv"]

    def test_list_files_rows_land_as_they_are(self, inbox: Path, tmp_path: Path) -> None:
        listed = run_tool(ListFiles(), Ports({}), {"paths_matching": str(inbox / "*")})["rows"]
        landed = run(Ports({"files": listed}), tmp_path / "landed")
        assert landed["name"].to_list() == ["rates.csv", "scan.bin"]
        assert contents(tmp_path / "landed")["scan.bin"] == BINARY

    def test_read_json_reads_it_with_the_columns_of_a_get_api_manifest(self, inbox: Path, tmp_path: Path) -> None:
        run(files(inbox / "rates.csv", inbox / "scan.bin"), tmp_path / "files")
        get_api_landing(tmp_path / "answers")
        read = {"key_column": "file"}
        ours = run_tool(ReadJson(), Ports({}), {"path": str(tmp_path / "files" / "manifest.json"), **read})["rows"]
        theirs = run_tool(ReadJson(), Ports({}), {"path": str(tmp_path / "answers" / "manifest.json"), **read})["rows"]
        assert ours.columns == theirs.columns == ["file", *FIELDS]
        assert ours["file"].to_list() == ["rates.csv", "scan.bin"]

    def test_the_folder_is_made_when_its_parent_is_there(self, inbox: Path, tmp_path: Path) -> None:
        run(files(inbox / "rates.csv"), tmp_path / "landed")
        assert (tmp_path / "landed").is_dir()

    def test_a_folder_whose_parent_is_missing_is_refused(self, inbox: Path, tmp_path: Path) -> None:
        message = refused(files(inbox / "rates.csv"), tmp_path / "no" / "landed")
        assert "does not exist" in message and not (tmp_path / "no").exists()

    def test_a_folder_that_is_a_file_is_refused(self, inbox: Path, tmp_path: Path) -> None:
        (tmp_path / "landed").write_bytes(b"x")
        assert "it is a file, not a folder" in refused(files(inbox / "rates.csv"), tmp_path / "landed")


class TestRefusedBeforeAnythingIsCopied:
    def test_a_missing_source_is_refused_and_nothing_is_copied(self, inbox: Path, tmp_path: Path) -> None:
        message = refused(files(inbox / "rates.csv", inbox / "gone.csv"), tmp_path / "landed", DataError)
        assert "gone.csv" in message and "there is no file there" in message
        assert not (tmp_path / "landed").exists()

    def test_a_folder_as_a_source_is_refused(self, inbox: Path, tmp_path: Path) -> None:
        (inbox / "sub").mkdir()
        assert "it is a folder, not a file" in refused(files(inbox / "sub"), tmp_path / "landed", DataError)

    def test_two_rows_landing_on_one_name_are_refused_naming_both_sources(self, inbox: Path, tmp_path: Path) -> None:
        message = refused(files(inbox / "rates.csv", inbox / "scan.bin", names=["a.csv", "a.csv"]), tmp_path / "landed", DataError)
        assert "two files on one name" in message and "rates.csv" in message and "scan.bin" in message
        assert not (tmp_path / "landed").exists()

    def test_two_names_differing_only_in_capitals_are_refused(self, inbox: Path, tmp_path: Path) -> None:
        message = refused(files(inbox / "rates.csv", inbox / "scan.bin", names=["A.csv", "a.csv"]), tmp_path / "landed", DataError)
        assert "differ only in capitals" in message

    def test_two_different_names_land(self, inbox: Path, tmp_path: Path) -> None:
        run(files(inbox / "rates.csv", inbox / "scan.bin", names=["a.csv", "b.csv"]), tmp_path / "landed")
        assert sorted(contents(tmp_path / "landed")) == ["a.csv", "b.csv", "manifest.json"]

    @pytest.mark.parametrize("name", ["sub/a.csv", "..", ".hidden.csv", " a.csv", "", None, "CON"])
    def test_an_unsafe_or_blank_name_is_refused(self, inbox: Path, tmp_path: Path, name: str | None) -> None:
        message = refused(files(inbox / "rates.csv", names=[name]), tmp_path / "landed", DataError)
        assert "cannot name a file safely" in message and not (tmp_path / "landed").exists()

    @pytest.mark.parametrize("name", ["manifest.json", "Landing.json", "files.json"])
    def test_a_name_a_landing_keeps_for_itself_is_refused(self, inbox: Path, tmp_path: Path, name: str) -> None:
        message = refused(files(inbox / "rates.csv", names=[name]), tmp_path / "landed", DataError, manifest="files.json")
        assert "kept for a landing's manifest or settings" in message

    def test_a_name_like_a_manifest_but_not_one_lands(self, inbox: Path, tmp_path: Path) -> None:
        run(files(inbox / "rates.csv", names=["manifest_2026-01.json"]), tmp_path / "landed")
        assert (tmp_path / "landed" / "manifest_2026-01.json").read_bytes() == RATES

    def test_a_file_at_a_landed_name_is_refused_without_overwrite(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        folder.mkdir()
        (folder / "scan.bin").write_bytes(b"older")
        message = refused(files(inbox / "rates.csv", inbox / "scan.bin"), folder, DataError)
        assert "refuses to replace" in message and "scan.bin" in message
        assert contents(folder) == {"scan.bin": b"older"}

    def test_overwrite_replaces_a_file_at_a_landed_name(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        folder.mkdir()
        (folder / "scan.bin").write_bytes(b"older")
        run(files(inbox / "scan.bin"), folder, overwrite=True)
        assert (folder / "scan.bin").read_bytes() == BINARY

    @pytest.mark.parametrize("rows", [0, 2])
    def test_a_port_with_no_path_column_is_refused_with_rows_or_none(self, tmp_path: Path, rows: int) -> None:
        port = Ports({"files": pl.DataFrame({"file": ["a.csv"] * rows}, schema={"file": pl.String})})
        assert "needs a column 'path'" in refused(port, tmp_path / "landed", allow_empty=True)

    @pytest.mark.parametrize("rows", [0, 2])
    def test_a_path_column_that_is_not_text_is_refused_with_rows_or_none(self, tmp_path: Path, rows: int) -> None:
        port = Ports({"files": pl.DataFrame({"path": [1] * rows}, schema={"path": pl.Int64})})
        assert "to hold text" in refused(port, tmp_path / "landed", allow_empty=True)

    def test_a_name_column_that_is_not_text_is_refused(self, inbox: Path, tmp_path: Path) -> None:
        port = Ports({"files": pl.DataFrame({"path": [str(inbox / "rates.csv")], "name": [1]})})
        assert "'name'" in refused(port, tmp_path / "landed")

    def test_a_blank_path_is_refused(self, tmp_path: Path) -> None:
        port = Ports({"files": pl.DataFrame({"path": [None, " "]}, schema={"path": pl.String})})
        assert "with no 'path'" in refused(port, tmp_path / "landed", DataError)

    def test_no_rows_is_refused_without_allow_empty(self, tmp_path: Path) -> None:
        assert "no file to land" in refused(files(), tmp_path / "landed", DataError)
        assert not (tmp_path / "landed").exists()

    def test_no_rows_with_allow_empty_lands_an_empty_manifest(self, tmp_path: Path) -> None:
        landed = run(files(), tmp_path / "landed", allow_empty=True)
        assert landed.height == 0 and landed.columns == ["name", "source", "bytes", "sha256"]
        assert manifest(tmp_path / "landed") == {}


class TestCopiesAreChecked:
    def test_a_file_that_changes_between_the_reads_is_refused_with_nothing_copied(
        self, inbox: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        digest = land_files._digest_source

        def saved_meanwhile(source: str, config: Any) -> str:
            Path(source).write_bytes(b"region,rate\nNorth,9.99\n")
            return digest(source, config)

        monkeypatch.setattr(land_files, "_digest_source", saved_meanwhile)
        message = refused(files(inbox / "rates.csv"), tmp_path / "landed")
        assert "changed while it was being landed" in message
        assert not (tmp_path / "landed").exists()

    def test_a_file_read_the_same_twice_lands(self, inbox: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []
        digest = land_files._digest_source
        monkeypatch.setattr(land_files, "_digest_source", lambda source, config: calls.append(source) or digest(source, config))
        run(files(inbox / "rates.csv"), tmp_path / "landed")
        assert calls == [str(inbox / "rates.csv")]

    def test_a_copy_that_does_not_match_is_refused_its_copies_removed(
        self, inbox: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        put = land_files.put_file

        def damaged(tool: str, path: str, data: bytes, config: Any) -> None:
            put(tool, path, data[:-1] if path.endswith("scan.bin") else data, config)

        monkeypatch.setattr(land_files, "put_file", damaged)
        folder = tmp_path / "landed"
        message = refused(files(inbox / "rates.csv", inbox / "scan.bin"), folder)
        assert "the copy does not match what was read" in message and "scan.bin" in message
        assert contents(folder) == {}


class TestOneManifestPerWriter:
    def test_its_own_manifest_is_refused_without_overwrite(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        run(files(inbox / "rates.csv"), folder)
        before = contents(folder)
        assert "already holds manifest.json" in refused(files(inbox / "scan.bin"), folder)
        assert contents(folder) == before

    def test_overwrite_replaces_its_own_and_removes_a_file_no_longer_landed(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        run(files(inbox / "rates.csv"), folder)
        (folder / "notes.txt").write_bytes(b"put here by hand")
        run(files(inbox / "scan.bin"), folder, overwrite=True)
        assert sorted(contents(folder)) == ["manifest.json", "notes.txt", "scan.bin"]
        assert list(manifest(folder)) == ["scan.bin"]

    def test_a_get_api_manifest_is_refused_even_with_overwrite(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        get_api_landing(folder)
        before = contents(folder)
        for overwrite in (False, True):
            message = refused(files(inbox / "rates.csv"), folder, overwrite=overwrite)
            assert "holds landing.json" in message and "manifest: files.json" in message
        assert contents(folder) == before

    def test_an_unfinished_get_api_landing_is_refused_for_manifest_json(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        get_api_landing(folder)
        (folder / "manifest.json").unlink()
        assert "holds landing.json" in refused(files(inbox / "rates.csv"), folder)

    def test_a_manifest_another_step_wrote_is_refused_even_with_overwrite(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        folder.mkdir()
        entry = dict.fromkeys(FIELDS) | {"method": "GET", "status": 200}
        (folder / "manifest.json").write_bytes(json.dumps({"page-0001.json": entry}).encode())
        for overwrite in (False, True):
            assert "was not written by land_files" in refused(files(inbox / "rates.csv"), folder, overwrite=overwrite)

    def test_a_manifest_that_is_not_json_is_refused_even_with_overwrite(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        folder.mkdir()
        (folder / "manifest.json").write_bytes(b"not json")
        assert "was not written by land_files" in refused(files(inbox / "rates.csv"), folder, overwrite=True)

    def test_its_own_manifest_lands_beside_get_apis_and_leaves_it_alone(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        get_api_landing(folder)
        before = contents(folder)
        run(files(inbox / "rates.csv"), folder, manifest="files.json")
        after = contents(folder)
        assert {name: after[name] for name in before} == before
        assert list(manifest(folder, "files.json")) == ["rates.csv"]
        assert list(manifest(folder)) == ["page-0001.json"]
        # A second landing with overwrite replaces only its own record.
        run(files(inbox / "scan.bin"), folder, manifest="files.json", overwrite=True)
        assert {name: contents(folder)[name] for name in before} == before
        assert sorted(contents(folder)) == ["files.json", "landing.json", "manifest.json", "page-0001.json", "scan.bin"]

    def test_a_name_get_apis_manifest_lists_is_refused_even_with_overwrite(self, inbox: Path, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        get_api_landing(folder)
        before = contents(folder)
        for overwrite in (False, True):
            message = refused(
                files(inbox / "rates.csv", names=["Page-0001.json"]), folder, DataError, manifest="files.json", overwrite=overwrite
            )
            assert "lists that name" in message
        assert contents(folder) == before

    def test_get_apis_overwrite_refuses_a_manifest_land_files_wrote(self, inbox: Path, tmp_path: Path, api_server: Any) -> None:
        folder = tmp_path / "landed"
        run(files(inbox / "rates.csv"), folder)
        before = contents(folder)
        api_server.answer("/rates", {"data": [{"region": "North"}]})
        config = {"url": api_server.url("/rates"), "records_at": "data", "land_to": str(folder), "overwrite": True}
        with pytest.raises(ConfigError, match="get_api did not write it"):
            run_tool(GetApi(), Ports({}), config)
        assert contents(folder) == before

    def test_get_apis_overwrite_still_replaces_its_own(self, tmp_path: Path, api_server: Any) -> None:
        folder = tmp_path / "landed"
        get_api_landing(folder)
        api_server.answer("/rates", {"data": [{"region": "North"}]})
        config = {"url": api_server.url("/rates"), "records_at": "data", "land_to": str(folder), "overwrite": True}
        run_tool(GetApi(), Ports({}), config)
        assert manifest(folder)["page-0001.json"]["rows"] == 1


class TestSettings:
    @pytest.mark.parametrize(
        ("name", "said"),
        [("files.csv", "does not end in '.json'"), ("landing.json", "the name get_api keeps"), ("a/files.json", "cannot name a file")],
    )
    def test_a_manifest_name_that_cannot_be_one_is_refused(self, tmp_path: Path, name: str, said: str) -> None:
        assert said in refused(files(), tmp_path / "landed", manifest=name, allow_empty=True)

    def test_s3_encryption_without_an_s3_folder_is_refused(self, tmp_path: Path) -> None:
        message = refused(files(), tmp_path / "landed", allow_empty=True, s3_encryption="AES256")
        assert "'s3_encryption'" in message and "not an 's3://' address" in message


def test_a_preview_holds_land_files_back(tmp_path: Path) -> None:
    spec = load_pipeline(
        {
            "name": "land",
            "steps": [
                {"id": "list", "tool": "list_files", "config": {"paths_matching": "inbox/*.csv"}},
                {"id": "land", "tool": "land_files", "config": {"folder": "landed/2026-01"}, "inputs": {"files": "list.rows"}},
            ],
        }
    )
    plan = preview_plan(spec)
    assert (plan.runs, plan.held_back) == (("list",), ("land",))


class TestS3:
    @pytest.fixture
    def bucket(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
        boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
        moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")
        for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        (tmp_path / "aws_config").write_bytes(b"[default]\nregion = us-east-1\n")
        monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws_config"))
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws_credentials"))
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        with moto.mock_aws():
            client = boto3.client("s3", region_name="us-east-1")
            client.create_bucket(Bucket="example-bucket")
            yield client

    def test_land_into_an_s3_folder(self, inbox: Path, bucket: Any) -> None:
        folder = "s3://example-bucket/landed/2026-01"
        landed = run(files(inbox / "scan.bin"), folder, s3_encryption="AES256")
        keys = sorted(item["Key"] for item in bucket.list_objects_v2(Bucket="example-bucket")["Contents"])
        assert keys == ["landed/2026-01/manifest.json", "landed/2026-01/scan.bin"]
        assert bucket.get_object(Bucket="example-bucket", Key="landed/2026-01/scan.bin")["Body"].read() == BINARY
        assert landed["sha256"].to_list() == [sha(BINARY)]
        assert "already holds manifest.json" in refused(files(inbox / "scan.bin"), folder)

    def test_land_from_an_s3_source(self, bucket: Any, tmp_path: Path) -> None:
        bucket.put_object(Bucket="example-bucket", Key="inbox/rates.csv", Body=RATES)
        landed = run(files("s3://example-bucket/inbox/rates.csv"), tmp_path / "landed")
        assert (tmp_path / "landed" / "rates.csv").read_bytes() == RATES
        assert landed["source"].to_list() == ["s3://example-bucket/inbox/rates.csv"]

    def test_a_missing_s3_source_is_refused(self, bucket: Any, tmp_path: Path) -> None:
        message = refused(files("s3://example-bucket/inbox/gone.csv"), tmp_path / "landed", DataError)
        assert "there is no file at that address" in message
