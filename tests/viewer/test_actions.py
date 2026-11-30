"""Project actions as settings: viewer/actions.py.

What ``actions:`` in etl-project.yaml may say, what a refusal names, and how the values typed into
an action's form become the words of its command. Running a command and the viewer's pages are in
test_server_actions.py.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.viewer.actions import (
    ACTION_KEYS,
    INPUT_KEYS,
    INPUT_TYPES,
    arguments,
    command_words,
    last_action_runs,
    run_action,
)
from dantron_etl.viewer.project import ProjectError, load_project

GOOD: dict[str, Any] = {
    "title": "Month-end close",
    "command": ["python", "scripts/close.py", "--yes"],
    "inputs": [
        {"name": "period", "flag": "--period", "type": "date"},
        {"name": "extras", "flag": "--extras", "type": "text", "optional": True, "help": "Names to add, as A;B"},
        {"name": "days", "flag": "--days", "type": "number", "optional": True},
        {"name": "frequency", "flag": "--frequency", "type": "choice", "choices": ["weekly", "monthly"]},
        {"name": "verbose", "flag": "--verbose", "type": "switch"},
        {"name": "out", "flag": "--out", "type": "folder", "optional": True},
    ],
    "preview": ["--dry-run"],
}


def project_with(root: Path, actions: Any, *, chains: tuple[str, ...] = ()) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pipelines").mkdir(exist_ok=True)
    if chains:
        (root / "pipelines" / "load.yaml").write_text(
            "name: Load\nsteps:\n  - id: read\n    tool: read_csv\n    config: {path: data/in.csv}\n"
            "  - id: save\n    tool: write_csv\n    config: {path: out/copy.csv, overwrite: true}\n"
            "    inputs: {rows: read.rows}\n",
            encoding="utf8",
        )
        (root / "chains").mkdir(exist_ok=True)
        for chain in chains:
            (root / "chains" / f"{chain}.yaml").write_text("pipelines:\n  - name: load\n", encoding="utf8")
    (root / "etl-project.yaml").write_text(yaml.safe_dump({"actions": actions}, sort_keys=False), encoding="utf8")
    return root


def one_action(tmp_path: Path, written: Any, **kwargs: Any) -> Any:
    project = load_project(project_with(tmp_path / "p", {"close": written}, **kwargs))
    return project.actions["close"]


FULL = {"period": "2026-11-30", "frequency": "weekly"}


# ---------------------------------------------------------------------------
# Reading the settings
# ---------------------------------------------------------------------------


class TestSettings:
    def test_a_good_action_reads_back_as_written(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, GOOD)
        assert action.problem is None
        assert action.title == "Month-end close"
        assert action.command == ("python", "scripts/close.py", "--yes")
        assert action.preview == ("--dry-run",)
        assert [entry.name for entry in action.inputs] == [entry["name"] for entry in GOOD["inputs"]]
        assert [entry.type for entry in action.inputs] == [entry["type"] for entry in GOOD["inputs"]]

    def test_a_switch_is_optional_and_other_inputs_are_not_unless_they_say_so(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, GOOD)
        optional = {entry.name: entry.optional for entry in action.inputs}
        assert optional == {"period": False, "extras": True, "days": True, "frequency": False, "verbose": True, "out": True}

    def test_no_actions_section_is_no_actions(self, tmp_path: Path) -> None:
        root = tmp_path / "p"
        root.mkdir()
        (root / "pipelines").mkdir()
        assert dict(load_project(root).actions) == {}

    def test_an_actions_section_that_is_not_a_mapping_refuses_the_settings(self, tmp_path: Path) -> None:
        with pytest.raises(ProjectError, match="'actions'"):
            load_project(project_with(tmp_path / "p", ["close"]))

    def test_a_problem_with_one_action_stays_on_it_and_the_other_still_reads(self, tmp_path: Path) -> None:
        root = project_with(tmp_path / "p", {"broken": {**GOOD, "colour": "red"}, "good": GOOD})
        actions = load_project(root).actions
        assert actions["good"].problem is None
        assert actions["broken"].problem is not None and "'colour'" in actions["broken"].problem
        assert actions["broken"].title == GOOD["title"]

    @pytest.mark.parametrize(
        ("change", "named"),
        [
            ({"command": "python scripts/close.py"}, "'command'"),
            ({"command": []}, "'command'"),
            ({"command": ["python", ""]}, "'command'"),
            ({"preview": "--dry-run"}, "'preview'"),
            ({"preview": []}, "Preview a real run"),
            ({"command": ["scripts/close.bat"]}, "batch file"),
            ({"command": ["Close.CMD", "--yes"]}, "batch file"),
            ({"title": ""}, "'title'"),
            ({"confirm": "click"}, "'confirm'"),
            ({"chain": "weekly"}, "'chain'"),
            ({"inputs": {"name": "period"}}, "'inputs'"),
            ({"inputs": [{"name": "period", "type": "date"}]}, "'flag'"),
            ({"inputs": [{"name": "period", "flag": "period"}]}, "'flag'"),
            ({"inputs": [{"name": "period", "flag": "--period", "type": "calendar"}]}, "'type'"),
            ({"inputs": [{"name": "period", "flag": "--period", "optional": "yes please"}]}, "'optional'"),
            ({"inputs": [{"name": "a b", "flag": "--a"}]}, "'name'"),
            ({"inputs": [{"name": "a", "flag": "--a"}, {"name": "a", "flag": "--b"}]}, "two inputs called 'a'"),
            ({"inputs": [{"name": "a", "flag": "--a", "choices": ["x"]}]}, "'choices'"),
            ({"inputs": [{"name": "a", "flag": "--a", "type": "choice"}]}, "'choices'"),
            ({"inputs": [{"name": "a", "flag": "--a", "type": "date", "default": "next week"}]}, "'default'"),
            ({"inputs": [{"name": "a", "flag": "--a", "colour": "red"}]}, "'colour'"),
        ],
    )
    def test_each_mistake_is_kept_on_the_action_naming_the_setting(
        self, tmp_path: Path, change: dict[str, Any], named: str
    ) -> None:
        action = one_action(tmp_path, {**GOOD, **change})
        assert action.problem is not None
        assert named in action.problem

    def test_a_chain_the_project_has_is_accepted(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, {**GOOD, "chain": "weekly"}, chains=("weekly",))
        assert action.problem is None
        assert action.chain == "weekly"

    def test_an_action_name_must_be_one_the_page_address_can_hold(self, tmp_path: Path) -> None:
        project = load_project(project_with(tmp_path / "p", {"close it": GOOD}))
        assert "not an action name" in (project.actions["close it"].problem or "")

    def test_a_date_default_from_yaml_is_kept_as_its_text(self, tmp_path: Path) -> None:
        inputs = [{"name": "period", "flag": "--period", "type": "date", "default": "2026-11-30"}]
        root = project_with(tmp_path / "p", {"close": {**GOOD, "inputs": inputs}})
        text = (root / "etl-project.yaml").read_text(encoding="utf8").replace("'2026-11-30'", "2026-11-30")
        (root / "etl-project.yaml").write_text(text, encoding="utf8")
        assert load_project(root).actions["close"].inputs[0].default == "2026-11-30"

    def test_every_word_a_settings_file_writes_survives_yaml(self) -> None:
        for word in (*ACTION_KEYS, *INPUT_KEYS, *INPUT_TYPES):
            assert yaml.safe_load(word) == word

    def test_a_pipeline_cannot_be_called_actions_because_the_viewer_uses_that_address(self, tmp_path: Path) -> None:
        root = tmp_path / "p"
        (root / "pipelines").mkdir(parents=True)
        (root / "pipelines" / "actions.yaml").write_text("steps: []\n", encoding="utf8")
        project = load_project(root)
        assert "actions" not in project.pipelines
        assert any("reserved" in problem for problem in project.problems)


# ---------------------------------------------------------------------------
# From typed values to the command's words
# ---------------------------------------------------------------------------


class TestArguments:
    def test_each_value_follows_its_flag_in_the_order_the_inputs_are_declared(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, GOOD)
        typed = {"out": "scratch", "frequency": "weekly", "days": "30", "extras": "A;B", "period": "2026-11-30"}
        assert arguments(action, typed) == (
            "--period", "2026-11-30", "--extras", "A;B", "--days", "30", "--frequency", "weekly", "--out", "scratch"
        )

    def test_a_blank_optional_input_is_left_out(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, GOOD)
        assert arguments(action, {**FULL, "extras": "  ", "out": ""}) == (
            "--period", "2026-11-30", "--frequency", "weekly"
        )

    def test_a_blank_required_input_is_refused_by_name(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, GOOD)
        with pytest.raises(ProjectError, match="period needs a value"):
            arguments(action, {**FULL, "period": ""})
        with pytest.raises(ProjectError, match="period needs a value"):
            arguments(action, {"frequency": "weekly"})

    def test_a_switch_on_is_its_flag_alone_and_off_is_nothing(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, GOOD)
        assert arguments(action, {**FULL, "verbose": True})[-1] == "--verbose"
        assert "--verbose" not in arguments(action, {**FULL, "verbose": False})
        assert "--verbose" not in arguments(action, FULL)

    @pytest.mark.parametrize(
        ("name", "value", "said"),
        [
            ("period", "30/11/2026", "is a date"),
            ("period", "2026-02-30", "is a date"),
            ("period", "2026-1-5", "is a date"),
            ("days", "thirty", "is a number"),
            ("frequency", "daily", "is one of weekly, monthly"),
            ("extras", "--write", "starts with '-'"),
            ("out", "-x", "starts with '-'"),
            ("extras", "A\nB", "line break"),
            ("extras", "A\x00", "control character"),
            ("verbose", "maybe", "is a switch"),
        ],
    )
    def test_a_value_that_does_not_fit_its_input_is_refused_by_name(
        self, tmp_path: Path, name: str, value: str, said: str
    ) -> None:
        action = one_action(tmp_path, GOOD)
        with pytest.raises(ProjectError, match=said) as refused:
            arguments(action, {**FULL, name: value})
        assert str(refused.value).startswith(name)

    def test_a_negative_number_is_a_number_not_an_option(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, GOOD)
        assert arguments(action, {**FULL, "days": "-7"})[2:4] == ("--days", "-7")

    def test_a_value_for_an_input_the_action_does_not_have_is_refused(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, GOOD)
        with pytest.raises(ProjectError, match="no input force"):
            arguments(action, {**FULL, "force": "yes"})

    def test_a_preview_adds_its_words_between_the_command_and_the_inputs(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, GOOD)
        given = arguments(action, FULL)
        assert command_words(action, "preview", FULL) == (*action.command, "--dry-run", *given)
        assert command_words(action, "real", FULL) == (*action.command, *given)

    def test_an_action_without_a_preview_refuses_one(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, {key: value for key, value in GOOD.items() if key != "preview"})
        assert action.preview is None
        with pytest.raises(ProjectError, match="has no preview"):
            command_words(action, "preview", FULL)
        assert command_words(action, "real", FULL)[: len(action.command)] == action.command

    def test_an_action_with_a_problem_refuses_to_build_a_command(self, tmp_path: Path) -> None:
        action = one_action(tmp_path, {**GOOD, "colour": "red"})
        with pytest.raises(ProjectError, match="colour"):
            command_words(action, "real", FULL)


# ---------------------------------------------------------------------------
# Running a command and what is kept of it
# ---------------------------------------------------------------------------


SCRIPT = """
import sys
print("first line")
print("to stderr", file=sys.stderr)
print("args:", " ".join(sys.argv[1:]))
sys.exit(int(sys.argv[-1]) if sys.argv[-1].isdigit() else 0)
"""


class TestRunning:
    def make(self, tmp_path: Path) -> tuple[Path, Any]:
        root = project_with(tmp_path / "p", {"close": {"command": ["python", "job.py"]}})
        (root / "job.py").write_text(SCRIPT, encoding="utf8")
        project = load_project(root)
        return root, project

    def test_python_is_the_viewers_own_python_and_both_streams_are_kept_in_order(self, tmp_path: Path) -> None:
        root, project = self.make(tmp_path)
        seen: list[str] = []
        record = run_action(root, project.runs_folder, project.actions["close"], "real", ("python", "job.py", "A"), seen.append)
        assert record.outcome == "finished" and record.exit_code == 0
        assert list(record.lines) == ["first line", "to stderr", "args: A"] == seen
        assert record.command == ("python", "job.py", "A")
        assert sys.executable not in " ".join(record.command)

    def test_a_non_zero_exit_is_a_failure_with_its_code(self, tmp_path: Path) -> None:
        root, project = self.make(tmp_path)
        record = run_action(root, project.runs_folder, project.actions["close"], "real", ("python", "job.py", "3"))
        assert (record.outcome, record.exit_code) == ("failed", 3)
        assert "exit code 3" in (record.message or "")

    def test_a_command_that_is_not_there_is_refused_and_saved_as_refused(self, tmp_path: Path) -> None:
        root, project = self.make(tmp_path)
        record = run_action(root, project.runs_folder, project.actions["close"], "real", ("no-such-command-here",))
        assert record.outcome == "refused" and record.exit_code is None
        assert last_action_runs(project.runs_folder, "close")["real"].outcome == "refused"

    def test_the_last_run_of_each_kind_is_kept_apart(self, tmp_path: Path) -> None:
        root, project = self.make(tmp_path)
        action = project.actions["close"]
        run_action(root, project.runs_folder, action, "preview", ("python", "job.py", "P"))
        run_action(root, project.runs_folder, action, "real", ("python", "job.py", "R1"))
        run_action(root, project.runs_folder, action, "real", ("python", "job.py", "R2"))
        saved = last_action_runs(project.runs_folder, "close")
        assert saved["preview"].lines[-1] == "args: P"
        assert saved["real"].lines[-1] == "args: R2"

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows keeps no owner-only permission bits")
    def test_a_saved_run_is_readable_by_its_owner_only(self, tmp_path: Path) -> None:
        root, project = self.make(tmp_path)
        run_action(root, project.runs_folder, project.actions["close"], "real", ("python", "job.py"))
        saved = project.runs_folder / "close.action" / "real.json"
        assert saved.stat().st_mode & 0o077 == 0


class TestTheCommandLine:
    """``run <chain>`` in a terminal says when an action usually starts the chain, and only then."""

    def plan_text(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, actions: Any) -> str:
        from dantron_etl.cli import main

        root = project_with(tmp_path / "p", actions, chains=("weekly", "monthly"))
        (root / "data").mkdir()
        (root / "out").mkdir()
        (root / "data" / "in.csv").write_text("a\n1\n", encoding="utf8")
        monkeypatch.chdir(root)
        monkeypatch.delenv("ETL_PROJECT_ROOT", raising=False)
        assert main(["run", "weekly"]) == 0
        return capsys.readouterr().out

    def test_a_chain_an_action_names_is_pointed_at_the_action(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        out = self.plan_text(tmp_path, monkeypatch, capsys, {"close": {**GOOD, "chain": "weekly"}})
        assert "action 'close'" in out

    def test_a_chain_no_action_names_says_nothing_of_actions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        out = self.plan_text(tmp_path, monkeypatch, capsys, {"close": {**GOOD, "chain": "monthly"}})
        assert "action" not in out


SPLIT = """
import sys, time
out = sys.stdout.buffer
for piece in (b"Caf\\xc3", b"\\xa9 \\xe2\\x82", b"\\xac100 total\\nlast line, no break"):
    out.write(piece)
    out.flush()
    time.sleep(0.15)
"""


class TestWhatIsKept:
    def test_a_character_written_in_two_halves_is_one_character(self, tmp_path: Path) -> None:
        root = project_with(tmp_path / "p", {"close": {"command": ["python", "split.py"]}})
        (root / "split.py").write_text(SPLIT, encoding="utf8")
        project = load_project(root)
        record = run_action(root, project.runs_folder, project.actions["close"], "real", ("python", "split.py"))
        assert list(record.lines) == ["Caf\u00e9 \u20ac100 total", "last line, no break"]

    def test_a_runs_folder_that_cannot_be_written_refuses_before_anything_runs(self, tmp_path: Path) -> None:
        root = project_with(tmp_path / "p", {"close": {"command": ["python", "job.py"]}})
        (root / "job.py").write_text("open('ran.txt', 'w').write('ran')\n", encoding="utf8")
        blocked = root / "blocked"
        blocked.write_text("a file where a folder should be", encoding="utf8")
        project = load_project(root)
        with pytest.raises(ProjectError, match="nothing was run"):
            run_action(root, blocked / "runs", project.actions["close"], "real", ("python", "job.py"))
        assert not (root / "ran.txt").exists()

    def test_the_latest_run_is_the_later_moment_even_across_a_clock_change(self, tmp_path: Path) -> None:
        from dantron_etl.viewer.action_web import _latest
        from dantron_etl.viewer.actions import ActionRecord, _save

        project = load_project(project_with(tmp_path / "p", {"close": {"command": ["python", "job.py"]}}))
        # 01:30 before the clocks go back is 05:30 UTC; 01:10 after it is 06:10 UTC, the later moment.
        _save(project.runs_folder, ActionRecord("close", "preview", "finished", "2026-11-01T01:30:00-04:00", None, (), 0, ()))
        _save(project.runs_folder, ActionRecord("close", "real", "finished", "2026-11-01T01:10:00-05:00", None, (), 0, ()))
        latest = _latest(project, "close")
        assert latest is not None and latest.kind == "real"
