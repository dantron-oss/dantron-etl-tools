"""Who uses a chain's value, as the plan, the chain page and the page's plan say it.

The rules pinned here, each with its mirror case:

- A derived value lists only the pipelines that write ``${rules.<name>}`` themselves, then "read by"
  the derived values and checks that read it. A helper read only by other derived values says
  "read by ...", not every pipeline those reach. The mirror: a derived value a pipeline names and a
  derived value reads says both.
- A parameter and a taken value still list every pipeline they reach, directly or through a derived
  value: that tells a person what changing one affects.
- ``ChainPlan.users`` keeps its meaning (through derived values), which the hand-off checks use.
"""

from datetime import date
from typing import Any

import pytest
import yaml

from dantron_etl.chains import load_chain
from dantron_etl.cli import main
from dantron_etl.viewer.chain_page import chain_page
from dantron_etl.viewer.chain_web import chain_plan

HEAD = (
    "parameters:\n"
    "  period: 2026-01-15\n"
    "derived:\n"
    "  month_start: month_start([period])\n"
    "  period_end: month_end([month_start])\n"
    "  period_start: '[month_start]'\n"
    "checks:\n"
    "  in_order:\n"
    "    check: '[period_end] > [period_start]'\n"
    "    message: The period must end after it starts.\n"
)


def project(chain_project: Any, head: str = HEAD, first: str = "out/a_${rules.period_end}.csv") -> Any:
    chain_project.source("inbox/ledger.csv")
    chain_project.copy("p1", ["inbox/ledger.csv"], first)
    chain_project.copy("p2", ["inbox/ledger.csv"], "out/b_${rules.period_start}.csv")
    chain_project.chain("c", head + "pipelines:\n  - name: p1\n  - name: p2\n")
    return chain_project


def plan_text(chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> str:
    monkeypatch.chdir(chain_project.root)
    assert main(["run", "c"]) == 0
    return capsys.readouterr().out


class TestTheText:
    def test_a_helper_says_read_by_and_not_every_pipeline(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        text = plan_text(project(chain_project), monkeypatch, capsys)
        assert "  month_start: 2026-01-01 = month_start([period]), read by period_end, period_start\n" in text
        assert "  period_end: 2026-01-31 = month_end([month_start]), used by p1; read by in_order\n" in text
        assert "  period_start: 2026-01-01 = [month_start], used by p2; read by in_order\n" in text

    def test_mirror_a_derived_value_a_pipeline_names_and_a_derived_value_reads_says_both(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        text = plan_text(project(chain_project, first="out/a_${rules.period_end}_${rules.month_start}.csv"), monkeypatch, capsys)
        assert "  month_start: 2026-01-01 = month_start([period]), used by p1; read by period_end, period_start\n" in text

    def test_a_parameter_still_lists_every_pipeline_it_reaches(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        text = plan_text(project(chain_project), monkeypatch, capsys)
        assert "  period: 2026-01-15, used by p1, p2\n" in text

    def test_a_taken_value_still_lists_every_pipeline_it_reaches(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        target = chain_project.root / "inbox" / "dates.csv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"as_at\n2026-03-20\n")
        steps = [
            {"id": "read_0", "tool": "read_csv", "config": {"path": "inbox/dates.csv"}},
            {"id": "write", "tool": "write_csv", "config": {"path": "out/as_at.csv", "overwrite": True, "make_folders": True},
             "inputs": {"rows": "read_0.rows"}},
        ]
        chain_project.pipeline("find", yaml.safe_dump({"name": "find", "steps": steps}, sort_keys=False))
        chain_project.source("inbox/ledger.csv")
        chain_project.copy("p1", ["inbox/ledger.csv"], "out/a_${rules.next_day}.csv")
        chain_project.chain(
            "c",
            "from_pipelines:\n  as_at:\n    pipeline: find\n    file: out/as_at.csv\n    column: as_at\n"
            "    example: 2026-03-14\nderived:\n  next_day: add_days([as_at], 1)\n"
            "pipelines:\n  - name: find\n  - name: p1\n    after: [find]\n",
        )
        text = plan_text(chain_project, monkeypatch, capsys)
        assert "checked with 2026-03-14, used by p1\n" in text
        assert "  next_day: 2026-03-15 = add_days([as_at], 1), used by p1\n" in text


class TestThePage:
    def test_the_page_says_it_as_the_text_does(self, chain_project: Any) -> None:
        page = chain_page(project(chain_project).project(), "c")
        assert (
            '<tr class="derived" data-value="month_start"><td><code>month_start</code></td><td>2026-01-01'
            '<p class="note">worked out from <code>month_start([period])</code></p></td>'
            "<td>read by period_end, period_start</td></tr>"
        ) in page
        assert "<td>p1; read by in_order</td>" in page
        assert "<td><code>period</code></td><td>2026-01-15</td><td>p1, p2</td>" in page

    def test_the_pages_plan_gives_used_by_and_read_by(self, chain_project: Any) -> None:
        shown = chain_plan(project(chain_project).project(), "c", {})
        by_name = {one["name"]: one for one in shown["derived"]}
        assert by_name["month_start"]["used_by"] == [] and by_name["month_start"]["read_by"] == ["period_end", "period_start"]
        assert by_name["period_end"]["used_by"] == ["p1"] and by_name["period_end"]["read_by"] == ["in_order"]


class TestUsersKeepsItsMeaning:
    def test_users_still_reaches_through_derived_values(self, chain_project: Any) -> None:
        plan = load_chain(project(chain_project).root, "c")
        assert plan.users("month_start") == ("p1", "p2")
        assert plan.users("period") == ("p1", "p2")
        assert plan.named_by("month_start") == ()
        assert plan.derived["period_end"] == date(2026, 1, 31)
