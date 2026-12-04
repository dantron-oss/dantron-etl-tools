"""A scheduled run whose project keeps its files or its runs in cloud storage: what it needs, and what it reports.

The tests that save a run reach storage: moto's stand-in for S3 in memory, and the local emulators for
Google Cloud Storage and Azure (compose.yaml starts both; without them those tests skip). The rules
pinned here, each with its mirror:

- A 'gs://' address in a step adds the 'gcs' extra and GOOGLE_APPLICATION_CREDENTIALS; an 'az://' one
  adds the 'azure' extra and AZURE_STORAGE_CONNECTION_STRING. Mirror: an address of one kind adds
  nothing of another's, and a local path adds nothing.
- Where the project keeps its runs counts as a step does: a runs folder in 's3://', 'gs://' or 'az://'
  adds that storage's extra and variables. Mirror: a runs folder that is a folder adds nothing.
- `dantron-etl prefect` writes those into prefect.yaml for a project whose runs are kept in storage, with
  the line on a better sign-in for Google and Azure, and the runs_storage profile for S3.
- run_task in a project whose runs are in S3, Google Cloud Storage or Azure reports the run's address in
  its view line, and 'view --run' on that address opens the run.
"""

from __future__ import annotations

import http.client
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

from dantron_etl.scheduling import environment_names, extras_needed, run_task, write_prefect
from dantron_etl.scheduling.needs import AWS_VARIABLES, AZURE_VARIABLES, GOOGLE_VARIABLES
from dantron_etl.scheduling.task import VIEW_COMMAND
from dantron_etl.spec import Pipeline, Step
from dantron_etl.viewer import run_store
from dantron_etl.viewer.server import start_run_server


def pipeline(*configs: dict[str, Any]) -> Pipeline:
    """A pipeline built in code: one read_csv step per settings. Never run; only read."""
    steps = tuple(Step(id=f"s{at}", tool="read_csv", config=config, inputs={}) for at, config in enumerate(configs))
    return Pipeline(name="p", steps=steps)


class TestNeeds:
    @pytest.mark.parametrize(
        ("address", "extra", "variables"),
        [
            ("s3://bucket/in/ledger.csv", "s3", AWS_VARIABLES),
            ("gs://bucket/in/ledger.csv", "gcs", GOOGLE_VARIABLES),
            ("AZ://container/in/ledger.csv", "azure", AZURE_VARIABLES),
        ],
    )
    def test_an_address_in_a_step_adds_its_extra_and_variables_only(
        self, address: str, extra: str, variables: tuple[str, ...]
    ) -> None:
        spec = pipeline({"path": address})
        assert extras_needed(spec, {}) == (extra,)
        assert environment_names(spec) == tuple(sorted(variables))

    def test_every_kind_of_address_in_one_pipeline_adds_them_all(self) -> None:
        spec = pipeline({"path": "gs://b/a.csv"}, {"path": "az://c/a.csv"}, {"path": "s3://b/a.csv"})
        assert extras_needed(spec, {}) == ("azure", "gcs", "s3")
        assert environment_names(spec) == tuple(sorted(AWS_VARIABLES + GOOGLE_VARIABLES + AZURE_VARIABLES))

    @pytest.mark.parametrize(
        ("store", "extra", "variables"),
        [("s3://runs/etl", "s3", AWS_VARIABLES), ("gs://runs/etl", "gcs", GOOGLE_VARIABLES), ("az://runs/etl", "azure", AZURE_VARIABLES)],
    )
    def test_where_the_runs_are_kept_counts_as_a_step_does(self, store: str, extra: str, variables: tuple[str, ...]) -> None:
        spec = pipeline({"path": "inbox/ledger.csv"})
        assert extras_needed(spec, {}, runs_store=store) == (extra,)
        assert environment_names(spec, store) == tuple(sorted(variables))

    def test_mirror_a_runs_folder_and_local_paths_add_nothing(self) -> None:
        spec = pipeline({"path": "inbox/ledger.csv"})
        assert extras_needed(spec, {}, runs_store=None) == ()
        assert environment_names(spec, None) == ()


class TestPrefectFiles:
    def project(self, chain_project: Any, settings: str) -> Any:
        chain_project.source("inbox/ledger.csv", rows=3)
        chain_project.copy("load", ["inbox/ledger.csv"], "stage/ledger.csv")
        chain_project.settings(settings)
        return chain_project

    def deployment(self, chain_project: Any) -> tuple[dict[str, Any], str]:
        write_prefect(chain_project.root, "load", pool="managed")
        text = (chain_project.root / "prefect.yaml").read_text(encoding="utf8")
        return yaml.safe_load(text), text

    @pytest.mark.parametrize(
        ("store", "extra", "variable", "advice"),
        [
            ("gs://example-runs/etl", "gcs", "GOOGLE_APPLICATION_CREDENTIALS", "service account is better"),
            ("az://example-runs/etl", "azure", "AZURE_STORAGE_CONNECTION_STRING", "managed identity is better"),
        ],
    )
    def test_runs_in_storage_put_its_extra_and_variable_in_prefect_yaml(
        self, chain_project: Any, store: str, extra: str, variable: str, advice: str
    ) -> None:
        parsed, text = self.deployment(self.project(chain_project, f"runs_folder: {store}\n"))
        variables = parsed["deployments"][0]["work_pool"]["job_variables"]
        assert any(f"[{extra}]" in package for package in variables["pip_packages"])
        assert variable in variables["env"] and advice in text

    def test_runs_in_s3_add_the_runs_storage_profile(self, chain_project: Any) -> None:
        parsed, text = self.deployment(
            self.project(chain_project, "runs_folder: s3://example-runs/etl\nruns_storage: {aws_profile: reporting}\n")
        )
        variables = parsed["deployments"][0]["work_pool"]["job_variables"]
        assert any("[s3]" in package for package in variables["pip_packages"])
        assert "AWS_ACCESS_KEY_ID" in variables["env"] and "AWS profile reporting" in text

    def test_mirror_runs_in_a_folder_add_no_storage(self, chain_project: Any) -> None:
        parsed, text = self.deployment(self.project(chain_project, "runs_folder: output_files/runs\n"))
        variables = parsed["deployments"][0]["work_pool"]["job_variables"]
        assert not any("[" in package for package in variables["pip_packages"])
        assert variables["env"] == {} and "service account" not in text and "managed identity" not in text


# ---------------------------------------------------------------------------
# A scheduled run, saved to storage
# ---------------------------------------------------------------------------


@pytest.fixture
def aws_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """An empty bucket in moto's S3, in memory; its address."""
    boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
    moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws_config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws_credentials"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with moto.mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="example-runs")
        yield "s3://example-runs"


@pytest.fixture(params=["s3", "gs", "az"])
def store_root(request: pytest.FixtureRequest) -> str:
    """The address of an empty bucket in each storage in turn."""
    if request.param == "s3":
        return request.getfixturevalue("aws_store")
    return request.getfixturevalue("gcs_store" if request.param == "gs" else "azure_store").root


def get(server: Any, path: str) -> tuple[int, bytes]:
    parts = urlsplit(server.url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=30)
    try:
        connection.request("GET", path, headers={"Host": f"127.0.0.1:{parts.port}"})
        answer = connection.getresponse()
        return answer.status, answer.read()
    finally:
        connection.close()


class TestRunTask:
    def test_the_view_line_names_the_address_and_it_opens(
        self, chain_project: Any, store_root: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(run_store.CACHE_ENV, str(tmp_path / "run-cache"))
        chain_project.source("inbox/ledger.csv", rows=3)
        chain_project.copy("load", ["inbox/ledger.csv"], "stage/ledger.csv")
        chain_project.settings(f"runs_folder: {store_root}/etl-runs\n")
        told = run_task(chain_project.root, "load")
        assert told.finished, told.summary
        assert told.saved_to is not None and told.saved_to.startswith(f"{store_root}/etl-runs/load/")
        assert told.view_command == f"{VIEW_COMMAND} {told.saved_to}"
        assert told.view_command in told.summary
        run_store._MARKERS.clear()
        server = start_run_server(told.saved_to)
        try:
            status, page = get(server, "/")
            assert status == 200 and told.saved_to.encode() in page
            status, body = get(server, "/api/rows?port=read_0.rows")
            assert status == 200 and json.loads(body)["total"] == 3
        finally:
            server.shutdown()
            run_store._MARKERS.clear()
