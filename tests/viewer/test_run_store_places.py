"""Where runs can be kept, the storage layer under them, and the cache a run in storage is opened through.

The rules pinned here, each with its mirror:

- runs_folder is a folder in the project, a full path (a Windows one on Windows), or an address a
  backend serves. A one-letter scheme is a Windows drive, not an address. An address with no bucket,
  or a wildcard, is refused; so is one no backend serves, naming the addresses that are.
- runs_storage holds the sign-in settings of the storage the runs are kept in, as its backend takes
  them: an unknown key, a KMS key without KMS, and runs_storage beside a runs_folder that is a folder
  are refused by name. Mirror: aws_profile is kept, and the save signs in with it; a profile that is
  not set up stops the save, naming the profile and the copy kept on this computer.
- An S3-compatible store is reached through AWS_ENDPOINT_URL_S3: the run's uploads go there.
- A backend added with register_backend is served everywhere at once: a runs_folder in it saves,
  lists and opens a run, a file tool writes to it, and a refusal lists it among the addresses served.
- The file tools' old name for the S3 backend is the very module the storage layer uses.
- The S3 backend lists the folders directly under a prefix, and fetches a byte range of an object.
  It makes one client for one sign-in and uses it again; another profile or AWS setting makes another.
- The cache drops a run not opened for 14 days, then the runs opened longest ago while it holds more
  than its limit. Mirror: a run opened lately, in a cache under its limit, is kept.
"""

from __future__ import annotations

import io
import os
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

import polars as pl
import pytest

from dantron_etl import storage
from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.preview import PortStore
from dantron_etl.registry import get_tool
from dantron_etl.storage import Address, StoredObject, register_backend
from dantron_etl.viewer import run_store
from dantron_etl.viewer.project import ProjectError, _runs_folder, load_project
from dantron_etl.viewer.runs import UNSENT_SUFFIX, execute, open_run, project_runs, run_files

NAME = "orders"
ROWS = b"party,amount\nPartner A,1234.56\nPartner B,-5.50\n"


def make_project(root: Path, settings: str) -> Any:
    (root / "pipelines" / NAME).mkdir(parents=True, exist_ok=True)
    (root / "etl-project.yaml").write_bytes(settings.encode("utf8"))
    (root / "pipelines" / NAME / "orders.csv").write_bytes(ROWS)
    (root / "pipelines" / f"{NAME}.yaml").write_bytes(
        b"name: Orders\nsteps:\n  - id: read\n    tool: read_csv\n    config: {path: pipelines/orders/orders.csv}\n"
        b"  - id: keep\n    tool: filter\n    config: {predicate: '[amount] > 0'}\n    inputs: {rows: read.rows}\n"
        b"  - id: save\n    tool: write_csv\n    config: {path: out/kept.csv, overwrite: true, make_folders: true}\n    inputs: {rows: keep.true}\n"
    )
    return load_project(root)


def refused(root: Path, settings: str) -> str:
    with pytest.raises(ProjectError) as caught:
        make_project(root, settings)
    return str(caught.value)


@pytest.fixture(autouse=True)
def own_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(run_store.CACHE_ENV, str(tmp_path / "run-cache"))
    run_store._MARKERS.clear()
    yield
    run_store._MARKERS.clear()


# ---------------------------------------------------------------------------
# Where runs can be kept
# ---------------------------------------------------------------------------


class TestRunsFolder:
    def test_a_full_path_keeps_the_runs_there(self, tmp_path: Path) -> None:
        elsewhere = tmp_path / "share" / "etl-runs"
        project = make_project(tmp_path / "p", f"runs_folder: '{elsewhere}'\n")
        record = execute(project, project.pipelines[NAME], "preview")
        assert project.runs_store is None
        assert record.directory == elsewhere / NAME and (elsewhere / NAME / "run.json").is_file()

    @pytest.mark.skipif(os.name != "nt", reason="a Windows path is a full path only on Windows")
    def test_a_windows_full_path_keeps_the_runs_there(self, tmp_path: Path) -> None:
        elsewhere = str(tmp_path / "share" / "etl-runs")
        assert "\\" in elsewhere and elsewhere[1] == ":"
        project = make_project(tmp_path / "p", f"runs_folder: '{elsewhere}'\n")
        assert project.runs_folder == Path(elsewhere)
        assert execute(project, project.pipelines[NAME], "preview").directory == Path(elsewhere) / NAME

    @pytest.mark.parametrize("drive", ["C:/etl-runs", "C://etl-runs", "D:\\etl-runs"])
    def test_a_drive_letter_is_not_an_address(self, drive: str) -> None:
        assert _runs_folder(drive, None) == (drive, None)

    @pytest.mark.parametrize("address", ["abfss://container/runs", "ftp://host/runs", "https://example.com/runs"])
    def test_an_address_no_backend_serves_is_refused_naming_those_that_are(self, tmp_path: Path, address: str) -> None:
        said = refused(tmp_path, f"runs_folder: '{address}'\n")
        assert address in said and "'s3://' (Amazon S3)" in said and "full path" in said

    @pytest.mark.parametrize("address", ["s3://", "s3:///runs", "s3://bucket/runs/*", "s3://buck?t/runs"])
    def test_an_address_with_no_bucket_or_a_wildcard_is_refused(self, tmp_path: Path, address: str) -> None:
        said = refused(tmp_path, f"runs_folder: '{address}'\n")
        assert address in said and "bucket" in said

    @pytest.mark.parametrize(
        ("written", "kept"),
        [("s3://bucket", "s3://bucket"), ("s3://bucket/", "s3://bucket"), ("S3://bucket//etl-runs//", "s3://bucket/etl-runs")],
    )
    def test_mirror_an_s3_address_is_kept_without_a_slash_at_the_end(self, tmp_path: Path, written: str, kept: str) -> None:
        assert make_project(tmp_path, f"runs_folder: '{written}'\n").runs_store == kept


class TestRunsStorage:
    def test_aws_profile_is_kept(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, "runs_folder: s3://bucket/runs\nruns_storage: {aws_profile: reporting}\n")
        assert dict(project.runs_storage) == {"aws_profile": "reporting"}

    def test_an_unknown_setting_is_refused_by_name(self, tmp_path: Path) -> None:
        said = refused(tmp_path, "runs_folder: s3://bucket/runs\nruns_storage: {aws_secret: x}\n")
        assert "runs_storage" in said and "aws_secret" in said

    def test_a_kms_key_without_kms_is_refused(self, tmp_path: Path) -> None:
        said = refused(tmp_path, "runs_folder: s3://bucket/runs\nruns_storage: {s3_kms_key_id: alias/runs-key}\n")
        assert "s3_kms_key_id" in said and "aws:kms" in said

    def test_not_a_mapping_is_refused(self, tmp_path: Path) -> None:
        assert "runs_storage" in refused(tmp_path, "runs_folder: s3://bucket/runs\nruns_storage: reporting\n")

    def test_beside_a_folder_it_would_do_nothing_and_is_refused(self, tmp_path: Path) -> None:
        said = refused(tmp_path, "runs_folder: output_files/runs\nruns_storage: {aws_profile: reporting}\n")
        assert "runs_storage" in said and "would do nothing" in said


# ---------------------------------------------------------------------------
# Signing in to S3, and an S3-compatible store
# ---------------------------------------------------------------------------


@pytest.fixture
def aws_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "aws_config"
    config.write_bytes(b"[profile reporting]\nregion = us-east-1\n")
    credentials = tmp_path / "aws_credentials"
    credentials.write_bytes(b"[reporting]\naws_access_key_id = testing\naws_secret_access_key = testing\n")
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
                 "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture
def bucket(aws_settings: None) -> Iterator[Any]:
    boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
    moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="example-runs")
        yield client


class TestSigningIn:
    def test_the_save_signs_in_with_runs_storage_profile(self, tmp_path: Path, bucket: Any) -> None:
        project = make_project(tmp_path, "runs_folder: s3://example-runs/etl-runs\nruns_storage: {aws_profile: reporting}\n")
        record = execute(project, project.pipelines[NAME], "preview")
        assert record.saved_to.startswith("s3://example-runs/etl-runs/orders/")

    def test_a_profile_not_set_up_stops_the_save_naming_it_and_the_copy_here(self, tmp_path: Path, bucket: Any) -> None:
        project = make_project(tmp_path, "runs_folder: s3://example-runs/etl-runs\nruns_storage: {aws_profile: nobody}\n")
        with pytest.raises(ProjectError) as caught:
            execute(project, project.pipelines[NAME], "preview")
        said = str(caught.value)
        kept = next((project.runs_folder / f"{NAME}{UNSENT_SUFFIX}").iterdir())
        assert "'nobody'" in said and str(kept) in said

    def test_an_s3_compatible_store_is_reached_through_aws_endpoint_url_s3(
        self, tmp_path: Path, aws_settings: None, api_server: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
        monkeypatch.setenv("AWS_ENDPOINT_URL_S3", api_server.url(""))
        project = make_project(tmp_path, "runs_folder: s3://example-runs/etl-runs\n")
        with pytest.raises(ProjectError):
            execute(project, project.pipelines[NAME], "preview")  # the stand-in store answers every request 404
        sent = [(method, target) for method, target, _, _ in api_server.requests]
        assert any(method == "PUT" and target.startswith("/example-runs/etl-runs/orders/") for method, target in sent)


# ---------------------------------------------------------------------------
# The storage layer
# ---------------------------------------------------------------------------


class Memory:
    """A storage service held in memory, as a new backend would be written: 'mem://box/key'."""

    scheme = "mem"
    title = "Memory store"

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def settings(self, writes: bool) -> Mapping[str, Any]:
        return {}

    def notes(self, writes: bool) -> tuple[str, ...]:
        return ()

    def field_help(self, writes: bool) -> Mapping[str, str]:
        return {}

    def check_settings(self, tool: str, config: Mapping[str, Any], used: bool) -> None:
        return None

    def size(self, tool: str, field: str, address: Address, config: Mapping[str, Any]) -> int | None:
        found = self.objects.get((address.bucket, address.key))
        return None if found is None else len(found)

    def fetch(self, tool: str, field: str, address: Address, config: Mapping[str, Any]) -> bytes:
        if (address.bucket, address.key) not in self.objects:
            raise ConfigError(f"{tool} found no file at '{address.text}'")
        return self.objects[(address.bucket, address.key)]

    def fetch_range(self, tool: str, field: str, address: Address, start: int, length: int, config: Mapping[str, Any]) -> bytes:
        return self.fetch(tool, field, address, config)[start:start + length]

    def listing(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[StoredObject]:
        moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
        return [
            StoredObject(key, len(data), moment)
            for (box, key), data in sorted(self.objects.items())
            if box == bucket and key.startswith(prefix)
        ]

    def folders(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[str]:
        found = {key[len(prefix):].split("/")[0] for (box, key) in self.objects if box == bucket and key.startswith(prefix)
                 and "/" in key[len(prefix):]}
        return sorted(found)

    def upload(self, tool: str, address: Address, source: IO[bytes], config: Mapping[str, Any]) -> None:
        self.objects[(address.bucket, address.key)] = source.read()

    def delete(self, tool: str, bucket: str, keys: Sequence[str], config: Mapping[str, Any]) -> None:
        for key in keys:
            self.objects.pop((bucket, key), None)


@pytest.fixture
def memory() -> Iterator[Memory]:
    backend = Memory()
    register_backend(backend)
    try:
        yield backend
    finally:
        storage._BACKENDS.pop("mem", None)


class TestANewBackend:
    def test_a_runs_folder_in_it_saves_lists_and_opens_a_run(self, tmp_path: Path, memory: Memory) -> None:
        project = make_project(tmp_path, "runs_folder: mem://box/etl-runs\n")
        record = execute(project, project.pipelines[NAME], "preview")
        assert record.saved_to.startswith("mem://box/etl-runs/orders/")
        assert ("box", record.saved_to[len("mem://box/"):] + "/" + run_store.COMPLETE_FILE) in memory.objects
        run_store._MARKERS.clear()
        assert project_runs(project, NAME)[0].saved_to == record.saved_to
        opened = open_run(record.saved_to)
        rows = PortStore(opened.directory, run_files(opened)).window("keep.true")
        assert rows.rows == (("Partner A", "1234.56"),)

    def test_a_file_tool_writes_to_it(self, memory: Memory) -> None:
        rows = pl.DataFrame({"party": ["Partner A"], "amount": [1234.56]})
        run_tool(get_tool("write_csv"), Ports({"rows": rows}), {"path": "mem://box/out/kept.csv"})
        assert pl.read_csv(io.BytesIO(memory.objects[("box", "out/kept.csv")])).equals(rows)

    def test_a_refusal_lists_it_among_the_addresses_served(self, tmp_path: Path, memory: Memory) -> None:
        said = refused(tmp_path, "runs_folder: 'ftp://host/runs'\n")
        assert "'mem://' (Memory store)" in said and "'s3://' (Amazon S3)" in said

    def test_mirror_without_it_its_addresses_are_refused(self, tmp_path: Path) -> None:
        said = refused(tmp_path, "runs_folder: 'mem://box/etl-runs'\n")
        assert "'mem://box/etl-runs'" in said and "Memory store" not in said


class TestTheS3Backend:
    def test_the_file_tools_old_name_is_the_storage_layers_module(self) -> None:
        from dantron_etl.storage import s3
        from dantron_etl.tools import _s3

        assert _s3 is s3

    def test_a_client_is_made_once_for_one_sign_in(self, aws_settings: None, monkeypatch: pytest.MonkeyPatch) -> None:
        pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
        from dantron_etl.storage import s3

        monkeypatch.setattr(s3, "_CLIENTS", {})
        first = s3._client("read_csv", "s3://example-runs/k", {})
        assert s3._client("write_csv", "s3://example-runs/other", {}) is first
        # Mirror: another profile, or another AWS setting, makes another client.
        assert s3._client("read_csv", "s3://example-runs/k", {"aws_profile": "reporting"}) is not first
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
        moved = s3._client("read_csv", "s3://example-runs/k", {})
        assert moved is not first and moved.meta.region_name == "eu-west-1"

    def test_folders_lists_only_the_folders_directly_under_a_prefix(self, bucket: Any) -> None:
        for key in ("runs/orders/a/run.json", "runs/orders/b/x/run.json", "runs/orders/loose.json", "runs/other/c/run.json"):
            bucket.put_object(Bucket="example-runs", Key=key, Body=b"{}")
        backend = storage.backend_for("s3")
        assert backend is not None
        assert backend.folders("test", "f", "example-runs", "runs/orders/", {}) == ["a", "b"]
        assert backend.folders("test", "f", "example-runs", "runs/nothing/", {}) == []

    def test_fetch_range_reads_part_of_an_object(self, bucket: Any) -> None:
        bucket.put_object(Bucket="example-runs", Key="data.bin", Body=b"0123456789")
        backend = storage.backend_for("s3")
        assert backend is not None
        at = Address("s3://example-runs/data.bin", "s3", "example-runs", "data.bin")
        assert backend.fetch_range("test", "f", at, 2, 3, {}) == b"234"
        assert backend.fetch_range("test", "f", at, 8, 5, {}) == b"89"
        assert backend.fetch_range("test", "f", at, 20, 5, {}) == b""
        missing = Address("s3://example-runs/none.bin", "s3", "example-runs", "none.bin")
        with pytest.raises(ConfigError, match="found no file at 's3://example-runs/none.bin'"):
            backend.fetch_range("test", "f", missing, 0, 5, {})


# ---------------------------------------------------------------------------
# The cache of fetched run files
# ---------------------------------------------------------------------------


def cached_run(name: str, size: int, opened_days_ago: float, now: float) -> Path:
    folder = run_store.cache_root() / name
    folder.mkdir(parents=True)
    (folder / "rows.parquet").write_bytes(b"x" * size)
    used = folder / ".used"
    used.write_bytes(b"")
    moment = now - opened_days_ago * 86400
    os.utime(used, (moment, moment))
    return folder


class TestTheCache:
    def test_a_run_not_opened_for_14_days_is_dropped(self) -> None:
        now = time.time()
        old = cached_run("old", 10, 15, now)
        recent = cached_run("recent", 10, 1, now)
        assert run_store.sweep_cache(now=now) == [old]
        assert not old.exists() and recent.exists()

    def test_over_its_limit_the_runs_opened_longest_ago_go_first(self) -> None:
        now = time.time()
        oldest = cached_run("oldest", 600, 3, now)
        middle = cached_run("middle", 600, 2, now)
        newest = cached_run("newest", 600, 1, now)
        assert run_store.sweep_cache(now=now, max_bytes=1300) == [oldest]
        assert middle.exists() and newest.exists()

    def test_mirror_under_its_limit_and_opened_lately_everything_is_kept(self) -> None:
        now = time.time()
        kept = [cached_run(name, 100, 2, now) for name in ("one", "two")]
        assert run_store.sweep_cache(now=now, max_bytes=1000) == []
        assert all(folder.exists() for folder in kept)

    def test_the_cache_is_outside_the_project_and_named_by_the_run(self, tmp_path: Path) -> None:
        first = run_store.cache_folder("s3://example-runs/etl-runs/orders/one")
        assert first.parent == tmp_path / "run-cache"
        assert first == run_store.cache_folder("s3://example-runs/etl-runs/orders/one/")
        assert first != run_store.cache_folder("s3://example-runs/etl-runs/orders/two")
