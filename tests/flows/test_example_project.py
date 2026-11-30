"""The lending library demo in examples/library loads, runs, and gives the counts worked out by hand.

The demo is the first thing a new reader runs, so it is held to the library's standard: the project
loads with no problem, every pipeline and the chain load, the action reads, and a real run gives the
counts below, which were made by hand from data/loans.csv. Its action script is run the way the
viewer runs it, through run_action: the preview writes nothing, a real run records the week, and a
second publication of the same week is refused by the script's own check.

Every run happens in a copy of the demo under tmp_path, never in the checkout.
"""

from __future__ import annotations

import csv
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import pytest

from dantron_etl.chains import load_chain, run_chain
from dantron_etl.chains import running as chain_running
from dantron_etl.paths import project_root
from dantron_etl.viewer.actions import command_words, run_action
from dantron_etl.viewer.project import load_entry, load_project

CHECKOUT = project_root(__file__)
EXAMPLE = CHECKOUT / "examples" / "library"
PIPELINES = ("load_loans", "load_members", "loans_by_branch", "report_workbook")
#: The day the counts below were made for. A loan still out with an earlier due date is overdue.
AS_OF = date(2026, 11, 30)

# Each branch's loans, loans still out, and overdue loans, counted by hand from data/loans.csv as of
# 30 November 2026, branches in alphabetical order. In the week of 9 November card 1199 is not on
# the member list, so loan L006 is left out of the counts; member 1104 is listed twice but counted
# once. The week of 16 November has neither oddity, and nothing in it is overdue yet: L014 is due on
# the 30th itself.
BY_HAND = {
    "2026-11-09": [("Central", "4", "1", "1"), ("Hillcrest", "4", "2", "2"), ("Riverside", "3", "1", "1")],
    "2026-11-16": [("Central", "4", "1", "0"), ("Hillcrest", "3", "1", "0"), ("Riverside", "3", "2", "0")],
}
CARD_NOT_FOUND_BY_HAND = {"2026-11-09": ["L006"], "2026-11-16": []}
OVERDUE_BY_HAND = {"2026-11-09": ["L002", "L004", "L009", "L012"], "2026-11-16": []}


@pytest.fixture
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh copy of the demo, as a reader gets it: nothing in output/ but .gitkeep, no saved runs."""
    monkeypatch.delenv("ETL_PROJECT_ROOT", raising=False)
    copy = tmp_path / "library"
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


def _preview(demo: Path, week: str) -> tuple[int | None, tuple[str, ...]]:
    project = load_project(demo)
    action = project.actions["publish_week"]
    record = run_action(demo, project.runs_folder, action, "preview", command_words(action, "preview", {"week": week}))
    return record.exit_code, record.lines


# ---------------------------------------------------------------------------
# It loads
# ---------------------------------------------------------------------------


def test_the_project_loads_with_no_problem(demo: Path) -> None:
    project = load_project(demo)
    assert project.problems == ()
    assert sorted(project.pipelines) == sorted(PIPELINES)
    assert [entry.problem for entry in project.pipelines.values()] == [None] * len(PIPELINES)
    assert list(project.chains) == ["weekly_report"]
    assert project.chains["weekly_report"].problem is None
    assert project.time_zone == "America/New_York"


@pytest.mark.parametrize("name", PIPELINES)
def test_every_pipeline_loads_and_can_be_followed_by_card(demo: Path, name: str) -> None:
    project = load_project(demo)
    entry = project.pipelines[name]
    spec = load_entry(project, entry, as_of=AS_OF)
    assert spec.steps
    assert entry.focus is not None


def test_the_chain_runs_the_loads_first_and_hands_files_along(demo: Path) -> None:
    plan = load_chain(demo, "weekly_report")
    assert plan.values == {"week": date(2026, 11, 9)}
    assert plan.after("loans_by_branch") == ("load_loans", "load_members")
    assert plan.after("report_workbook") == ("loans_by_branch",)
    passed = {(one.writer, one.reader, one.target.shown) for one in plan.handoffs}
    assert passed == {
        ("load_loans", "loans_by_branch", "output/loans_checked.csv"),
        ("load_members", "loans_by_branch", "output/members_checked.csv"),
        ("loans_by_branch", "report_workbook", "output/by_branch_2026-11-09.csv"),
        ("loans_by_branch", "report_workbook", "output/overdue_2026-11-09.csv"),
        ("loans_by_branch", "report_workbook", "output/card_not_found_2026-11-09.csv"),
    }


def test_the_action_reads_and_passes_the_week_to_the_script(demo: Path) -> None:
    action = load_project(demo).actions["publish_week"]
    assert action.problem is None
    assert action.chain == "weekly_report"
    assert command_words(action, "preview", {"week": "2026-11-09"}) == (
        "python", "scripts/publish_week.py", "--dry-run", "--week", "2026-11-09",
    )
    assert command_words(action, "real", {"week": "2026-11-09"}) == (
        "python", "scripts/publish_week.py", "--week", "2026-11-09",
    )


# ---------------------------------------------------------------------------
# It gives the counts worked out by hand
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("week", ["2026-11-09", "2026-11-16"])
def test_a_real_run_of_the_chain_gives_the_counts_made_by_hand(demo: Path, threads: None, week: str) -> None:
    plan = load_chain(demo, "weekly_report", {"week": week})
    run = run_chain(
        demo, "weekly_report", confirm_digest=plan.digest, parameters={"week": week}, echo_steps=False, as_of=AS_OF
    )

    assert run.outcome == "finished"
    assert {member.pipeline: member.outcome for member in run.members} == dict.fromkeys(PIPELINES, "finished")
    counts = _rows(demo / "output" / f"by_branch_{week}.csv")
    assert [(row["branch"], row["loans"], row["still_out"], row["overdue"]) for row in counts] == BY_HAND[week]
    not_found = _rows(demo / "output" / f"card_not_found_{week}.csv")
    assert [row["loan_id"] for row in not_found] == CARD_NOT_FOUND_BY_HAND[week]
    overdue = _rows(demo / "output" / f"overdue_{week}.csv")
    assert [row["loan_id"] for row in overdue] == OVERDUE_BY_HAND[week]

    # Nothing is lost: the counted loans and the unknown-card loans are every loan of the week whose
    # dates are in order. The one loan returned before it was borrowed is set aside, in another week.
    monday = date.fromisoformat(week)
    in_week = [
        row for row in _rows(demo / "data" / "loans.csv")
        if monday <= date.fromisoformat(row["borrowed_on"]) < monday + timedelta(days=7)
        and (not row["returned_on"] or row["returned_on"] >= row["borrowed_on"])
    ]
    assert sum(int(row["loans"]) for row in counts) + len(not_found) == len(in_week)
    assert [row["loan_id"] for row in _rows(demo / "output" / "loans_to_check.csv")] == ["L025"]

    from openpyxl import load_workbook

    workbook = load_workbook(demo / "output" / f"weekly_report_{week}.xlsx", read_only=True)
    assert workbook.sheetnames == ["By branch", "Overdue", "Card not found"]


# ---------------------------------------------------------------------------
# The action's script, run as the viewer runs it
# ---------------------------------------------------------------------------


def test_the_preview_of_the_action_shows_the_plan_and_writes_nothing(demo: Path, script_env: None) -> None:
    before = _files(demo)
    code, lines = _preview(demo, "2026-11-09")

    assert code == 0, lines
    assert "  report_workbook: output/weekly_report_2026-11-09.xlsx" in lines
    assert "  and one line in output/published_weeks.csv" in lines
    assert lines[-1] == "This was a dry run. Nothing was run and nothing was written."
    # The viewer keeps the preview's own record; the script itself wrote nothing.
    assert _files(demo) - before == {"output_files/runs/publish_week.action/preview.json"}


def test_a_week_still_to_come_is_refused_before_anything_runs(demo: Path, script_env: None) -> None:
    later = date(2999, 1, 1)
    monday = later + timedelta(days=(7 - later.weekday()) % 7)
    code, lines = _preview(demo, monday.isoformat())
    assert code == 1
    assert lines[-1].startswith(f"Refused: the week of {monday.isoformat()} has not started yet.")


def test_a_day_that_is_not_a_monday_is_refused(demo: Path, script_env: None) -> None:
    code, lines = _preview(demo, "2026-11-11")
    assert code == 1
    assert lines[-1] == "Refused: 2026-11-11 is a Wednesday. Write the Monday the week starts on, such as 2026-11-09."


@pytest.mark.slow
def test_publishing_a_week_records_it_and_a_second_time_is_refused(demo: Path, script_env: None) -> None:
    project = load_project(demo)
    action = project.actions["publish_week"]
    words = command_words(action, "real", {"week": "2026-11-09"})
    published = demo / "output" / "published_weeks.csv"

    first = run_action(demo, project.runs_folder, action, "real", words)
    assert first.exit_code == 0, first.lines
    assert first.lines[-1] == "The week of 2026-11-09 is published. The workbook is output/weekly_report_2026-11-09.xlsx."
    assert [(row["week"], row["outcome"]) for row in _rows(published)] == [("2026-11-09", "finished")]
    assert (demo / "output" / "weekly_report_2026-11-09.xlsx").is_file()

    second = run_action(demo, project.runs_folder, action, "real", words)
    assert second.exit_code == 1
    assert second.lines[-1].startswith("Refused: the week of 2026-11-09 was published at ")
    assert len(_rows(published)) == 1
    assert not any(line.startswith("Starting ") for line in second.lines)
