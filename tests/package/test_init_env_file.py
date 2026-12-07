"""``init`` and ``new`` and the env file: the setting written, and the file kept out of git.

Rules pinned here, each with its mirror:

- With a ``.env`` beside it, the settings init writes name it (``env_file: .env``) and load with it;
  without one, the line stays a comment and the settings name none.
- With a ``.env`` beside it, a ``.gitignore`` already there gains a line leaving it out; without one,
  that ``.gitignore`` is left exactly as it was. One that already leaves it out is left alone too.
- An env file the settings already name is the one left out of git, whatever its name.
- Settings already there that do not name a ``.env`` beside them are left alone, and the command says
  which line to add; settings that name it get no such line.
- ``new`` writes the setting as a comment and a ``.gitignore`` that leaves ``.env`` out.

Each is checked twice where git can be asked: once in a git checkout, asking git, and once in a
plain folder, reading the file.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from dantron_etl.cli import main
from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.scaffold import init_project, write_project

GIT = shutil.which("git")


def call(argv: list[str]) -> int:
    try:
        return main(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)


def ignored(folder: Path, name: str) -> bool:
    """Whether the folder's own .gitignore leaves ``name`` out: asked of git in a git checkout."""
    lines = (folder / ".gitignore").read_text(encoding="utf-8").splitlines()
    if GIT is not None and (folder / ".git").is_dir():
        asked = subprocess.run(
            [GIT, "-c", f"core.excludesFile={os.devnull}", "check-ignore", "-q", "--no-index", name], cwd=folder, timeout=30
        )
        return asked.returncode == 0
    return name in lines or f"/{name}" in lines


@pytest.fixture(params=["git", "plain"])
def repo(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    folder = tmp_path / "month_end"
    folder.mkdir()
    if request.param == "git":
        if GIT is None:
            pytest.skip("git is not installed")
        subprocess.run([GIT, "init", "-q"], cwd=folder, check=True, timeout=30)
    return folder


class TestTheSetting:
    def test_a_env_file_beside_it_is_named_in_the_settings_init_writes(self, repo: Path) -> None:
        (repo / ".env").write_bytes(b"A=1\n")
        init_project(repo)
        settings = yaml.safe_load((repo / "etl-project.yaml").read_bytes())
        assert settings["env_file"] == ".env"
        assert load_project(repo).env_file == repo.resolve() / ".env"

    def test_without_one_the_line_stays_a_comment(self, repo: Path) -> None:
        init_project(repo)
        text = (repo / "etl-project.yaml").read_text(encoding="utf-8")
        assert "env_file" not in yaml.safe_load(text)
        assert "# env_file: .env" in text.splitlines()
        assert load_project(repo).env_file is None


class TestGitignore:
    def test_a_gitignore_there_gains_a_line_for_a_env_file_beside_it(self, repo: Path) -> None:
        (repo / ".gitignore").write_bytes(b"*.pyc\n")
        (repo / ".env").write_bytes(b"A=1\n")
        report = init_project(repo)
        assert ignored(repo, ".env")
        assert (repo / ".gitignore").read_bytes().startswith(b"*.pyc\n")
        assert ".env" in report.ignored and (repo / ".gitignore") in report.added

    def test_without_a_env_file_the_gitignore_gains_no_such_line(self, repo: Path) -> None:
        (repo / ".gitignore").write_bytes(b"*.pyc\noutput_files/\n")
        report = init_project(repo)
        assert (repo / ".gitignore").read_bytes() == b"*.pyc\noutput_files/\n"
        assert report.ignored == []

    def test_a_gitignore_that_already_leaves_it_out_is_left_alone(self, repo: Path) -> None:
        (repo / ".gitignore").write_bytes(b"output_files/\n.env\n")
        (repo / ".env").write_bytes(b"A=1\n")
        report = init_project(repo)
        assert (repo / ".gitignore").read_bytes() == b"output_files/\n.env\n"
        assert (repo / ".gitignore") in report.skipped

    def test_a_new_gitignore_leaves_it_out(self, repo: Path) -> None:
        (repo / ".env").write_bytes(b"A=1\n")
        init_project(repo)
        assert ignored(repo, ".env")

    def test_the_env_file_the_settings_name_is_the_one_left_out(self, repo: Path) -> None:
        (repo / "etl-project.yaml").write_bytes(b"env_file: config/local.env\n")
        (repo / ".gitignore").write_bytes(b"*.pyc\n")
        init_project(repo)
        assert ignored(repo, "config/local.env")
        assert (repo / "etl-project.yaml").read_bytes() == b"env_file: config/local.env\n"


class TestCommand:
    def test_settings_that_do_not_name_a_env_file_beside_them_get_a_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "etl-project.yaml").write_bytes(b"pipeline_folders: [pipelines]\n")
        (tmp_path / ".gitignore").write_bytes(b"*.pyc\n")
        (tmp_path / ".env").write_bytes(b"A=1\n")
        monkeypatch.chdir(tmp_path)
        assert call(["init"]) == 0
        out = capsys.readouterr().out
        assert "'env_file: .env'" in out
        assert (tmp_path / "etl-project.yaml").read_bytes() == b"pipeline_folders: [pipelines]\n"
        assert ".env, kept out of git" in out

    def test_settings_that_name_it_get_no_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "etl-project.yaml").write_bytes(b"env_file: .env\n")
        (tmp_path / ".env").write_bytes(b"A=1\n")
        monkeypatch.chdir(tmp_path)
        assert call(["init"]) == 0
        assert "'env_file: .env'" not in capsys.readouterr().out


def test_new_writes_the_setting_as_a_comment_and_a_gitignore_that_leaves_env_out(tmp_path: Path) -> None:
    folder = tmp_path / "fresh"
    write_project(folder)
    text = (folder / "etl-project.yaml").read_text(encoding="utf-8")
    assert "# env_file: .env" in text.splitlines() and "env_file" not in yaml.safe_load(text)
    assert ".env" in (folder / ".gitignore").read_text(encoding="utf-8").splitlines()
