"""Running a chain from its page in the viewer: the form, Check, Real run, progress and the busy rules.

Every test sends real HTTP requests to a real server on a port the system picks. The pipelines of a
chain run in threads here (the default pool is swapped for a thread pool), except in one test that
runs them the default way, each in a process of its own. A "gate" holds every pipeline back until
the test opens it, so a run can be seen in progress without guessing at timings.

Assertions compare the server's answers with what is on disk: the chain's saved runs, the files
written or not written, and the plan load_chain works out. The page is parsed, not searched.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote

from pathlib import Path

import pytest
import yaml

from dantron_etl.chains import chain_runs, load_chain
from dantron_etl.chains import running as chain_running
from dantron_etl.viewer import server as server_module
from dantron_etl.viewer.server import ViewerServer, start_server

WAIT_SECONDS = 60.0
ACTION_SETTINGS = (
    "actions:\n"
    "  close:\n"
    "    title: Close the month\n"
    "    chain: month_end\n"
    "    command: [python, scripts/close.py]\n"
)


# ---------------------------------------------------------------------------
# Pools the chain's pipelines run in
# ---------------------------------------------------------------------------


class Gate:
    """A thread pool whose jobs wait until the test opens the gate."""

    def __init__(self) -> None:
        self.opened = threading.Event()

    def open(self) -> None:
        self.opened.set()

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
def threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run each pipeline of a chain in a thread, not a process: the same runner, quicker."""
    monkeypatch.setattr(chain_running, "_process_pool", lambda size: ThreadPoolExecutor(size))


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> Gate:
    """Hold every pipeline of a chain back until ``gate.open()``. Opened at the end in any case."""
    found = Gate()
    monkeypatch.setattr(chain_running, "_process_pool", found.pool)
    yield found  # type: ignore[misc]
    found.open()


@pytest.fixture
def served(chain_project: Any) -> Iterator[Callable[[], ViewerServer]]:
    """``served()`` starts a viewer on the chain project; it is stopped when the test ends."""
    started: list[ViewerServer] = []

    def start() -> ViewerServer:
        server = start_server(chain_project.project(), port=0)
        started.append(server)
        return server

    yield start
    for server in started:
        server.shutdown()


# ---------------------------------------------------------------------------
# Talking to the server
# ---------------------------------------------------------------------------


class Answer:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body

    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def text(self) -> str:
        return self.body.decode("utf8", errors="replace")


def call(server: ViewerServer, method: str, target: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> Answer:
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
    try:
        connection.request(method, target, body=body, headers=headers or {})
        answer = connection.getresponse()
        return Answer(answer.status, answer.read())
    finally:
        connection.close()


def token(server: ViewerServer) -> dict[str, str]:
    return {"X-Run-Token": server.token}


def plan(server: ViewerServer, chain: str = "month_end", **values: str) -> Answer:
    query = "&".join(f"set.{quote(key)}={quote(value)}" for key, value in values.items())
    return call(server, "GET", f"/{chain}/api/plan?{query}", headers=token(server))


def post(server: ViewerServer, payload: dict[str, Any], path: str = "/api/run-chain", **headers: str) -> Answer:
    sent = {"Content-Type": "application/json", **token(server), **headers}
    return call(server, "POST", path, body=json.dumps(payload).encode("utf8"), headers=sent)


def run_request(server: ViewerServer, chain: str = "month_end", **values: str) -> dict[str, Any]:
    """The request the page sends after showing the plan for ``values`` and the name being typed."""
    shown = plan(server, chain, **values).json()
    today = shown["today"]["date"] if shown["today"] else None
    return {"chain": chain, "parameters": values, "confirm": chain, "digest": shown["digest"], "today": today}


def progress(server: ViewerServer, chain: str = "month_end", since: int = 0) -> dict[str, Any]:
    answer = call(server, "GET", f"/{chain}/api/progress?since={since}", headers=token(server))
    assert answer.status == 200, answer.text
    return answer.json()


def wait_ended(server: ViewerServer, chain: str = "month_end") -> dict[str, Any]:
    deadline = time.monotonic() + WAIT_SECONDS
    seen: dict[str, Any] = {}
    while time.monotonic() < deadline:
        seen = progress(server, chain)
        if seen["state"] not in ("running", "idle"):
            return seen
        time.sleep(0.05)
    raise AssertionError(f"chain {chain!r} did not end within {WAIT_SECONDS}s; last progress: {seen}")


def nothing_ran(chain_project: Any, chain: str = "month_end") -> None:
    """No chain run saved, no pipeline run saved, no file written by a pipeline of the chain."""
    project = chain_project.project()
    assert chain_runs(project, chain) == ()
    assert not project.runs_folder.exists() or not any(project.runs_folder.iterdir())
    for folder in ("stage", "clean", "reports", "out"):
        assert not list((chain_project.root / folder).glob("*.csv"))


def break_pipeline(chain_project: Any, name: str, reads: str, writes: str) -> None:
    """Make ``name`` fail at its second step, after reading, before writing."""
    steps = [
        {"id": "read", "tool": "read_csv", "config": {"path": reads}},
        {"id": "pick", "tool": "select_columns", "config": {"columns": ["no_such_column"]}, "inputs": {"rows": "read.rows"}},
        {"id": "write", "tool": "write_csv", "config": {"path": writes, "overwrite": True}, "inputs": {"rows": "pick.rows"}},
    ]
    chain_project.pipeline(name, yaml.safe_dump({"name": name, "steps": steps}, sort_keys=False))


def limits(chain_project: Any) -> None:
    """A chain with a whole-number parameter, ``min_amount``, used in a filter."""
    chain_project.source("inbox/orders.csv", rows=4)
    chain_project.copy("load_orders", ["inbox/orders.csv"], "stage/orders.csv")
    pick = [
        {"id": "read", "tool": "read_csv", "config": {"path": "stage/orders.csv"}},
        {"id": "keep", "tool": "filter", "config": {"predicate": "[amount] > ${rules.min_amount}"}, "inputs": {"rows": "read.rows"}},
        {"id": "write", "tool": "write_csv", "config": {"path": "out/picked.csv", "overwrite": True}, "inputs": {"rows": "keep.true"}},
    ]
    (chain_project.root / "out").mkdir(exist_ok=True)
    chain_project.pipeline("pick_orders", yaml.safe_dump({"name": "pick_orders", "steps": pick}, sort_keys=False))
    chain_project.chain(
        "limits",
        "parameters:\n  min_amount: 0\npipelines:\n  - load_orders\n  - {name: pick_orders, after: [load_orders]}\n",
    )


# ---------------------------------------------------------------------------
# Reading the page
# ---------------------------------------------------------------------------


class Page(HTMLParser):
    """The run section of a chain page: its inputs, its buttons, its links and its code."""

    def __init__(self) -> None:
        super().__init__()
        self.section: dict[str, str] | None = None
        self.inputs: dict[str, dict[str, str | None]] = {}
        self.buttons: dict[str, dict[str, str | None]] = {}
        self.links: list[str] = []
        self.by_action: list[str] = []
        self.code: list[str] = []
        self._in_code = False
        self._in_by_action = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        classes = (found.get("class") or "").split()
        if tag == "section" and "chainrun" in classes:
            self.section = {key: value or "" for key, value in found.items()}
        elif tag == "input" and found.get("data-param"):
            self.inputs[found["data-param"] or ""] = found
        elif tag == "button" and found.get("data-chain-act"):
            self.buttons[found["data-chain-act"] or ""] = found
        elif tag == "p" and "by-action" in classes:
            self._in_by_action = True
        elif tag == "a" and self._in_by_action:
            self.links.append(found.get("href") or "")
        elif tag == "code":
            self._in_code = True
            self.code.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag == "code":
            self._in_code = False
        if tag == "p":
            self._in_by_action = False

    def handle_data(self, data: str) -> None:
        if self._in_code:
            self.code[-1] += data
        if self._in_by_action:
            self.by_action.append(data)


def page_of(server: ViewerServer, chain: str = "month_end") -> Page:
    answer = call(server, "GET", f"/{chain}/")
    assert answer.status == 200, answer.text
    parsed = Page()
    parsed.feed(answer.text)
    return parsed


# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------


class TestTheForm:
    def test_each_parameter_has_a_field_of_its_kind_holding_its_default(self, chain_project: Any, served: Any) -> None:
        chain_project.month_end()
        chain_project.chain(
            "kinds",
            "parameters:\n"
            "  period: '2026-11'\n"
            "  cutoff: 2026-11-30\n"
            "  final: true\n"
            "  draft: false\n"
            "  regions: [North, South]\n"
            "  rows: 3\n"
            "pipelines:\n  - load_ledger\n",
        )
        page = page_of(served(), "kinds")
        shown = {name: (found["type"], found["data-kind"], found["data-default"]) for name, found in page.inputs.items()}
        assert shown == {
            "period": ("text", "text", "2026-11"),
            "cutoff": ("date", "date", "2026-11-30"),
            "final": ("checkbox", "checkbox", "true"),
            "draft": ("checkbox", "checkbox", "false"),
            "regions": ("text", "list", "North;South"),
            "rows": ("text", "text", "3"),
        }
        assert "checked" in page.inputs["final"] and "checked" not in page.inputs["draft"]
        assert {name: found.get("value") for name, found in page.inputs.items() if name not in ("final", "draft")} == {
            "period": "2026-11", "cutoff": "2026-11-30", "regions": "North;South", "rows": "3",
        }

    def test_the_form_shows_while_the_chain_is_refused_and_check_names_the_refusal(
        self, chain_project: Any, served: Any
    ) -> None:
        # No pipeline uses 'rows', so load_chain refuses the chain; the form still comes from the file.
        chain_project.month_end()
        chain_project.chain("kinds", "parameters:\n  rows: 3\npipelines:\n  - load_ledger\n")
        server = served()
        assert set(page_of(server, "kinds").inputs) == {"rows"}
        answer = plan(server, "kinds")
        assert answer.status == 200
        assert "rows" in answer.json()["problem"] and answer.json()["digest"] is None

    def test_a_chain_with_no_action_has_check_and_real_run_and_the_command(self, chain_project: Any, served: Any) -> None:
        chain_project.month_end()
        page = page_of(served())
        assert set(page.buttons) == {"check", "real"}
        assert page.section is not None and page.section["data-chain"] == "month_end"
        assert page.section["data-running"] == "0"
        assert page.links == []
        assert any("--write" in code for code in page.code)

    def test_a_chain_an_action_starts_has_check_but_no_real_run_and_links_to_the_action(
        self, chain_project: Any, served: Any
    ) -> None:
        chain_project.month_end()
        chain_project.settings(ACTION_SETTINGS)
        page = page_of(served())
        assert set(page.buttons) == {"check"}
        assert page.links == ["/actions/close/"]
        assert "Close the month" in "".join(page.by_action)
        assert not any("--write" in code for code in page.code)


# ---------------------------------------------------------------------------
# Check: the plan
# ---------------------------------------------------------------------------


class TestThePlan:
    def test_with_the_defaults_it_is_the_plan_the_command_shows(self, chain_project: Any, served: Any) -> None:
        chain_project.month_end()
        shown = plan(served()).json()
        expected = load_chain(chain_project.root, "month_end")
        assert shown["digest"] == expected.digest and shown["problem"] is None
        assert shown["order"] == list(expected.order)
        assert shown["values"] == {"period": "2026-11"} and shown["asked"] == []
        assert shown["max_parallel"] == expected.max_parallel
        # The same files, named from the project folder, as the action's output names them.
        root = Path(chain_project.root).resolve()
        assert {m["pipeline"]: [w["target"] for w in m["writes"]] for m in shown["members"]} == {
            name: [Path(w.target).relative_to(root).as_posix() for w in member.write_list]
            for name, member in expected.members.items()
        }
        assert shown["today"] is None
        nothing_ran(chain_project)

    def test_a_changed_value_changes_the_writes_and_the_digest(self, chain_project: Any, served: Any) -> None:
        chain_project.month_end()
        server = served()
        default = plan(server).json()
        changed = plan(server, period="2026-12").json()
        assert changed["digest"] == load_chain(chain_project.root, "month_end", {"period": "2026-12"}).digest
        assert changed["digest"] != default["digest"]
        assert changed["values"] == {"period": "2026-12"} and changed["asked"] == ["period"]
        targets = {m["pipeline"]: [w["target"] for w in m["writes"]] for m in changed["members"]}
        assert any(t.endswith("revenue_2026-12.csv") for t in targets["revenue"])
        assert not any("2026-11" in t for ts in targets.values() for t in ts)
        nothing_ran(chain_project)

    def test_a_bad_value_is_refused_by_name(self, chain_project: Any, served: Any) -> None:
        limits(chain_project)
        shown = plan(served(), "limits", min_amount="ten").json()
        assert "min_amount" in shown["problem"] and "'ten'" in shown["problem"]
        assert shown["digest"] is None
        nothing_ran(chain_project, "limits")

    def test_a_good_value_of_the_same_parameter_is_read_as_its_kind(self, chain_project: Any, served: Any) -> None:
        limits(chain_project)
        shown = plan(served(), "limits", min_amount="10").json()
        assert shown["problem"] is None
        assert shown["digest"] == load_chain(chain_project.root, "limits", {"min_amount": 10}).digest

    def test_an_unknown_parameter_is_refused_by_name(self, chain_project: Any, served: Any) -> None:
        chain_project.month_end()
        shown = plan(served(), periodd="2026-12").json()
        assert "'periodd'" in shown["problem"] and shown["digest"] is None

    def test_today_is_named_with_its_zone_when_a_pipeline_calls_it(self, chain_project: Any, served: Any) -> None:
        chain_project.month_end()
        chain_project.settings("time_zone: UTC\n")
        steps = [
            {"id": "read", "tool": "read_csv", "config": {"path": "inbox/ledger.csv"}},
            {"id": "day", "tool": "formula", "config": {"columns": [{"name": "on", "value": "today()"}]}, "inputs": {"rows": "read.rows"}},
            {"id": "write", "tool": "write_csv", "config": {"path": "stage/ledger.csv", "overwrite": True}, "inputs": {"rows": "day.rows"}},
        ]
        chain_project.pipeline("load_ledger", yaml.safe_dump({"name": "load_ledger", "steps": steps}, sort_keys=False))
        shown = plan(served()).json()
        assert shown["problem"] is None, shown["problem"]
        assert shown["today"]["time_zone"] == "UTC" and len(shown["today"]["date"]) == 10

    def _dated(self, chain_project: Any) -> None:
        chain_project.month_end()
        chain_project.settings("time_zone: UTC\n")
        steps = [
            {"id": "read", "tool": "read_csv", "config": {"path": "inbox/ledger.csv"}},
            {"id": "day", "tool": "formula", "config": {"columns": [{"name": "on", "value": "today()"}]}, "inputs": {"rows": "read.rows"}},
            {"id": "write", "tool": "write_csv", "config": {"path": "stage/ledger.csv", "overwrite": True}, "inputs": {"rows": "day.rows"}},
        ]
        chain_project.pipeline("load_ledger", yaml.safe_dump({"name": "load_ledger", "steps": steps}, sort_keys=False))

    @pytest.mark.parametrize("sent", [None, "2001-01-01"])
    def test_a_real_run_confirmed_for_another_date_than_today_gives_is_refused(
        self, chain_project: Any, served: Any, threads: None, sent: Any
    ) -> None:
        """Confirmed at 23:59 and started at 00:00 is the same refusal: the date shown is no longer the date."""
        self._dated(chain_project)
        server = served()
        answer = post(server, {**run_request(server), "today": sent})
        assert answer.status == 409 and "today()" in answer.json()["error"]
        assert answer.json()["plan"]["today"]["date"] != sent
        nothing_ran(chain_project)

    def test_a_real_run_uses_the_date_that_was_shown_and_saves_the_zone_it_was_read_in(
        self, chain_project: Any, served: Any, threads: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The clock passes midnight once the run is confirmed: the run still uses the date shown."""
        import datetime as dt

        from dantron_etl.chains import chain_runs, running
        from dantron_etl.viewer.project import load_project

        self._dated(chain_project)
        server = served()
        reads: list[int] = []

        def clock(project: Any) -> tuple[dt.date, str]:
            reads.append(1)
            return (dt.date(2026, 11, 30) if len(reads) <= 2 else dt.date(2026, 12, 1)), "UTC"

        monkeypatch.setattr(running, "today_in", clock)
        request = run_request(server)
        assert request["today"] == "2026-11-30"
        assert post(server, request).status == 202
        # The extra column the dated step adds is not what revenue expects, so the chain may stop there;
        # the date is saved with the run either way.
        assert wait_ended(server)["state"] in ("finished", "failed")
        (run,) = chain_runs(load_project(chain_project.root), "month_end")
        assert run.as_of == {"date": request["today"], "time_zone": "UTC", "given": False}

    def test_the_plan_and_the_progress_need_the_token(self, chain_project: Any, served: Any) -> None:
        chain_project.month_end()
        server = served()
        assert call(server, "GET", "/month_end/api/plan").status == 403
        assert call(server, "GET", "/month_end/api/progress").status == 403
        assert call(server, "GET", "/month_end/api/plan", headers=token(server)).status == 200


# ---------------------------------------------------------------------------
# Real run: refusals before anything runs
# ---------------------------------------------------------------------------


class TestARefusedRealRun:
    def test_without_the_token_nothing_runs(self, chain_project: Any, served: Any, threads: None) -> None:
        chain_project.month_end()
        server = served()
        request = run_request(server)
        answer = call(server, "POST", "/api/run-chain", body=json.dumps(request).encode(), headers={"Content-Type": "application/json"})
        assert answer.status == 403
        assert progress(server)["state"] == "idle"
        nothing_ran(chain_project)

    def test_from_another_site_nothing_runs(self, chain_project: Any, served: Any, threads: None) -> None:
        chain_project.month_end()
        server = served()
        assert post(server, run_request(server), Origin="http://elsewhere.example").status == 403
        nothing_ran(chain_project)

    @pytest.mark.parametrize("typed", ["", "month-end", "Month_end", None])
    def test_the_wrong_name_typed_runs_nothing(self, chain_project: Any, served: Any, threads: None, typed: Any) -> None:
        chain_project.month_end()
        server = served()
        answer = post(server, {**run_request(server), "confirm": typed})
        assert answer.status == 400 and "month_end" in answer.json()["error"]
        nothing_ran(chain_project)

    def test_a_digest_for_other_values_is_refused_with_the_new_plan(self, chain_project: Any, served: Any, threads: None) -> None:
        chain_project.month_end()
        server = served()
        request = {**run_request(server), "parameters": {"period": "2026-12"}}
        answer = post(server, request)
        assert answer.status == 409
        assert answer.json()["plan"]["digest"] == load_chain(chain_project.root, "month_end", {"period": "2026-12"}).digest
        nothing_ran(chain_project)

    def test_a_pipeline_changed_since_the_plan_was_shown_is_refused(self, chain_project: Any, served: Any, threads: None) -> None:
        chain_project.month_end()
        server = served()
        request = run_request(server)
        chain_project.copy("revenue", ["clean/ledger_${rules.period}.csv", "clean/customers.csv"], "reports/other.csv")
        answer = post(server, request)
        assert answer.status == 409 and answer.json()["plan"]["digest"] != request["digest"]
        nothing_ran(chain_project)

    @pytest.mark.parametrize("digest", [None, 7, ""])
    def test_a_missing_or_wrong_digest_is_refused(self, chain_project: Any, served: Any, threads: None, digest: Any) -> None:
        chain_project.month_end()
        server = served()
        answer = post(server, {**run_request(server), "digest": digest})
        assert answer.status in (400, 409)
        nothing_ran(chain_project)

    def test_a_bad_value_is_refused_by_name_and_nothing_runs(self, chain_project: Any, served: Any, threads: None) -> None:
        limits(chain_project)
        server = served()
        request = {**run_request(server, "limits"), "parameters": {"min_amount": "ten"}}
        answer = post(server, request)
        assert answer.status == 409 and "min_amount" in answer.json()["error"]
        nothing_ran(chain_project, "limits")

    @pytest.mark.parametrize("parameters", [{"period": 2026}, ["period"], {"period": None}])
    def test_values_not_sent_as_text_are_refused(self, chain_project: Any, served: Any, threads: None, parameters: Any) -> None:
        chain_project.month_end()
        server = served()
        answer = post(server, {**run_request(server), "parameters": parameters})
        assert answer.status == 400
        nothing_ran(chain_project)

    def test_an_unknown_chain_is_refused(self, chain_project: Any, served: Any, threads: None) -> None:
        chain_project.month_end()
        server = served()
        answer = post(server, {**run_request(server), "chain": "load_ledger"})
        assert answer.status == 404
        nothing_ran(chain_project)

    def test_today_with_no_time_zone_is_refused_before_anything_runs(self, chain_project: Any, served: Any, threads: None) -> None:
        chain_project.month_end()
        steps = [
            {"id": "read", "tool": "read_csv", "config": {"path": "inbox/ledger.csv"}},
            {"id": "day", "tool": "formula", "config": {"columns": [{"name": "on", "value": "today()"}]}, "inputs": {"rows": "read.rows"}},
            {"id": "write", "tool": "write_csv", "config": {"path": "stage/ledger.csv", "overwrite": True}, "inputs": {"rows": "day.rows"}},
        ]
        chain_project.pipeline("load_ledger", yaml.safe_dump({"name": "load_ledger", "steps": steps}, sort_keys=False))
        server = served()
        shown = plan(server).json()
        assert "time zone" in shown["problem"] and shown["digest"] is None
        digest = load_chain(chain_project.root, "month_end").digest
        answer = post(server, {"chain": "month_end", "parameters": {}, "confirm": "month_end", "digest": digest})
        assert answer.status == 409 and "today()" in answer.json()["error"]
        nothing_ran(chain_project)


# ---------------------------------------------------------------------------
# Real run: it runs as the command does
# ---------------------------------------------------------------------------


class TestARealRun:
    def test_it_finishes_saves_the_chains_run_and_writes_with_the_values_given(
        self, chain_project: Any, served: Any, threads: None
    ) -> None:
        chain_project.month_end()
        server = served()
        answer = post(server, run_request(server, period="2026-12"))
        assert answer.status == 202, answer.text
        ended = wait_ended(server)
        assert ended["state"] == "finished" and ended["message"] is None
        (saved,) = chain_runs(chain_project.project(), "month_end")
        assert saved.outcome == "finished" and saved.values == {"period": "2026-12"}
        assert {m.pipeline: m.outcome for m in saved.members} == dict.fromkeys(saved.covered, "finished")
        assert set(saved.covered) == set(load_chain(chain_project.root, "month_end").order)
        assert (chain_project.root / "reports" / "revenue_2026-12.csv").is_file()
        assert (chain_project.root / "clean" / "ledger_2026-12.csv").is_file()
        assert not (chain_project.root / "reports" / "revenue_2026-11.csv").exists()
        lines = progress(server)["lines"]
        assert lines.index("Starting revenue.") > lines.index("Finished: clean_ledger, 2 of 2 steps.")

    def test_after_it_ends_the_page_shows_it_and_does_not_follow_a_run(
        self, chain_project: Any, served: Any, threads: None
    ) -> None:
        chain_project.month_end()
        server = served()
        assert post(server, run_request(server)).status == 202
        wait_ended(server)
        page = page_of(server)
        assert page.section is not None and page.section["data-running"] == "0"

    @pytest.mark.parametrize(
        ("broken", "reads", "writes", "other"),
        [
            ("clean_ledger", "stage/ledger.csv", "clean/ledger_${rules.period}.csv", "clean_customers"),
            ("clean_customers", "stage/customers.csv", "clean/customers.csv", "clean_ledger"),
        ],
    )
    def test_a_failure_stops_what_waits_for_it_and_the_other_branch_finishes(
        self, chain_project: Any, served: Any, threads: None, broken: str, reads: str, writes: str, other: str
    ) -> None:
        chain_project.month_end()
        break_pipeline(chain_project, broken, reads, writes)
        server = served()
        assert post(server, run_request(server)).status == 202
        ended = wait_ended(server)
        assert ended["state"] == "failed"
        assert broken in ended["message"] and "revenue" in ended["message"] and other not in ended["message"]
        (saved,) = chain_runs(chain_project.project(), "month_end")
        outcomes = {m.pipeline: m.outcome for m in saved.members}
        assert outcomes[broken] == "failed" and outcomes[other] == "finished" and outcomes["revenue"] == "not started"
        assert not list((chain_project.root / "reports").glob("*.csv"))

    def test_progress_since_gives_only_the_new_lines(self, chain_project: Any, served: Any, threads: None) -> None:
        chain_project.month_end()
        server = served()
        assert post(server, run_request(server)).status == 202
        wait_ended(server)
        whole = progress(server)
        assert whole["next"] == len(whole["lines"]) and len(whole["lines"]) >= 10
        later = progress(server, since=3)
        assert later["lines"] == whole["lines"][3:] and later["next"] == whole["next"]
        assert progress(server, since=whole["next"])["lines"] == []
        for bad in ("-1", "x"):
            assert call(server, "GET", f"/month_end/api/progress?since={bad}", headers=token(server)).status == 400

    @pytest.mark.slow
    def test_it_runs_each_pipeline_in_a_process_of_its_own_by_default(self, chain_project: Any, served: Any) -> None:
        chain_project.source("inbox/ledger.csv", rows=3)
        chain_project.copy("load_ledger", ["inbox/ledger.csv"], "stage/ledger.csv")
        chain_project.copy("clean_ledger", ["stage/ledger.csv"], "clean/ledger.csv")
        chain_project.chain("small", "pipelines:\n  - load_ledger\n  - {name: clean_ledger, after: [load_ledger]}\n")
        server = served()
        assert post(server, run_request(server, "small")).status == 202
        assert wait_ended(server, "small")["state"] == "finished"
        assert (chain_project.root / "clean" / "ledger.csv").is_file()


# ---------------------------------------------------------------------------
# Busy rules
# ---------------------------------------------------------------------------


class TestWhatIsBusy:
    def test_while_it_runs_the_page_follows_it_and_a_second_run_is_refused(
        self, chain_project: Any, served: Any, gate: Gate
    ) -> None:
        chain_project.month_end()
        server = served()
        request = run_request(server)
        assert post(server, request).status == 202
        assert progress(server)["state"] == "running"
        page = page_of(server)
        assert page.section is not None and page.section["data-running"] == "1"
        again = post(server, request)
        assert again.status == 409 and "chain 'month_end'" in again.json()["error"]
        gate.open()
        assert wait_ended(server)["state"] == "finished"
        assert len(chain_runs(chain_project.project(), "month_end")) == 1
        # Mirror: once it has ended, it can be run again at once.
        assert post(server, request).status == 202
        wait_ended(server)

    def test_a_pipeline_the_chain_holds_cannot_be_started_alone(self, chain_project: Any, served: Any, gate: Gate) -> None:
        chain_project.month_end()
        server = served()
        assert post(server, run_request(server)).status == 202
        alone = post(server, {"pipeline": "revenue", "kind": "preview"}, path="/api/run")
        assert alone.status == 409 and "chain 'month_end'" in alone.json()["error"]
        gate.open()
        wait_ended(server)
        # Mirror: after the chain, the pipeline starts alone.
        assert post(server, {"pipeline": "revenue", "kind": "preview"}, path="/api/run").status == 202

    def test_a_chain_is_refused_while_one_of_its_pipelines_runs_alone(
        self, chain_project: Any, served: Any, threads: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        chain_project.month_end()
        opened = threading.Event()
        real_execute = server_module.execute

        def held_execute(*args: Any, **kwargs: Any) -> Any:
            opened.wait(WAIT_SECONDS)
            return real_execute(*args, **kwargs)

        monkeypatch.setattr(server_module, "execute", held_execute)
        server = served()
        request = run_request(server)
        try:
            assert post(server, {"pipeline": "clean_ledger", "kind": "preview"}, path="/api/run").status == 202
            refused = post(server, request)
            assert refused.status == 409 and "clean_ledger" in refused.json()["error"]
            nothing_ran(chain_project)
        finally:
            opened.set()
        deadline = time.monotonic() + WAIT_SECONDS
        while call(server, "GET", "/clean_ledger/api/progress").json()["state"] == "running":
            assert time.monotonic() < deadline
            time.sleep(0.05)
        # Mirror: once the pipeline has ended, the chain starts.
        assert post(server, request).status == 202
        assert wait_ended(server)["state"] == "finished"

    def test_a_pipeline_in_no_running_chain_is_not_held(self, chain_project: Any, served: Any, gate: Gate) -> None:
        chain_project.month_end()
        chain_project.source("inbox/notes.csv")
        chain_project.copy("notes", ["inbox/notes.csv"], "out/notes.csv")
        server = served()
        assert post(server, run_request(server)).status == 202
        assert post(server, {"pipeline": "notes", "kind": "preview"}, path="/api/run").status == 202
        gate.open()
        assert wait_ended(server)["state"] == "finished"


class TestAChainAnActionStarts:
    def test_a_real_run_is_refused_and_sends_the_reader_to_the_action(
        self, chain_project: Any, served: Any, threads: None
    ) -> None:
        chain_project.month_end()
        chain_project.settings(ACTION_SETTINGS)
        server = served()
        shown = plan(server)
        assert shown.status == 200 and shown.json()["digest"] is not None
        answer = post(server, run_request(server))
        assert answer.status == 409
        assert "Close the month" in answer.json()["error"] and answer.json()["action"] == "/actions/close/"
        nothing_ran(chain_project)

    def test_mirror_an_action_on_another_chain_leaves_this_one_runnable(
        self, chain_project: Any, served: Any, threads: None
    ) -> None:
        chain_project.month_end()
        chain_project.chain("other", "pipelines:\n  - load_ledger\n")
        chain_project.settings(ACTION_SETTINGS.replace("chain: month_end", "chain: other"))
        server = served()
        assert set(page_of(server).buttons) == {"check", "real"}
        assert post(server, run_request(server)).status == 202
        assert wait_ended(server)["state"] == "finished"


class TestAListParameter:
    """A list is written A;B in the form. A blank list is the empty list, not the default."""

    @pytest.fixture
    def weekly(self, chain_project: Any) -> Any:
        source = chain_project.root / "inbox" / "partners.csv"
        source.parent.mkdir(parents=True)
        source.write_text("partner,amount\nA,1\nB,2\nC,3\n", encoding="utf8")
        (chain_project.root / "out").mkdir()
        steps = [
            {"id": "read", "tool": "read_csv", "config": {"path": "inbox/partners.csv"}},
            {"id": "kept", "tool": "filter", "config": {"predicate": "[partner] in ${rules.codes}"},
             "inputs": {"rows": "read.rows"}},
            {"id": "write", "tool": "write_csv", "config": {"path": "out/kept.csv", "overwrite": True,
             "allow_empty": True}, "inputs": {"rows": "kept.true"}},
        ]
        chain_project.pipeline("catch_up", yaml.safe_dump({"name": "catch_up", "steps": steps}, sort_keys=False))
        chain_project.chain("weekly", "parameters:\n  codes: [A]\npipelines:\n  - name: catch_up\n")
        return chain_project

    def kept(self, project: Any) -> list[str]:
        return (project.root / "out" / "kept.csv").read_text(encoding="utf8").splitlines()[1:]

    def test_values_between_semicolons_are_all_used_in_one_run(self, weekly: Any, served: Any, threads: None) -> None:
        server = served()
        shown = plan(server, "weekly", codes="A;C").json()
        assert shown["values"] == {"codes": "A;C"}
        assert shown["digest"] == load_chain(weekly.root, "weekly", {"codes": "A;C"}).digest
        assert post(server, run_request(server, "weekly", codes="A;C")).status == 202
        assert wait_ended(server, "weekly")["state"] == "finished"
        assert self.kept(weekly) == ["A,1", "C,3"]

    def test_a_blank_list_is_no_values_not_the_default(self, weekly: Any, served: Any, threads: None) -> None:
        server = served()
        shown = plan(server, "weekly", codes="").json()
        assert shown["values"] == {"codes": ""} and shown["asked"] == ["codes"]
        assert shown["digest"] == load_chain(weekly.root, "weekly", {"codes": ""}).digest
        assert shown["digest"] != plan(server, "weekly").json()["digest"]
        assert post(server, run_request(server, "weekly", codes="")).status == 202
        assert wait_ended(server, "weekly")["state"] == "finished"
        assert self.kept(weekly) == []
