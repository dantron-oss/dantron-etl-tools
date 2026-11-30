"""Project actions in the viewer: action_web.py and its routes in server.py.

Every test starts a real server on a free port over a small project whose action is a real Python
script. The script appends a line to a ledger file on a real run, prints its plan on a preview, and
can be told to fail, or to wait while a file is there. The assertions compare what the server says with the ledger on disk
and the saved records, not with wording.
"""

from __future__ import annotations

import html
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.server import ViewerServer, start_server

WAIT_SECONDS = 60.0
DONE = {"finished", "failed", "refused"}
SECRET = "postgresql://reader:pa55-word-never-shown@db.internal:5432/finance"

SCRIPT = """
import argparse, os, pathlib, sys, time
parser = argparse.ArgumentParser()
parser.add_argument("--dry-run", action="store_true")
parser.add_argument("--period")
parser.add_argument("--catch-up")
parser.add_argument("--fail", action="store_true")
parser.add_argument("--wait")
args = parser.parse_args()
print("period:", args.period)
print("catch up:", args.catch_up)
print("database address given:", "yes" if os.environ.get("TEST_ACTION_DB_URL") else "no")
if args.wait:
    deadline = time.time() + 60
    while pathlib.Path(args.wait).exists() and time.time() < deadline:
        time.sleep(0.02)
    print("carrying on after the wait")
if args.fail:
    print("Refused: this is not the production database.", file=sys.stderr)
    sys.exit(3)
if args.dry_run:
    print("would add 1 line to out/ledger.txt")
    sys.exit(0)
out = pathlib.Path("out")
out.mkdir(exist_ok=True)
with open(out / "ledger.txt", "a") as ledger:
    ledger.write(f"{args.period}\\n")
print("ledger: +1 new entries")
"""

PIPELINE = (
    "name: Load\nsteps:\n  - id: read\n    tool: read_csv\n    config: {path: data/in.csv}\n"
    "  - id: save\n    tool: write_csv\n    config: {path: out/copy.csv, overwrite: true}\n"
    "    inputs: {rows: read.rows}\n"
)

SETTINGS: dict[str, Any] = {
    "actions": {
        "close": {
            "title": "Weekly close",
            "chain": "weekly",
            "command": ["python", "scripts/job.py"],
            "inputs": [
                {"name": "period", "flag": "--period", "type": "date", "default": "2026-11-30"},
                {"name": "catch_up", "flag": "--catch-up", "type": "text", "optional": True, "help": "Banks, as A;B"},
                {"name": "fail", "flag": "--fail", "type": "switch"},
                {"name": "wait", "flag": "--wait", "type": "text", "optional": True},
            ],
            "preview": ["--dry-run"],
        },
        "quick": {"command": ["python", "scripts/job.py", "--period", "2026-01-01"]},
        "missing": {"command": ["no-such-command-here"]},
        "broken": {"command": "python scripts/job.py"},
    }
}

PERIOD = {"period": "2026-11-30", "catch_up": "", "fail": False, "wait": ""}


@pytest.fixture(autouse=True)
def _no_root_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ETL_PROJECT_ROOT", raising=False)


def make_project(root: Path) -> Path:
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "job.py").write_text(SCRIPT, encoding="utf8")
    (root / "pipelines").mkdir()
    (root / "pipelines" / "load.yaml").write_text(PIPELINE, encoding="utf8")
    (root / "data").mkdir()
    (root / "data" / "in.csv").write_text("a\n1\n", encoding="utf8")
    (root / "chains").mkdir()
    (root / "chains" / "weekly.yaml").write_text("title: Weekly\npipelines:\n  - name: load\n", encoding="utf8")
    (root / "etl-project.yaml").write_text(yaml.safe_dump(SETTINGS, sort_keys=False), encoding="utf8")
    return root


@dataclass
class Served:
    root: Path
    server: ViewerServer

    @property
    def ledger(self) -> list[str]:
        path = self.root / "out" / "ledger.txt"
        return path.read_text(encoding="utf8").splitlines() if path.exists() else []


@pytest.fixture
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Served]:
    monkeypatch.setenv("TEST_ACTION_DB_URL", SECRET)
    root = make_project(tmp_path / "project")
    server = start_server(load_project(root), port=0)
    try:
        yield Served(root, server)
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# Talking to the server
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Answer:
    status: int
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.body)


def call(server: ViewerServer, method: str, target: str, body: Any = None, *, token: bool = True) -> Answer:
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
    headers = {"X-Run-Token": server.token} if token else {}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf8")
        headers["Content-Type"] = "application/json"
    try:
        connection.request(method, target, body=data, headers=headers)
        answer = connection.getresponse()
        return Answer(answer.status, answer.read())
    finally:
        connection.close()


def start(served: Served, kind: str, inputs: dict[str, Any] | None = None, **extra: Any) -> Answer:
    payload = {"action": "close", "kind": kind, "inputs": PERIOD if inputs is None else inputs, **extra}
    return call(served.server, "POST", "/api/action", payload)


def progress(served: Served, name: str = "close", since: int = 0) -> dict[str, Any]:
    answer = call(served.server, "GET", f"/actions/{name}/api/progress?since={since}")
    assert answer.status == 200, answer.text
    return answer.json()


def wait_done(served: Served, name: str = "close") -> dict[str, Any]:
    deadline = time.monotonic() + WAIT_SECONDS
    seen: dict[str, Any] = {}
    while time.monotonic() < deadline:
        seen = progress(served, name)
        if seen["state"] in DONE and not seen["saved"]:
            return seen
        time.sleep(0.03)
    raise AssertionError(f"action {name!r} did not end; last progress: {seen}")


def previewed(served: Served, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
    answer = start(served, "preview", inputs)
    assert answer.status == 202, answer.text
    done = wait_done(served)
    assert done["state"] == "finished", done
    return done


def run_for_real(served: Served, inputs: dict[str, Any] | None = None, **extra: Any) -> Answer:
    approved = progress(served)["approved"]
    payload = {"confirm": "close", "preview": approved["id"] if approved else None, **extra}
    return start(served, "real", inputs, **payload)


class _Elements(HTMLParser):
    """Every element's tag and attributes, in order."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.found.append((tag, dict(attrs)))


def elements(page: str) -> list[tuple[str, dict[str, str | None]]]:
    parser = _Elements()
    parser.feed(page)
    return parser.found


def page_data(page: str) -> dict[str, Any]:
    found = re.search(r'<script type="application/json" id="page-data">(.*?)</script>', page, re.S)
    assert found is not None
    return json.loads(found.group(1))


# ---------------------------------------------------------------------------
# The pages
# ---------------------------------------------------------------------------


class TestPages:
    def test_the_home_page_links_every_action_the_settings_declare(self, served: Served) -> None:
        page = call(served.server, "GET", "/").text
        links = {attrs.get("href") for tag, attrs in elements(page) if tag == "a"}
        assert {f"/actions/{name}/" for name in SETTINGS["actions"]} <= links

    def test_an_actions_page_has_one_field_per_input_named_as_declared(self, served: Served) -> None:
        page = call(served.server, "GET", "/actions/close/").text
        fields = [attrs["data-input"] for _, attrs in elements(page) if "data-input" in attrs]
        assert fields == [entry["name"] for entry in SETTINGS["actions"]["close"]["inputs"]]
        kinds = {attrs["data-input"]: attrs.get("type") for _, attrs in elements(page) if "data-input" in attrs}
        assert kinds == {"period": "date", "catch_up": "text", "fail": "checkbox", "wait": "text"}
        period = next(attrs for _, attrs in elements(page) if attrs.get("data-input") == "period")
        assert period.get("value") == "2026-11-30"

    def test_preview_is_offered_only_to_an_action_that_has_one(self, served: Served) -> None:
        def acts(name: str) -> list[str | None]:
            page = call(served.server, "GET", f"/actions/{name}/").text
            return [attrs.get("data-act") for _, attrs in elements(page) if "data-act" in attrs]

        assert acts("close") == ["preview", "real"]
        assert acts("quick") == ["real"]

    def test_an_action_with_a_problem_says_it_and_cannot_run(self, served: Served) -> None:
        page = call(served.server, "GET", "/actions/broken/").text
        assert page_data(page)["runs"] is False
        assert "&#x27;command&#x27;" in page or "'command'" in html.unescape(page)
        answer = call(served.server, "POST", "/api/action", {"action": "broken", "kind": "real", "confirm": "broken"})
        assert answer.status == 409

    def test_an_action_the_project_does_not_have_is_not_found(self, served: Served) -> None:
        assert call(served.server, "GET", "/actions/nothing/").status == 404
        assert call(served.server, "GET", "/actions/close").status == 301

    def test_an_action_naming_its_chain_links_to_the_chains_page(self, served: Served) -> None:
        page = call(served.server, "GET", "/actions/close/").text
        assert "/weekly/" in {attrs.get("href") for tag, attrs in elements(page) if tag == "a"}


# ---------------------------------------------------------------------------
# Preview, then a real run
# ---------------------------------------------------------------------------


class TestPreviewThenRun:
    def test_a_preview_shows_what_the_script_printed_and_writes_nothing(self, served: Served) -> None:
        done = previewed(served)
        assert "period: 2026-11-30" in done["lines"]
        assert "would add 1 line to out/ledger.txt" in done["lines"]
        assert done["exit_code"] == 0
        assert served.ledger == []

    def test_a_real_run_before_any_preview_is_refused_and_writes_nothing(self, served: Served) -> None:
        answer = run_for_real(served)
        assert answer.status == 409
        time.sleep(0.2)
        assert served.ledger == []

    def test_a_real_run_after_a_preview_with_the_same_inputs_writes_once(self, served: Served) -> None:
        previewed(served)
        assert run_for_real(served).status == 202
        done = wait_done(served)
        assert done["state"] == "finished" and done["kind"] == "real"
        assert "ledger: +1 new entries" in done["lines"]
        assert served.ledger == ["2026-11-30"]

    def test_a_real_run_with_other_inputs_than_the_preview_is_refused(self, served: Served) -> None:
        previewed(served)
        answer = run_for_real(served, {**PERIOD, "period": "2026-12-07"})
        assert answer.status == 409
        assert served.ledger == []

    def test_a_preview_is_used_up_by_one_real_run(self, served: Served) -> None:
        previewed(served)
        approved = progress(served)["approved"]
        assert run_for_real(served).status == 202
        wait_done(served)
        again = start(served, "real", confirm="close", preview=approved["id"])
        assert again.status == 409
        assert served.ledger == ["2026-11-30"]

    def test_a_preview_that_fails_lets_no_real_run_start(self, served: Served) -> None:
        start(served, "preview", {**PERIOD, "fail": True})
        assert wait_done(served)["state"] == "failed"
        assert progress(served)["approved"] is None
        assert run_for_real(served, {**PERIOD, "fail": True}).status == 409

    @pytest.mark.parametrize("typed", ["", "Close", "close "])
    def test_a_real_run_needs_the_actions_name_typed_exactly(self, served: Served, typed: str) -> None:
        previewed(served)
        approved = progress(served)["approved"]
        answer = start(served, "real", confirm=typed, preview=approved["id"])
        assert answer.status == 400
        assert served.ledger == []

    def test_an_action_without_a_preview_runs_on_the_typed_name_alone(self, served: Served) -> None:
        answer = call(served.server, "POST", "/api/action", {"action": "quick", "kind": "real", "confirm": "quick"})
        assert answer.status == 202
        assert wait_done(served, "quick")["state"] == "finished"
        assert served.ledger == ["2026-01-01"]

    def test_a_failing_run_shows_the_scripts_refusal_and_its_exit_code(self, served: Served) -> None:
        answer = call(
            served.server, "POST", "/api/action", {"action": "close", "kind": "preview", "inputs": {**PERIOD, "fail": True}}
        )
        assert answer.status == 202
        done = wait_done(served)
        assert (done["state"], done["exit_code"]) == ("failed", 3)
        assert "Refused: this is not the production database." in done["lines"]
        assert served.ledger == []

    def test_a_command_that_is_not_there_is_refused(self, served: Served) -> None:
        answer = call(served.server, "POST", "/api/action", {"action": "missing", "kind": "real", "confirm": "missing"})
        assert answer.status == 202
        assert wait_done(served, "missing")["state"] == "refused"

    @pytest.mark.parametrize(
        "inputs",
        [{**PERIOD, "catch_up": "--fail"}, {**PERIOD, "period": "next week"}, {**PERIOD, "force": "yes"}, {"catch_up": ""}],
    )
    def test_an_input_that_does_not_fit_is_refused_before_anything_runs(self, served: Served, inputs: dict[str, Any]) -> None:
        answer = start(served, "preview", inputs)
        assert answer.status == 400
        assert progress(served)["state"] == "idle"

    def test_the_last_run_shows_again_after_the_page_is_reloaded(self, served: Served) -> None:
        previewed(served)
        restarted = start_server(load_project(served.root), port=0)
        try:
            again = call(restarted, "GET", "/actions/close/api/progress?since=0").json()
        finally:
            restarted.shutdown()
        assert again["saved"] is True and again["kind"] == "preview" and again["state"] == "finished"
        assert "period: 2026-11-30" in again["lines"]
        # A preview from before the viewer started is not one this viewer showed, so it opens no real run.
        assert again["approved"] is None

    def test_progress_since_gives_only_the_lines_not_yet_shown(self, served: Served) -> None:
        done = previewed(served)
        later = progress(served, since=2)
        assert later["first"] == 2
        assert later["lines"] == done["lines"][2:]
        assert later["next"] == len(done["lines"])
        assert progress(served, since=done["next"])["lines"] == []


# ---------------------------------------------------------------------------
# One run at a time, and what a run holds
# ---------------------------------------------------------------------------


class TestOneAtATime:
    def test_a_second_run_is_refused_while_one_goes_and_allowed_after(self, served: Served, tmp_path: Path) -> None:
        hold = tmp_path / "hold"
        hold.write_text("", encoding="utf8")
        assert start(served, "preview", {**PERIOD, "wait": str(hold)}).status == 202
        again = start(served, "preview")
        assert again.status == 409
        assert again.json()["error"] == "action 'close' is already running. Wait for it to end."
        hold.unlink()
        assert wait_done(served)["state"] == "finished"
        assert start(served, "preview").status == 202
        wait_done(served)

    def test_a_real_run_holds_the_pipelines_of_its_chain_and_lets_go_after(self, served: Served, tmp_path: Path) -> None:
        hold = tmp_path / "hold"
        inputs = {**PERIOD, "wait": str(hold)}
        previewed(served, inputs)
        hold.write_text("", encoding="utf8")
        assert run_for_real(served, inputs).status == 202
        alone = call(served.server, "POST", "/api/run", {"pipeline": "load", "kind": "preview"})
        assert alone.status == 409
        assert "action 'close'" in alone.json()["error"]
        hold.unlink()
        assert wait_done(served)["state"] == "finished"
        assert call(served.server, "POST", "/api/run", {"pipeline": "load", "kind": "preview"}).status == 202

    def test_a_preview_holds_only_the_action_not_its_chain(self, served: Served, tmp_path: Path) -> None:
        hold = tmp_path / "hold"
        hold.write_text("", encoding="utf8")
        assert start(served, "preview", {**PERIOD, "wait": str(hold)}).status == 202
        assert call(served.server, "POST", "/api/run", {"pipeline": "load", "kind": "preview"}).status == 202
        hold.unlink()
        wait_done(served)


# ---------------------------------------------------------------------------
# The token, and nothing of the environment shown
# ---------------------------------------------------------------------------


class TestSafety:
    def test_output_needs_the_run_token(self, served: Served) -> None:
        assert call(served.server, "GET", "/actions/close/api/progress", token=False).status == 403

    def test_starting_needs_the_run_token(self, served: Served) -> None:
        answer = call(served.server, "POST", "/api/action", {"action": "close", "kind": "preview", "inputs": PERIOD}, token=False)
        assert answer.status == 403
        assert progress(served)["state"] == "idle"

    def test_the_script_gets_the_environment_and_the_page_and_records_never_show_it(self, served: Served) -> None:
        previewed(served)
        assert run_for_real(served).status == 202
        done = wait_done(served)
        assert "database address given: yes" in done["lines"]
        shown = [
            call(served.server, "GET", "/").text,
            call(served.server, "GET", "/actions/close/").text,
            json.dumps(progress(served)),
        ]
        saved = [path.read_text(encoding="utf8") for path in (served.root / "output_files").rglob("*") if path.is_file()]
        for text in shown + saved:
            assert SECRET not in text
            assert "pa55-word" not in text


# ---------------------------------------------------------------------------
# Stopping the viewer while a script runs
# ---------------------------------------------------------------------------

VIEWER = """
import sys, time
from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.server import start_server
server = start_server(load_project(sys.argv[1]), port=0)
print(server.port, server.token, flush=True)
time.sleep(600)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="ctrl-c reaches a process group only on POSIX")
def test_stopping_the_viewer_with_ctrl_c_does_not_cut_off_a_run_halfway(tmp_path: Path) -> None:
    """ctrl-c in a terminal goes to every process in its group. The script must not be one of them, and
    must still have somewhere to print once the viewer is gone."""
    root = make_project(tmp_path / "project")
    hold = tmp_path / "hold"
    viewer = subprocess.Popen(
        [sys.executable, "-c", VIEWER, str(root)], stdout=subprocess.PIPE, text=True, start_new_session=True
    )
    try:
        assert viewer.stdout is not None
        port, token = viewer.stdout.readline().split()

        def ask(method: str, target: str, body: Any = None) -> Answer:
            connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=30)
            headers = {"X-Run-Token": token, "Content-Type": "application/json"}
            try:
                connection.request(method, target, body=None if body is None else json.dumps(body), headers=headers)
                answer = connection.getresponse()
                return Answer(answer.status, answer.read())
            finally:
                connection.close()

        inputs = {**PERIOD, "wait": str(hold)}
        assert ask("POST", "/api/action", {"action": "close", "kind": "preview", "inputs": inputs}).status == 202
        deadline = time.monotonic() + WAIT_SECONDS
        while ask("GET", "/actions/close/api/progress").json()["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.03)
        approved = ask("GET", "/actions/close/api/progress").json()["approved"]
        hold.write_text("", encoding="utf8")
        payload = {"action": "close", "kind": "real", "inputs": inputs, "confirm": "close", "preview": approved["id"]}
        assert ask("POST", "/api/action", payload).status == 202
        while "period: 2026-11-30" not in ask("GET", "/actions/close/api/progress").json()["lines"]:
            assert time.monotonic() < deadline
            time.sleep(0.03)
        os.killpg(viewer.pid, signal.SIGINT)
        viewer.wait(timeout=30)
    finally:
        if viewer.poll() is None:
            viewer.kill()
    hold.unlink()
    ledger = root / "out" / "ledger.txt"
    deadline = time.monotonic() + WAIT_SECONDS
    while not ledger.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ledger.read_text(encoding="utf8").splitlines() == ["2026-11-30"]


@pytest.mark.skipif(sys.platform == "win32", reason="ctrl-c reaches a process group only on POSIX")
def test_a_viewer_started_while_an_earlier_ones_run_still_goes_refuses_a_second_run_and_keeps_its_record(
    tmp_path: Path,
) -> None:
    """The run that matters is the one a stopped viewer left going: a new viewer must not start another
    on top of it, and must keep what it printed once it ends."""
    root = make_project(tmp_path / "project")
    hold = tmp_path / "hold"
    inputs = {**PERIOD, "wait": str(hold)}
    viewer = subprocess.Popen(
        [sys.executable, "-c", VIEWER, str(root)], stdout=subprocess.PIPE, text=True, start_new_session=True
    )
    try:
        assert viewer.stdout is not None
        port, token = viewer.stdout.readline().split()
        first = Served(root, _Remote(int(port), token))  # type: ignore[arg-type]
        previewed(first, inputs)
        hold.write_text("", encoding="utf8")
        assert run_for_real(first, inputs).status == 202
        deadline = time.monotonic() + WAIT_SECONDS
        while "period: 2026-11-30" not in progress(first)["lines"]:
            assert time.monotonic() < deadline
            time.sleep(0.03)
        os.killpg(viewer.pid, signal.SIGINT)
        viewer.wait(timeout=30)
    finally:
        if viewer.poll() is None:
            viewer.kill()

    second = start_server(load_project(root), port=0)
    try:
        now = Served(root, second)
        seen = progress(now)
        assert (seen["state"], seen["kind"], seen["saved"]) == ("running", "real", False)
        assert "period: 2026-11-30" in seen["lines"]
        assert start(now, "preview").status == 409
        alone = call(second, "POST", "/api/run", {"pipeline": "load", "kind": "preview"})
        assert alone.status == 409 and "earlier viewer" in alone.json()["error"]
        hold.unlink()
        deadline = time.monotonic() + WAIT_SECONDS
        while progress(now)["state"] == "running":
            assert time.monotonic() < deadline
            time.sleep(0.05)
        ended = progress(now)
        assert (ended["state"], ended["kind"], ended["saved"], ended["exit_code"]) == ("unknown", "real", True, None)
        assert "ledger: +1 new entries" in ended["lines"]
        assert now.ledger == ["2026-11-30"]
        assert not list((root / "output_files" / "runs" / "close.action").glob("running.json"))
        assert not list((root / "output_files" / "runs" / "close.action").glob(".*.log"))
        assert start(now, "preview").status == 202
        wait_done(now)
    finally:
        second.shutdown()


@dataclass(frozen=True)
class _Remote:
    """A viewer running in another process, addressed like a ViewerServer."""

    port: int
    token: str
