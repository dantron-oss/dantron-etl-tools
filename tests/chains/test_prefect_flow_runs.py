"""The flow `prefect <name>` writes, run for real against a small stand-in for Prefect.

Prefect is never installed for the tests. A small package of the same name is written for each test,
with the few parts the flow uses: flow, task, submit with wait_for, get_run_logger, the thread pool
and create_markdown_artifact. It notes each thing it is asked to do. It starts tasks latest first,
holding back only what wait_for says, so a flow that forgot wait_for would start a pipeline before
the one it needs. A task whose wait_for failed is not run. The flow runs in a process of its own, from
another folder, with this checkout's library.

The rules pinned here, each with its mirror case:

- A chain's pipelines run in the chain's order, each after the pipelines it waits for, and each writes.
- Every task is given the same date and the same moment, read once in the flow, and every pipeline's
  saved run records that moment, not its own clock: each task starts a second after the one before.
- Each task posts one artifact: the report, with the line that opens its run in the viewer. A failed
  pipeline posts its artifact before its task fails; a pipeline waiting for it does not run and posts
  nothing; the flow fails. A finished chain's flow finishes.
- A value taken from a pipeline is read once that pipeline has finished, and given to the pipeline
  that uses it.
- A pipeline's own flow runs it once, posts its artifact, and fails when the pipeline fails.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.scheduling import write_prefect
from dantron_etl.scheduling.task import VIEW_COMMAND
from dantron_etl.viewer.runs import RUN_FILE

SRC = Path(__file__).resolve().parents[2] / "src"

_FAKE_INIT = '''
"""A stand-in for the parts of Prefect a written flow uses. It notes everything it is asked to do."""
import json
import os

_NOTES = []
_PENDING = []


def note(kind, **data):
    _NOTES.append({"kind": kind, **data})
    with open(os.environ["FAKE_PREFECT_NOTES"], "w", encoding="utf8") as out:
        json.dump(_NOTES, out, default=str)


class _Logger:
    def info(self, text):
        note("log", level="info", text=text)

    def warning(self, text):
        note("log", level="warning", text=text)

    def error(self, text):
        note("log", level="error", text=text)


def get_run_logger():
    return _Logger()


class _Future:
    def __init__(self, task, args, wait_for):
        self.task, self.args, self.wait_for = task, args, list(wait_for)
        self.state, self.value, self.error = None, None, None

    def _resolve(self):
        if self.state is not None:
            return
        for before in self.wait_for:
            before._resolve()
        if any(before.state != "completed" for before in self.wait_for):
            self.state = "not ready"
            note("not ready", task=self.task.name)
            return
        note("start", task=self.task.name, args=[str(one) for one in self.args])
        if os.environ.get("FAKE_PREFECT_PAUSE"):
            import time

            time.sleep(1.1)  # a task that read its own clock now would read a later second than the flow did
        try:
            self.value = self.task.fn(*self.args)
        except Exception as error:
            self.state, self.error = "failed", error
            note("failed", task=self.task.name, error=str(error))
        else:
            self.state = "completed"
            note("completed", task=self.task.name)

    def result(self):
        self._resolve()
        if self.state == "failed":
            raise self.error
        if self.state != "completed":
            raise RuntimeError(f"{self.task.name} is not ready")
        return self.value


class _Task:
    def __init__(self, fn, name=None):
        self.fn, self.name = fn, name or fn.__name__

    def with_options(self, task_run_name=None, **ignored):
        return _Task(self.fn, task_run_name or self.name)

    def submit(self, *args, wait_for=()):
        future = _Future(self, args, wait_for)
        _PENDING.append(future)
        note("submit", task=self.name, wait_for=[one.task.name for one in wait_for])
        return future

    def __call__(self, *args):
        return _Future(self, args, ()).result()


def task(fn=None, **ignored):
    return _Task(fn) if fn is not None else (lambda inner: _Task(inner))


def flow(fn=None, *, name=None, task_runner=None, **ignored):
    def wrap(inner):
        def run(*args, **kwargs):
            note("flow", name=name, workers=getattr(task_runner, "max_workers", None))
            try:
                returned = inner(*args, **kwargs)
                for future in reversed(_PENDING):  # latest first: only wait_for holds a task back
                    future._resolve()
                stopped = [future.task.name for future in _PENDING if future.state != "completed"]
                if stopped:
                    raise RuntimeError(f"tasks did not complete: {stopped}")
            except BaseException as error:
                note("flow failed", error=str(error))
                raise
            note("flow completed")
            return returned
        return run
    return wrap(fn) if fn is not None else wrap
'''

_FAKE_ARTIFACTS = '''
from . import note


def create_markdown_artifact(markdown, key=None, description=None):
    note("artifact", key=key, markdown=markdown, description=description)
'''

_FAKE_RUNNERS = '''
class ThreadPoolTaskRunner:
    def __init__(self, max_workers=None):
        self.max_workers = max_workers
'''


def fake_prefect(folder: Path) -> Path:
    package = folder / "prefect"
    package.mkdir(parents=True)
    (package / "__init__.py").write_bytes(_FAKE_INIT.encode("utf8"))
    (package / "artifacts.py").write_bytes(_FAKE_ARTIFACTS.encode("utf8"))
    (package / "task_runners.py").write_bytes(_FAKE_RUNNERS.encode("utf8"))
    return folder


def run_flow(
    chain_project: Any, name: str, tmp_path: Path, *, write: bool = True, pause: bool = False
) -> tuple[int, list[dict[str, Any]], str]:
    """Write the flow for ``name`` and run it with the stand-in, from another folder. Returns the exit code and notes.

    ``write=False`` runs the flow written earlier: a pipeline broken after that is refused by the command.
    ``pause`` makes each task wait a second before it starts.
    """
    if write:
        write_prefect(chain_project.root, name, overwrite=True)
    fake = fake_prefect(tmp_path / "fake")
    notes = tmp_path / "notes.json"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(fake), str(SRC)]), "FAKE_PREFECT_NOTES": str(notes)}
    if pause:
        env["FAKE_PREFECT_PAUSE"] = "1"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    done = subprocess.run(
        [sys.executable, str(chain_project.root / f"{name}_flow.py")],
        cwd=elsewhere, env=env, capture_output=True, text=True, timeout=300,
    )
    return done.returncode, json.loads(notes.read_text(encoding="utf8")), done.stderr


def kinds(notes: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [one for one in notes if one["kind"] == kind]


def three_in_a_row(chain_project: Any) -> Any:
    """load, then clean (after load), then report (after clean). clean calls today(), so the date is shared."""
    chain_project.settings("time_zone: America/New_York\n")
    chain_project.source("inbox/ledger.csv", rows=3)
    chain_project.copy("load", ["inbox/ledger.csv"], "stage/ledger.csv")
    dated = [{"id": "day", "tool": "formula", "config": {"columns": [{"name": "day", "value": "today()"}]},
              "inputs": {"rows": "read_0.rows"}}]
    chain_project.copy("clean", ["stage/ledger.csv"], more_steps=[
        *dated,
        {"id": "write", "tool": "write_csv", "config": {"path": "clean/ledger.csv", "overwrite": True, "make_folders": True},
         "inputs": {"rows": "day.rows"}},
    ])
    chain_project.copy("report", ["clean/ledger.csv"], "reports/out_${rules.period}.csv")
    chain_project.chain(
        "close",
        "parameters:\n  period: '2026-11'\n"
        "pipelines:\n  - name: load\n  - name: clean\n    after: [load]\n  - name: report\n    after: [clean]\n",
    )
    return chain_project


class TestAChainsFlow:
    def test_the_pipelines_run_in_order_and_each_posts_its_report(self, chain_project: Any, tmp_path: Path) -> None:
        three_in_a_row(chain_project)
        code, notes, errors = run_flow(chain_project, "close", tmp_path)
        assert code == 0, errors
        assert [one["task"] for one in kinds(notes, "start")] == ["load", "clean", "report"]
        assert [one["wait_for"] for one in kinds(notes, "submit")] == [[], ["load"], ["clean"]]
        assert (chain_project.root / "reports" / "out_2026-11.csv").is_file()
        artifacts = kinds(notes, "artifact")
        assert [one["key"] for one in artifacts] == ["close-load", "close-clean", "close-report"]
        for artifact in artifacts:
            assert f"\n{VIEW_COMMAND} " in artifact["markdown"]
            assert artifact["description"].endswith("steps ran.")
        assert kinds(notes, "flow completed")
        assert kinds(notes, "flow")[0] == {"kind": "flow", "name": "close", "workers": 2}
        assert any("step 'write' (write_csv)" in one["text"] for one in kinds(notes, "log"))

    def test_every_task_is_given_one_date_and_one_moment(self, chain_project: Any, tmp_path: Path) -> None:
        three_in_a_row(chain_project)
        code, notes, errors = run_flow(chain_project, "close", tmp_path, pause=True)
        assert code == 0, errors
        given = {(one["args"][2], one["args"][3]) for one in kinds(notes, "start")}
        assert len(given) == 1
        day, moment = given.pop()
        assert day != "None"
        assert moment[19] in "+-", f"the moment was read without its UTC offset: {moment}"
        saved = [
            json.loads((chain_project.root / "output_files" / "runs" / name / RUN_FILE).read_text(encoding="utf8"))
            for name in ("load", "clean", "report")
        ]
        assert {one["run_started"] for one in saved} == {moment[:19].replace(" ", "T")}
        assert saved[1]["as_of"]["date"] == day

    def test_a_failure_posts_its_report_then_fails_and_stops_what_waits(self, chain_project: Any, tmp_path: Path) -> None:
        three_in_a_row(chain_project)
        write_prefect(chain_project.root, "close")
        steps = [
            {"id": "read", "tool": "read_csv", "config": {"path": "stage/ledger.csv"}},
            {"id": "pick", "tool": "select_columns", "config": {"columns": ["no_such_column"]}, "inputs": {"rows": "read.rows"}},
            {"id": "write", "tool": "write_csv", "config": {"path": "clean/ledger.csv", "overwrite": True, "make_folders": True},
             "inputs": {"rows": "pick.rows"}},
        ]
        chain_project.pipeline("clean", yaml.safe_dump({"name": "clean", "steps": steps}, sort_keys=False))
        code, notes, _ = run_flow(chain_project, "close", tmp_path, write=False)
        assert code != 0
        order = [(one["kind"], one.get("task") or one.get("key")) for one in notes if one["kind"] != "log"]
        assert order.index(("artifact", "close-clean")) < order.index(("failed", "clean"))
        failed = next(one for one in kinds(notes, "artifact") if one["key"] == "close-clean")
        assert "### clean: failed" in failed["markdown"] and "no_such_column" in failed["markdown"]
        assert f"\n{VIEW_COMMAND} " in failed["markdown"]
        assert failed["description"].startswith("clean failed at step pick")
        assert ("not ready", "report") in order
        assert "close-report" not in [one["key"] for one in kinds(notes, "artifact")]
        assert kinds(notes, "flow failed") and not kinds(notes, "flow completed")

    def test_a_value_taken_from_a_pipeline_reaches_the_one_that_uses_it(self, chain_project: Any, tmp_path: Path) -> None:
        target = chain_project.root / "inbox" / "dates.csv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"as_at\n2026-03-20\n")
        chain_project.copy("find_as_at", ["inbox/dates.csv"], "out/as_at.csv")
        chain_project.source("inbox/ledger.csv")
        chain_project.copy("report", ["inbox/ledger.csv"], "reports/report_${rules.as_at}.csv")
        chain_project.chain(
            "c",
            "from_pipelines:\n  as_at:\n    pipeline: find_as_at\n    file: out/as_at.csv\n    column: as_at\n"
            "    example: 2026-03-14\npipelines:\n  - name: find_as_at\n  - name: report\n    after: [find_as_at]\n",
        )
        code, notes, errors = run_flow(chain_project, "c", tmp_path)
        assert code == 0, errors
        assert (chain_project.root / "reports" / "report_2026-03-20.csv").is_file()
        assert not (chain_project.root / "reports" / "report_2026-03-14.csv").exists()
        report = next(one for one in kinds(notes, "start") if one["task"] == "report")
        assert "datetime.date(2026, 3, 20)" in report["args"][1]


class TestAPipelinesFlow:
    def test_it_runs_the_pipeline_and_posts_its_report(self, chain_project: Any, tmp_path: Path) -> None:
        chain_project.source("inbox/a.csv")
        chain_project.copy("solo", ["inbox/a.csv"], "out/solo.csv")
        code, notes, errors = run_flow(chain_project, "solo", tmp_path)
        assert code == 0, errors
        assert [one["task"] for one in kinds(notes, "start")] == ["solo"]
        (artifact,) = kinds(notes, "artifact")
        assert artifact["key"] == "solo" and "| write | write_csv | file out/solo.csv | 2 |" in artifact["markdown"]
        assert f"\n{VIEW_COMMAND} " in artifact["markdown"]
        assert (chain_project.root / "out" / "solo.csv").is_file()

    @pytest.mark.parametrize("why", ["fails", "does not load"])
    def test_a_failure_posts_its_report_then_fails(self, chain_project: Any, tmp_path: Path, why: str) -> None:
        chain_project.source("inbox/a.csv")
        chain_project.copy("solo", ["inbox/a.csv"], "out/solo.csv")
        # The command refuses a pipeline that does not run, so it is broken after the flow is written.
        write_prefect(chain_project.root, "solo")
        if why == "fails":
            steps = [
                {"id": "read", "tool": "read_csv", "config": {"path": "inbox/a.csv"}},
                {"id": "pick", "tool": "select_columns", "config": {"columns": ["nope"]}, "inputs": {"rows": "read.rows"}},
                {"id": "write", "tool": "write_csv", "config": {"path": "out/solo.csv"}, "inputs": {"rows": "pick.rows"}},
            ]
            chain_project.pipeline("solo", yaml.safe_dump({"name": "solo", "steps": steps}, sort_keys=False))
        else:
            chain_project.pipeline("solo", "name: solo\nsteps:\n  - {id: r, tool: no_such_tool}\n")
        code, notes, _ = run_flow(chain_project, "solo", tmp_path, write=False)
        assert code != 0
        order = [one["kind"] for one in notes if one["kind"] in ("artifact", "failed")]
        assert order == ["artifact", "failed"]
        (artifact,) = kinds(notes, "artifact")
        assert f"\n{VIEW_COMMAND} " in artifact["markdown"]
        assert kinds(notes, "flow failed")
