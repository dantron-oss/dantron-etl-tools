"""today(): the run's date, taken once, recorded, and part of what a cached frame is checked against.

The client's rulings: the date is taken once when the run starts, recorded, and can be set with
--as-of; it is part of the resume check; the time zone it is read in is a project setting and is
recorded; and when a chain passes an as_of parameter too, the two must be equal or the run is refused.
"""

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import polars as pl
import pytest
import yaml

from dantron_etl import CachedFrame, PipelineError, RunError, load_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.chains import ChainError
from dantron_etl.cli import main
from dantron_etl.expr import ExpressionError, calls_today, compile_expr, run_date, sql_condition
from dantron_etl.preview import PAGE_NAME
from dantron_etl.tools.filter import Filter
from dantron_etl.viewer.project import ProjectError, load_project, today_in
from dantron_etl.viewer.runs import RUN_FILE, execute

DAY = date(2026, 11, 29)
DAYS = pl.DataFrame({"due_on": [date(2026, 11, 28), date(2026, 11, 29), date(2026, 11, 30)]})


def _document(source: Path) -> dict[str, Any]:
    """Read due dates, mark the overdue ones with today(), keep them, and check one step further on."""
    return {
        "name": "overdue",
        "steps": [
            {"id": "read", "tool": "read_csv", "config": {"path": str(source), "column_types": [{"column": "due_on", "type": "Date"}]}},
            {"id": "mark", "tool": "formula", "config": {"columns": [{"name": "as_of", "value": "today()"}]}, "inputs": {"rows": "read.rows"}},
            {"id": "late", "tool": "filter", "config": {"predicate": "[due_on] < [as_of]"}, "inputs": {"rows": "mark.rows"}},
            {"id": "check", "tool": "assert_rows", "config": {"predicate": "[as_of] = today()"}, "inputs": {"rows": "late.true"}},
        ],
    }


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "due.csv"
    path.write_text("due_on\n2026-11-28\n2026-11-29\n2026-11-30\n", encoding="utf8")
    return path


class TestTheFunction:
    def test_it_gives_the_run_date_on_every_row(self) -> None:
        with run_date(DAY):
            kept = DAYS.filter(compile_expr("[due_on] < today()", DAYS.schema))

        assert kept["due_on"].to_list() == [date(2026, 11, 28)]

    def test_it_is_a_date(self) -> None:
        with run_date(DAY):
            value = pl.DataFrame({"x": [1]}).select(compile_expr("today()").alias("d"))

        assert value.schema["d"] == pl.Date and value["d"][0] == DAY

    def test_it_takes_no_argument(self) -> None:
        with pytest.raises(ExpressionError) as raised:
            compile_expr("today(1)")

        assert "today() takes exactly 0 arguments" in str(raised.value)

    @pytest.mark.parametrize(
        ("text", "calls"),
        [("[d] < today()", True), ("year(today()) = 2026", True), ("'today()' = [x]", False), ("[today] = 1", False)],
    )
    def test_a_call_is_told_from_the_word(self, text: str, calls: bool) -> None:
        assert calls_today(text) is calls

    def test_a_step_run_outside_a_run_is_refused_rather_than_given_a_stand_in(self) -> None:
        with pytest.raises(ConfigError) as raised:
            run_tool(Filter(), Ports({"rows": DAYS}), {"predicate": "[due_on] < today()"})

        assert "calls today()" in str(raised.value) and "no run has given one" in str(raised.value)

    def test_the_mirror_inside_a_run_it_runs(self) -> None:
        with run_date(DAY):
            result = run_tool(Filter(), Ports({"rows": DAYS}), {"predicate": "[due_on] < today()"})

        assert result["true"].height == 1

    def test_a_database_condition_sends_the_run_date_as_a_value(self) -> None:
        with run_date(DAY):
            condition = sql_condition("[due_on] >= today()", "postgres", DAYS.schema)

        assert condition.sql == '("due_on" >= %s)' and condition.parameters == (DAY,)


class TestARun:
    def test_a_flow_calling_today_without_a_date_is_refused_before_any_step(self, source: Path) -> None:
        with pytest.raises(RunError) as raised:
            run_pipeline(load_pipeline(_document(source)))

        assert "step 'mark' calls today()" in str(raised.value)

    def test_the_mirror_a_flow_not_calling_it_needs_no_date(self, source: Path) -> None:
        document = _document(source)
        document["steps"] = document["steps"][:1] + [
            {"id": "check", "tool": "assert_rows", "config": {"predicate": "[due_on] > date'2026-01-01'"}, "inputs": {"rows": "read.rows"}}
        ]

        trace = run_pipeline(load_pipeline(document))

        assert trace.as_of is None

    def test_every_today_in_the_run_gives_the_one_date_and_the_trace_records_it(self, source: Path) -> None:
        trace = run_pipeline(load_pipeline(_document(source), as_of=DAY))

        assert trace.as_of == DAY
        assert trace.frame("late.true")["due_on"].to_list() == [date(2026, 11, 28)]
        assert set(trace.frame("mark.rows")["as_of"].to_list()) == {DAY}

    def test_another_date_gives_other_figures_from_the_same_file(self, source: Path) -> None:
        later = run_pipeline(load_pipeline(_document(source), as_of=date(2026, 12, 1)))

        assert later.frame("late.true").height == 3

    def test_only_the_steps_calling_it_and_what_follows_them_change_fingerprint(self, source: Path) -> None:
        one = load_pipeline(_document(source), as_of=DAY)
        other = load_pipeline(_document(source), as_of=date(2026, 11, 30))

        assert one.today_steps() == ("mark", "check")
        assert one.fingerprint("read") == other.fingerprint("read")
        assert one.fingerprint("mark") != other.fingerprint("mark")
        assert one.fingerprint("late.true") != other.fingerprint("late.true"), "late reads what mark made"

    def test_a_flow_without_today_keeps_the_fingerprint_it_had(self, source: Path) -> None:
        document = {"name": "plain", "steps": _document(source)["steps"][:1] + [
            {"id": "check", "tool": "assert_rows", "config": {"predicate": "[due_on] > date'2026-01-01'"}, "inputs": {"rows": "read.rows"}}
        ]}

        assert load_pipeline(document).fingerprint("check") == load_pipeline(document, as_of=DAY).fingerprint("check")

    def test_a_frame_cut_on_another_day_is_refused_on_resume(self, source: Path) -> None:
        yesterday = load_pipeline(_document(source), as_of=date(2026, 11, 30))
        trace = run_pipeline(yesterday)
        cached = {"mark.rows": CachedFrame(trace.frame("mark.rows"), yesterday.fingerprint("mark"))}

        with pytest.raises(RunError) as raised:
            run_pipeline(load_pipeline(_document(source), as_of=DAY), cached=cached)
        assert "fingerprint" in str(raised.value)

        again = run_pipeline(load_pipeline(_document(source), as_of=date(2026, 11, 30)), cached=cached)
        assert again.cached

    def test_a_date_and_time_is_refused_as_the_date(self, source: Path) -> None:
        with pytest.raises(PipelineError):
            load_pipeline(_document(source), as_of=datetime(2026, 11, 29, 9))  # type: ignore[arg-type]


class TestAnAsOfRule:
    @pytest.mark.parametrize("rule", [date(2026, 11, 30), "2026-11-30"])
    def test_a_rule_naming_another_date_is_refused(self, source: Path, rule: Any) -> None:
        with pytest.raises(PipelineError) as raised:
            load_pipeline(_document(source), as_of=DAY, rules={"as_of": rule})

        message = str(raised.value)
        assert "2026-11-29" in message and "2026-11-30" in message and "--as-of 2026-11-30" in message

    @pytest.mark.parametrize("rule", [DAY, "2026-11-29"])
    def test_the_mirror_the_same_date_is_fine(self, source: Path, rule: Any) -> None:
        assert load_pipeline(_document(source), as_of=DAY, rules={"as_of": rule}).as_of == DAY

    def test_a_rule_that_is_not_a_date_is_refused(self, source: Path) -> None:
        with pytest.raises(PipelineError) as raised:
            load_pipeline(_document(source), as_of=DAY, rules={"as_of": "end of month"})

        assert "not a date" in str(raised.value)


def _project(root: Path, settings: str = "", *documents: tuple[str, dict[str, Any]]) -> Path:
    (root / "pipelines").mkdir(parents=True, exist_ok=True)
    (root / "etl-project.yaml").write_text(settings, encoding="utf8")
    (root / "due.csv").write_text("due_on\n2026-11-28\n2026-11-29\n2026-11-30\n", encoding="utf8")
    for name, document in documents:
        (root / "pipelines" / f"{name}.yaml").write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf8")
    return root


def _overdue(name: str = "overdue", **extra: Any) -> tuple[str, dict[str, Any]]:
    document = _document(Path("due.csv"))
    document["name"] = name
    document["steps"][0]["config"]["path"] = "due.csv"
    return name, document


class TestTheProjectsTimeZone:
    def test_the_date_is_read_in_the_zone_the_settings_state(self, tmp_path: Path) -> None:
        """UTC+14 and UTC-11 are 25 hours apart, so their dates always differ."""
        east = load_project(_project(tmp_path / "east", "time_zone: Pacific/Kiritimati\n"))
        west = load_project(_project(tmp_path / "west", "time_zone: Pacific/Pago_Pago\n"))

        assert today_in(east) == (datetime.now(ZoneInfo("Pacific/Kiritimati")).date(), "Pacific/Kiritimati")
        assert today_in(east)[0] != today_in(west)[0]

    @pytest.mark.parametrize("written", ["Mars/Olympus", "''", "5"])
    def test_a_zone_the_computer_does_not_know_is_refused(self, tmp_path: Path, written: str) -> None:
        with pytest.raises(ProjectError) as raised:
            load_project(_project(tmp_path, f"time_zone: {written}\n"))

        assert "time_zone" in str(raised.value)

    def test_without_a_zone_there_is_no_date(self, tmp_path: Path) -> None:
        assert today_in(load_project(_project(tmp_path))) == (None, None)


class TestTheSavedRun:
    def test_the_date_and_its_zone_are_recorded_and_shown(self, tmp_path: Path) -> None:
        project = load_project(_project(tmp_path, "time_zone: Pacific/Kiritimati\n", _overdue()))

        record = execute(project, project.pipelines["overdue"], "preview")

        saved = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        expected = datetime.now(ZoneInfo("Pacific/Kiritimati")).date().isoformat()
        assert record.outcome == "finished"
        assert saved["as_of"] == {"date": expected, "time_zone": "Pacific/Kiritimati", "given": False}
        assert f"{expected} (Pacific/Kiritimati)" in (record.directory / PAGE_NAME).read_text(encoding="utf8")

    def test_a_date_given_is_recorded_as_given(self, tmp_path: Path) -> None:
        project = load_project(_project(tmp_path, "time_zone: Pacific/Kiritimati\n", _overdue()))

        record = execute(project, project.pipelines["overdue"], "preview", as_of=DAY)

        saved = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert saved["as_of"] == {"date": "2026-11-29", "time_zone": None, "given": True}

    def test_no_zone_and_no_date_is_refused_saying_how_to_give_one(self, tmp_path: Path) -> None:
        project = load_project(_project(tmp_path, "", _overdue()))

        record = execute(project, project.pipelines["overdue"], "preview")

        assert record.outcome == "refused"
        assert "time_zone" in (record.message or "") and "--as-of" in (record.message or "")

    def test_a_run_not_calling_today_records_no_date(self, tmp_path: Path) -> None:
        name, document = _overdue()
        document["steps"] = document["steps"][:1] + [
            {"id": "check", "tool": "assert_rows", "config": {"predicate": "[due_on] > date'2026-01-01'"}, "inputs": {"rows": "read.rows"}}
        ]
        project = load_project(_project(tmp_path, "", (name, document)))

        record = execute(project, project.pipelines[name], "preview")

        assert record.outcome == "finished"
        assert "as_of" not in json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))


class TestARunAScriptSaves:
    def test_the_date_is_recorded_too(self, tmp_path: Path) -> None:
        from dantron_etl import read_pipeline
        from dantron_etl.viewer.runs import save_run

        root = _project(tmp_path, "", _overdue())
        spec = read_pipeline(root / "pipelines" / "overdue.yaml", as_of=date(2026, 12, 15))
        trace = run_pipeline(spec, base_dir=root)

        record = save_run(load_project(root), "overdue", spec, trace)

        saved = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert saved["as_of"] == {"date": "2026-12-15", "time_zone": None, "given": True}


class TestTheCommand:
    def test_as_of_repeats_a_past_run(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = _project(tmp_path, "", _overdue())
        monkeypatch.chdir(root)

        assert main(["run", "overdue", "--as-of", "2026-11-30"]) == 0

        saved = next((root / "output_files" / "runs").rglob(RUN_FILE))
        assert json.loads(saved.read_text(encoding="utf8"))["as_of"]["date"] == "2026-11-30"

    def test_a_date_that_is_not_one_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(_project(tmp_path, "", _overdue()))

        with pytest.raises(SystemExit) as raised:
            main(["run", "overdue", "--as-of", "30/11/2026"])

        assert raised.value.code == 2


def _chain(root: Path, text: str) -> None:
    (root / "chains").mkdir(exist_ok=True)
    (root / "chains" / "weekly.yaml").write_text(text, encoding="utf8")


def _uses_as_of(name: str) -> tuple[str, dict[str, Any]]:
    """A pipeline that writes the as_of parameter into a column, so the chain can pass it."""
    name, document = _overdue(name)
    document["steps"][1]["config"]["columns"].append({"name": "param", "value": "[due_on] < ${rules.as_of}"})
    return name, document


class TestAChain:
    def test_every_pipeline_gets_one_date(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        root = _project(tmp_path, "time_zone: Pacific/Kiritimati\n", _overdue("first"), _overdue("second"))
        _chain(root, "pipelines:\n  - name: first\n  - name: second\n    after: [first]\n")
        monkeypatch.chdir(root)

        assert main(["run", "weekly", "--write", "--yes", "--as-of", "2026-11-29"]) == 0

        dates = {json.loads(path.read_text(encoding="utf8"))["as_of"]["date"] for path in (root / "output_files" / "runs").rglob(RUN_FILE)}
        assert dates == {"2026-11-29"}
        chain_run = json.loads(next((root / "output_files" / "runs").rglob("weekly*/*.json")).read_text(encoding="utf8"))
        assert chain_run["as_of"] == {"date": "2026-11-29", "time_zone": None, "given": True}

    def test_an_as_of_parameter_naming_another_date_is_refused_before_anything_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _project(tmp_path, "", _uses_as_of("first"))
        _chain(root, "parameters:\n  as_of: 2026-11-30\npipelines:\n  - name: first\n")
        monkeypatch.chdir(root)

        assert main(["run", "weekly", "--as-of", "2026-11-29"]) == 1

        printed = capsys.readouterr()
        assert "as_of is 2026-11-30" in printed.err and "--as-of 2026-11-30" in printed.err
        assert not (root / "output_files" / "runs").exists() or not list((root / "output_files" / "runs").rglob(RUN_FILE))

    def test_the_mirror_the_same_date_runs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        root = _project(tmp_path, "", _uses_as_of("first"))
        _chain(root, "parameters:\n  as_of: 2026-11-30\npipelines:\n  - name: first\n")
        monkeypatch.chdir(root)

        assert main(["run", "weekly", "--write", "--yes", "--as-of", "2026-11-30"]) == 0
        assert "today() gives 2026-11-30 in every pipeline (given with --as-of)" in capsys.readouterr().out

    def test_a_pipeline_calling_today_without_any_date_stops_the_chain_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = _project(tmp_path, "", _overdue("first"))
        _chain(root, "pipelines:\n  - name: first\n")
        monkeypatch.chdir(root)

        assert main(["run", "weekly", "--write", "--yes"]) == 1
        assert "time_zone" in capsys.readouterr().err

    def test_run_chain_itself_refuses_the_clash(self, tmp_path: Path) -> None:
        from dantron_etl.chains import load_chain, run_chain

        root = _project(tmp_path, "", _uses_as_of("first"))
        _chain(root, "parameters:\n  as_of: 2026-11-30\npipelines:\n  - name: first\n")
        plan = load_chain(root, "weekly")

        with pytest.raises(ChainError):
            run_chain(root, "weekly", confirm_digest=plan.digest, as_of=DAY)
