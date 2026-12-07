"""Runs kept in Google Cloud Storage and in Azure Blob Storage: saved, listed and opened as runs in S3 are.

Every test that reaches storage runs against the service's local emulator, once for each: fake-gcs-
server for 'gs://', Azurite for 'az://' (compose.yaml starts both). Without them those tests skip. Each
test forgets the runs read so far, so what it lists and opens is read from storage, as another
computer would.

The rules pinned here, each with its mirror:

- A run of a project whose runs_folder is 'gs://bucket/folder' or 'az://container/folder' is uploaded to
  '<folder>/<pipeline>/<run id>/', with complete.json last, holding the run's record and the size of
  every other file. The copy on this computer is removed. saved_to is the run's address.
- A run without complete.json (an upload that stopped) is never listed; the complete run before it is.
  Mirror: the newest complete run is the one listed.
- An upload that fails stops with a refusal naming the address and the copy kept on this computer, and
  nothing is listed.
- The viewer lists and opens a run in storage as it opens one in a folder: the same ports, the same rows,
  a search across every row. 'view --run <address>' opens one run; an address with no complete.json is
  refused naming it. `dantron-etl run` prints the address and the line that opens it.
- A chain's run is uploaded as one file and read back, latest first; run_member's run opens by its address.
- runs_storage is refused beside a 'gs://' or 'az://' runs_folder: neither takes a setting, so it would
  do nothing. Mirror: runs_folder alone is kept.
"""

from __future__ import annotations

import http.client
import json
from collections.abc import Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from dantron_etl.chains import chain_runs, load_chain, run_chain, run_member
from dantron_etl.cli import main
from dantron_etl.errors import ConfigError
from dantron_etl.preview import MANIFEST, PAGE_NAME
from dantron_etl.storage import backend_for
from dantron_etl.viewer import run_store
from dantron_etl.viewer.live import LIVE_FOLDER
from dantron_etl.viewer.project import ProjectError, load_project
from dantron_etl.viewer.runs import RUN_FILE, UNSENT_SUFFIX, execute, open_run, project_runs
from dantron_etl.viewer.server import start_run_server, start_server

NAME = "orders"
ROWS = b"party,amount\nPartner A,1234.56\nPartner B,-5.50\nPartner A,20.00\nPartner C,7.25\n"


@pytest.fixture(autouse=True)
def own_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(run_store.CACHE_ENV, str(tmp_path / "run-cache"))
    forget()
    yield
    forget()


def forget() -> None:
    """Forget every run read so far, as a viewer on another computer would not have read them."""
    run_store._MARKERS.clear()
    run_store._CHAIN_RUNS.clear()


def make_project(root: Path, runs_folder: str, extra: str = "") -> Any:
    (root / "pipelines" / NAME).mkdir(parents=True, exist_ok=True)
    (root / "etl-project.yaml").write_bytes(f"runs_folder: '{runs_folder}'\n{extra}".encode("utf8"))
    (root / "pipelines" / NAME / "orders.csv").write_bytes(ROWS)
    (root / "pipelines" / f"{NAME}.yaml").write_bytes(
        b"name: Orders kept\nsteps:\n"
        b"  - id: read\n    tool: read_csv\n    config: {path: pipelines/orders/orders.csv}\n"
        b"  - id: keep\n    tool: filter\n    config: {predicate: '[amount] > 0'}\n    inputs: {rows: read.rows}\n"
        b"  - id: save\n    tool: write_csv\n    config: {path: out/kept.csv, overwrite: true, make_folders: true}\n"
        b"    inputs: {rows: keep.true}\n"
    )
    return load_project(root)


@pytest.fixture
def project(tmp_path: Path, cloud_store: Any) -> Any:
    return make_project(tmp_path / "project", cloud_store.address("etl-runs"))


def preview(project: Any) -> Any:
    return execute(project, project.pipelines[NAME], "preview")


class Uploads:
    """Every object the backend uploads, by key, in the order the uploads ended."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, scheme: str, fail_on: str | None = None) -> None:
        self.keys: list[str] = []
        kind = type(backend_for(scheme))
        real = kind.upload

        def upload(backend: Any, tool: str, address: Any, source: Any, config: Any) -> None:
            if fail_on is not None and address.key.endswith(fail_on):
                raise ConfigError(f"{tool} cannot write '{address.text}': access was refused.")
            real(backend, tool, address, source, config)
            self.keys.append(address.key)

        monkeypatch.setattr(kind, "upload", upload)


# ---------------------------------------------------------------------------
# Saving and listing
# ---------------------------------------------------------------------------


class TestSaving:
    def test_a_preview_is_uploaded_whole_with_complete_json_last(
        self, project: Any, cloud_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uploads = Uploads(monkeypatch, cloud_store.scheme)
        record = preview(project)
        assert record.outcome == "finished", record.message
        assert record.saved_to.startswith(cloud_store.address(f"etl-runs/{NAME}/"))
        folder = cloud_store.key_of(record.saved_to) + "/"
        uploaded = {key[len(folder):] for key in cloud_store.keys(folder)}
        marker = json.loads(cloud_store.got(folder + run_store.COMPLETE_FILE))
        assert set(marker["files"]) == uploaded - {run_store.COMPLETE_FILE}
        assert {RUN_FILE, MANIFEST, PAGE_NAME} <= uploaded
        assert all(marker["files"][name] == len(cloud_store.got(folder + name)) for name in marker["files"])
        assert uploads.keys[-1] == folder + run_store.COMPLETE_FILE
        assert sum(key.endswith(run_store.COMPLETE_FILE) for key in uploads.keys) == 1
        # The run's live progress stays beside the runs a while, for the viewer: names and counts, no copy of the run.
        assert [
            path for path in project.runs_folder.rglob("*")
            if path.is_file() and LIVE_FOLDER not in path.relative_to(project.runs_folder).parts
        ] == []

    def test_an_upload_without_complete_json_is_not_listed(self, project: Any, cloud_store: Any) -> None:
        first = preview(project)
        second = preview(project)
        cloud_store.remove(f"{cloud_store.key_of(second.saved_to)}/{run_store.COMPLETE_FILE}")
        forget()
        good, failed = project_runs(project, NAME)
        assert failed is None and good is not None and good.saved_to == first.saved_to

    def test_mirror_the_newest_complete_run_is_listed(self, project: Any) -> None:
        preview(project)
        second = preview(project)
        forget()
        assert project_runs(project, NAME)[0].saved_to == second.saved_to

    def test_a_failed_upload_is_refused_naming_the_copy_kept_here(
        self, project: Any, cloud_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        Uploads(monkeypatch, cloud_store.scheme, fail_on=".parquet")
        with pytest.raises(ProjectError) as caught:
            preview(project)
        kept = next((project.runs_folder / f"{NAME}{UNSENT_SUFFIX}").iterdir())
        assert str(kept) in str(caught.value) and cloud_store.address("etl-runs") in str(caught.value)
        assert not [key for key in cloud_store.keys() if key.endswith(run_store.COMPLETE_FILE)]
        forget()
        assert project_runs(project, NAME) == (None, None)


# ---------------------------------------------------------------------------
# Opening
# ---------------------------------------------------------------------------


def get(server: Any, path: str) -> tuple[int, bytes]:
    parts = urlsplit(server.url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=30)
    try:
        connection.request("GET", path, headers={"Host": f"127.0.0.1:{parts.port}"})
        answer = connection.getresponse()
        return answer.status, answer.read()
    finally:
        connection.close()


def get_json(server: Any, path: str) -> Any:
    status, body = get(server, path)
    assert status == 200, body
    return json.loads(body)


@pytest.fixture
def servers() -> Iterator[list[Any]]:
    made: list[Any] = []
    yield made
    for server in made:
        server.shutdown()


class TestOpening:
    def test_the_viewer_lists_and_opens_a_run_with_the_rows_a_folder_gives(
        self, project: Any, tmp_path: Path, servers: list[Any]
    ) -> None:
        record = preview(project)
        here = make_project(tmp_path / "here", "output_files/runs")
        preview(here)
        forget()
        stored, local = start_server(project, port=0), start_server(here, port=0)
        servers += [stored, local]
        status, page = get(stored, f"/{NAME}/good/")
        assert status == 200 and f"This run is kept in <code>{record.saved_to}</code>".encode() in page
        for port in ("read.rows", "keep.true", "keep.false"):
            path = f"/{NAME}/good/api/rows?port={port}&limit=500"
            assert get_json(stored, path) == get_json(local, path)
        searched = get_json(stored, f"/{NAME}/good/api/rows?port=read.rows&f.party=Partner%20A")
        assert searched["matched"] == 2

    def test_view_run_opens_one_run_by_its_address(self, project: Any, servers: list[Any]) -> None:
        record = preview(project)
        forget()
        server = start_run_server(record.saved_to)
        servers.append(server)
        status, page = get(server, "/")
        assert status == 200 and record.saved_to.encode() in page
        assert get_json(server, "/api/rows?port=keep.true")["total"] == 3
        assert open_run(record.saved_to).outcome == "finished"

    def test_an_address_with_no_complete_run_is_refused_naming_it(self, project: Any, cloud_store: Any) -> None:
        record = preview(project)
        cloud_store.remove(f"{cloud_store.key_of(record.saved_to)}/{run_store.COMPLETE_FILE}")
        forget()
        with pytest.raises(ProjectError, match=run_store.COMPLETE_FILE) as caught:
            start_run_server(record.saved_to)
        assert record.saved_to in str(caught.value)

    def test_run_prints_the_address_and_how_to_open_it(
        self, project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(project.root)
        assert main(["run", NAME]) == 0
        said = capsys.readouterr().out
        forget()
        good, _ = project_runs(project, NAME)
        assert good is not None and f"dantron-etl view --run {good.saved_to}" in said


# ---------------------------------------------------------------------------
# Chains
# ---------------------------------------------------------------------------


def threads(size: int) -> Executor:
    return ThreadPoolExecutor(size)


class TestChains:
    def test_a_chains_run_is_uploaded_as_one_file_and_read_back_latest_first(
        self, chain_project: Any, cloud_store: Any
    ) -> None:
        chain_project.month_end()
        chain_project.settings(f"runs_folder: {cloud_store.address('etl-runs')}\n")
        plan = load_chain(chain_project.root, "month_end", {"period": "2026-12"})

        def run() -> Any:
            return run_chain(
                chain_project.root, "month_end", confirm_digest=plan.digest, parameters={"period": "2026-12"},
                executor=threads, echo_steps=False,
            )

        first, second = run(), run()
        assert first.outcome == second.outcome == "finished"
        assert cloud_store.key_of(second.saved_to) in cloud_store.keys("etl-runs/month_end.chain/")
        assert not second.saved.exists()
        forget()
        found = chain_runs(chain_project.project(), "month_end")
        assert [one.saved_to for one in found] == [second.saved_to, first.saved_to]
        member = run_member(chain_project.root, "month_end", "load_ledger", {"period": "2026-12"})
        assert member.saved_to.startswith(cloud_store.address("etl-runs/load_ledger/"))
        forget()
        assert open_run(member.saved_to).pipeline == "load_ledger"


# ---------------------------------------------------------------------------
# The project's settings
# ---------------------------------------------------------------------------


class TestSettings:
    @pytest.mark.parametrize("scheme", ["gs", "az"])
    def test_runs_storage_beside_gs_or_az_is_refused_as_doing_nothing(self, tmp_path: Path, scheme: str) -> None:
        with pytest.raises(ProjectError) as caught:
            make_project(tmp_path, f"{scheme}://example-runs/etl-runs", extra="runs_storage: {aws_profile: reporting}\n")
        assert "runs_storage" in str(caught.value) and "aws_profile" in str(caught.value)

    @pytest.mark.parametrize("scheme", ["gs", "az"])
    def test_mirror_runs_folder_alone_is_kept(self, tmp_path: Path, scheme: str) -> None:
        project = make_project(tmp_path, f"{scheme.upper()}://example-runs//etl-runs/")
        assert project.runs_store == f"{scheme}://example-runs/etl-runs"
        assert dict(project.runs_storage) == {}
