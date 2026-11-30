"""Close one month: check it may be closed, run the month_end chain, and record the close.

The viewer starts this script from the "Close a month" action. It runs from a terminal too:

    python scripts/close_month.py --period 2026-11 --dry-run   # the checks and the plan; nothing runs
    python scripts/close_month.py --period 2026-11             # the checks, then the chain for real

It shows the shape a real project's script takes:

1. Checks before the run. A month still to come is refused, and so is a month already closed.
2. The run itself: the month_end chain, through the library's Python API, with the month as its
   `period` parameter.
3. A record after the run: one line in output/closed_periods.csv saying which month, when, and how
   the run ended.

The script never changes a figure. Every figure is made by the chain's pipelines, where each step
can be opened in the viewer. This script only decides whether they run, and writes down that they did.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dantron_etl import project_root
from dantron_etl.chains import ChainError, load_chain, run_chain

ROOT = project_root(__file__)
CHAIN = "month_end"
#: One line per close: the month, when the run ended, and how. Lines are only ever added.
CLOSED = ROOT / "output" / "closed_periods.csv"
COLUMNS = ("period", "closed_at", "outcome")


def main() -> int:
    asked = argparse.ArgumentParser(description="Close one month: run the month_end chain for it and record it.")
    asked.add_argument("--period", required=True, help="the month to close, written 2026-11")
    asked.add_argument("--dry-run", action="store_true", help="make the checks and show the plan; run nothing")
    arguments = asked.parse_args()
    period = arguments.period

    # The plan: the chain loaded with this month. It refuses a chain that cannot run as written.
    try:
        plan = load_chain(ROOT, CHAIN, {"period": period})
    except ChainError as error:
        print(f"Refused: {error}")
        return 1
    now = datetime.now(ZoneInfo(plan.project.time_zone or "UTC"))

    # 1. The checks before the run.
    problem = refusal(period, now)
    if problem:
        print(f"Refused: {problem}")
        return 1
    print(f"Checks passed: {period} is not still to come and has not been closed.")

    if arguments.dry_run:
        print(f"Closing {period} runs the chain '{CHAIN}' in this order: {', '.join(plan.order)}.")
        print("It will write:")
        for member in plan.order:
            for write in plan.members[member].write_list:
                print(f"  {member}: {shown(write.target)}")
        print(f"  and one line in {CLOSED.relative_to(ROOT).as_posix()}")
        print("This was a dry run. Nothing was run and nothing was written.")
        return 0

    # 2. The run. The digest is the plan's own: if a pipeline changed since it was loaded, the run is refused.
    print(f"Closing {period}.")
    try:
        result = run_chain(
            ROOT, CHAIN, confirm_digest=plan.digest, parameters={"period": period}, report=lambda line: print(line, flush=True)
        )
    except ChainError as error:
        print(f"Refused: {error}")
        return 1

    # 3. The record after the run, kept whether the run finished or not.
    record(period, datetime.now(ZoneInfo(plan.project.time_zone or "UTC")), result.outcome)
    print()
    print(f"{period}: the chain {result.outcome}.")
    for member in result.members:
        print(f"  {member.pipeline}: {member.outcome}")
    print(f"Recorded in {CLOSED.relative_to(ROOT).as_posix()}.")
    if result.outcome != "finished":
        print(f"{period} is not closed. Look at the failed pipeline in the viewer, put it right, and close it again.")
        return 1
    print(f"{period} is closed. The workbook is output/month_end_{period}.xlsx.")
    return 0


def refusal(period: str, now: datetime) -> str | None:
    """Why ``period`` may not be closed now, or None when it may."""
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        return f"{period!r} is not a month. Write it as 2026-11."
    this_month = now.strftime("%Y-%m")
    if period > this_month:
        return f"{period} has not started yet. It is {this_month} now."
    for line in closed_lines():
        if line["period"] == period and line["outcome"] == "finished":
            return (
                f"{period} was closed at {line['closed_at']}. A closed month is not run again, because its "
                f"figures have been sent. To close it again on purpose, remove its line from "
                f"{CLOSED.relative_to(ROOT).as_posix()} first."
            )
    return None


def shown(target: str) -> str:
    """A file the chain writes, as a path from the project folder when it is inside it."""
    path = Path(target)
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else target


def closed_lines() -> list[dict[str, str]]:
    """The lines of the closing record, oldest first. None yet is an empty list."""
    if not CLOSED.exists():
        return []
    with CLOSED.open(newline="", encoding="utf-8") as opened:
        return list(csv.DictReader(opened))


def record(period: str, when: datetime, outcome: str) -> None:
    """Add one line to the closing record, writing its header first when the file is new."""
    new = not CLOSED.exists()
    with CLOSED.open("a", newline="", encoding="utf-8") as opened:
        writer = csv.writer(opened)
        if new:
            writer.writerow(COLUMNS)
        writer.writerow((period, when.isoformat(timespec="seconds"), outcome))


if __name__ == "__main__":
    sys.exit(main())
