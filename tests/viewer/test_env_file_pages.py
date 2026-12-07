"""The viewer shows, beside the run buttons, which environment variables the steps read and whether each is set.

The pages are parsed, not searched. Rules pinned here, each with its mirror:

- A pipeline's page lists every variable its steps name, once each, inside the run bar: a set one
  is marked set, one not set is marked missing and named again in a line of its own. With every one
  set there is no such line; a pipeline that reads none has no list at all.
- A saved run's page carries the same list in its run bar.
- A name written with a rule is shown as written, neither set nor missing.
- A chain's page lists the variables of every pipeline in it, beside its Check and Real run buttons.
- A variable the env file set says so; one the environment set does not. The home page names the
  variables the env file set, and those the environment kept.
- No page holds a variable's value.
"""

from __future__ import annotations

import http.client
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.viewer.env_file import EnvFileRead
from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.runs import execute
from dantron_etl.viewer.server import ViewerServer, start_server

SET_VARIABLE = "ETL_PAGES_TEST_SET"
MISSING_VARIABLE = "ETL_PAGES_TEST_MISSING"
SECRET = "pAg3-Hidden-Value-8812"


class Panel(HTMLParser):
    """Every environment list on a page: where it sits, its items and its line naming what is missing."""

    def __init__(self) -> None:
        super().__init__()
        self.open: list[tuple[str, set[str]]] = []
        self.panels: list[dict[str, Any]] = []
        self._item: dict[str, Any] | None = None
        self._said: bool = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = {key: value or "" for key, value in attrs}
        classes = set(found.get("class", "").split())
        if tag == "div" and "environment" in classes:
            inside = {name for _, names in self.open for name in names}
            self.panels.append(
                {"inside": inside, "missing": int(found["data-missing"]), "items": {}, "said": ""}
            )
        elif tag == "li" and "data-variable" in found and self.panels:
            self._item = {"set": found["data-set"], "classes": classes, "text": ""}
            self.panels[-1]["items"][found["data-variable"]] = self._item
        elif tag == "p" and "missing-said" in classes:
            self._said = True
        if tag not in ("meta", "input", "br", "img", "link"):
            self.open.append((tag, classes))

    def handle_endtag(self, tag: str) -> None:
        while self.open:
            name, _ = self.open.pop()
            if name == tag:
                break
        if tag == "li":
            self._item = None
        if tag == "p":
            self._said = False

    def handle_data(self, data: str) -> None:
        if self._item is not None:
            self._item["text"] += data
        if self._said:
            self.panels[-1]["said"] += data


def parse(markup: str) -> Panel:
    found = Panel()
    found.feed(markup)
    return found


def reads(name: str, *connections: str) -> str:
    steps: list[dict[str, Any]] = []
    for at, connection in enumerate(connections):
        steps.append({"id": f"read_{at}", "tool": "read_table", "config": {"connection": connection, "table": "ledger"}})
    last = "read_0.rows"
    for at in range(1, len(connections)):
        steps.append({"id": f"stack_{at}", "tool": "union", "inputs": {"top": last, "bottom": f"read_{at}.rows"}})
        last = f"stack_{at}.rows"
    steps.append({"id": "write", "tool": "write_csv", "config": {"path": f"out/{name}.csv"}, "inputs": {"rows": last}})
    return yaml.safe_dump({"name": name, "steps": steps}, sort_keys=False)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(SET_VARIABLE, SECRET)
    monkeypatch.delenv(MISSING_VARIABLE, raising=False)
    root = tmp_path / "project"
    (root / "pipelines").mkdir(parents=True)
    (root / "chains").mkdir()
    (root / "etl-project.yaml").write_bytes(b"pipelines:\n  by_rule:\n    rules: {db: ETL_PAGES_TEST_RULED}\n")
    (root / "pipelines" / "both.yaml").write_bytes(reads("both", SET_VARIABLE, MISSING_VARIABLE, SET_VARIABLE).encode())
    (root / "pipelines" / "only_set.yaml").write_bytes(reads("only_set", SET_VARIABLE).encode())
    (root / "pipelines" / "by_rule.yaml").write_bytes(reads("by_rule", "${rules.db}").encode())
    (root / "out").mkdir()
    (root / "data.csv").write_bytes(b"id,amount\n1,2.5\n")
    none = {"name": "none", "steps": [
        {"id": "read", "tool": "read_csv", "config": {"path": "data.csv"}},
        {"id": "write", "tool": "write_csv", "config": {"path": "out/none.csv"}, "inputs": {"rows": "read.rows"}},
    ]}
    (root / "pipelines" / "none.yaml").write_bytes(yaml.safe_dump(none, sort_keys=False).encode())
    (root / "chains" / "month_end.yaml").write_bytes(b"pipelines:\n  - only_set\n  - by_rule\n  - none\n")
    return root


@pytest.fixture
def served(project: Path) -> Iterator[Any]:
    started: list[ViewerServer] = []

    def start(env_file: EnvFileRead | None = None) -> ViewerServer:
        server = start_server(load_project(project), port=0, env_file=env_file)
        started.append(server)
        return server

    yield start
    for server in started:
        server.shutdown()


def get(server: ViewerServer, target: str) -> str:
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
    try:
        connection.request("GET", target)
        answer = connection.getresponse()
        body = answer.read().decode("utf-8")
        assert answer.status == 200, body
        return body
    finally:
        connection.close()


def only_panel(markup: str) -> dict[str, Any]:
    panels = parse(markup).panels
    assert len(panels) == 1, panels
    return panels[0]


class TestPipelinePage:
    def test_each_variable_is_listed_once_set_or_missing_inside_the_run_bar(self, served: Any) -> None:
        markup = get(served(), "/both/")
        panel = only_panel(markup)
        assert "runbar" in panel["inside"]
        assert sorted(panel["items"]) == sorted([SET_VARIABLE, MISSING_VARIABLE])
        assert panel["items"][SET_VARIABLE]["set"] == "1" and "set" in panel["items"][SET_VARIABLE]["classes"]
        missing = panel["items"][MISSING_VARIABLE]
        assert missing["set"] == "0" and "missing" in missing["classes"] and "not set" in missing["text"]
        assert panel["missing"] == 1
        assert MISSING_VARIABLE in panel["said"] and SET_VARIABLE not in panel["said"]
        assert SECRET not in markup

    def test_with_every_variable_set_nothing_is_said_missing(self, served: Any) -> None:
        panel = only_panel(get(served(), "/only_set/"))
        assert panel["missing"] == 0 and panel["said"] == ""
        assert [item["set"] for item in panel["items"].values()] == ["1"]

    def test_setting_the_missing_one_turns_it_to_set(self, served: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        server = served()
        monkeypatch.setenv(MISSING_VARIABLE, SECRET)
        panel = only_panel(get(server, "/both/"))
        assert panel["missing"] == 0
        assert {name: item["set"] for name, item in panel["items"].items()} == {SET_VARIABLE: "1", MISSING_VARIABLE: "1"}

    def test_a_pipeline_that_reads_no_variable_has_no_list(self, served: Any) -> None:
        assert parse(get(served(), "/none/")).panels == []

    def test_a_name_written_with_a_rule_is_shown_as_written_neither_set_nor_missing(self, served: Any) -> None:
        panel = only_panel(get(served(), "/by_rule/"))
        assert list(panel["items"]) == ["${rules.db}"]
        item = panel["items"]["${rules.db}"]
        assert item["set"] == "" and "by-rule" in item["classes"] and "missing" not in item["classes"]
        assert panel["missing"] == 0

    def test_a_saved_runs_page_has_the_list_in_its_run_bar(self, served: Any, project: Path) -> None:
        loaded = load_project(project)
        record = execute(loaded, loaded.pipelines["none"], "preview")
        assert record.outcome == "finished"
        (project / "pipelines" / "none.yaml").write_bytes(reads("none", MISSING_VARIABLE).encode())
        server = served()
        markup = get(server, "/none/good/")
        panel = only_panel(markup)
        assert "runbar" in panel["inside"] and panel["items"][MISSING_VARIABLE]["set"] == "0"


class TestEnvFileNames:
    FOUND = EnvFileRead(path=Path("/x/.env"), shown=".env", from_file=(SET_VARIABLE,), kept=("ETL_PAGES_KEPT",))

    def test_a_variable_the_file_set_says_so(self, served: Any) -> None:
        panel = only_panel(get(served(self.FOUND), "/both/"))
        assert "from .env" in panel["items"][SET_VARIABLE]["text"]
        assert "from .env" not in panel["items"][MISSING_VARIABLE]["text"]

    def test_without_the_file_no_variable_says_it_came_from_one(self, served: Any) -> None:
        panel = only_panel(get(served(), "/both/"))
        assert all("from" not in item["text"] for item in panel["items"].values())

    def test_the_home_page_names_what_the_file_set_and_what_the_environment_kept(self, served: Any) -> None:
        markup = get(served(self.FOUND), "/")
        line = markup.split('class="root envfile">', 1)[1].split("</p>", 1)[0]
        assert SET_VARIABLE in line and "ETL_PAGES_KEPT" in line
        assert SECRET not in markup

    def test_the_home_page_says_nothing_of_a_file_when_none_was_read(self, served: Any) -> None:
        assert "envfile" not in get(served(), "/")


class TestChainPage:
    def test_the_chain_lists_the_variables_of_every_pipeline_beside_its_buttons(self, served: Any) -> None:
        markup = get(served(), "/month_end/")
        panel = only_panel(markup)
        assert "chainrun" in panel["inside"]
        assert sorted(panel["items"]) == sorted([SET_VARIABLE, "${rules.db}"])
        assert panel["missing"] == 0
        assert SECRET not in markup

    def test_a_missing_variable_in_one_pipeline_is_marked_on_the_chain(self, served: Any, project: Path) -> None:
        (project / "chains" / "month_end.yaml").write_bytes(b"pipelines:\n  - only_set\n  - both\n")
        panel = only_panel(get(served(), "/month_end/"))
        assert panel["missing"] == 1 and panel["items"][MISSING_VARIABLE]["set"] == "0"
