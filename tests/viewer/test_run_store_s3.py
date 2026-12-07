"""Runs kept in Amazon S3: saved there, listed from there, and opened from there, as a run in a folder is.

Every test runs against moto's stand-in for S3, in memory. None reaches AWS. Each test forgets the
runs read so far, so what it lists and opens is read from the bucket, as another computer would.

The rules pinned here, each with its mirror:

- A run of a project whose runs_folder is 's3://bucket/folder' is saved on this computer, then every
  file is uploaded to '<folder>/<pipeline>/<run id>/', then complete.json, last. complete.json holds
  the run's record and the size of every other file. The copy on this computer is removed. Mirror: a
  project whose runs_folder is a folder uploads nothing and keeps the run in its slot.
- The record's saved_to is the run's address; for a run in a folder it is the folder.
- A failed run is uploaded too, and a refused one. The last good run and the last failed one are found
  in the bucket; the failed one only when it is newer than the good one, as a folder keeps them.
- A run without complete.json (an upload that stopped) is never listed; the run before it is.
- An upload that fails stops with a refusal naming the address and the copy kept on this computer; no
  complete.json is uploaded; nothing is listed; the copy kept opens with 'view --run <folder>'.
- save_rows: false uploads no rows. Mirror: true uploads every port's rows.
- A real run, and save_run for a project's own script, save to the bucket as a preview does.
- A preview's landed answers are uploaded inside its run, and the record names them by address.
- The viewer lists and opens a run in the bucket as it opens one in a folder: the same ports, the same
  rows, a search across every row, the CSV and a step's panel. The page says where the run is kept;
  a run in a folder's page says nothing of the kind.
- Opening a run fetches complete.json and the page, and no rows. A port's rows are fetched the first
  time they are asked for and kept in the cache; asked again, they are not fetched again.
- 'view --run' opens one run wherever it is: its address in the bucket (with or without a '/' at the
  end), a folder in the project, or a full path elsewhere. An address with no complete.json and a
  folder with no run are refused by name. `dantron-etl run` prints the address and the line that opens it;
  for a run in a folder it prints the folder.
"""

from __future__ import annotations

import json
import http.client
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import polars as pl
import pytest

boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")

from dantron_etl.cli import main  # noqa: E402
from dantron_etl.errors import ConfigError  # noqa: E402
from dantron_etl.preview import MANIFEST, PAGE_NAME  # noqa: E402
from dantron_etl.storage.s3 import S3  # noqa: E402
from dantron_etl.viewer import run_store  # noqa: E402
from dantron_etl.viewer.live import LIVE_FOLDER  # noqa: E402
from dantron_etl.viewer.project import ProjectError, load_entry, load_project  # noqa: E402
from dantron_etl.viewer.runs import (  # noqa: E402
    RUN_FILE,
    UNSENT_SUFFIX,
    execute,
    open_run,
    project_runs,
    save_run,
    writes,
    writes_digest,
)
from dantron_etl.viewer.server import start_run_server, start_server  # noqa: E402

BUCKET = "example-runs"
STORE = f"s3://{BUCKET}/etl-runs"
NAME = "orders"
ROWS = "party,amount\nPartner A,1234.56\nPartner B,-5.50\nPartner A,20.00\nPartner C,7.25\n"


@pytest.fixture
def aws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """An empty bucket in moto's S3, with every AWS setting of this machine out of reach, and a cache of its own."""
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
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(run_store.CACHE_ENV, str(tmp_path / "run-cache"))
    forget()
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client
    forget()


def forget() -> None:
    """Forget every run read so far, as a viewer on another computer would not have read them."""
    run_store._MARKERS.clear()
    run_store._CHAIN_RUNS.clear()


def keys(client: Any, prefix: str = "") -> list[str]:
    found = []
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix):
        found += [item["Key"] for item in page.get("Contents", ())]
    return sorted(found)


def got(client: Any, key: str) -> bytes:
    return client.get_object(Bucket=BUCKET, Key=key)["Body"].read()


def key_of(address: str) -> str:
    return address[len(f"s3://{BUCKET}/"):]


def pipeline_text(predicate: str = "[amount] > 0") -> str:
    return (
        "name: Orders kept\n"
        "steps:\n"
        "  - id: read\n"
        "    tool: read_csv\n"
        "    config: {path: pipelines/orders/orders.csv}\n"
        "  - id: keep\n"
        "    tool: filter\n"
        f"    config: {{predicate: '{predicate}'}}\n"
        "    inputs: {rows: read.rows}\n"
        "  - id: check\n"
        "    tool: assert_rows\n"
        "    config: {predicate: '[amount] < 1000000', label: not huge}\n"
        "    inputs: {rows: keep.true}\n"
        "  - id: save\n"
        "    tool: write_csv\n"
        "    config: {path: out/kept.csv, overwrite: true, make_folders: true}\n"
        "    inputs: {rows: keep.true}\n"
    )


def make_project(root: Path, runs_folder: str = STORE, extra: str = "", predicate: str = "[amount] > 0") -> Any:
    (root / "pipelines" / NAME).mkdir(parents=True, exist_ok=True)
    (root / "etl-project.yaml").write_bytes(
        f"runs_folder: '{runs_folder}'\n{extra}pipelines:\n  {NAME}:\n    focus: party\n".encode("utf8")
    )
    (root / "pipelines" / NAME / "orders.csv").write_bytes(ROWS.encode("utf8"))
    (root / "pipelines" / f"{NAME}.yaml").write_bytes(pipeline_text(predicate).encode("utf8"))
    return load_project(root)


def preview(project: Any) -> Any:
    return execute(project, project.pipelines[NAME], "preview")


@pytest.fixture
def project(tmp_path: Path, aws: Any) -> Any:
    return make_project(tmp_path / "project")


class Uploads:
    """Every object the S3 backend uploads, by key, in the order the uploads ended."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, fail_on: str | None = None) -> None:
        self.keys: list[str] = []
        real = S3.upload

        def upload(backend: S3, tool: str, address: Any, source: Any, config: Any) -> None:
            if fail_on is not None and address.key.endswith(fail_on):
                raise ConfigError(f"{tool} cannot write '{address.text}': AWS refused access (AccessDenied).")
            real(backend, tool, address, source, config)
            self.keys.append(address.key)

        monkeypatch.setattr(S3, "upload", upload)


class Fetches:
    """Every object the S3 backend fetches, by key."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.keys: list[str] = []
        real = S3.fetch

        def fetch(backend: S3, tool: str, field: str, address: Any, config: Any) -> bytes:
            self.keys.append(address.key)
            return real(backend, tool, field, address, config)

        monkeypatch.setattr(S3, "fetch", fetch)


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------


class TestSaving:
    def test_a_preview_is_uploaded_whole_with_complete_json(self, project: Any, aws: Any) -> None:
        record = preview(project)
        assert record.outcome == "finished", record.message
        assert record.saved_to.startswith(f"{STORE}/{NAME}/")
        folder = key_of(record.saved_to) + "/"
        uploaded = {key[len(folder):] for key in keys(aws, folder)}
        marker = json.loads(got(aws, folder + run_store.COMPLETE_FILE))
        assert set(marker["files"]) == uploaded - {run_store.COMPLETE_FILE}
        assert {RUN_FILE, MANIFEST, PAGE_NAME} <= uploaded
        ports = json.loads(got(aws, folder + MANIFEST))
        assert {entry["file"] for entry in ports.values()} <= uploaded
        assert all(marker["files"][name] == len(got(aws, folder + name)) for name in marker["files"])
        assert marker["run"] == json.loads(got(aws, folder + RUN_FILE))

    def test_complete_json_is_uploaded_last(self, project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        uploads = Uploads(monkeypatch)
        preview(project)
        assert len(uploads.keys) > 3
        assert uploads.keys[-1].endswith("/" + run_store.COMPLETE_FILE)
        assert sum(key.endswith(run_store.COMPLETE_FILE) for key in uploads.keys) == 1

    def test_the_copy_on_this_computer_is_removed(self, project: Any) -> None:
        preview(project)
        # The run's live progress stays beside the runs a while, for the viewer: names and counts, no copy of the run.
        left = [
            path for path in project.runs_folder.rglob("*")
            if path.is_file() and LIVE_FOLDER not in path.relative_to(project.runs_folder).parts
        ]
        assert left == []
        assert (project.root / ".dantron" / ".gitignore").read_bytes() == b"*\n"

    def test_mirror_a_runs_folder_uploads_nothing(self, tmp_path: Path, aws: Any) -> None:
        here = make_project(tmp_path / "here", runs_folder="output_files/runs")
        record = preview(here)
        assert record.saved_to == str(here.runs_folder / NAME) == str(record.directory)
        assert keys(aws) == []

    def test_a_failed_upload_is_refused_naming_the_copy_kept_here(
        self, project: Any, aws: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        Uploads(monkeypatch, fail_on=".parquet")
        with pytest.raises(ProjectError) as caught:
            preview(project)
        said = str(caught.value)
        kept = next((project.runs_folder / f"{NAME}{UNSENT_SUFFIX}").iterdir())
        assert str(kept) in said and STORE in said and "AccessDenied" in said
        assert (kept / RUN_FILE).is_file() and (kept / MANIFEST).is_file()
        assert not [key for key in keys(aws) if key.endswith(run_store.COMPLETE_FILE)]
        forget()
        assert project_runs(project, NAME) == (None, None)
        reopened = open_run(str(kept))
        assert reopened.outcome == "finished" and reopened.directory == kept.resolve()

    def test_a_failed_run_is_uploaded_too(self, tmp_path: Path, aws: Any) -> None:
        failing = make_project(tmp_path / "p", predicate="[amount] > 0").pipelines[NAME]
        failing_text = pipeline_text().replace("[amount] < 1000000", "[amount] < 100")
        failing.path.write_bytes(failing_text.encode("utf8"))
        project = load_project(tmp_path / "p")
        record = preview(project)
        assert record.outcome == "failed" and record.failed_step == "check"
        assert record.saved_to.startswith(f"{STORE}/{NAME}/")
        forget()
        good, failed = project_runs(project, NAME)
        assert good is None and failed is not None and failed.saved_to == record.saved_to

    def test_a_refused_run_is_uploaded_too(self, tmp_path: Path, aws: Any) -> None:
        project = make_project(tmp_path / "p")
        project.pipelines[NAME].path.write_bytes(b"name: broken\nsteps:\n  - id: read\n    tool: no_such_tool\n")
        record = preview(load_project(tmp_path / "p"))
        assert record.outcome == "refused"
        assert run_store.COMPLETE_FILE in {key.rsplit("/", 1)[-1] for key in keys(aws, key_of(record.saved_to))}

    def test_a_good_run_newer_than_a_failed_one_hides_it(self, tmp_path: Path, aws: Any) -> None:
        root = tmp_path / "p"
        project = make_project(root)
        good_text = project.pipelines[NAME].path.read_bytes()
        project.pipelines[NAME].path.write_bytes(good_text.replace(b"[amount] < 1000000", b"[amount] < 100"))
        failed = preview(load_project(root))
        project.pipelines[NAME].path.write_bytes(good_text)
        good = preview(load_project(root))
        forget()
        assert project_runs(load_project(root), NAME) == (good, None)
        # Mirror: a failed run newer than the good one is shown beside it.
        project.pipelines[NAME].path.write_bytes(good_text.replace(b"[amount] < 1000000", b"[amount] < 100"))
        newer = preview(load_project(root))
        forget()
        found = project_runs(load_project(root), NAME)
        assert found[0] is not None and found[0].saved_to == good.saved_to
        assert found[1] is not None and found[1].saved_to == newer.saved_to != failed.saved_to

    def test_save_rows_false_uploads_no_rows(self, tmp_path: Path, aws: Any) -> None:
        record = preview(make_project(tmp_path / "p", extra="save_rows: false\n"))
        names = keys(aws, key_of(record.saved_to))
        assert not [key for key in names if key.endswith(".parquet")]
        assert any(key.endswith(MANIFEST) for key in names)
        # Mirror: rows saved, every port's rows uploaded.
        kept = preview(make_project(tmp_path / "q"))
        assert any(key.endswith(".parquet") for key in keys(aws, key_of(kept.saved_to)))

    def test_a_real_run_saves_to_the_bucket(self, project: Any) -> None:
        entry = project.pipelines[NAME]
        digest = writes_digest(writes(load_entry(project, entry), project.root))
        record = execute(project, entry, "real", confirm_digest=digest)
        assert record.outcome == "finished", record.message
        assert record.saved_to.startswith(f"{STORE}/{NAME}/") and record.kind == "real"
        assert (project.root / "out" / "kept.csv").is_file()

    def test_save_run_for_a_projects_own_script_saves_to_the_bucket(self, project: Any, aws: Any) -> None:
        from dantron_etl import run_pipeline

        spec = load_entry(project, project.pipelines[NAME])
        trace = run_pipeline(spec, until=("check",), base_dir=project.root)
        record = save_run(project, NAME, spec, trace)
        assert record.saved_to.startswith(f"{STORE}/{NAME}/")
        forget()
        assert project_runs(project, NAME)[0].saved_to == record.saved_to


class TestLanded:
    def test_a_previews_landed_answers_are_uploaded_inside_its_run(self, tmp_path: Path, aws: Any, api_server: Any) -> None:
        api_server.answer("/rates", raw=b'{"data": [{"region": "North", "amount": 1234.56}]}')
        root = tmp_path / "p"
        (root / "pipelines").mkdir(parents=True)
        (root / "etl-project.yaml").write_bytes(f"runs_folder: {STORE}\n".encode("utf8"))
        settings = f"{{url: '{api_server.url('/rates')}', records_at: data, land_to: landed/2026-01, make_folders: true}}"
        (root / "pipelines" / "rates.yaml").write_bytes(
            (
                "name: Rates\nsteps:\n  - id: fetch\n    tool: get_api\n"
                f"    config: {settings}\n"
                "  - id: check\n    tool: assert_rows\n    config: {predicate: '[amount] > 0', label: positive}\n"
                "    inputs: {rows: fetch.rows}\n"
            ).encode("utf8")
        )
        project = load_project(root)
        record = execute(project, project.pipelines["rates"], "preview")
        assert record.outcome == "finished", record.message
        folder = key_of(record.saved_to)
        assert f"{folder}/landed/fetch/page-0001.json" in keys(aws, folder)
        saved = json.loads(got(aws, f"{folder}/{RUN_FILE}"))
        assert saved["landed"] == {"fetch": f"{record.saved_to}/landed/fetch"}
        assert not (root / "landed").exists()


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


class TestListing:
    def test_an_upload_without_complete_json_is_not_listed(self, project: Any, aws: Any) -> None:
        first = preview(project)
        second = preview(project)
        aws.delete_object(Bucket=BUCKET, Key=f"{key_of(second.saved_to)}/{run_store.COMPLETE_FILE}")
        forget()
        good, failed = project_runs(project, NAME)
        assert failed is None and good is not None and good.saved_to == first.saved_to

    def test_mirror_the_newest_complete_run_is_listed(self, project: Any) -> None:
        preview(project)
        second = preview(project)
        forget()
        assert project_runs(project, NAME)[0].saved_to == second.saved_to

    def test_a_listed_run_is_read_from_the_bucket(self, project: Any) -> None:
        record = preview(project)
        forget()
        good, _ = project_runs(project, NAME)
        assert good is not None
        assert (good.pipeline, good.kind, good.outcome, good.steps_ran, good.held_back) == (
            record.pipeline, record.kind, record.outcome, record.steps_ran, record.held_back
        )
        assert good.directory == run_store.cache_folder(record.saved_to)


# ---------------------------------------------------------------------------
# The viewer
# ---------------------------------------------------------------------------


def get(server: Any, path: str) -> tuple[int, dict[str, str], bytes]:
    parts = urlsplit(server.url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=30)
    try:
        connection.request("GET", path, headers={"Host": f"127.0.0.1:{parts.port}"})
        answer = connection.getresponse()
        return answer.status, dict(answer.getheaders()), answer.read()
    finally:
        connection.close()


def get_json(server: Any, path: str) -> Any:
    status, _, body = get(server, path)
    assert status == 200, body
    return json.loads(body)


@pytest.fixture
def viewer(project: Any) -> Iterator[Any]:
    server = start_server(project, port=0, reveal=lambda target: None)  # type: ignore[arg-type,return-value]
    try:
        yield server
    finally:
        server.shutdown()


def parquet_rows(aws: Any, record: Any, port: str) -> pl.DataFrame:
    folder = key_of(record.saved_to)
    entry = json.loads(got(aws, f"{folder}/{MANIFEST}"))[port]
    import io

    return pl.read_parquet(io.BytesIO(got(aws, f"{folder}/{entry['file']}")))


class TestTheViewer:
    def test_the_page_says_where_the_run_is_kept(self, project: Any, viewer: Any) -> None:
        record = preview(project)
        forget()
        status, headers, _ = get(viewer, f"/{NAME}/")
        assert status == 303 and headers["Location"] == f"/{NAME}/good/"
        status, _, body = get(viewer, f"/{NAME}/good/")
        assert status == 200
        assert f"This run is kept in <code>{record.saved_to}</code>" in body.decode("utf-8")

    def test_mirror_a_run_in_a_folder_says_nothing_of_where_it_is_kept(self, tmp_path: Path, aws: Any) -> None:
        here = make_project(tmp_path / "here", runs_folder="output_files/runs")
        preview(here)
        server = start_server(here, port=0)
        try:
            _, _, body = get(server, f"/{NAME}/good/")
        finally:
            server.shutdown()
        assert b"This run is kept in" not in body

    def test_ports_rows_search_csv_and_panel_come_from_the_bucket(self, project: Any, aws: Any, viewer: Any) -> None:
        record = preview(project)
        forget()
        base = f"/{NAME}/good/api"
        ports = get_json(viewer, f"{base}/ports")["ports"]
        assert ports == json.loads(got(aws, f"{key_of(record.saved_to)}/{MANIFEST}"))
        rows = get_json(viewer, f"{base}/rows?port=read.rows&limit=500")
        expected = parquet_rows(aws, record, "read.rows")
        assert rows["total"] == expected.height == 4
        assert [row[0] for row in rows["rows"]] == expected["party"].to_list()
        searched = get_json(viewer, f"{base}/rows?port=read.rows&f.party=Partner%20A")
        assert searched["matched"] == 2 and {row[0] for row in searched["rows"]} == {"Partner A"}
        status, _, body = get(viewer, f"{base}/csv?port=keep.true")
        assert status == 200
        assert pl.read_csv(body).height == parquet_rows(aws, record, "keep.true").height
        status, _, panel = get(viewer, f"{base}/panel?step=keep")
        assert status == 200 and panel == got(aws, f"{key_of(record.saved_to)}/panels/keep.html")

    def test_the_same_rows_as_a_run_in_a_folder(self, tmp_path: Path, project: Any, viewer: Any) -> None:
        preview(project)
        here = make_project(tmp_path / "here", runs_folder="output_files/runs")
        preview(here)
        local = start_server(here, port=0)
        try:
            for port in ("read.rows", "keep.true", "keep.false"):
                path = f"/{NAME}/good/api/rows?port={port}&limit=500"
                assert get_json(viewer, path) == get_json(local, path)
        finally:
            local.shutdown()

    def test_opening_a_run_fetches_no_rows_and_a_port_is_fetched_once(
        self, project: Any, viewer: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        preview(project)
        forget()
        fetches = Fetches(monkeypatch)
        assert get(viewer, f"/{NAME}/good/")[0] == 200
        assert not [key for key in fetches.keys if key.endswith(".parquet")]
        get_json(viewer, f"/{NAME}/good/api/rows?port=read.rows")
        first = [key for key in fetches.keys if key.endswith(".parquet")]
        assert len(first) == 1
        get_json(viewer, f"/{NAME}/good/api/rows?port=read.rows&f.party=Partner")
        get_json(viewer, f"/{NAME}/good/api/rows?port=read.rows&offset=1")
        assert [key for key in fetches.keys if key.endswith(".parquet")] == first


# ---------------------------------------------------------------------------
# view --run
# ---------------------------------------------------------------------------


@pytest.fixture
def opened() -> Iterator[list[Any]]:
    servers: list[Any] = []
    yield servers
    for server in servers:
        server.shutdown()


def open_one(opened: list[Any], where: str) -> Any:
    server = start_run_server(where)
    opened.append(server)
    return server


class TestViewOneRun:
    @pytest.mark.parametrize("slash", ["", "/"])
    def test_a_run_in_the_bucket_opens_by_its_address(self, project: Any, aws: Any, opened: list[Any], slash: str) -> None:
        record = preview(project)
        forget()
        server = open_one(opened, record.saved_to + slash)
        status, _, page = get(server, "/")
        assert status == 200 and record.saved_to.encode("utf-8") in page
        rows = get_json(server, "/api/rows?port=keep.true")
        assert rows["total"] == parquet_rows(aws, record, "keep.true").height
        assert get_json(server, "/api/ports")["ports"] == json.loads(got(aws, f"{key_of(record.saved_to)}/{MANIFEST}"))
        assert get(server, "/orders/api/file")[0] == 404

    def test_a_run_in_a_folder_and_at_a_full_path_opens(self, tmp_path: Path, aws: Any, opened: list[Any]) -> None:
        here = make_project(tmp_path / "here", runs_folder="output_files/runs")
        in_project = preview(here)
        elsewhere = tmp_path / "mounted" / "etl-runs"
        full = make_project(tmp_path / "full", runs_folder=elsewhere.as_posix())
        at_full_path = preview(full)
        assert at_full_path.directory == elsewhere / NAME
        for record in (in_project, at_full_path):
            server = open_one(opened, record.saved_to)
            assert get(server, "/")[0] == 200
            assert get_json(server, "/api/rows?port=read.rows")["total"] == 4

    def test_an_address_with_no_complete_run_is_refused(self, project: Any, aws: Any) -> None:
        record = preview(project)
        aws.delete_object(Bucket=BUCKET, Key=f"{key_of(record.saved_to)}/{run_store.COMPLETE_FILE}")
        forget()
        with pytest.raises(ProjectError, match=run_store.COMPLETE_FILE) as caught:
            start_run_server(record.saved_to)
        assert record.saved_to in str(caught.value)

    def test_a_folder_with_no_run_is_refused(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        empty = tmp_path / "nothing here"
        empty.mkdir()
        assert main(["view", "--run", str(empty), "--no-browser"]) == 1
        assert str(empty) in capsys.readouterr().err


class TestTheCommand:
    def test_run_prints_the_address_and_how_to_open_it(
        self, project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(project.root)
        assert main(["run", NAME]) == 0
        said = capsys.readouterr().out
        forget()
        good, _ = project_runs(project, NAME)
        assert good is not None and f"dantron-etl view --run {good.saved_to}" in said

    def test_mirror_a_run_in_a_folder_prints_its_folder(
        self, tmp_path: Path, aws: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        here = make_project(tmp_path / "here", runs_folder="output_files/runs")
        monkeypatch.chdir(here.root)
        assert main(["run", NAME]) == 0
        said = capsys.readouterr().out
        assert str(here.runs_folder / NAME) in said and "--run" not in said
