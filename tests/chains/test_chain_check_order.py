"""When a chain's checks run, how its hand-offs are printed, and checking a chain with values given.

The rules pinned here, each with its mirror case:

- A check runs as soon as every value it reads is known. One reading only a parameter refuses a
  parameter written wrongly with its own message, before a derived value that cannot read it fails
  with its own error. Mirror: a check reading that derived value still runs after it, so the derived
  value's error comes first there; and a true check lets every derived value be worked out.
- Checks ready together are worked out in file order: the first false one is the one refused.
- Several hand-offs that read the same to a person (one pattern meeting several files a pipeline
  writes) are printed once, in the plan text and on the chain page. Mirror: hand-offs that differ
  are each printed.
- `dantron-etl check` on a chain takes --set NAME=VALUE and --as-of, and checks the chain with them
  as a run given them would load it: a template named from a parameter is refused under the default
  and found under the value given. A malformed --set is refused by name. A pipeline file is refused
  --set and --as-of, which are for a chain.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.chains import ChainError, load_chain
from dantron_etl.cli import main
from dantron_etl.viewer.chain_page import chain_page

MONTH = (
    "parameters:\n"
    "  month: 2026-11\n"
    "derived:\n"
    "  month_end: format_date(month_end(parse_date(concat([month], '-01'), '%Y-%m-%d')), '%Y-%m-%d')\n"
)
WRITTEN_SO = (
    "  month_ok:\n"
    "    check: regex_match([month], '^[0-9]{4}-[0-9]{2}$')\n"
    "    message: month must be written YYYY-MM\n"
)
LATE = (
    "  end_ok:\n"
    "    check: ends_with([month_end], '-30')\n"
    "    message: the month must have 30 days\n"
)


def worked(chain_project: Any, checks: str) -> Any:
    chain_project.source("inbox/ledger.csv")
    chain_project.copy("report", ["inbox/ledger.csv"], "out/r_${rules.month_end}.csv")
    chain_project.chain("c", MONTH + "checks:\n" + checks + "pipelines:\n  - name: report\n")
    return chain_project


def refused(root: Path, parameters: dict[str, Any] | None = None) -> str:
    with pytest.raises(ChainError) as caught:
        load_chain(root, "c", parameters)
    return str(caught.value)


class TestWhenAChecksRuns:
    def test_a_check_on_a_parameter_refuses_it_before_a_derived_value_fails(self, chain_project: Any) -> None:
        message = refused(worked(chain_project, WRITTEN_SO).root, {"month": "Nov 2026"})
        assert "The check month_ok" in message and "month must be written YYYY-MM" in message
        assert "month_end" not in message

    def test_written_after_the_derived_value_it_guards_it_still_runs_first(self, chain_project: Any) -> None:
        # The check's place in the file does not matter: it reads only a parameter.
        worked(chain_project, WRITTEN_SO)
        text = (chain_project.root / "chains" / "c.yaml").read_text(encoding="utf8")
        assert text.index("month_ok") > text.index("month_end:")
        assert "month must be written YYYY-MM" in refused(chain_project.root, {"month": "Nov 2026"})

    def test_mirror_a_check_reading_the_derived_value_runs_after_it(self, chain_project: Any) -> None:
        message = refused(worked(chain_project, LATE).root, {"month": "Nov 2026"})
        assert "The derived value month_end" in message and "gives no value" in message

    def test_mirror_a_true_check_lets_every_value_be_worked_out(self, chain_project: Any) -> None:
        plan = load_chain(worked(chain_project, WRITTEN_SO + LATE).root, "c")
        assert dict(plan.derived) == {"month_end": "2026-11-30"}

    def test_the_late_check_still_refuses_once_its_value_is_known(self, chain_project: Any) -> None:
        message = refused(worked(chain_project, WRITTEN_SO + LATE).root, {"month": "2026-12"})
        assert "The check end_ok" in message and "the month must have 30 days" in message

    def test_checks_ready_together_go_in_file_order(self, chain_project: Any) -> None:
        second = WRITTEN_SO.replace("month_ok", "month_short").replace(
            "'^[0-9]{4}-[0-9]{2}$'", "'^.{7}$'"
        ).replace("month must be written YYYY-MM", "month must be seven characters")
        message = refused(worked(chain_project, second + WRITTEN_SO).root, {"month": "Nov 2026"})
        assert "month must be seven characters" in message and "YYYY-MM" not in message


def two_files_one_pattern(chain_project: Any, reads: str = "out/*.csv") -> Any:
    chain_project.source("inbox/a.csv")
    (chain_project.root / "out").mkdir()
    steps = [
        {"id": "read", "tool": "read_csv", "config": {"path": "inbox/a.csv"}},
        {"id": "one", "tool": "write_csv", "config": {"path": "out/one.csv", "overwrite": True}, "inputs": {"rows": "read.rows"}},
        {"id": "two", "tool": "write_csv", "config": {"path": "out/two.csv", "overwrite": True}, "inputs": {"rows": "read.rows"}},
    ]
    chain_project.pipeline("maker", yaml.safe_dump({"name": "maker", "steps": steps}))
    taker = [
        {"id": "read", "tool": "read_csv", "config": {"paths_matching": reads, "file_column": "file"}},
        {"id": "write", "tool": "write_csv", "config": {"path": "done/all.csv", "overwrite": True}, "inputs": {"rows": "read.rows"}},
    ]
    (chain_project.root / "done").mkdir()
    chain_project.pipeline("taker", yaml.safe_dump({"name": "taker", "steps": taker}))
    chain_project.chain("c", "pipelines:\n  - name: maker\n  - name: taker\n    after: [maker]\n")
    return chain_project


class TestHandOffLines:
    def test_the_same_line_is_printed_once(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        root = two_files_one_pattern(chain_project).root
        assert len(load_chain(root, "c").handoffs) == 2
        monkeypatch.chdir(root)
        assert main(["run", "c"]) == 0
        printed = capsys.readouterr().out
        assert printed.count("maker -> taker: out/*.csv") == 1

    def test_the_chain_page_lists_it_once(self, chain_project: Any) -> None:
        plan = load_chain(two_files_one_pattern(chain_project).root, "c")
        assert plan.handoff_lines() == (("maker", "out/*.csv", "taker"),)
        page = chain_page(plan.project, "c", plan)
        assert page.count("<td>out/*.csv</td>") == 1

    def test_mirror_hand_offs_that_differ_are_each_printed(self, chain_project: Any) -> None:
        # Two reads, each of one file: two lines.
        root = two_files_one_pattern(chain_project).root
        taker = [
            {"id": "a", "tool": "read_csv", "config": {"path": "out/one.csv"}},
            {"id": "b", "tool": "read_csv", "config": {"path": "out/two.csv"}},
            {"id": "both", "tool": "union", "inputs": {"top": "a.rows", "bottom": "b.rows"}},
            {"id": "write", "tool": "write_csv", "config": {"path": "done/all.csv", "overwrite": True}, "inputs": {"rows": "both.rows"}},
        ]
        chain_project.pipeline("taker", yaml.safe_dump({"name": "taker", "steps": taker}))
        lines = load_chain(root, "c").handoff_lines()
        assert lines == (("maker", "out/one.csv", "taker"), ("maker", "out/two.csv", "taker"))


def templated(chain_project: Any) -> Path:
    """A chain whose workbook's template is in a folder named by the parameter 'run', its default a placeholder."""
    from openpyxl import Workbook

    root = chain_project.root
    chain_project.source("inbox/a.csv")
    (root / "out").mkdir()
    (root / "in" / "run-0042").mkdir(parents=True)
    book = Workbook()
    book.active.title = "Cover"
    book.save(root / "in" / "run-0042" / "template.xlsx")
    steps = [
        {"id": "read", "tool": "read_csv", "config": {"path": "inbox/a.csv"}},
        {
            "id": "book",
            "tool": "write_excel",
            "config": {
                "path": "out/r.xlsx",
                "overwrite": True,
                "template": "in/${rules.run}/template.xlsx",
                "sheets": [{"port": "rows", "sheet": "Data"}],
            },
            "inputs": {"rows": "read.rows"},
        },
    ]
    chain_project.pipeline("report", yaml.safe_dump({"name": "report", "steps": steps}))
    chain_project.chain("c", "parameters:\n  run: RUN_ID\npipelines:\n  - name: report\n")
    return root


class TestCheckWithValues:
    def test_the_default_placeholder_is_refused(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.chdir(templated(chain_project))
        assert main(["check", "chains/c.yaml"]) == 1
        assert "in/RUN_ID/template.xlsx" in capsys.readouterr().err

    def test_the_value_given_is_checked(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.chdir(templated(chain_project))
        assert main(["check", "chains/c.yaml", "--set", "run=run-0042"]) == 0
        assert "ok, a chain of 1 pipelines" in capsys.readouterr().out

    def test_a_value_given_that_names_no_template_is_still_refused(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.chdir(templated(chain_project))
        assert main(["check", "chains/c.yaml", "--set", "run=run-0043"]) == 1
        assert "in/run-0043/template.xlsx" in capsys.readouterr().err

    def test_a_malformed_set_is_refused_by_name(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.chdir(templated(chain_project))
        assert main(["check", "chains/c.yaml", "--set", "run"]) == 1
        assert "--set 'run' is not NAME=VALUE" in capsys.readouterr().err

    def test_as_of_gives_today(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        chain_project.source("inbox/ledger.csv")
        chain_project.copy("report", ["inbox/ledger.csv"], "out/r_${rules.day}.csv")
        chain_project.chain(
            "c",
            "derived:\n  day: today()\nchecks:\n  in_2026:\n    check: year([day]) = 2026\n"
            "    message: the day must be in 2026\npipelines:\n  - name: report\n",
        )
        monkeypatch.chdir(chain_project.root)
        assert main(["check", "chains/c.yaml", "--as-of", "2026-11-30"]) == 0
        assert main(["check", "chains/c.yaml", "--as-of", "2025-11-30"]) == 1
        assert "the day must be in 2026" in capsys.readouterr().err

    def test_a_pipeline_file_is_refused_set_and_as_of(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.chdir(templated(chain_project))
        assert main(["check", "pipelines/report.yaml", "--set", "run=run-0042"]) == 1
        assert "--set is for checking a chain" in capsys.readouterr().err
        assert main(["check", "pipelines/report.yaml", "--as-of", "2026-11-30"]) == 1
        assert "--as-of is for checking a chain" in capsys.readouterr().err
