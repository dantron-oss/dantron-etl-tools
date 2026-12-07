"""Live progress of a chain's run: each pipeline's state, the step each running one is on, and the page.

The rules pinned here, each with its mirror:

- While a chain runs, its live file gives each pipeline as waiting, running, finished, failed or
  skipped, and each running one names its own live file, so the step it is on can be read: "step 2
  of 2: write", with the rows out of the step before. The pipelines are held at a gate, so the middle
  of the run is looked at, not guessed at. Mirror: at the end every pipeline is finished, and the
  file says where the chain's run was saved.
- A pipeline that fails is failed at the step it stopped at; one that waits on it is skipped and
  names it. Mirror: the pipelines on the other branch finished.
- As many pipelines as max_parallel are running at once, and the chain's page marks every one of
  them running and the rest waiting. Mirror: with max_parallel 1, one is running.
- A chain run outside the viewer, as the command runs it, shows on the chain's page and progress
  answer while it goes; when it ends, the answer says how. Mirror: the viewer's own run is not
  confused with the file of an earlier run.
- A chain's live file whose process has gone is shown as stopped: its running pipelines stopped, its
  waiting ones skipped, and the file says so. Mirror: while the process runs, it stays running; a
  file from another computer is never judged here.
- The chain's file holds no parameter value.
- Run the default way, each pipeline in a process of its own, the chain's file names each pipeline's
  file, and that file was written by the other process.
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.chains import load_chain, run_chain
from dantron_etl.chains import running as chain_running
from dantron_etl.viewer import live
from dantron_etl.viewer.live import LIVE_FOLDER, ChainLive, chain_view, read_live
from dantron_etl.viewer.server import ViewerServer, start_server

WAIT_SECONDS = 60.0


def threads(size: int) -> Executor:
    return ThreadPoolExecutor(size)


class Gate:
    """A thread pool whose jobs wait until the test opens the gate."""

    def __init__(self) -> None:
        self.opened = threading.Event()

    def pool(self, size: int) -> Executor:
        inner = ThreadPoolExecutor(size)
        opened = self.opened

        class Held(Executor):
            def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
                def later() -> Any:
                    opened.wait(WAIT_SECONDS)
                    return fn(*args, **kwargs)

                return inner.submit(later)

            def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
                inner.shutdown(wait=wait, cancel_futures=cancel_futures)

        return Held()


@pytest.fixture
def no_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Write each live file on every change, so the middle of a run can be read exactly."""
    monkeypatch.setattr(live, "MIN_GAP", 0.0)


def start(chain_project: Any, name: str = "month_end", **options: Any) -> tuple[threading.Thread, list[Any]]:
    """Run the chain as the command does, on a thread of its own. The run lands in the list."""
    plan = load_chain(chain_project.root, name, options.get("parameters"))
    ended: list[Any] = []
    options.setdefault("executor", threads)
    options.setdefault("echo_steps", False)
    thread = threading.Thread(
        target=lambda: ended.append(run_chain(chain_project.root, name, confirm_digest=plan.digest, **options))
    )
    thread.start()
    return thread, ended


def current(chain_project: Any, name: str = "month_end") -> dict[str, Any]:
    found = read_live(chain_project.project().runs_folder, "chain", name)
    assert found is not None
    return found


def states(found: dict[str, Any]) -> dict[str, str]:
    return {one["pipeline"]: one["state"] for one in found["members"]}


def wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(f"{what} did not happen within {WAIT_SECONDS}s")


def three_alone(chain_project: Any, max_parallel: int) -> None:
    """Chain ``side``: three pipelines that wait on nothing, ``max_parallel`` at a time."""
    for name in ("north", "south", "east"):
        chain_project.source(f"inbox/{name}.csv", rows=2)
        chain_project.copy(name, [f"inbox/{name}.csv"], f"out/{name}.csv")
    chain_project.chain(
        "side",
        f"title: Side by side\nmax_parallel: {max_parallel}\npipelines:\n  - name: north\n  - name: south\n  - name: east\n",
    )


# ---------------------------------------------------------------------------
# The viewer
# ---------------------------------------------------------------------------


@pytest.fixture
def served(chain_project: Any) -> Iterator[Callable[[], ViewerServer]]:
    started: list[ViewerServer] = []

    def go() -> ViewerServer:
        server = start_server(chain_project.project(), port=0)
        started.append(server)
        return server

    yield go
    for server in started:
        server.shutdown()


def get(server: ViewerServer, target: str, token: bool = False) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
    try:
        connection.request("GET", target, headers={"X-Run-Token": server.token} if token else {})
        answer = connection.getresponse()
        return answer.status, answer.read()
    finally:
        connection.close()


def progress(server: ViewerServer, name: str) -> dict[str, Any]:
    status, body = get(server, f"/{name}/api/progress?since=0", token=True)
    assert status == 200, body
    return json.loads(body)


class ChainPage(HTMLParser):
    """Each box of the chain's graph, its classes and the state it says; the run section; the live box."""

    def __init__(self) -> None:
        super().__init__()
        self.nodes: dict[str, dict[str, Any]] = {}
        self.section: dict[str, str | None] | None = None
        self.live: dict[str, str | None] | None = None
        self.live_line = ""
        self._node: str | None = None
        self._in: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        classes = (found.get("class") or "").split()
        if tag == "a" and "node" in classes and found.get("data-pipeline"):
            self._node = str(found["data-pipeline"])
            self.nodes[self._node] = {"classes": set(classes), "said": ""}
        elif tag == "text" and self._node and "nstate" in classes:
            self._in = "said"
        elif tag == "section" and "chainrun" in classes:
            self.section = found
        elif tag == "section" and "livechain" in classes:
            self.live = found
        elif tag == "p" and "liveline" in classes and self.live is not None:
            self._in = "line"

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._node = None
        if tag in ("text", "p"):
            self._in = None

    def handle_data(self, data: str) -> None:
        if self._in == "said" and self._node:
            self.nodes[self._node]["said"] += data
        elif self._in == "line":
            self.live_line += data


def chain_page(server: ViewerServer, name: str) -> ChainPage:
    status, body = get(server, f"/{name}/")
    assert status == 200, body
    found = ChainPage()
    found.feed(body.decode("utf8"))
    return found


# ---------------------------------------------------------------------------
# The file during a chain's run
# ---------------------------------------------------------------------------


class TestEachPipelinesState:
    def test_the_running_pipelines_say_the_step_they_are_on_and_the_rest_wait(
        self, chain_project: Any, no_gap: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        chain_project.month_end()
        reached, go = threading.Semaphore(0), threading.Event()

        def held(member: str) -> Callable[[Any], None]:
            def sink(event: Any) -> None:
                if member.startswith("load_"):
                    reached.release()
                    go.wait(WAIT_SECONDS)

            return sink

        monkeypatch.setattr(chain_running, "_echo", held)
        thread, ended = start(chain_project, echo_steps=True)
        try:
            # Both loads run at once (max_parallel 2), each held after its first step.
            assert reached.acquire(timeout=WAIT_SECONDS) and reached.acquire(timeout=WAIT_SECONDS)
            found = current(chain_project)
            assert found["state"] == "running"
            assert states(found) == {
                "load_ledger": "running", "load_customers": "running",
                "clean_ledger": "waiting", "clean_customers": "waiting", "revenue": "waiting",
            }
            view = chain_view(found)
            assert view is not None
            by_name = {one["pipeline"]: one for one in view["members"]}
            ledger = by_name["load_ledger"]
            assert "step 2 of 2: write" in ledger["line"]
            assert [(one["step"], one["state"], one["counts"]) for one in ledger["steps"]] == [
                ("read_0", "finished", "3 out"), ("write", "running", ""),
            ]
            assert by_name["load_customers"]["steps"][0]["counts"] == "2 out"
            assert ledger["label"].startswith("running ") and ledger["label"].endswith(", step 2 of 2")
            assert ledger["elapsed"] is not None and by_name["revenue"]["elapsed"] is None
            assert by_name["revenue"]["label"] == "waiting"
            assert "0 of 5 pipelines finished" in view["line"] and "load_ledger" in view["line"]
        finally:
            go.set()
            thread.join(WAIT_SECONDS)
        [run] = ended
        found = current(chain_project)
        assert found["state"] == "finished" and found["saved_to"] == run.saved_to
        assert set(states(found).values()) == {"finished"}
        assert all(one["progress"] is None or one["progress"]["state"] == "finished" for one in found["members"])

    def test_a_failed_pipeline_names_its_step_and_the_one_waiting_on_it_is_skipped(self, chain_project: Any) -> None:
        chain_project.month_end()
        steps = [
            {"id": "read", "tool": "read_csv", "config": {"path": "stage/ledger.csv"}},
            {"id": "pick", "tool": "select_columns", "config": {"columns": ["no_such_column"]}, "inputs": {"rows": "read.rows"}},
            {"id": "write", "tool": "write_csv", "config": {"path": "clean/ledger.csv", "overwrite": True}, "inputs": {"rows": "pick.rows"}},
        ]
        chain_project.pipeline("clean_ledger", yaml.safe_dump({"name": "clean_ledger", "steps": steps}, sort_keys=False))
        thread, ended = start(chain_project)
        thread.join(WAIT_SECONDS)
        assert ended[0].outcome == "failed"
        found = current(chain_project)
        assert found["state"] == "failed"
        assert states(found) == {
            "load_ledger": "finished", "load_customers": "finished", "clean_customers": "finished",
            "clean_ledger": "failed", "revenue": "skipped",
        }
        members = {one["pipeline"]: one for one in found["members"]}
        assert members["clean_ledger"]["failed_step"] == "pick" and members["revenue"]["after_failed"] == "clean_ledger"
        assert members["clean_customers"]["after_failed"] is None
        view = chain_view(found)
        assert view is not None
        labels = {one["pipeline"]: one["label"] for one in view["members"]}
        assert labels["clean_ledger"] == "failed at step pick"
        assert labels["revenue"] == "skipped: clean_ledger did not finish"
        assert labels["load_ledger"] == "finished, 2 of 2 steps"

    def test_the_file_holds_no_parameter_value(self, chain_project: Any) -> None:
        chain_project.month_end()
        thread, ended = start(chain_project, parameters={"period": "P-7781-Q"})
        thread.join(WAIT_SECONDS)
        assert ended[0].outcome == "finished"
        assert (chain_project.root / "reports" / "revenue_P-7781-Q.csv").is_file()  # the value was used
        for path in (chain_project.project().runs_folder / LIVE_FOLDER).iterdir():
            assert b"P-7781-Q" not in path.read_bytes(), path.name


class TestSideBySide:
    @pytest.mark.parametrize("max_parallel", [2, 1])
    def test_every_pipeline_running_at_once_is_marked_on_the_page(
        self, chain_project: Any, no_gap: None, served: Callable[[], ViewerServer], max_parallel: int
    ) -> None:
        three_alone(chain_project, max_parallel)
        server = served()
        gate = Gate()
        thread, ended = start(chain_project, "side", executor=gate.pool)
        try:
            runs = chain_project.project().runs_folder

            def started() -> bool:
                found = read_live(runs, "chain", "side")
                return found is not None and list(states(found).values()).count("running") == max_parallel

            wait_for(started, f"{max_parallel} pipelines starting")
            shown = chain_page(server, "side")
            assert shown.section is not None and shown.section["data-running"] == "1"
            running = sorted(name for name, node in shown.nodes.items() if "live-running" in node["classes"])
            waiting = sorted(name for name, node in shown.nodes.items() if "live-waiting" in node["classes"])
            assert len(running) == max_parallel and len(waiting) == 3 - max_parallel
            assert all(shown.nodes[name]["said"].startswith("running ") for name in running)
            assert all(shown.nodes[name]["said"] == "waiting" for name in waiting)
            now = progress(server, "side")
            assert now["state"] == "running" and now["lines"] == []
            assert sorted(one["pipeline"] for one in now["live"]["members"] if one["state"] == "running") == running
            assert shown.live is not None and shown.live["data-state"] == "running"
        finally:
            gate.opened.set()
            thread.join(WAIT_SECONDS)
        assert ended[0].outcome == "finished"
        done = progress(server, "side")
        assert done["state"] == "finished" and done["live"]["saved_to"] == ended[0].saved_to
        after = chain_page(server, "side")
        assert after.section is not None and after.section["data-running"] == "0"
        assert not any(cls.startswith("live-") for node in after.nodes.values() for cls in node["classes"])
        assert "finished" in after.live_line and "3 of 3 pipelines finished" in after.live_line


class TestARunWhoseProcessHasGone:
    @staticmethod
    def gone_pid() -> int:
        """The id of a process that has ended."""
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait(WAIT_SECONDS)
        return ended.pid

    def file_of(self, chain_project: Any, pid: int, host: str | None = None) -> Path:
        three_alone(chain_project, 2)
        runs = chain_project.project().runs_folder
        chain = ChainLive(runs, "side", "Side by side", ("north", "south", "east"), ("north", "south", "east"), 2, gap=0.0)
        chain.started("north", "unknown")
        path = chain.file.path
        data = json.loads(path.read_bytes())
        data.update(pid=pid, host=host or data["host"])
        path.write_bytes(json.dumps(data).encode("utf8"))
        return path

    def test_it_shows_as_stopped_and_its_file_says_so(self, chain_project: Any, served: Callable[[], ViewerServer]) -> None:
        path = self.file_of(chain_project, self.gone_pid())
        server = served()
        now = progress(server, "side")
        assert now["state"] == "stopped"
        assert {one["pipeline"]: one["state"] for one in now["live"]["members"]} == {
            "north": "stopped", "south": "skipped", "east": "skipped",
        }
        assert "stopped without finishing" in now["live"]["line"]
        assert json.loads(path.read_bytes())["state"] == "stopped"
        shown = chain_page(server, "side")
        assert shown.section is not None and shown.section["data-running"] == "0"
        assert "live-stopped" in shown.nodes["north"]["classes"]

    def test_while_its_process_runs_it_stays_running(self, chain_project: Any) -> None:
        self.file_of(chain_project, os.getpid())
        assert current(chain_project, "side")["state"] == "running"

    def test_a_file_from_another_computer_is_never_judged_here(self, chain_project: Any) -> None:
        self.file_of(chain_project, self.gone_pid(), host="another-computer.example")
        assert current(chain_project, "side")["state"] == "running"


class TestWhenTheChainEnds:
    def test_a_pipeline_still_waiting_is_skipped_and_one_running_is_stopped(self, tmp_path: Path) -> None:
        chain = ChainLive(tmp_path, "side", "Side", ("north", "south", "east"), ("north", "south"), 1, gap=0.0)
        chain.started("north", "unknown")
        chain.end("stopped")
        data = json.loads(chain.file.path.read_bytes())
        assert {one["pipeline"]: one["state"] for one in data["members"]} == {
            "north": "stopped", "south": "skipped", "east": "not in this run",
        }

    def test_a_chain_that_finished_leaves_each_pipeline_as_it_ended(self, tmp_path: Path) -> None:
        chain = ChainLive(tmp_path, "side", "Side", ("north", "south"), ("north", "south"), 1, gap=0.0)
        chain.started("north", "unknown")
        chain.ended("north", "finished", steps_ran=2, steps_total=2)
        chain.ended("south", "skipped", after_failed="west")
        chain.end("finished")
        data = json.loads(chain.file.path.read_bytes())
        assert {one["pipeline"]: one["state"] for one in data["members"]} == {"north": "finished", "south": "skipped"}


class TestEachPipelineInItsOwnProcess:
    def test_the_chains_file_names_each_pipelines_file_written_by_another_process(self, chain_project: Any) -> None:
        chain_project.source("inbox/a.csv", rows=2)
        chain_project.copy("first", ["inbox/a.csv"], "stage/a.csv")
        chain_project.copy("second", ["stage/a.csv"], "out/a.csv")
        chain_project.chain("pair", "pipelines:\n  - name: first\n  - name: second\n    after: [first]\n")
        plan = load_chain(chain_project.root, "pair")
        run = run_chain(chain_project.root, "pair", confirm_digest=plan.digest, echo_steps=False)
        assert run.outcome == "finished"
        runs = chain_project.project().runs_folder
        found = current(chain_project, "pair")
        for member in found["members"]:
            own = json.loads((runs / LIVE_FOLDER / f"pipeline.{member['pipeline']}.{member['live']}.json").read_bytes())
            assert own["state"] == "finished" and own["chain"] == "pair"
            assert own["pid"] != os.getpid() and own["pid"] != found["pid"]
