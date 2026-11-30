"""Publish one week's lending report: check the week, run the weekly_report chain, and record it.

The viewer starts this script from the "Publish the week's report" action. It runs from a terminal too:

    python scripts/publish_week.py --week 2026-11-09 --dry-run   # the checks and the plan; nothing runs
    python scripts/publish_week.py --week 2026-11-09             # the checks, then the chain for real

It shows the shape a real project's script takes:

1. Checks before the run. The week must be written as its Monday, must have started, and must not
   have been published already.
2. The run itself: the weekly_report chain, through the library's Python API, with the week as its
   `week` parameter.
3. A record after the run: one line in output/published_weeks.csv saying which week, when, and how
   the run ended.

The script never changes a count. Every count is made by the chain's pipelines, where each step can
be opened in the viewer. This script only decides whether they run, and writes down that they did.
"""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dantron_etl import project_root
from dantron_etl.chains import ChainError, load_chain, run_chain

ROOT = project_root(__file__)
CHAIN = "weekly_report"
#: One line per publication: the week, when the run ended, and how. Lines are only ever added.
PUBLISHED = ROOT / "output" / "published_weeks.csv"
COLUMNS = ("week", "published_at", "outcome")


def main() -> int:
    asked = argparse.ArgumentParser(description="Publish one week's lending report: run the chain for it and record it.")
    asked.add_argument("--week", required=True, help="the Monday the week starts on, written 2026-11-09")
    asked.add_argument("--dry-run", action="store_true", help="make the checks and show the plan; run nothing")
    arguments = asked.parse_args()
    week = arguments.week

    # 1. The checks before the run: first that the week is written as its Monday.
    problem = badly_written(week)
    if problem:
        print(f"Refused: {problem}")
        return 1

    # The plan: the chain loaded with this week. It refuses a chain that cannot run as written.
    try:
        plan = load_chain(ROOT, CHAIN, {"week": week})
    except ChainError as error:
        print(f"Refused: {error}")
        return 1
    zone = ZoneInfo(plan.project.time_zone or "UTC")

    # Then that the week has started and has not been published already.
    problem = refusal(week, datetime.now(zone).date())
    if problem:
        print(f"Refused: {problem}")
        return 1
    print(f"Checks passed: the week of {week} has started and has not been published.")

    if arguments.dry_run:
        print(f"Publishing it runs the chain '{CHAIN}' in this order: {', '.join(plan.order)}.")
        print("It will write:")
        for member in plan.order:
            for write in plan.members[member].write_list:
                print(f"  {member}: {shown(write.target)}")
        print(f"  and one line in {shown(PUBLISHED)}")
        print("This was a dry run. Nothing was run and nothing was written.")
        return 0

    # 2. The run. The digest is the plan's own: if a pipeline changed since it was loaded, the run is refused.
    print(f"Publishing the week of {week}.")
    try:
        result = run_chain(
            ROOT, CHAIN, confirm_digest=plan.digest, parameters={"week": week}, report=lambda line: print(line, flush=True)
        )
    except ChainError as error:
        print(f"Refused: {error}")
        return 1

    # 3. The record after the run, kept whether the run finished or not.
    record(week, datetime.now(zone), result.outcome)
    print()
    print(f"The week of {week}: the chain {result.outcome}.")
    for member in result.members:
        print(f"  {member.pipeline}: {member.outcome}")
    print(f"Recorded in {shown(PUBLISHED)}.")
    if result.outcome != "finished":
        print("The week is not published. Look at the failed pipeline in the viewer, put it right, and publish again.")
        return 1
    print(f"The week of {week} is published. The workbook is output/weekly_report_{week}.xlsx.")
    return 0


def badly_written(week: str) -> str | None:
    """Why ``week`` is not a week written as its Monday, or None when it is."""
    try:
        monday = date.fromisoformat(week) if len(week) == 10 else None
    except ValueError:
        monday = None
    if monday is None:
        return f"{week!r} is not a date. Write the Monday the week starts on, such as 2026-11-09."
    if monday.isoweekday() != 1:
        return f"{week} is a {monday:%A}. Write the Monday the week starts on, such as 2026-11-09."
    return None


def refusal(week: str, today: date) -> str | None:
    """Why the week starting ``week`` may not be published ``today``, or None when it may."""
    if date.fromisoformat(week) > today:
        return f"the week of {week} has not started yet. Today is {today.isoformat()}."
    for line in published_lines():
        if line["week"] == week and line["outcome"] == "finished":
            return (
                f"the week of {week} was published at {line['published_at']}. A published week is not run "
                f"again, because its report has gone to the branches. To publish it again on purpose, "
                f"remove its line from {shown(PUBLISHED)} first."
            )
    return None


def shown(target: str | Path) -> str:
    """A file, as a path from the project folder with forward slashes when it is inside it."""
    path = Path(target)
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.as_posix()


def published_lines() -> list[dict[str, str]]:
    """The lines of the publishing record, oldest first. None yet is an empty list."""
    if not PUBLISHED.exists():
        return []
    with PUBLISHED.open(newline="", encoding="utf-8") as opened:
        return list(csv.DictReader(opened))


def record(week: str, when: datetime, outcome: str) -> None:
    """Add one line to the publishing record, writing its header first when the file is new."""
    new = not PUBLISHED.exists()
    with PUBLISHED.open("a", newline="", encoding="utf-8") as opened:
        writer = csv.writer(opened)
        if new:
            writer.writerow(COLUMNS)
        writer.writerow((week, when.isoformat(timespec="seconds"), outcome))


if __name__ == "__main__":
    sys.exit(main())
