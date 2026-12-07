"""The command reads the project's env file: ``env_file: .env`` in etl-project.yaml.

Every test works on a real project folder with a real SQLite database, whose address is held by an
environment variable that only the env file sets. Rules pinned here, each with its mirror:

- ``run`` reads the file: a read_table step finds its connection. With ``--no-env-file`` it does
  not, and the step is refused by the variable's name.
- A variable already set in the environment wins over the file; one not set takes the file's value.
- A chain's pipelines, each run in a process of its own, see the file's variables, from the command
  and from the viewer's chain run.
- A file the settings name that is missing stops every command that reads it (run, check, prefect,
  chain suggest, view) before anything runs; ``--no-env-file`` skips it and the command goes on.
- A file git tracks is refused, saying how to untrack it; the same file untracked is read.
- A value is never in what the command prints nor in the saved run's files.
- The Python API never reads the file: ``execute``, ``run_alone`` and ``load_chain`` see only the
  environment they are given.
- The setting must be a path; it is read from the project folder, or in full.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.cli import _read_env_file, main
from dantron_etl.chains import load_chain
from dantron_etl.scheduling import run_alone
from dantron_etl.viewer.project import ProjectError, load_project
from dantron_etl.viewer.runs import execute
from dantron_etl.viewer.server import start_server

GIT = shutil.which("git")
DB_VARIABLE = "ETL_ENVFILE_TEST_DB"
SECRET_VARIABLE = "ETL_ENVFILE_TEST_TOKEN"
SECRET = "zq9-Unseen-Secret-4471"
WAIT_SECONDS = 60.0


def call(argv: list[str]) -> int:
    try:
        return main(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)


def database(path: Path, rows: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("create table ledger (id integer, amount real)")
        connection.executemany("insert into ledger values (?, ?)", [(n, n * 1.5) for n in range(1, rows + 1)])
    return path


def read_ledger(name: str, writes: str | None = None) -> str:
    steps: list[dict[str, Any]] = [{"id": "read", "tool": "read_table", "config": {"connection": DB_VARIABLE, "table": "ledger"}}]
    if writes is not None:
        steps.append({"id": "write", "tool": "write_csv", "config": {"path": writes, "overwrite": True}, "inputs": {"rows": "read.rows"}})
    else:
        steps.append({"id": "keep", "tool": "select_columns", "config": {"columns": ["id"]}, "inputs": {"rows": "read.rows"}})
        steps.append({"id": "out", "tool": "write_csv", "config": {"path": f"out/{name}.csv", "overwrite": True}, "inputs": {"rows": "keep.rows"}})
    return yaml.safe_dump({"name": name, "steps": steps}, sort_keys=False)


@pytest.fixture
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The test's variables are not set to start with, and are taken away again afterwards."""
    for name in (DB_VARIABLE, SECRET_VARIABLE):
        # Set first, so monkeypatch takes it away again even when the command sets it during the test.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    yield


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_environment: None) -> Path:
    """A project whose .env holds the database address, three rows in it, and a secret nothing reads."""
    root = tmp_path / "project"
    (root / "pipelines").mkdir(parents=True)
    (root / "chains").mkdir()
    (root / "out").mkdir()
    db = database(root / "data" / "ledger.db", rows=3)
    (root / "etl-project.yaml").write_bytes(b"env_file: .env\n")
    (root / ".env").write_bytes(
        f"# the database the steps read\n{DB_VARIABLE}=sqlite:///{db}\n{SECRET_VARIABLE}='{SECRET}'\n".encode()
    )
    (root / "pipelines" / "ledger.yaml").write_bytes(read_ledger("ledger").encode())
    monkeypatch.chdir(root)
    return root


def run_record(root: Path, pipeline: str) -> dict[str, Any]:
    found = sorted((root / "output_files" / "runs" / pipeline).rglob("run.json"))
    assert found, f"no run of {pipeline} was saved"
    return json.loads(found[-1].read_bytes())


# ---------------------------------------------------------------------------
# run reads the file; --no-env-file does not
# ---------------------------------------------------------------------------


class TestRun:
    def test_a_step_finds_its_connection_in_the_env_file(self, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert call(["run", "ledger"]) == 0, capsys.readouterr().err
        assert "read (read_table): 3 rows out" in capsys.readouterr().out
        assert run_record(project, "ledger")["outcome"] == "finished"

    def test_with_no_env_file_the_step_is_refused_by_the_variables_name(
        self, project: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert call(["run", "ledger", "--no-env-file"]) == 1
        assert DB_VARIABLE in capsys.readouterr().err

    def test_a_variable_already_set_wins_over_the_file(
        self, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        other = database(tmp_path / "other.db", rows=5)
        monkeypatch.setenv(DB_VARIABLE, f"sqlite:///{other}")
        assert call(["run", "ledger"]) == 0
        assert "read (read_table): 5 rows out" in capsys.readouterr().out

    def test_no_value_is_printed_or_saved_with_the_run(self, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert call(["run", "ledger", "--write", "--yes"]) == 0
        printed = capsys.readouterr()
        assert SECRET not in printed.out + printed.err
        saved = [path for path in (project / "output_files").rglob("*") if path.is_file()]
        assert saved
        for path in saved:
            assert SECRET.encode() not in path.read_bytes(), path

    def test_the_file_is_read_from_the_project_folder_from_a_folder_below_it(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(project / "pipelines")
        assert call(["run", "ledger"]) == 0, capsys.readouterr().err

    def test_a_full_path_is_read_as_it_is(
        self, project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        elsewhere = tmp_path / "secrets" / "ledger.env"
        elsewhere.parent.mkdir()
        (project / ".env").replace(elsewhere)
        (project / "etl-project.yaml").write_bytes(f"env_file: {json.dumps(str(elsewhere))}\n".encode())
        assert call(["run", "ledger"]) == 0, capsys.readouterr().err


# ---------------------------------------------------------------------------
# A missing file, and a file git tracks
# ---------------------------------------------------------------------------


@pytest.fixture
def missing(project: Path) -> Path:
    """The project of :func:`project` with its .env gone, a chain, and a pipeline that reads no variable."""
    (project / ".env").unlink()
    (project / "data.csv").write_bytes(b"id,amount\n1,2.5\n")
    plain = {"name": "plain", "steps": [
        {"id": "read", "tool": "read_csv", "config": {"path": "data.csv"}},
        {"id": "write", "tool": "write_csv", "config": {"path": "out/plain.csv", "overwrite": True}, "inputs": {"rows": "read.rows"}},
    ]}
    (project / "pipelines" / "plain.yaml").write_bytes(yaml.safe_dump(plain, sort_keys=False).encode())
    (project / "chains" / "nightly.yaml").write_bytes(b"pipelines:\n  - plain\n")
    return project


COMMANDS_THAT_READ_IT = {
    "run": ["run", "plain"],
    "run a chain": ["run", "nightly"],
    "check": ["check", "pipelines/plain.yaml"],
    "check a chain": ["check", "chains/nightly.yaml"],
    "chain suggest": ["chain", "suggest", "weekly", "plain", "--print"],
    "prefect": ["prefect", "plain"],
}


class TestMissingFile:
    @pytest.mark.parametrize("argv", list(COMMANDS_THAT_READ_IT.values()), ids=list(COMMANDS_THAT_READ_IT))
    def test_a_missing_file_stops_the_command_before_anything_runs(
        self, missing: Path, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert call(argv) == 1
        said = capsys.readouterr()
        assert "env_file" in said.err and "Create it" in said.err and "--no-env-file" in said.err
        assert str(missing / ".env") in said.err
        assert not (missing / "output_files").exists()
        assert not (missing / "plain_flow.py").exists()

    @pytest.mark.parametrize("argv", list(COMMANDS_THAT_READ_IT.values()), ids=list(COMMANDS_THAT_READ_IT))
    def test_with_no_env_file_the_command_goes_on(
        self, missing: Path, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert call([*argv, "--no-env-file"]) == 0, capsys.readouterr().err

    def test_view_stops_on_a_missing_file_before_it_serves(self, missing: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert call(["view", "--no-browser", "--port", "0"]) == 1
        assert "Create it" in capsys.readouterr().err

    def test_view_of_one_saved_run_stops_on_a_missing_file_too(
        self, missing: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert call(["view", "--no-browser", "--run", str(missing / "nowhere")]) == 1
        assert "Create it" in capsys.readouterr().err

    def test_a_file_that_is_not_named_is_not_read(self, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
        (project / "etl-project.yaml").write_bytes(b"")
        assert call(["run", "ledger"]) == 1
        assert DB_VARIABLE in capsys.readouterr().err


@pytest.mark.skipif(GIT is None, reason="git is not installed")
class TestTrackedFile:
    def repo(self, project: Path) -> None:
        for words in (["init", "-q"], ["config", "user.email", "test@example.com"], ["config", "user.name", "Test"]):
            subprocess.run([GIT, *words], cwd=project, check=True, timeout=30)

    def test_a_file_git_tracks_is_refused_with_how_to_untrack_it(
        self, project: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.repo(project)
        subprocess.run([GIT, "add", ".env"], cwd=project, check=True, timeout=30)
        assert call(["run", "ledger"]) == 1
        said = capsys.readouterr().err
        assert "tracked by git" in said and "git rm --cached .env" in said
        assert SECRET not in said
        assert not (project / "output_files").exists()

    def test_the_same_file_untracked_in_a_repository_is_read(
        self, project: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.repo(project)
        assert call(["run", "ledger"]) == 0, capsys.readouterr().err

    def test_with_no_env_file_a_tracked_file_is_not_looked_at(
        self, project: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.repo(project)
        subprocess.run([GIT, "add", ".env"], cwd=project, check=True, timeout=30)
        assert call(["run", "ledger", "--no-env-file"]) == 1
        assert "tracked by git" not in capsys.readouterr().err


# ---------------------------------------------------------------------------
# A chain's pipelines, each in a process of its own
# ---------------------------------------------------------------------------


@pytest.fixture
def chained(project: Path) -> Path:
    (project / "pipelines" / "copy_ledger.yaml").write_bytes(read_ledger("copy_ledger", "out/ledger.csv").encode())
    (project / "chains" / "month_end.yaml").write_bytes(b"pipelines:\n  - copy_ledger\n")
    return project


def test_a_chains_pipelines_see_the_file_from_the_command(chained: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert call(["run", "month_end", "--write", "--yes"]) == 0, capsys.readouterr()
    assert (chained / "out" / "ledger.csv").read_bytes().count(b"\n") == 4


def test_a_chains_pipelines_see_the_file_from_the_viewers_run(chained: Path) -> None:
    import http.client

    project = load_project(chained)
    found = _read_env_file(project, argparse.Namespace(no_env_file=False))
    assert found is not None and DB_VARIABLE in found.from_file
    server = start_server(project, port=0, env_file=found)
    try:
        def ask(method: str, target: str, body: dict[str, Any] | None = None) -> Any:
            connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
            try:
                headers = {"X-Run-Token": server.token, "Content-Type": "application/json"}
                connection.request(method, target, body=json.dumps(body).encode() if body else None, headers=headers)
                answer = connection.getresponse()
                return answer.status, json.loads(answer.read())
            finally:
                connection.close()

        status, plan = ask("GET", "/month_end/api/plan")
        assert status == 200 and plan["problem"] is None, plan
        status, started = ask(
            "POST", "/api/run-chain",
            {"chain": "month_end", "parameters": {}, "confirm": "month_end", "digest": plan["digest"], "today": None},
        )
        assert status == 202, started
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            _, now = ask("GET", "/month_end/api/progress?since=0")
            if now["state"] not in ("running", "idle"):
                break
            time.sleep(0.1)
        assert now["state"] == "finished", now
    finally:
        server.shutdown()
    assert (chained / "out" / "ledger.csv").read_bytes().count(b"\n") == 4
    assert SECRET.encode() not in b"".join(p.read_bytes() for p in (chained / "output_files").rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# The Python API never reads it
# ---------------------------------------------------------------------------


class TestPythonApi:
    def test_execute_does_not_read_the_file(self, project: Path) -> None:
        loaded = load_project(project)
        record = execute(loaded, loaded.pipelines["ledger"], "preview")
        assert record.outcome != "finished"
        assert DB_VARIABLE in (record.message or "")

    def test_run_alone_does_not_read_the_file(self, project: Path) -> None:
        record = run_alone(project, "ledger")
        assert record.outcome != "finished"
        assert DB_VARIABLE in (record.message or "")

    def test_load_chain_and_load_project_leave_the_environment_as_it_was(self, chained: Path) -> None:
        import os

        before = dict(os.environ)
        load_chain(chained, "month_end")
        assert load_project(chained).env_file == chained.resolve() / ".env"
        assert dict(os.environ) == before

    def test_the_command_does_read_it(self, chained: Path) -> None:
        """The mirror of the three above: the same project, through the command's own reading."""
        import os

        _read_env_file(load_project(chained), argparse.Namespace(no_env_file=False))
        assert os.environ[DB_VARIABLE].startswith("sqlite:///")
        record = execute(load_project(chained), load_project(chained).pipelines["ledger"], "preview")
        assert record.outcome == "finished"


# ---------------------------------------------------------------------------
# The setting itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("written", ["5", "''", "[.env]", "{a: b}"])
def test_a_setting_that_is_not_a_path_is_refused_by_name(tmp_path: Path, written: str) -> None:
    (tmp_path / "pipelines").mkdir()
    (tmp_path / "etl-project.yaml").write_bytes(f"env_file: {written}\n".encode())
    with pytest.raises(ProjectError, match="'env_file'"):
        load_project(tmp_path)


def test_no_setting_means_no_env_file(tmp_path: Path) -> None:
    (tmp_path / "pipelines").mkdir()
    (tmp_path / ".env").write_bytes(b"A=1\n")
    assert load_project(tmp_path).env_file is None
