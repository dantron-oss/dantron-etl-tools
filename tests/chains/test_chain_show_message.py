"""show_message in a chain: each pipeline's lines come back from its own process and are printed last.

The rules pinned here, each with its mirror case:

- **After the chain's own report, each pipeline's messages are printed, grouped under its name, in
  the chain's order.** A pipeline with no show_message step prints no group.
- **A pipeline that stops prints none; one that finished still prints its own**, even when the
  chain failed.
- **The chain's saved run does not hold the lines**: they are kept in each pipeline's own run.
- **The lines cross from the worker process**: the chain runs each pipeline in a process of its own,
  as the command does.
"""

import json
from typing import Any

import pytest

from dantron_etl.cli import main


def shows(step: str, title: str | None, text: str) -> list[dict[str, Any]]:
    """A formula building a line from each id, then a show_message step showing it."""
    line = f"concat('{text} ', format_number([id], 0, ',', '.'))"
    config: dict[str, Any] = {"column": "line", **({"title": title} if title else {})}
    return [
        {"id": f"{step}_line", "tool": "formula", "config": {"columns": [{"name": "line", "value": line}]},
         "inputs": {"rows": "read_0.rows"}},
        {"id": step, "tool": "show_message", "config": config, "inputs": {"rows": f"{step}_line.rows"}},
    ]


@pytest.fixture
def chain(chain_project: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    chain_project.source("inbox/ledger.csv", rows=2)
    chain_project.copy("load", ["inbox/ledger.csv"], "stage/ledger.csv", more_steps=shows("loaded", "Loaded", "row"))
    chain_project.copy("quiet", ["stage/ledger.csv"], "stage/quiet.csv")
    chain_project.copy("report", ["stage/ledger.csv"], "reports/ledger.csv", more_steps=shows("reported", None, "reported"))
    chain_project.chain(
        "close",
        "title: Close\n"
        "pipelines:\n"
        "  - name: load\n"
        "  - name: quiet\n"
        "    after: [load]\n"
        "  - name: report\n"
        "    after: [quiet]\n",
    )
    monkeypatch.chdir(chain_project.root)
    return chain_project


LOAD = "From load:\n  Message from step loaded: Loaded\n    row 1\n    row 2\n"
REPORT = "From report:\n  Message from step reported\n    reported 1\n    reported 2\n"


def test_each_pipelines_messages_are_printed_last_grouped_in_the_chains_order(
    chain: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["run", "close", "--write", "--yes"]) == 0
    out = capsys.readouterr().out
    assert out.endswith(LOAD + REPORT)
    assert "From quiet:" not in out
    assert out.index("The chain's run is saved in") < out.index("From load:")


def test_a_pipeline_that_stops_prints_none_and_one_that_finished_still_does(
    chain: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    chain.copy("report", ["stage/missing.csv"], "reports/ledger.csv", more_steps=shows("reported", None, "reported"))
    chain.chain(
        "close",
        "title: Close\n"
        "pipelines:\n"
        "  - name: load\n"
        "  - name: quiet\n"
        "    after: [load]\n"
        "  - name: report\n"
        "    after: [load]\n",
    )
    assert main(["run", "close", "--write", "--yes"]) == 1
    captured = capsys.readouterr()
    assert "Chain close failed:" in captured.err
    assert captured.out.endswith(LOAD)
    assert "From report:" not in captured.out + captured.err
    assert "reported 1" not in captured.out + captured.err


def test_the_chains_saved_run_does_not_hold_the_lines(chain: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "close", "--write", "--yes"]) == 0
    saved = list((chain.project().runs_folder / "close.chain").glob("*.json"))
    assert len(saved) == 1
    data = json.loads(saved[0].read_text(encoding="utf8"))
    assert all("messages" not in member for member in data["members"])
    assert "row 1" not in saved[0].read_text(encoding="utf8")
    # The chain's run still reads back, with no messages on it.
    from dantron_etl.chains import chain_runs

    (run,) = chain_runs(chain.project(), "close")
    assert all(member.messages == () for member in run.members)
