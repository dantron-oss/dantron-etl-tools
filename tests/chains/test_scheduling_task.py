"""One pipeline run for real as a scheduler's task: alone or in a chain, saved, and told in markdown.

The rules pinned here, each with its mirror case:

- ``run_alone`` runs a pipeline for real on its own and saves the run, as ``run --write --yes`` does:
  its writers write. An unknown name is refused, naming the pipelines there are; nothing is saved.
- ``run_task`` with a chain runs the pipeline as ``run_member`` does, with the chain's values; without
  one, as ``run_alone`` does. Parameters without a chain are refused.
- A finished run, a failed run and a run refused before it starts all come back without raising, with
  their outcome. A failed run and a refused one say why; a finished one does not. Only a run that was
  saved has a place and the line that opens it in the viewer; a refusal before the start says nothing
  was saved.
- The report lists each writer with what it writes and the rows it was given; a writer the run never
  reached says so. A pipeline that writes nothing says so.
- ``prepare_member`` refuses exactly as ``run_member`` does, and ``MemberRun.run`` gives the same run.
- ``run_date`` is the chain's one date when something calls today(), and None when nothing does.
"""

import json
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest
import yaml

from dantron_etl.chains import ChainError, load_chain, run_member
from dantron_etl.chains.running import prepare_member
from dantron_etl.scheduling import run_alone, run_date, run_task
from dantron_etl.scheduling.task import VIEW_COMMAND
from dantron_etl.viewer.project import ProjectError
from dantron_etl.viewer.runs import RUN_FILE

MOMENT = datetime(2026, 11, 30, 6, 0, tzinfo=timezone(timedelta(hours=-5)))


def two_step_chain(chain_project: Any) -> Any:
    """load copies inbox/ledger.csv to stage/; report copies it on to reports/out_<period>.csv."""
    chain_project.source("inbox/ledger.csv", rows=3)
    chain_project.copy("load", ["inbox/ledger.csv"], "stage/ledger.csv")
    chain_project.copy("report", ["stage/ledger.csv"], "reports/out_${rules.period}.csv")
    chain_project.chain(
        "close",
        "title: Close\nparameters:\n  period: '2026-11'\npipelines:\n  - name: load\n  - name: report\n    after: [load]\n",
    )
    return chain_project


def broken(chain_project: Any, name: str, reads: str, writes: str) -> None:
    steps = [
        {"id": "read", "tool": "read_csv", "config": {"path": reads}},
        {"id": "pick", "tool": "select_columns", "config": {"columns": ["no_such_column"]}, "inputs": {"rows": "read.rows"}},
        {"id": "write", "tool": "write_csv", "config": {"path": writes, "overwrite": True}, "inputs": {"rows": "pick.rows"}},
    ]
    chain_project.pipeline(name, yaml.safe_dump({"name": name, "steps": steps}, sort_keys=False))


class Lines:
    """A logger that keeps what it was told."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def info(self, text: str) -> None:
        self.lines.append(("info", text))

    def warning(self, text: str) -> None:
        self.lines.append(("warning", text))

    def error(self, text: str) -> None:
        self.lines.append(("error", text))


class TestRunAlone:
    def test_it_runs_for_real_and_saves_the_run(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        record = run_alone(chain_project.root, "load", run_started=MOMENT)
        assert record.outcome == "finished" and record.kind == "real"
        assert (chain_project.root / "stage" / "ledger.csv").read_text(encoding="utf8").count("\n") == 4
        saved = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert saved["run_started"] == "2026-11-30T06:00:00"
        assert "chain" not in saved

    def test_an_unknown_pipeline_is_refused_by_name_and_nothing_is_saved(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        with pytest.raises(ProjectError, match=r"no pipeline 'lod'.*did you mean 'load'.*Its chains: close"):
            run_alone(chain_project.root, "lod")
        assert not (chain_project.root / "output_files").exists()

    def test_the_logger_hears_each_step(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        heard = Lines()
        run_alone(chain_project.root, "load", logger=heard)
        assert [text for _, text in heard.lines if "step 'write'" in text]


class TestRunTask:
    def test_a_finished_run_reports_its_writers_rows_and_the_view_line(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        run_task(chain_project.root, "load", chain="close", run_started=MOMENT)
        told = run_task(chain_project.root, "report", chain="close", parameters={"period": "2026-12"}, run_started=MOMENT)
        assert told.finished and told.outcome == "finished"
        assert told.headline == "report finished: 2 of 2 steps ran."
        assert (chain_project.root / "reports" / "out_2026-12.csv").is_file()
        assert "| write | write_csv | file reports/out_2026-12.csv | 3 |" in told.summary
        assert "Chain **close**" in told.summary and "period = 2026-12" in told.summary
        assert told.saved_to == str(told.record.directory)
        assert told.view_command == f"{VIEW_COMMAND} {told.saved_to}"
        assert f"\n{told.view_command}\n" in told.summary
        assert told.artifact_key == "close-report"
        saved = json.loads((told.record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert saved["run_started"] == "2026-11-30T06:00:00" and saved["chain"]["values"] == {"period": "2026-12"}
        assert "Stopped at" not in told.summary and told.summary.count("```") == 2  # the view line's block only

    def test_a_failed_run_says_where_and_why_and_still_gives_the_view_line(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        broken(chain_project, "report", "stage/ledger.csv", "reports/out_${rules.period}.csv")
        run_task(chain_project.root, "load", chain="close")
        told = run_task(chain_project.root, "report", chain="close")
        assert not told.finished and told.outcome == "failed"
        assert told.headline.startswith("report failed at step pick: ")
        assert "no_such_column" in told.summary
        assert "Stopped at step **pick**." in told.summary
        assert "| write | write_csv | file reports/out_2026-11.csv | did not run |" in told.summary
        assert told.saved_to is not None and told.saved_to.endswith("report.failed")
        assert f"\n{VIEW_COMMAND} {told.saved_to}\n" in told.summary

    def test_a_run_refused_before_it_starts_says_nothing_was_saved(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        told = run_task(chain_project.root, "report", chain="close", parameters={"no_such": 1})
        assert told.outcome == "refused" and not told.finished
        assert told.record is None and told.saved_to is None and told.view_command is None
        assert "no_such" in told.summary and "Nothing was saved" in told.summary
        assert VIEW_COMMAND not in told.summary
        assert told.headline.startswith("report was refused: ")

    def test_a_refusal_is_told_to_the_logger(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        heard = Lines()
        run_task(chain_project.root, "nowhere", chain="close", logger=heard)
        assert heard.lines and heard.lines[-1][0] == "error" and "nowhere" in heard.lines[-1][1]

    def test_alone_it_runs_with_the_pipelines_own_values(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        chain_project.copy("solo", ["inbox/ledger.csv"], "out/solo.csv")
        told = run_task(chain_project.root, "solo")
        assert told.finished and told.chain is None and told.artifact_key == "solo"
        assert "Run on its own." in told.summary and "Values" not in told.summary
        assert (chain_project.root / "out" / "solo.csv").is_file()

    def test_alone_a_pipeline_that_does_not_load_is_saved_as_refused(self, chain_project: Any) -> None:
        chain_project.pipeline("bad", "name: bad\nsteps:\n  - {id: r, tool: no_such_tool}\n")
        told = run_task(chain_project.root, "bad")
        assert told.outcome == "refused" and told.saved_to is not None
        assert "no_such_tool" in told.summary and f"{VIEW_COMMAND} " in told.summary

    def test_a_pipeline_that_writes_nothing_says_so(self, chain_project: Any) -> None:
        chain_project.source("inbox/a.csv")
        chain_project.copy("look", ["inbox/a.csv"])
        told = run_task(chain_project.root, "look")
        assert "It writes nothing." in told.summary and "| step |" not in told.summary

    def test_parameters_without_a_chain_are_refused(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        with pytest.raises(ProjectError, match="parameters are a chain's"):
            run_task(chain_project.root, "load", parameters={"period": "2026-12"})

    def test_a_place_with_a_space_is_quoted_in_the_view_line(self, tmp_path: Any) -> None:
        from dantron_etl.scheduling.task import TaskRun

        told = TaskRun("p", None, "finished", "", "", "p", saved_to="/runs/Partner A/p")
        assert told.view_command == f'{VIEW_COMMAND} "/runs/Partner A/p"'


class TestPrepareMember:
    def test_it_refuses_as_run_member_does(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        for call in (prepare_member, run_member):
            with pytest.raises(ChainError, match="'nowhere' is not a pipeline of chain 'close'"):
                call(chain_project.root, "close", "nowhere")

    def test_its_run_is_the_run_run_member_makes(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        prepared = prepare_member(chain_project.root, "close", "load", run_started=MOMENT)
        assert prepared.spec.name == "load" and prepared.given == {}
        record = prepared.run()
        saved = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert record.outcome == "finished" and saved["chain"] == {"name": "close", "values": {}}
        assert saved["run_started"] == "2026-11-30T06:00:00"


class TestRunDate:
    def test_none_when_nothing_calls_today(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        assert run_date(load_chain(chain_project.root, "close"), date(2026, 11, 30)) is None

    def test_the_date_given_when_a_pipeline_calls_today(self, chain_project: Any) -> None:
        two_step_chain(chain_project)
        chain_project.copy(
            "load", ["inbox/ledger.csv"], "stage/ledger.csv",
        )
        steps = yaml.safe_load((chain_project.root / "pipelines" / "load.yaml").read_text(encoding="utf8"))
        steps["steps"].insert(1, {"id": "day", "tool": "formula", "config": {"columns": [{"name": "day", "value": "today()"}]},
                                  "inputs": {"rows": "read_0.rows"}})
        steps["steps"][-1]["inputs"] = {"rows": "day.rows"}
        chain_project.pipeline("load", yaml.safe_dump(steps, sort_keys=False))
        assert run_date(load_chain(chain_project.root, "close"), date(2026, 11, 30)) == date(2026, 11, 30)
        with pytest.raises(ChainError, match="no time zone"):
            run_date(load_chain(chain_project.root, "close"))
