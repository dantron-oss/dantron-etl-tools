"""How the chain check treats a post_api or put_api step: it sends to the web, not to the project.

The rules pinned here, each with its mirror:

- A sending step is no write of a project file or table, and is not a step whose target cannot be
  told; a write_csv step beside it is a write of its file.
- A pipeline that only sends to the web needs no 'after' in a chain beside one that reads files.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl import load_pipeline
from dantron_etl.chains import load_chain
from dantron_etl.chains.handoffs import touches


def pipeline(*steps: dict[str, Any]) -> dict[str, Any]:
    return {"name": "send", "steps": list(steps)}


READ_STEP = {"id": "invoices", "tool": "read_csv", "config": {"path": "out/a.csv"}}


def send_step(tool: str) -> dict[str, Any]:
    return {
        "id": "send",
        "tool": tool,
        "config": {"url": "https://api.example.com/invoices/{invoice}"},
        "inputs": {"rows": "invoices.rows"},
    }


@pytest.fixture
def in_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "out").mkdir()
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize("tool", ["post_api", "put_api"])
def test_a_sending_step_writes_nothing_of_the_project(in_project: Path, tool: str) -> None:
    reads, written, unknown = touches(load_pipeline(pipeline(READ_STEP, send_step(tool))), in_project)
    assert written == () and unknown == ()
    assert [touch.target.shown for touch in reads] == ["out/a.csv"]


def test_a_write_csv_step_beside_it_is_a_write_of_its_file(in_project: Path) -> None:
    save = {"id": "save", "tool": "write_csv", "config": {"path": "out/sent.csv"}, "inputs": {"rows": "send.responses"}}
    _, written, unknown = touches(load_pipeline(pipeline(READ_STEP, send_step("post_api"), save)), in_project)
    assert [(touch.step, touch.target.shown) for touch in written] == [("save", "out/sent.csv")]
    assert unknown == ()


def test_a_web_sender_needs_no_after_beside_a_file_reader(chain_project: Any) -> None:
    chain_project.source("inbox/a.csv")
    chain_project.copy("maker", ["inbox/a.csv"], "out/b.csv")
    sender = pipeline({**READ_STEP, "config": {"path": "inbox/a.csv"}}, send_step("put_api"))
    chain_project.pipeline("send", yaml.safe_dump(sender))
    chain_project.chain("c", "pipelines:\n  - name: maker\n  - name: send\n")
    assert load_chain(chain_project.root, "c").handoffs == ()
