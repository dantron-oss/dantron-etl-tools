"""The month-end demo in examples/month_end loads, runs, and gives the figures worked out by hand.

The demo is the first thing a new reader runs, so it is held to the library's standard: the project
loads with no problem, every pipeline and the chain load, the action reads, and a real run gives the
totals below, which were added up by hand from data/ledger.csv. Its action script is run the way the
viewer runs it, through run_action: the preview writes nothing, a real run records the month, and a
second close of the same month is refused by the script's own check.

Every run happens in a copy of the demo under tmp_path, never in the checkout.
"""

from __future__ import annotations

import csv
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest

from dantron_etl.chains import load_chain, run_chain
from dantron_etl.chains import running as chain_running
from dantron_etl.paths import project_root
from dantron_etl.viewer.actions import command_words, run_action
from dantron_etl.viewer.project import load_entry, load_project

CHECKOUT = project_root(__file__)
EXAMPLE = CHECKOUT / "examples" / "month_end"
PIPELINES = ("load_ledger", "load_customers", "revenue", "report_pack")

# Each customer's revenue and number of entries, added up by hand from data/ledger.csv, largest
# first as the revenue pipeline sorts them. In November C009 is not on the customer list, so its
# 880.00 is set aside; C005's 2,980.00 was billed twice and one is taken back by a credit; C007 and
# C008 have no entries. October has neither oddity.
BY_HAND = {
    "2026-11": [
        ("C004", "4645.00", "3"),
        ("C005", "2980.00", "3"),
        ("C006", "2320.00", "2"),
        ("C001", "1975.75", "3"),
        ("C002", "1840.50", "2"),
        ("C003", "1760.00", "2"),
    ],
    "2026-10": [
        ("C004", "4120.00", "2"),
        ("C006", "2160.00", "2"),
        ("C008", "2150.00", "1"),
        ("C002", "2050.00", "2"),
        ("C001", "1680.00", "2"),
        ("C003", "1655.00", "2"),
        ("C007", "975.50", "1"),
        ("C005", "950.25", "2"),
    ],
}
UNMATCHED_BY_HAND = {"2026-11": ["L023"], "2026-10": []}


@pytest.fixture
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh copy of the demo, as a reader gets it: nothing in output/ but .gitkeep, no saved runs."""
    monkeypatch.delenv("ETL_PROJECT_ROOT", raising=False)
    copy = tmp_path / "month_end"
    shutil.copytree(EXAMPLE, copy, ignore=shutil.ignore_patterns("output_files", "__pycache__"))
    for leftover in (copy / "output").iterdir():
        if leftover.name != ".gitkeep":
            leftover.unlink()
    return copy


@pytest.fixture
def threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run each pipeline of the chain in a thread, not a process: the same runner, quicker."""
    monkeypatch.setattr(chain_running, "_process_pool", lambda size: ThreadPoolExecutor(size))


@pytest.fixture
def script_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The action's script imports this checkout's library, as the test does."""
    paths = [str(CHECKOUT / "src"), *filter(None, [os.environ.get("PYTHONPATH")])]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(paths))


def _files(folder: Path) -> set[str]:
    return {path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()}


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as opened:
        return list(csv.DictReader(opened))


# ---------------------------------------------------------------------------
# It loads
# ---------------------------------------------------------------------------


def test_the_project_loads_with_no_problem(demo: Path) -> None:
    project = load_project(demo)
    assert project.problems == ()
    assert sorted(project.pipelines) == sorted(PIPELINES)
    assert [entry.problem for entry in project.pipelines.values()] == [None] * len(PIPELINES)
    assert list(project.chains) == ["month_end"]
    assert project.chains["month_end"].problem is None
    assert project.time_zone == "America/New_York"


@pytest.mark.parametrize("name", PIPELINES)
def test_every_pipeline_loads_and_can_be_followed_by_customer(demo: Path, name: str) -> None:
    project = load_project(demo)
    entry = project.pipelines[name]
    spec = load_entry(project, entry)
    assert spec.steps
    assert entry.focus is not None


def test_the_chain_runs_the_loads_first_and_hands_files_along(demo: Path) -> None:
    plan = load_chain(demo, "month_end")
    assert plan.values == {"period": "2026-11"}
    assert plan.after("revenue") == ("load_ledger", "load_customers")
    assert plan.after("report_pack") == ("revenue",)
    passed = {(one.writer, one.reader, one.target.shown) for one in plan.handoffs}
    assert passed == {
        ("load_ledger", "revenue", "output/ledger_checked.csv"),
        ("load_customers", "revenue", "output/customers_checked.csv"),
        ("revenue", "report_pack", "output/revenue_2026-11.csv"),
        ("revenue", "report_pack", "output/unmatched_2026-11.csv"),
    }


def test_the_action_reads_and_passes_the_month_to_the_script(demo: Path) -> None:
    action = load_project(demo).actions["close_month"]
    assert action.problem is None
    assert action.chain == "month_end"
    assert command_words(action, "preview", {"period": "2026-11"}) == (
        "python", "scripts/close_month.py", "--dry-run", "--period", "2026-11",
    )
    assert command_words(action, "real", {"period": "2026-11"}) == (
        "python", "scripts/close_month.py", "--period", "2026-11",
    )


# ---------------------------------------------------------------------------
# It gives the figures worked out by hand
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("period", ["2026-11", "2026-10"])
def test_a_real_run_of_the_chain_gives_the_totals_added_up_by_hand(demo: Path, threads: None, period: str) -> None:
    plan = load_chain(demo, "month_end", {"period": period})
    run = run_chain(demo, "month_end", confirm_digest=plan.digest, parameters={"period": period}, echo_steps=False)

    assert run.outcome == "finished"
    assert {member.pipeline: member.outcome for member in run.members} == dict.fromkeys(PIPELINES, "finished")
    totals = _rows(demo / "output" / f"revenue_{period}.csv")
    assert [(row["customer_id"], row["revenue"], row["entries"]) for row in totals] == BY_HAND[period]
    unmatched = _rows(demo / "output" / f"unmatched_{period}.csv")
    assert [row["entry_id"] for row in unmatched] == UNMATCHED_BY_HAND[period]

    # Nothing is lost: the customer totals and the set-aside entries add up to the month in the ledger.
    ledger = [row for row in _rows(demo / "data" / "ledger.csv") if row["posted_on"].startswith(period)]
    shown = sum(Decimal(row["revenue"]) for row in totals) + sum(Decimal(row["amount"]) for row in unmatched)
    assert shown == sum(Decimal(row["amount"]) for row in ledger)

    from openpyxl import load_workbook

    pack = load_workbook(demo / "output" / f"month_end_{period}.xlsx", read_only=True)
    assert pack.sheetnames == ["By customer", "By region", "Unmatched entries"]


# ---------------------------------------------------------------------------
# The action's script, run as the viewer runs it
# ---------------------------------------------------------------------------


def test_the_preview_of_the_action_shows_the_plan_and_writes_nothing(demo: Path, script_env: None) -> None:
    project = load_project(demo)
    action = project.actions["close_month"]
    before = _files(demo)
    record = run_action(
        demo, project.runs_folder, action, "preview", command_words(action, "preview", {"period": "2026-11"})
    )

    assert record.exit_code == 0, record.lines
    assert "  report_pack: output/month_end_2026-11.xlsx" in record.lines
    assert record.lines[-1] == "This was a dry run. Nothing was run and nothing was written."
    # The viewer keeps the preview's own record; the script itself wrote nothing.
    written = _files(demo) - before
    assert written == {"output_files/runs/close_month.action/preview.json"}


def test_a_month_still_to_come_is_refused_before_anything_runs(demo: Path, script_env: None) -> None:
    project = load_project(demo)
    action = project.actions["close_month"]
    record = run_action(
        demo, project.runs_folder, action, "preview", command_words(action, "preview", {"period": "2999-01"})
    )
    assert record.exit_code == 1
    assert record.lines[-1].startswith("Refused: 2999-01 has not started yet.")


@pytest.mark.slow
def test_closing_a_month_records_it_and_a_second_close_is_refused(demo: Path, script_env: None) -> None:
    project = load_project(demo)
    action = project.actions["close_month"]
    words = command_words(action, "real", {"period": "2026-11"})
    closed = demo / "output" / "closed_periods.csv"

    first = run_action(demo, project.runs_folder, action, "real", words)
    assert first.exit_code == 0, first.lines
    assert first.lines[-1] == "2026-11 is closed. The workbook is output/month_end_2026-11.xlsx."
    assert [(row["period"], row["outcome"]) for row in _rows(closed)] == [("2026-11", "finished")]
    assert (demo / "output" / "month_end_2026-11.xlsx").is_file()

    second = run_action(demo, project.runs_folder, action, "real", words)
    assert second.exit_code == 1
    assert second.lines[-1].startswith("Refused: 2026-11 was closed at ")
    assert len(_rows(closed)) == 1
    assert not any(line.startswith("Starting ") for line in second.lines)
