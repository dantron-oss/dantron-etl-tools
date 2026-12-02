"""A preview never sends: post_api and put_api are output tools, held back like every writer.

A project on disk starts a table with list_to_rows and sends it with a step pointed at a server on
this computer. The rules pinned here, each with its mirror:

- A preview holds the sending step back, with every step after it, and the server receives
  nothing; the step before it still runs. A real run sends every row.
- What a real run would do lists the sending step as a 'web' write: the method's tool, the address
  as the file writes it (an environment variable by its name), and in words how it sends, what a
  failed request does and what no rows does. Changing any of those changes the confirmation digest.
"""

from pathlib import Path
from typing import Any

import pytest

from dantron_etl import load_pipeline
from dantron_etl.viewer.project import load_entry, load_project
from dantron_etl.viewer.runs import execute, preview_plan, writes, writes_digest

NAME = "send_invoices"


def pipeline_text(tool: str, url: str) -> str:
    return (
        "name: Send invoices\n"
        "steps:\n"
        "  - id: make\n"
        "    tool: list_to_rows\n"
        "    config: {text: 'INV-1;INV-2', column: invoice}\n"
        "  - id: check\n"
        "    tool: assert_rows\n"
        "    config: {predicate: 'len([invoice]) > 0', label: named}\n"
        "    inputs: {rows: make.rows}\n"
        "  - id: send\n"
        f"    tool: {tool}\n"
        f"    config: {{url: '{url}/invoices/{{invoice}}'}}\n"
        "    inputs: {rows: check.rows}\n"
        "  - id: answers\n"
        "    tool: assert_rows\n"
        "    config: {predicate: '[ok]', label: accepted}\n"
        "    inputs: {rows: send.responses}\n"
    )


@pytest.fixture(params=["post_api", "put_api"])
def project(request: pytest.FixtureRequest, tmp_path: Path, api_server: Any) -> Any:
    (tmp_path / "pipelines").mkdir()
    (tmp_path / "pipelines" / f"{NAME}.yaml").write_text(pipeline_text(request.param, api_server.base), encoding="utf8")
    api_server.answer("/invoices/INV-1", {})
    api_server.answer("/invoices/INV-2", {})
    return load_project(tmp_path)


class TestAPreviewNeverSends:
    def test_the_sending_step_and_the_step_after_it_are_held_back(self, project: Any, api_server: Any) -> None:
        record = execute(project, project.pipelines[NAME], "preview")
        assert record.outcome == "finished"
        assert record.held_back == ("send", "answers")
        assert record.steps_ran == 2
        assert api_server.requests == []

    def test_a_real_run_sends_every_row(self, project: Any, api_server: Any) -> None:
        entry = project.pipelines[NAME]
        digest = writes_digest(writes(load_entry(project, entry), project.root))
        record = execute(project, entry, "real", confirm_digest=digest)
        assert record.outcome == "finished"
        assert [path for _, path, _, _ in api_server.requests] == ["/invoices/INV-1", "/invoices/INV-2"]


def flow(config: dict[str, Any], tool: str = "post_api") -> Any:
    return load_pipeline(
        {
            "name": "a flow",
            "steps": [
                {"id": "make", "tool": "list_to_rows", "config": {"text": "INV-1", "column": "invoice"}},
                {"id": "send", "tool": tool, "config": config, "inputs": {"rows": "make.rows"}},
            ],
        }
    )


class TestWhatARealRunWouldSend:
    def test_the_plan_holds_back_only_the_sender(self) -> None:
        plan = preview_plan(flow({"url": "https://api.example.com/invoices"}))
        assert (plan.runs, plan.held_back) == (("make",), ("send",))

    def test_a_sender_is_listed_as_a_web_write_with_its_address(self, tmp_path: Path) -> None:
        found = writes(flow({"url": "https://api.example.com/invoices/{invoice}"}, "put_api"), tmp_path)
        assert [(w.step, w.tool, w.kind, w.target) for w in found] == [
            ("send", "put_api", "web", "https://api.example.com/invoices/{invoice}")
        ]
        assert found[0].detail == (
            "sends each row as its own request; stops at the first failed request; stops the run if there are no rows"
        )

    def test_url_from_is_listed_by_the_variables_name(self, tmp_path: Path) -> None:
        config = {"url_from": "INVOICES_API_URL", "url_path": "/invoices", "send": "all_rows", "on_error": "record",
                  "allow_empty": True}
        found = writes(flow(config), tmp_path)
        assert found[0].target == "${INVOICES_API_URL}/invoices"
        assert found[0].detail == (
            "sends all rows in one request; records a failed request and carries on; sends nothing if there are no rows"
        )

    @pytest.mark.parametrize(
        "change",
        [
            {"url": "https://api.example.com/other"},
            {"send": "all_rows"},
            {"on_error": "record"},
            {"allow_empty": True},
            {"columns": ["invoice"]},
        ],
    )
    def test_any_change_to_the_sender_changes_the_digest(self, tmp_path: Path, change: dict[str, Any]) -> None:
        base = {"url": "https://api.example.com/invoices"}
        before = writes_digest(writes(flow(base), tmp_path))
        assert writes_digest(writes(flow({**base, **change}), tmp_path)) != before
