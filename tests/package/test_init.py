"""``dantron-etl init``: the viewer's settings and launchers added to a repo that already exists.

Every test works on real files in a temporary folder. The rule under test is always the same pair:
a file that is missing is written, and a file that is there is left exactly as it was, byte for
byte, except that a Makefile may gain a ``viewer`` target, a ``.gitignore`` the runs folder, and an
``AGENTS.md`` or ``CLAUDE.md`` the section sending agents to the manual, all added at the end
(test_agent_notes.py has those). Running ``init`` twice changes nothing the second time.
"""

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from dantron_etl.cli import main
from dantron_etl.viewer.project import ProjectError, load_project
from dantron_etl.viewer.scaffold import InitReport, init_project, viewer_target, write_project

COMMAND = "dantron-etl"
SETTINGS = "etl-project.yaml"
MAC = "Open ETL viewer.command"
WINDOWS = "Open ETL viewer.cmd"
TASKS = ".vscode/tasks.json"
AGENTS = "AGENTS.md"
CLAUDE = "CLAUDE.md"
EVERY_FILE = (SETTINGS, MAC, WINDOWS, TASKS, "Makefile", ".gitignore", AGENTS, CLAUDE)
MAKE = shutil.which("make")
GIT = shutil.which("git")
VIEW_LINE = f"{COMMAND} view"


def call(argv: list[str]) -> int:
    try:
        return main(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)


def snapshot(folder: Path) -> dict[str, bytes]:
    """Every file under ``folder`` and its bytes, leaving out git's own folder."""
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file() and ".git" not in path.relative_to(folder).parts
    }


def names(folder: Path, paths: list[Path]) -> list[str]:
    return [path.relative_to(folder).as_posix() for path in paths]


def make_dry_run(folder: Path, target: str) -> str:
    """What ``make -n <target>`` would run in ``folder``."""
    result = subprocess.run([MAKE, "-n", target], cwd=folder, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return result.stdout


def git_ignores(folder: Path, path: str) -> bool:
    asked = subprocess.run([GIT, "check-ignore", "-q", "--no-index", path], cwd=folder, timeout=30)
    return asked.returncode == 0


@pytest.fixture
def new_project(tmp_path: Path) -> Path:
    """A starter project written by ``new``, to compare init's files with."""
    folder = tmp_path / "made_by_new"
    write_project(folder)
    return folder


@pytest.fixture(params=["git", "plain"])
def repo(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """An existing repo folder, once as a git checkout and once as a plain folder."""
    folder = tmp_path / "month_end"
    folder.mkdir()
    if request.param == "git":
        if GIT is None:
            pytest.skip("git is not installed")
        subprocess.run([GIT, "init", "-q"], cwd=folder, check=True, timeout=30)
    return folder


# ---------------------------------------------------------------------------
# A folder with none of the files: every one is written
# ---------------------------------------------------------------------------


class TestEmptyRepo:
    def test_every_file_is_written_and_nothing_is_skipped(self, tmp_path: Path) -> None:
        report = init_project(tmp_path)
        assert sorted(names(tmp_path, report.written)) == sorted(EVERY_FILE)
        assert report.added == [] and report.skipped == []
        assert sorted(snapshot(tmp_path)) == sorted(EVERY_FILE)

    def test_the_settings_file_has_no_example_pipeline_and_loads(self, tmp_path: Path) -> None:
        init_project(tmp_path)
        text = (tmp_path / SETTINGS).read_text(encoding="utf-8")
        settings = yaml.safe_load(text)
        assert settings == {"pipeline_folders": ["pipelines"], "runs_folder": "output_files/runs"}
        assert "example:" not in text and "example.yaml" not in text
        assert "# pipelines:" in text and "# save_rows:" in text
        assert "@@" not in text
        project = load_project(tmp_path)
        assert dict(project.pipelines) == {}
        assert project.runs_folder == tmp_path.resolve() / "output_files" / "runs"

    def test_the_launchers_and_task_are_the_ones_new_writes(self, tmp_path: Path, new_project: Path) -> None:
        repo = tmp_path / "month_end"
        repo.mkdir()
        init_project(repo)
        for name in (MAC, WINDOWS, TASKS, "Makefile", ".gitignore", AGENTS, CLAUDE):
            assert (repo / name).read_bytes() == (new_project / name).read_bytes(), name

    @pytest.mark.skipif(os.name != "posix", reason="the executable bit is a POSIX idea")
    def test_the_mac_launcher_can_be_run_and_the_windows_one_has_windows_line_ends(self, tmp_path: Path) -> None:
        init_project(tmp_path)
        assert (tmp_path / MAC).stat().st_mode & stat.S_IXUSR
        assert not (tmp_path / WINDOWS).stat().st_mode & stat.S_IXUSR
        windows = (tmp_path / WINDOWS).read_bytes()
        assert windows.count(b"\n") == windows.count(b"\r\n") > 0
        assert b"\r\n" not in (tmp_path / MAC).read_bytes()

    def test_a_missing_pipeline_folder_is_reported_and_an_existing_one_is_not(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing"
        missing.mkdir()
        assert names(missing, init_project(missing).missing_pipeline_folders) == ["pipelines"]
        present = tmp_path / "present"
        (present / "pipelines").mkdir(parents=True)
        assert init_project(present).missing_pipeline_folders == []

    def test_the_pipeline_folders_reported_are_the_ones_the_settings_name(self, tmp_path: Path) -> None:
        (tmp_path / SETTINGS).write_text("pipeline_folders: [flows, pipelines]\n", encoding="utf-8")
        (tmp_path / "pipelines").mkdir()
        assert names(tmp_path, init_project(tmp_path).missing_pipeline_folders) == ["flows"]


# ---------------------------------------------------------------------------
# A file that is already there is left exactly as it was
# ---------------------------------------------------------------------------


class TestExistingFilesAreLeftAlone:
    @pytest.mark.parametrize(
        ("name", "content"),
        [
            (SETTINGS, b"# mine\npipeline_folders: [flows]\n"),
            (MAC, b"#!/bin/sh\necho mine\n"),
            (WINDOWS, b"@echo mine\n"),
            (TASKS, b'{"version": "2.0.0", "tasks": []}\n'),
            ("Makefile", b"viewer:\n\techo mine\n"),
            (".gitignore", b"output_files/\n"),
            (AGENTS, b"Read it first: dantron-etl manual\n"),
            (CLAUDE, b"@AGENTS.md\n"),
        ],
    )
    def test_an_existing_file_is_skipped_byte_for_byte_and_the_rest_are_written(
        self, tmp_path: Path, name: str, content: bytes
    ) -> None:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        report = init_project(tmp_path)
        assert path.read_bytes() == content
        assert names(tmp_path, report.skipped) == [name]
        assert sorted(names(tmp_path, report.written)) == sorted(set(EVERY_FILE) - {name})
        assert report.added == []

    @pytest.mark.parametrize(
        "start",
        [
            {},
            {"Makefile": b"all:\n\techo all\n", ".gitignore": b"*.pyc\n"},
            {"makefile": b"build:\n\techo build", ".gitignore": b"*.pyc", SETTINGS: b"runs_folder: saved/runs\n"},
            {SETTINGS: b": : [ broken"},
        ],
        ids=["empty", "makefile-and-gitignore-without", "lowercase-makefile-no-newlines", "broken-settings"],
    )
    def test_a_second_run_changes_nothing_and_reports_everything_skipped(
        self, repo: Path, start: dict[str, bytes]
    ) -> None:
        for name, content in start.items():
            (repo / name).write_bytes(content)
        init_project(repo)
        before = snapshot(repo)
        second = init_project(repo)
        assert snapshot(repo) == before
        assert second.written == [] and second.added == []
        makefile = "makefile" if "makefile" in start else "Makefile"
        expected = {SETTINGS, MAC, WINDOWS, TASKS, makefile, ".gitignore", AGENTS, CLAUDE}
        assert sorted(names(repo, second.skipped)) == sorted(expected)


# ---------------------------------------------------------------------------
# The Makefile
# ---------------------------------------------------------------------------


class TestMakefile:
    def test_new_and_init_write_the_same_viewer_target_with_a_tab_before_the_recipe(
        self, tmp_path: Path, new_project: Path
    ) -> None:
        block = viewer_target()
        assert block.endswith("\n") and "@@" not in block
        recipe = [line for line in block.splitlines() if line.startswith("\t")]
        assert len(recipe) == 1 and recipe[0].endswith(" view")
        assert block in (new_project / "Makefile").read_text(encoding="utf-8")
        repo = tmp_path / "month_end"
        repo.mkdir()
        (repo / "Makefile").write_text("all:\n\techo all\n", encoding="utf-8")
        init_project(repo)
        assert (repo / "Makefile").read_text(encoding="utf-8").endswith(block)

    @pytest.mark.skipif(MAKE is None, reason="make is not installed")
    def test_make_viewer_in_a_new_project_runs_the_view_command(self, new_project: Path) -> None:
        assert make_dry_run(new_project, "viewer").strip() == VIEW_LINE

    @pytest.mark.skipif(MAKE is None, reason="make is not installed")
    def test_make_viewer_prefers_the_projects_own_venv(self, new_project: Path) -> None:
        own = new_project / ".venv" / "bin" / COMMAND
        own.parent.mkdir(parents=True)
        own.write_text("#!/bin/sh\n", encoding="utf-8")
        assert make_dry_run(new_project, "viewer").strip() == f".venv/bin/{COMMAND} view"

    @pytest.mark.parametrize("ending", ["\n", ""], ids=["ends-in-newline", "no-final-newline"])
    def test_a_makefile_without_the_target_gains_it_and_keeps_every_byte(self, tmp_path: Path, ending: str) -> None:
        original = f"# the repo's own\n.PHONY: all\nall:\n\techo all{ending}".encode()
        (tmp_path / "Makefile").write_bytes(original)
        report = init_project(tmp_path)
        assert names(tmp_path, report.added) == ["Makefile"]
        after = (tmp_path / "Makefile").read_bytes()
        assert after.startswith(original)
        added = after[len(original) :].decode("utf-8")
        lines = original.decode("utf-8").splitlines()
        assert after.decode("utf-8").splitlines()[: len(lines) + 1] == [*lines, ""], "one blank line, then the target"
        assert f"Added by {COMMAND} init" in added
        assert added.endswith(viewer_target())
        if MAKE is not None:
            assert make_dry_run(tmp_path, "viewer").strip() == VIEW_LINE
            assert make_dry_run(tmp_path, "all").strip() == "echo all"

    @pytest.mark.parametrize(
        "text",
        [
            "viewer:\n\techo mine\n",
            "viewer :\n\techo mine\n",
            "viewer::\n\techo mine\n",
            "open viewer: all\n\techo mine\n",
            "all:\n\techo all\nviewer: all ## mine\n\techo mine\n",
        ],
    )
    def test_a_makefile_with_a_viewer_target_is_left_alone(self, tmp_path: Path, text: str) -> None:
        (tmp_path / "Makefile").write_text(text, encoding="utf-8")
        report = init_project(tmp_path)
        assert (tmp_path / "Makefile").read_text(encoding="utf-8") == text
        assert "Makefile" in names(tmp_path, report.skipped)
        assert report.added == []

    @pytest.mark.parametrize(
        "text",
        [
            "viewer := firefox\nall:\n\techo $(viewer)\n",
            "viewer ::= firefox\nall:\n\techo $(viewer)\n",
            "viewer = firefox\nall:\n\techo $(viewer)\n",
            "viewer ?= firefox\nall:\n\techo $(viewer)\n",
            "all:\n\tviewer: echo\n",
            "# viewer: not yet\nall:\n\techo all\n",
            "viewers:\n\techo many\n",
            "preview:\n\techo preview\n",
        ],
        ids=["simple-variable", "posix-variable", "recursive-variable", "default-variable", "recipe-line",
             "comment", "longer-name", "name-ending-in-view"],
    )
    def test_a_makefile_that_only_mentions_viewer_gains_the_target(self, tmp_path: Path, text: str) -> None:
        (tmp_path / "Makefile").write_text(text, encoding="utf-8")
        report = init_project(tmp_path)
        assert names(tmp_path, report.added) == ["Makefile"]
        after = (tmp_path / "Makefile").read_text(encoding="utf-8")
        assert after.startswith(text) and after.endswith(viewer_target())
        if MAKE is not None:
            assert make_dry_run(tmp_path, "viewer").strip() == VIEW_LINE

    def test_the_lowercase_makefile_is_the_one_added_to(self, tmp_path: Path) -> None:
        (tmp_path / "makefile").write_text("all:\n\techo all\n", encoding="utf-8")
        report = init_project(tmp_path)
        assert names(tmp_path, report.added) == ["makefile"]
        assert sorted(path.name for path in tmp_path.iterdir() if path.name.lower() == "makefile") == ["makefile"]
        assert (tmp_path / "makefile").read_text(encoding="utf-8").endswith(viewer_target())

    def test_gnumakefile_comes_first_as_it_does_for_make(self, tmp_path: Path) -> None:
        (tmp_path / "GNUmakefile").write_text("all:\n\techo gnu\n", encoding="utf-8")
        (tmp_path / "Makefile").write_text("all:\n\techo plain\n", encoding="utf-8")
        report = init_project(tmp_path)
        assert names(tmp_path, report.added) == ["GNUmakefile"]
        assert (tmp_path / "Makefile").read_text(encoding="utf-8") == "all:\n\techo plain\n"
        if MAKE is not None:
            assert make_dry_run(tmp_path, "viewer").strip() == VIEW_LINE


# ---------------------------------------------------------------------------
# .gitignore: saved runs are copies of the data
# ---------------------------------------------------------------------------


class TestGitignore:
    def test_a_missing_gitignore_is_written_and_ignores_the_runs_folder(self, repo: Path) -> None:
        report = init_project(repo)
        assert ".gitignore" in names(repo, report.written)
        assert "output_files/" in (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
        if GIT is not None and (repo / ".git").exists():
            assert git_ignores(repo, "output_files/runs/")

    def test_a_missing_gitignore_also_ignores_a_runs_folder_the_settings_move(self, repo: Path) -> None:
        (repo / SETTINGS).write_text("runs_folder: saved/runs\n", encoding="utf-8")
        report = init_project(repo)
        assert ".gitignore" in names(repo, report.written)
        assert report.added == []
        assert "/saved/runs/" in (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
        if GIT is not None and (repo / ".git").exists():
            assert git_ignores(repo, "saved/runs/")

    @pytest.mark.parametrize(
        "text",
        ["output_files/\n", "/output_files/runs/\n", "output_files\n", "*.pyc\noutput_files/*\n", "runs/\n"],
    )
    def test_a_gitignore_that_already_ignores_the_runs_folder_is_left_alone(self, repo: Path, text: str) -> None:
        (repo / ".gitignore").write_text(text, encoding="utf-8")
        report = init_project(repo)
        assert (repo / ".gitignore").read_text(encoding="utf-8") == text
        assert ".gitignore" in names(repo, report.skipped)

    @pytest.mark.parametrize(
        "text",
        ["", "*.pyc\n", "*.pyc", "# output_files/\n", "output_files/runs.bak\n", "/runs/\n", "other/output_files/\n"],
        ids=["empty", "unrelated", "no-final-newline", "comment", "similar-name", "anchored-elsewhere", "deeper"],
    )
    def test_a_gitignore_that_does_not_ignore_the_runs_folder_gains_a_line(self, repo: Path, text: str) -> None:
        (repo / ".gitignore").write_text(text, encoding="utf-8")
        report = init_project(repo)
        assert names(repo, report.added)[-1] == ".gitignore"
        after = (repo / ".gitignore").read_text(encoding="utf-8")
        assert after.startswith(text)
        assert "/output_files/runs/" in after[len(text) :].splitlines()
        lines = text.splitlines()
        assert after.splitlines()[: len(lines) + 1] == [*lines, ""], "one blank line, then the added lines"
        assert f"Added by {COMMAND} init" in after[len(text) :]
        if GIT is not None and (repo / ".git").exists():
            assert git_ignores(repo, "output_files/runs/")

    def test_the_runs_folder_is_read_from_the_existing_settings(self, repo: Path) -> None:
        (repo / SETTINGS).write_text("runs_folder: saved/runs\n", encoding="utf-8")
        (repo / ".gitignore").write_text("output_files/\n", encoding="utf-8")
        report = init_project(repo)
        assert ".gitignore" in names(repo, report.added)
        assert (repo / ".gitignore").read_text(encoding="utf-8").splitlines()[-1] == "/saved/runs/"

    def test_a_runs_folder_outside_the_repo_leaves_gitignore_alone(self, repo: Path) -> None:
        (repo / SETTINGS).write_text("runs_folder: ../runs\n", encoding="utf-8")
        (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        report = init_project(repo)
        assert (repo / ".gitignore").read_text(encoding="utf-8") == "*.pyc\n"
        assert ".gitignore" in names(repo, report.skipped)

    @pytest.mark.parametrize(
        "settings",
        [b": : [ broken", b"- a list\n- not settings\n", b"runs_folder: 5\npipeline_folders: 7\n", b"\xff\xfe"],
        ids=["not-yaml", "a-list", "wrong-types", "not-text"],
    )
    def test_a_broken_settings_file_does_not_stop_init_and_is_left_alone(
        self, repo: Path, settings: bytes
    ) -> None:
        (repo / SETTINGS).write_bytes(settings)
        (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        report = init_project(repo)
        assert (repo / SETTINGS).read_bytes() == settings
        assert SETTINGS in names(repo, report.skipped)
        assert (repo / ".gitignore").read_text(encoding="utf-8").splitlines()[-1] == "/output_files/runs/"
        assert names(repo, report.missing_pipeline_folders) == ["pipelines"]


# ---------------------------------------------------------------------------
# Refusals and the command
# ---------------------------------------------------------------------------


class TestRefusals:
    def test_a_folder_that_does_not_exist_is_refused_and_not_made(self, tmp_path: Path) -> None:
        with pytest.raises(ProjectError, match="does not exist"):
            init_project(tmp_path / "missing")
        assert not (tmp_path / "missing").exists()

    def test_a_file_is_refused_and_left_alone(self, tmp_path: Path) -> None:
        path = tmp_path / "notes.txt"
        path.write_text("mine", encoding="utf-8")
        with pytest.raises(ProjectError, match="is a file"):
            init_project(path)
        assert path.read_text(encoding="utf-8") == "mine"
        assert sorted(item.name for item in tmp_path.iterdir()) == ["notes.txt"]

    @pytest.mark.parametrize("make_it", ["missing", "file"])
    def test_the_command_refuses_with_exit_one_and_one_sentence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], make_it: str
    ) -> None:
        monkeypatch.chdir(tmp_path)
        if make_it == "file":
            (tmp_path / "target").write_text("mine", encoding="utf-8")
        assert call(["init", "target"]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert len(captured.err.strip().splitlines()) == 1 and "target" in captured.err
        expected = ["target"] if make_it == "file" else []
        assert sorted(item.name for item in tmp_path.iterdir()) == expected


class TestCommand:
    def test_init_in_the_current_folder_prints_what_it_wrote_then_how_to_open_the_viewer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "Makefile").write_text("all:\n\techo all\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        assert call(["init"]) == 0
        out = capsys.readouterr().out
        written, rest = out.split("Written:\n", 1)[1].split("Added to:\n", 1)
        assert sorted(line.strip() for line in written.splitlines()) == sorted(set(EVERY_FILE) - {"Makefile"})
        assert rest.splitlines()[0].strip().startswith("Makefile")
        assert "Left alone" not in out
        assert "pipeline_folders" in out and "pipelines/" in out
        assert "cd " not in out
        assert out.rstrip().splitlines()[-1].strip().startswith("make viewer")
        assert VIEW_LINE in out.rstrip().splitlines()[-1]

    def test_a_second_run_lists_everything_as_left_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "pipelines").mkdir()
        monkeypatch.chdir(tmp_path)
        assert call(["init"]) == 0
        capsys.readouterr()
        before = snapshot(tmp_path)
        assert call(["init"]) == 0
        out = capsys.readouterr().out
        assert snapshot(tmp_path) == before
        assert "Written:" not in out and "Added to:" not in out
        left = out.split("Left alone, already there:\n", 1)[1].split("Next:\n", 1)[0]
        assert sorted(line.strip() for line in left.splitlines()) == sorted(EVERY_FILE)
        assert "pipeline_folders" not in out, "the pipeline folder exists, so there is nothing to say about it"

    def test_a_folder_given_is_the_one_set_up_and_the_next_step_says_to_go_there(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "month_end").mkdir()
        monkeypatch.chdir(tmp_path)
        assert call(["init", "month_end"]) == 0
        out = capsys.readouterr().out
        assert "cd month_end" in out
        assert sorted(snapshot(tmp_path / "month_end")) == sorted(EVERY_FILE)
        assert sorted(item.name for item in tmp_path.iterdir()) == ["month_end"]


def test_the_report_holds_only_paths_inside_the_folder(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text("all:\n\techo all\n", encoding="utf-8")
    report = init_project(tmp_path)
    assert isinstance(report, InitReport)
    every = report.written + report.added + report.skipped + report.missing_pipeline_folders
    assert all(path.resolve().is_relative_to(tmp_path.resolve()) for path in every)


@pytest.mark.skipif(GIT is None, reason="git is not installed")
def test_a_personal_global_ignore_file_does_not_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the repo's own ignore files protect everyone's clone, so a person's global one is not asked."""
    excludes = tmp_path / "my_excludes"
    excludes.write_text("output_files/\n", encoding="utf-8")
    config = tmp_path / "my_gitconfig"
    config.write_text(f"[core]\n\texcludesFile = {excludes.as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    repo = tmp_path / "month_end"
    repo.mkdir()
    subprocess.run([GIT, "init", "-q"], cwd=repo, check=True, timeout=30)
    (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    assert git_ignores(repo, "output_files/runs/"), "the global file should ignore it for this person"
    report = init_project(repo)
    assert ".gitignore" in names(repo, report.added)
    assert (repo / ".gitignore").read_text(encoding="utf-8").splitlines()[-1] == "/output_files/runs/"


@pytest.mark.skipif(sys.platform == "win32", reason="making a symbolic link needs extra rights on Windows")
@pytest.mark.parametrize(
    "where",
    [
        ("etl-project.yaml",),
        ("Open ETL viewer.command",),
        (".vscode", "tasks.json"),
        ("Makefile",),
        (".gitignore",),
        (AGENTS,),
        (CLAUDE,),
    ],
)
def test_a_link_to_nothing_is_left_alone_and_nothing_is_written_where_it_points(tmp_path: Path, where: tuple[str, ...]) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    link = repo.joinpath(*where)
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside / "target")
    report = init_project(repo)
    assert list(outside.iterdir()) == []
    assert link.is_symlink() and not link.exists()
    assert link in report.skipped
