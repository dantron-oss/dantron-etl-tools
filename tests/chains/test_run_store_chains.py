"""A chain's runs, and run_member's, kept in Amazon S3 when the project keeps its runs there.

Every test runs against moto's stand-in for S3, in memory. The chain's pipelines run in threads, so
they see the same stand-in. The rules pinned here, each with its mirror:

- A chain's run is uploaded as one file, '<folder>/<chain>.chain/<file>.json', and removed from this
  computer. ChainRun.saved_to is its address; each pipeline's directory is its own run's address.
  Mirror: a project whose runs_folder is a folder keeps the chain's run there, and saved_to is its path.
- chain_runs reads a chain's runs from the bucket, the latest first, as another computer would.
- The lock that lets one real run of a chain go at a time is a file on this computer, in the project's
  own work folder, never in the bucket.
- An upload of the chain's run that fails is refused, naming the address and the copy kept here.
- run_member saves its pipeline's run in the bucket, and its record's saved_to opens with 'view --run'.
"""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")

from dantron_etl.chains import ChainError, chain_runs, load_chain, run_chain, run_member  # noqa: E402
from dantron_etl.chains import running  # noqa: E402
from dantron_etl.errors import ConfigError  # noqa: E402
from dantron_etl.storage.s3 import S3  # noqa: E402
from dantron_etl.viewer import run_store  # noqa: E402
from dantron_etl.viewer.runs import open_run  # noqa: E402

BUCKET = "example-runs"
STORE = f"s3://{BUCKET}/etl-runs"


@pytest.fixture
def aws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """An empty bucket in moto's S3, with every AWS setting of this machine out of reach."""
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
                 "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws_config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws_credentials"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv(run_store.CACHE_ENV, str(tmp_path / "run-cache"))
    forget()
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client
    forget()


def forget() -> None:
    run_store._MARKERS.clear()
    run_store._CHAIN_RUNS.clear()


def keys(client: Any, prefix: str = "") -> list[str]:
    return sorted(item["Key"] for item in client.list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", ()))


def threads(size: int) -> Executor:
    return ThreadPoolExecutor(size)


@pytest.fixture
def stored(chain_project: Any, aws: Any) -> Any:
    chain_project.month_end()
    chain_project.settings(f"runs_folder: {STORE}\n")
    return chain_project


def run(chain_project: Any) -> Any:
    plan = load_chain(chain_project.root, "month_end", {"period": "2026-12"})
    return run_chain(
        chain_project.root, "month_end", confirm_digest=plan.digest, parameters={"period": "2026-12"},
        executor=threads, echo_steps=False,
    )


class TestAChainsRun:
    def test_the_chains_run_is_uploaded_as_one_file_and_removed_here(self, stored: Any, aws: Any) -> None:
        result = run(stored)
        assert result.outcome == "finished"
        assert result.saved_to.startswith(f"{STORE}/month_end.chain/") and result.saved_to.endswith(".json")
        assert result.saved_to[len(f"s3://{BUCKET}/"):] in keys(aws, "etl-runs/month_end.chain/")
        assert not result.saved.exists()

    def test_each_pipeline_names_its_own_run_by_address(self, stored: Any) -> None:
        result = run(stored)
        for member in result.members:
            assert member.directory is not None and member.directory.startswith(f"{STORE}/{member.pipeline}/")
            assert open_run(member.directory).pipeline == member.pipeline

    def test_chain_runs_are_read_from_the_bucket_latest_first(self, stored: Any) -> None:
        first = run(stored)
        second = run(stored)
        forget()
        found = chain_runs(stored.project(), "month_end")
        assert [one.saved_to for one in found] == [second.saved_to, first.saved_to]
        assert chain_runs(stored.project(), "month_end", limit=1)[0].members == second.members

    def test_mirror_a_runs_folder_keeps_the_chains_run_there(self, chain_project: Any, aws: Any) -> None:
        chain_project.month_end()
        result = run(chain_project)
        assert result.saved.is_file() and result.saved_to == str(result.saved)
        assert keys(aws) == []

    def test_the_lock_is_on_this_computer_in_the_projects_work_folder(
        self, stored: Any, aws: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        taken: list[Path] = []
        real = running.take_lock

        def watching(path: Path, *rest: Any) -> Any:
            taken.append(path)
            return real(path, *rest)

        monkeypatch.setattr(running, "take_lock", watching)
        run(stored)
        assert len(taken) == 1
        assert taken[0].parent == stored.project().runs_folder / "month_end.chain"
        assert stored.root.resolve() / ".dantron" in taken[0].parents
        assert not [key for key in keys(aws) if key.endswith(".lock")]

    def test_a_failed_upload_of_the_chains_run_is_refused_naming_the_copy_here(
        self, stored: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = S3.upload

        def refusing(backend: S3, tool: str, address: Any, source: Any, config: Any) -> None:
            if ".chain/" in address.key:
                raise ConfigError(f"{tool} cannot write '{address.text}': AWS refused access (AccessDenied).")
            real(backend, tool, address, source, config)

        monkeypatch.setattr(S3, "upload", refusing)
        with pytest.raises(ChainError) as caught:
            run(stored)
        said = str(caught.value)
        kept = next((stored.project().runs_folder / "month_end.chain").glob("*.json"))
        assert str(kept) in said and f"{STORE}/month_end.chain/" in said


class TestRunMember:
    def test_run_member_saves_to_the_bucket_and_reports_where(self, stored: Any, aws: Any) -> None:
        record = run_member(stored.root, "month_end", "load_ledger", {"period": "2026-12"})
        assert record.outcome == "finished", record.message
        assert record.saved_to.startswith(f"{STORE}/load_ledger/")
        forget()
        reopened = open_run(record.saved_to)
        assert (reopened.pipeline, reopened.kind, reopened.outcome) == ("load_ledger", "real", "finished")
