"""Live progress of a pipeline's run: the file the run keeps while it goes, and how the viewer shows it.

The rules pinned here, each with its mirror:

- While a run goes, its live file names the step running now and, for each step that has ended, its
  rows in and out. The middle of a run is looked at from a sink the run calls after the live file's
  own, with no gap between writes, so nothing is left to timing. Mirror: once the run has ended, the
  file says how and where the run was saved, for a finished run and a failed one alike.
- A failed run marks the step it stopped at as failed, and the steps after it never show as
  finished. The page marks that step and links to the failed run; a finished run links to the good one.
- The file holds counts, never values: no row value, no failure message and no environment value is
  in any version of it written during a run. Every write is kept and searched as bytes. Mirror: the
  run's own message does hold the row values, so the search would find them were they there.
- Writes are throttled: a run of 300 steps writes its file a bounded number of times, at least the
  gap apart, and always its last state. Mirror: with no gap, every step writes once.
- A write that fails never fails the run and is logged once; nothing half-written is left. A replace
  that Windows refuses for a moment, because a reader has the file open, is tried again.
- A run started by the command, or in another process, shows on the viewer's progress answer and on
  the pipeline's page while it goes, and the answer says how it ended. Mirror: when that process is
  gone without finishing, the run shows as stopped, and its file says so.
- Live progress never stops a run, even when it breaks; a run that breaks while saving is never left
  showing as running.
- Reading: a run still going comes before one that ended; an ended run is kept an hour, then its file
  goes; a file of another shape is skipped; a chain's pipeline shows its own run, never a later one.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
import yaml

import dantron_etl
from dantron_etl import cli
from dantron_etl.viewer import live
from dantron_etl.viewer import runs as runs_module
from dantron_etl.viewer.live import LIVE_FOLDER, LiveFile, pipeline_view, read_live
from dantron_etl.viewer.project import load_entry
from dantron_etl.viewer.runs import execute, writes, writes_digest
from dantron_etl.viewer.server import ViewerServer, start_server

WAIT_SECONDS = 60.0
ORDERS = b"id,partner,amount\n1,Partner A,1234.56\n2,Partner B,2345.67\n"
SECRET = "Example-Secret-7f3e9a"


# ---------------------------------------------------------------------------
# A project with one pipeline
# ---------------------------------------------------------------------------


def orders(chain_project: Any, *, fail: bool = False) -> Any:
    """Pipeline ``orders``: read two rows, split them on amount, check the rows kept, write them.

    With ``fail``, the check refuses the one row kept, and its message lists that row's values.
    """
    (chain_project.root / "inbox").mkdir(exist_ok=True)
    (chain_project.root / "inbox" / "orders.csv").write_bytes(ORDERS)
    (chain_project.root / "out").mkdir(exist_ok=True)
    steps = [
        {"id": "read", "tool": "read_csv", "config": {"path": "inbox/orders.csv"}},
        {"id": "keep", "tool": "filter", "config": {"predicate": "[amount] > 2000"}, "inputs": {"rows": "read.rows"}},
        {
            "id": "check", "tool": "assert_rows", "config": {"predicate": "[amount] < 0" if fail else "[amount] > 0"},
            "inputs": {"rows": "keep.true"},
        },
        {"id": "write", "tool": "write_csv", "config": {"path": "out/orders.csv", "overwrite": True}, "inputs": {"rows": "check.rows"}},
    ]
    chain_project.pipeline("orders", yaml.safe_dump({"name": "Orders", "steps": steps}, sort_keys=False))
    return chain_project.project()


def real(project: Any, sink: Callable[[Any], None] | None = None) -> Any:
    entry = project.pipelines["orders"]
    digest = writes_digest(writes(load_entry(project, entry), project.root))
    return execute(project, entry, "real", confirm_digest=digest, sink=sink)


def live_files(project: Any) -> list[Path]:
    folder = project.runs_folder / LIVE_FOLDER
    return sorted(folder.iterdir()) if folder.is_dir() else []


@pytest.fixture
def no_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Write the live file on every change, so the middle of a run can be read exactly."""
    monkeypatch.setattr(live, "MIN_GAP", 0.0)


@pytest.fixture
def every_write(monkeypatch: pytest.MonkeyPatch) -> list[tuple[float, bytes]]:
    """Each write of any live file, as the bytes written and the moment it began, in order.

    The moment is taken before the write, as the throttle takes it: a slow write on Windows would
    otherwise make the next gap look short."""
    kept: list[tuple[float, bytes]] = []
    original = live._write

    def keep(path: Path, data: Any) -> None:
        began = time.monotonic()
        original(path, data)
        kept.append((began, path.read_bytes()))

    monkeypatch.setattr(live, "_write", keep)
    return kept


# ---------------------------------------------------------------------------
# The page, parsed
# ---------------------------------------------------------------------------


class Page(HTMLParser):
    """The live box of a pipeline's page: its attributes, its line, and each step listed in it."""

    def __init__(self) -> None:
        super().__init__()
        self.box: dict[str, str | None] | None = None
        self.line = ""
        self.items: list[dict[str, Any]] = []
        self.progress: dict[str, str | None] | None = None
        self._in: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        if "data-live" in found:
            self.box = found
        elif "data-progress" in found:
            self.progress = found
        elif tag == "p" and found.get("class") == "liveline":
            self._in = "line"
        elif tag == "li" and self.box is not None and "data-step" in found:
            self.items.append({"class": found.get("class"), "step": found["data-step"], "text": ""})
            self._in = "item"

    def handle_endtag(self, tag: str) -> None:
        if tag in ("p", "li"):
            self._in = None

    def handle_data(self, data: str) -> None:
        if self._in == "line":
            self.line += data
        elif self._in == "item":
            self.items[-1]["text"] += data


def parsed(text: str) -> Page:
    page = Page()
    page.feed(text)
    return page


@pytest.fixture
def served() -> Iterator[Callable[[Any], ViewerServer]]:
    started: list[ViewerServer] = []

    def start(project: Any) -> ViewerServer:
        server = start_server(project, port=0)
        started.append(server)
        return server

    yield start
    for server in started:
        server.shutdown()


def get(server: ViewerServer, target: str) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
    try:
        connection.request("GET", target)
        answer = connection.getresponse()
        return answer.status, answer.read()
    finally:
        connection.close()


def progress(server: ViewerServer) -> dict[str, Any]:
    status, body = get(server, "/orders/api/progress")
    assert status == 200, body
    return json.loads(body)


def page(server: ViewerServer) -> Page:
    status, body = get(server, "/orders/")
    if status in (301, 303):
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
        connection.request("GET", "/orders/")
        target = connection.getresponse().getheader("Location")
        connection.close()
        status, body = get(server, str(target))
    assert status == 200, body
    return parsed(body.decode("utf8"))


def wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(f"{what} did not happen within {WAIT_SECONDS}s")


# ---------------------------------------------------------------------------
# The file during a run and at its end
# ---------------------------------------------------------------------------


class TestTheFileWhileARunGoes:
    def test_it_names_the_step_running_now_and_the_counts_of_each_step_that_ended(self, chain_project: Any, no_gap: None) -> None:
        project = orders(chain_project)
        seen: dict[str, Any] = {}

        def look(event: Any) -> None:
            if event.step_id == "keep":
                seen.update(read_live(project.runs_folder, "pipeline", "orders") or {})

        assert execute(project, project.pipelines["orders"], "preview", sink=look).outcome == "finished"
        assert seen["state"] == "running" and seen["kind"] == "preview"
        assert seen["running_step"] == "check"
        assert seen["order"] == ["read", "keep", "check"]  # a preview holds the writer back
        assert [(one["step"], one["rows_in"], one["rows_out"]) for one in seen["steps"]] == [
            ("read", None, {"rows": 2}),
            ("keep", 2, {"true": 1, "false": 1}),
        ]
        view = pipeline_view(seen)
        assert view is not None
        assert view["at"] == 3 and view["total"] == 3 and view["running_step"] == "check"
        assert "step 3 of 3: check" in view["line"]
        assert [(one["step"], one["state"], one["counts"]) for one in view["steps"]] == [
            ("read", "finished", "2 out"),
            ("keep", "finished", "2 in, out true 1, false 1"),
            ("check", "running", ""),
        ]

    def test_a_finished_run_says_so_and_where_it_was_saved(self, chain_project: Any) -> None:
        project = orders(chain_project)
        record = real(project)
        assert record.outcome == "finished"
        found = read_live(project.runs_folder, "pipeline", "orders")
        assert found is not None
        assert found["state"] == "finished" and found["running_step"] is None and found["failed_step"] is None
        assert found["saved_to"] == record.saved_to
        assert [one["step"] for one in found["steps"]] == ["read", "keep", "check", "write"]
        view = pipeline_view(found, project.runs_folder)
        assert view is not None
        assert view["open"] == "/orders/good/" and view["at"] is None
        assert {one["state"] for one in view["steps"]} == {"finished"}

    def test_a_failed_run_marks_the_step_it_stopped_at(self, chain_project: Any) -> None:
        project = orders(chain_project, fail=True)
        record = real(project)
        assert record.outcome == "failed" and record.failed_step == "check"
        found = read_live(project.runs_folder, "pipeline", "orders")
        assert found is not None
        assert found["state"] == "failed" and found["failed_step"] == "check" and found["saved_to"] == record.saved_to
        view = pipeline_view(found, project.runs_folder)
        assert view is not None
        assert view["open"] == "/orders/failed/"
        assert [(one["step"], one["state"]) for one in view["steps"]] == [
            ("read", "finished"), ("keep", "finished"), ("check", "failed"), ("write", "waiting"),
        ]
        assert "failed at step check" in view["line"]

    def test_once_a_step_fails_no_step_shows_as_running(self, chain_project: Any, no_gap: None) -> None:
        project = orders(chain_project, fail=True)
        seen: list[dict[str, Any]] = []

        def look(event: Any) -> None:
            if event.step_id == "check":
                found = read_live(project.runs_folder, "pipeline", "orders")
                assert found is not None
                seen.append(found)

        real(project, sink=look)
        [at_failure] = seen
        assert at_failure["state"] == "running" and at_failure["failed_step"] == "check"
        assert at_failure["running_step"] is None

    def test_a_new_run_clears_the_file_of_the_last_one(self, chain_project: Any) -> None:
        project = orders(chain_project)
        real(project)
        real(project)
        assert len(live_files(project)) == 1


class TestTheFileHoldsCountsNeverValues:
    def test_no_row_value_message_or_environment_value_is_ever_written(
        self, chain_project: Any, no_gap: None, every_write: list[tuple[float, bytes]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LIVE_PROGRESS_SECRET", SECRET)
        project = orders(chain_project, fail=True)
        record = real(project)
        # The run's own message lists the row it refused: the values are there to be found.
        assert "Partner B" in (record.message or "") and "2345.67" in (record.message or "")
        assert len(every_write) >= 4
        for _, written in every_write:
            for value in (b"Partner", b"1234.56", b"2345.67", SECRET.encode(), b"offend", b"[amount]"):
                assert value not in written, (value, written)


class TestWritesAreThrottled:
    @staticmethod
    def long_pipeline(chain_project: Any, steps: int) -> Any:
        chain_project.settings("save_rows: false\n")
        (chain_project.root / "inbox").mkdir(exist_ok=True)
        (chain_project.root / "inbox" / "orders.csv").write_bytes(ORDERS)
        (chain_project.root / "out").mkdir(exist_ok=True)
        found: list[dict[str, Any]] = [{"id": "s0", "tool": "read_csv", "config": {"path": "inbox/orders.csv"}}]
        for at in range(1, steps - 1):
            found.append(
                {"id": f"s{at}", "tool": "select_columns", "config": {"columns": ["id", "amount"]}, "inputs": {"rows": f"s{at - 1}.rows"}}
            )
        found.append(
            {"id": "write", "tool": "write_csv", "config": {"path": "out/long.csv", "overwrite": True}, "inputs": {"rows": f"s{steps - 2}.rows"}}
        )
        chain_project.pipeline("long", yaml.safe_dump({"name": "Long", "steps": found}, sort_keys=False))
        return chain_project.project()

    @staticmethod
    def run_long(project: Any) -> Any:
        entry = project.pipelines["long"]
        digest = writes_digest(writes(load_entry(project, entry), project.root))
        return execute(project, entry, "real", confirm_digest=digest)

    def test_a_run_of_300_steps_writes_a_bounded_number_of_times_and_its_last_state(
        self, chain_project: Any, every_write: list[tuple[float, bytes]]
    ) -> None:
        project = self.long_pipeline(chain_project, 300)
        record = self.run_long(project)
        assert record.outcome == "finished", record.message
        moments = [moment for moment, _ in every_write]
        # Every write but the last waits the gap after the one before; the last is the run's end.
        gaps = [later - earlier for earlier, later in zip(moments[:-2], moments[1:-1], strict=True)]
        # Less a little for a timer on Windows, which can wake up to one clock tick early.
        assert all(gap >= live.MIN_GAP - 0.02 for gap in gaps), gaps
        assert len(every_write) <= (moments[-1] - moments[0]) / live.MIN_GAP + 2
        assert len(every_write) < 300
        last = json.loads(every_write[-1][1])
        assert last["state"] == "finished" and len(last["steps"]) == 300

    def test_with_no_gap_every_step_writes_once(
        self, chain_project: Any, no_gap: None, every_write: list[tuple[float, bytes]]
    ) -> None:
        project = self.long_pipeline(chain_project, 30)
        assert self.run_long(project).outcome == "finished"
        # Once as the run starts, once per step, once as it ends.
        assert len(every_write) == 1 + 30 + 1

    def test_a_state_held_back_is_written_once_the_gap_has_passed(self, tmp_path: Path) -> None:
        file = LiveFile(tmp_path / "pipeline.x.1.json", gap=0.05)
        file.put({"format": 1, "n": 1})
        file.put({"format": 1, "n": 2})  # within the gap: held back, not lost
        assert json.loads(file.path.read_bytes())["n"] == 1
        wait_for(lambda: json.loads(file.path.read_bytes())["n"] == 2, "the held-back state being written")
        assert file.writes == 2

    def test_a_timer_left_over_from_a_write_made_at_once_waits_out_the_gap(self, tmp_path: Path) -> None:
        """A state held back starts a timer. When a later state is written at once because the gap has
        passed, that timer is still waiting. When it fires it must not write again inside the gap."""
        now = [0.0]
        moments: list[float] = []
        file = LiveFile(tmp_path / "pipeline.x.1.json", gap=0.2, clock=lambda: now[0])
        original = live._write

        def keep(path: Path, data: Any) -> None:
            moments.append(now[0])
            original(path, data)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(live, "_write", keep)
            file.put({"format": 1, "n": 1})  # written at 0
            now[0] = 0.05
            file.put({"format": 1, "n": 2})  # held back: a timer starts, firing in 0.15 s
            first = file._timer
            assert first is not None
            now[0] = 0.2
            file.put({"format": 1, "n": 3})  # the gap has passed: written at once, at 0.2
            now[0] = 0.21
            file.put({"format": 1, "n": 4})  # held back again
            wait_for(lambda: file._timer is not first, "the first timer firing")
            assert moments == [0.0, 0.2], "the timer wrote again inside the gap"
            now[0] = 0.5
            wait_for(lambda: len(moments) == 3, "the held-back state being written once the gap has passed")
            assert moments[2] >= 0.2 + 0.2
            assert json.loads(file.path.read_bytes())["n"] == 4

    def test_the_last_state_is_written_at_once_and_nothing_after_it(self, tmp_path: Path) -> None:
        file = LiveFile(tmp_path / "pipeline.x.1.json", gap=60.0)
        file.put({"format": 1, "n": 1})
        file.put({"format": 1, "n": 2})
        file.put({"format": 1, "n": 3}, final=True)
        file.put({"format": 1, "n": 4})
        assert json.loads(file.path.read_bytes())["n"] == 3
        assert file.writes == 2


    def test_with_no_gap_nothing_is_written_after_the_last_state_either(self, tmp_path: Path) -> None:
        file = LiveFile(tmp_path / "pipeline.x.1.json", gap=0.0)
        file.put({"format": 1, "n": 1}, final=True)
        file.put({"format": 1, "n": 2})
        assert json.loads(file.path.read_bytes())["n"] == 1
        assert file.writes == 1


class TestAWriteThatFails:
    def test_a_replace_refused_for_a_moment_is_tried_again(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        original, refused = os.replace, []

        def busy(source: Any, target: Any) -> None:
            if LIVE_FOLDER in str(target) and len(refused) < 2:
                refused.append(target)
                raise PermissionError(13, "The process cannot access the file because it is being used")
            original(source, target)

        monkeypatch.setattr(os, "replace", busy)
        file = LiveFile(tmp_path / LIVE_FOLDER / "pipeline.x.1.json", gap=0.0)
        file.put({"format": 1, "state": "running"}, final=True)
        assert len(refused) == 2
        assert json.loads(file.path.read_bytes())["state"] == "running"
        assert [path.name for path in file.path.parent.iterdir()] == [file.path.name]

    def test_a_write_that_keeps_failing_never_fails_the_run_and_is_logged_once(
        self, chain_project: Any, no_gap: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        original = os.replace

        def never(source: Any, target: Any) -> None:
            if LIVE_FOLDER in str(target):
                raise PermissionError(13, "denied")
            original(source, target)

        monkeypatch.setattr(os, "replace", never)
        project = orders(chain_project)
        with caplog.at_level(logging.WARNING, logger=live.__name__):
            record = real(project)
        assert record.outcome == "finished"
        assert len([one for one in caplog.records if one.name == live.__name__]) == 1
        assert live_files(project) == []  # no temporary file left behind


# ---------------------------------------------------------------------------
# A run started elsewhere, seen by the viewer
# ---------------------------------------------------------------------------


    def test_a_live_progress_that_breaks_never_stops_the_run_or_its_other_sink(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original = live.LiveFile.put
        calls: list[int] = []

        def broken(self: Any, data: Any, *, final: bool = False) -> None:
            calls.append(1)
            if len(calls) == 1:
                original(self, data, final=final)  # the run's first state, written as it starts
                return
            raise RuntimeError("the live progress broke")

        monkeypatch.setattr(live.LiveFile, "put", broken)
        project = orders(chain_project)
        heard: list[str] = []
        record = real(project, sink=lambda event: heard.append(event.step_id))
        assert record.outcome == "finished"
        assert heard == ["read", "keep", "check", "write"]
        assert len(calls) == 6  # the start, each of four steps, and the end: each one broke after the first
        assert (chain_project.root / "out" / "orders.csv").is_file()

    def test_a_run_that_breaks_while_saving_is_never_left_running(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("the save broke")

        monkeypatch.setattr(runs_module, "_save_trace", broken)
        project = orders(chain_project)
        with pytest.raises(RuntimeError, match="the save broke"):
            real(project)
        found = read_live(project.runs_folder, "pipeline", "orders")
        assert found is not None and found["state"] == "failed" and found["running_step"] is None


class TestWhichRunIsRead:
    """Reading a live file: the run still going comes first, an ended run is kept an hour, a file of
    another shape is skipped, and a chain's pipeline shows its own run, never a later one."""

    @staticmethod
    def file(runs: Path, live_id: str, **fields: Any) -> Path:
        path = runs / LIVE_FOLDER / f"pipeline.orders.{live_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "format": 1, "what": "pipeline", "pipeline": "orders", "kind": "real", "id": live_id,
            "pid": os.getpid(), "host": live._host(), "state": "running", "started": None, "ended": None,
            "updated": None, "order": ["read"], "running_step": "read", "steps": [], "failed_step": None,
            "saved_to": None,
        }
        data.update(fields)
        path.write_bytes(json.dumps(data).encode("utf8"))
        return path

    def test_the_run_still_going_comes_before_a_later_one_that_ended(self, tmp_path: Path) -> None:
        now = datetime.now().astimezone()
        self.file(tmp_path, "a", started=(now - timedelta(minutes=5)).isoformat())
        self.file(
            tmp_path, "b", state="finished", started=(now - timedelta(minutes=1)).isoformat(), ended=now.isoformat()
        )
        found = read_live(tmp_path, "pipeline", "orders")
        assert found is not None and found["id"] == "a"

    def test_with_none_going_the_latest_that_ended_is_read(self, tmp_path: Path) -> None:
        now = datetime.now().astimezone()
        self.file(tmp_path, "a", state="failed", started=(now - timedelta(minutes=5)).isoformat(), ended=now.isoformat())
        self.file(
            tmp_path, "b", state="finished", started=(now - timedelta(minutes=1)).isoformat(), ended=now.isoformat()
        )
        found = read_live(tmp_path, "pipeline", "orders")
        assert found is not None and found["id"] == "b"

    def test_a_run_that_ended_over_an_hour_ago_is_gone_and_its_file_removed(self, tmp_path: Path) -> None:
        long_ago = (datetime.now().astimezone() - timedelta(hours=2)).isoformat()
        path = self.file(tmp_path, "a", state="finished", started=long_ago, ended=long_ago)
        assert read_live(tmp_path, "pipeline", "orders") is None
        assert not path.exists()

    def test_a_run_that_ended_a_minute_ago_is_still_read(self, tmp_path: Path) -> None:
        moment = (datetime.now().astimezone() - timedelta(minutes=1)).isoformat()
        path = self.file(tmp_path, "a", state="finished", started=moment, ended=moment)
        found = read_live(tmp_path, "pipeline", "orders")
        assert found is not None and found["state"] == "finished"
        assert path.exists()

    def test_a_file_of_another_shape_is_skipped(self, tmp_path: Path) -> None:
        self.file(tmp_path, "a", format=2, started=datetime.now().astimezone().isoformat())
        assert read_live(tmp_path, "pipeline", "orders") is None

    def test_a_new_run_leaves_the_file_of_a_run_still_going(self, tmp_path: Path) -> None:
        first = live.PipelineLive(tmp_path, "orders", "real", ["read"], live_id="first")
        live.PipelineLive(tmp_path, "orders", "preview", ["read"], live_id="second")
        assert first.file.path.exists()

    def test_a_chains_pipeline_shows_its_own_run_not_a_later_one(self, tmp_path: Path) -> None:
        live.PipelineLive(tmp_path, "orders", "real", ["read"], chain="month", live_id="mine")
        time.sleep(0.01)
        live.PipelineLive(tmp_path, "orders", "preview", ["read"], live_id="later")
        chain = live.ChainLive(tmp_path, "month", "Month", ("orders",), ("orders",), 1, gap=0.0)
        chain.started("orders", "mine")
        found = read_live(tmp_path, "chain", "month")
        assert found is not None
        [member] = found["members"]
        assert member["progress"] is not None and member["progress"]["id"] == "mine"
        assert read_live(tmp_path, "pipeline", "orders")["id"] == "later"  # the mirror: alone, the latest


class TestARunStartedElsewhere:
    def test_a_run_from_the_command_shows_on_the_page_and_its_end_is_told(
        self, chain_project: Any, no_gap: None, served: Callable[[Any], ViewerServer], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = orders(chain_project)
        server = served(project)
        reached, go = threading.Event(), threading.Event()

        def held(event: Any) -> None:
            if event.step_id == "keep":
                reached.set()
                go.wait(WAIT_SECONDS)

        monkeypatch.setattr(cli, "_print_event", held)
        monkeypatch.chdir(project.root)
        codes: list[int] = []
        command = threading.Thread(target=lambda: codes.append(cli.main(["run", "orders", "--write", "--yes"])))
        command.start()
        try:
            assert reached.wait(WAIT_SECONDS)
            now = progress(server)
            assert now["state"] == "running" and now["kind"] == "real"
            assert now["live"]["running_step"] == "check" and now["live"]["at"] == 3 and now["live"]["total"] == 4
            shown = page(server)
            assert shown.progress is not None and shown.progress["data-running"] == "1"
            assert shown.box is not None and shown.box["data-state"] == "running"
            assert "step 3 of 4: check" in shown.line
            assert [(item["step"], item["class"], item["text"]) for item in shown.items] == [
                ("read", "live-finished", "read: 2 out"),
                ("keep", "live-finished", "keep: 2 in, out true 1, false 1"),
                ("check", "live-running", "check (running)"),
            ]
        finally:
            go.set()
            command.join(WAIT_SECONDS)
        assert codes == [0]
        ended = progress(server)
        assert ended["state"] == "finished" and ended["live"]["open"] == "/orders/good/"

    def test_a_failed_run_from_the_command_is_marked_where_it_stopped(
        self, chain_project: Any, served: Callable[[Any], ViewerServer], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = orders(chain_project, fail=True)
        server = served(project)
        monkeypatch.chdir(project.root)
        assert cli.main(["run", "orders", "--write", "--yes"]) != 0
        ended = progress(server)
        assert ended["state"] == "failed" and ended["failed_step"] == "check"
        shown = page(server)
        assert shown.box is not None
        assert shown.box["data-state"] == "failed" and shown.box["data-failed-step"] == "check"
        assert [(item["step"], item["class"]) for item in shown.items] == [
            ("read", "live-finished"), ("keep", "live-finished"), ("check", "live-failed"),
        ]
        assert shown.progress is not None and shown.progress["data-running"] == "0"

    def test_a_run_whose_process_was_killed_shows_as_stopped(
        self, chain_project: Any, served: Callable[[Any], ViewerServer], tmp_path: Path
    ) -> None:
        project = orders(chain_project)
        script = tmp_path / "live_run.py"
        script.write_bytes(
            b"import sys, time\n"
            b"from pathlib import Path\n"
            b"from dantron_etl.viewer import live\n"
            b"from dantron_etl.viewer.project import load_project\n"
            b"from dantron_etl.viewer.runs import execute\n"
            b"live.MIN_GAP = 0.0\n"
            b"project = load_project(Path(sys.argv[1]))\n"
            b"def held(event):\n"
            b"    if event.step_id == 'keep':\n"
            b"        while True:\n"
            b"            time.sleep(0.05)\n"
            b"execute(project, project.pipelines['orders'], 'preview', sink=held)\n"
        )
        environment = {**os.environ, "PYTHONPATH": str(Path(dantron_etl.__file__).parents[1])}
        other = subprocess.Popen([sys.executable, str(script), str(project.root)], env=environment)
        try:
            def reached_keep() -> bool:
                found = read_live(project.runs_folder, "pipeline", "orders")
                return found is not None and found.get("running_step") == "check"

            wait_for(reached_keep, "the other process reaching step check")
            server = served(project)
            going = progress(server)
            assert going["state"] == "running" and going["live"]["running_step"] == "check"
            assert going["live"]["state"] == "running"
        finally:
            other.kill()
            other.wait(WAIT_SECONDS)
        stopped = progress(server)
        assert stopped["state"] == "stopped"
        assert stopped["live"]["state"] == "stopped" and "stopped without finishing" in stopped["live"]["line"]
        [kept] = live_files(project)
        assert json.loads(kept.read_bytes())["state"] == "stopped"
        shown = page(server)
        assert shown.progress is not None and shown.progress["data-running"] == "0"
        assert shown.box is not None and shown.box["data-state"] == "stopped"
