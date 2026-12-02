"""show_message in a run: the preview runs it, the command prints its lines last, and the page shows them.

The rules pinned here, each with its mirror case:

- **A preview runs it**, because it writes nothing; a writer beside it is still held back.
- **A real run does not list it among what it writes**; the writer beside it is listed.
- **A pipeline may end in it**: it is not a dead end.
- **The command prints a block per show_message step after the run's other output**, in run order:
  the step id, its title if it has one, and its lines. Preview and real run alike; title and none.
- **A run that stops prints no messages**, even from a show_message step that ran before it stopped.
- **The printed title and lines carry no control characters**, so a value cannot rewrite the terminal.
- **The run page shows a Messages section when the run finished**, not when it stopped, and not when
  the pipeline keeps no rows. A pipeline with no show_message step has none.
- **run.json does not hold the lines**: they are on the step's `shown` port, kept with the run.
- **The whole worked shape runs**: group_by and formula build '3 invoices due; total 1,234.56'.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from dantron_etl import load_pipeline
from dantron_etl.cli import main
from dantron_etl.preview import PAGE_NAME
from dantron_etl.viewer.messages import Message, messages_text
from dantron_etl.viewer.project import load_entry, load_project
from dantron_etl.viewer.runs import RUN_FILE, execute, preview_plan, writes

NAME = "due"
LINE = "concat(format_number([invoices], 0, ',', '.'), ' invoices due; total ', format_number([total], 2, ',', '.'))"


def pipeline_text(*, title: str | None = "Invoices due", fail: bool = False, writer: bool = True) -> str:
    steps = [
        {"id": "read", "tool": "read_csv", "config": {"path": "pipelines/due/invoices.csv"}},
        {
            "id": "total",
            "tool": "group_by",
            "config": {"aggregations": [
                {"name": "invoices", "function": "count"},
                {"name": "total", "function": "sum", "value": "[amount]"},
            ]},
            "inputs": {"rows": "read.rows"},
        },
        {"id": "word", "tool": "formula", "config": {"columns": [{"name": "line", "value": LINE}]}, "inputs": {"rows": "total.rows"}},
        {"id": "summary", "tool": "show_message", "config": {"column": "line", **({"title": title} if title else {})},
         "inputs": {"rows": "word.rows"}},
        {"id": "each", "tool": "show_message", "config": {"column": "party"}, "inputs": {"rows": "read.rows"}},
    ]
    if fail:
        steps.append({"id": "check", "tool": "assert_rows", "config": {"predicate": "[amount] < 0"}, "inputs": {"rows": "read.rows"}})
    if writer:
        steps.append({"id": "save", "tool": "write_csv", "config": {"path": "out/due.csv", "overwrite": True}, "inputs": {"rows": "read.rows"}})
    import yaml

    return yaml.safe_dump({"name": "Invoices due", "steps": steps}, sort_keys=False)


def make_project(root: Path, *, settings: str = "", parties: tuple[str, ...] = ("Partner A", "Partner B", "Partner C"), **options: Any) -> Path:
    (root / "etl-project.yaml").write_text(settings, encoding="utf8")
    (root / "pipelines" / NAME).mkdir(parents=True)
    (root / "out").mkdir()
    (root / "pipelines" / f"{NAME}.yaml").write_text(pipeline_text(**options), encoding="utf8")
    amounts = ["1000.00", "200.00", "34.56"]
    rows = ["party,amount", *(f"{party},{amount}" for party, amount in zip(parties, amounts, strict=True))]
    (root / "pipelines" / NAME / "invoices.csv").write_bytes(("\n".join(rows) + "\n").encode("utf8"))
    return root


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return make_project(tmp_path)


def printed(capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    captured = capsys.readouterr()
    return captured.out, captured.err


def loaded_spec(root: Path) -> Any:
    project = load_project(root)
    return load_entry(project, project.pipelines[NAME])


SUMMARY = "Message from step summary: Invoices due\n  3 invoices due; total 1,234.56"
EACH = "Message from step each\n  Partner A\n  Partner B\n  Partner C"


class TestWhatRuns:
    def test_a_preview_runs_it_and_still_holds_the_writer_back(self, project: Path) -> None:
        plan = preview_plan(loaded_spec(project))
        assert "summary" in plan.runs and "each" in plan.runs
        assert plan.held_back == ("save",)

    def test_a_real_run_lists_the_writer_and_not_it(self, project: Path) -> None:
        assert [write.step for write in writes(loaded_spec(project), project)] == ["save"]

    def test_a_pipeline_may_end_in_it(self) -> None:
        spec = load_pipeline({"name": "ends", "steps": [
            {"id": "list", "tool": "list_to_rows", "config": {"values": ["a"], "column": "line"}},
            {"id": "say", "tool": "show_message", "config": {"column": "line"}, "inputs": {"rows": "list.rows"}},
        ]})
        assert spec.order() == ("list", "say")


class TestTheCommand:
    def test_a_preview_prints_each_block_after_the_run_in_run_order(self, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert main(["run", NAME]) == 0
        out, _ = printed(capsys)
        order = loaded_spec(project).order()
        first, second = (SUMMARY, EACH) if order.index("summary") < order.index("each") else (EACH, SUMMARY)
        assert out.endswith(f"{first}\n{second}\n")
        # After the run's own lines: the last of them names where the run is saved.
        assert out.index("The run is saved in") < out.index("Message from step")

    def test_a_real_run_prints_them_too(self, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert main(["run", NAME, "--write", "--yes"]) == 0
        out, _ = printed(capsys)
        assert SUMMARY in out and EACH in out
        assert out.index("The run is saved in") < out.index("Message from step")
        assert (project / "out" / "due.csv").is_file()

    def test_with_no_title_the_heading_names_only_the_step(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                         capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.chdir(tmp_path)
        make_project(tmp_path, title=None)
        assert main(["run", NAME]) == 0
        out, _ = printed(capsys)
        assert "Message from step summary\n  3 invoices due; total 1,234.56\n" in out
        assert "Message from step summary:" not in out

    @pytest.mark.parametrize("how", [["run", NAME], ["run", NAME, "--write", "--yes"]], ids=["preview", "real"])
    def test_a_run_that_stops_prints_no_messages(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str], how: list[str]) -> None:
        monkeypatch.chdir(tmp_path)
        make_project(tmp_path, fail=True)
        assert main(how) == 1
        out, err = printed(capsys)
        assert "The run stopped at step check" in err
        assert "Message from step" not in out + err
        assert "total 1,234.56" not in out + err

    def test_a_control_character_in_a_line_or_the_title_is_not_printed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                       capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.chdir(tmp_path)
        make_project(tmp_path, title="Due\x1b[2J now", parties=("\x1b[31mPartner A\x1b[0m", "Partner\x07 B", "Partner C"))
        assert main(["run", NAME]) == 0
        out, _ = printed(capsys)
        assert "\x1b" not in out and "\x07" not in out
        assert "Message from step summary: Due[2J now" in out
        assert "  [31mPartner A[0m\n  Partner B\n" in out


class TestTheRecordAndThePage:
    def test_the_record_carries_the_messages_and_run_json_does_not(self, project: Path) -> None:
        loaded = load_project(project)
        record = execute(loaded, loaded.pipelines[NAME], "preview")
        assert record.outcome == "finished"
        by_step = {message.step: message for message in record.messages}
        assert by_step["summary"] == Message("summary", "Invoices due", ("3 invoices due; total 1,234.56",))
        assert by_step["each"].lines == ("Partner A", "Partner B", "Partner C")
        saved = (record.directory / RUN_FILE).read_text(encoding="utf8")
        assert "total 1,234.56" not in saved and "messages" not in json.loads(saved)

    def test_a_stopped_run_carries_none(self, tmp_path: Path) -> None:
        make_project(tmp_path, fail=True)
        loaded = load_project(tmp_path)
        record = execute(loaded, loaded.pipelines[NAME], "preview")
        assert record.outcome == "failed"
        assert record.messages == ()

    def test_the_page_shows_a_messages_section_when_the_run_finished(self, project: Path) -> None:
        loaded = load_project(project)
        record = execute(loaded, loaded.pipelines[NAME], "preview")
        page = (record.directory / PAGE_NAME).read_text(encoding="utf8")
        section = page[page.index('<section class="messages"'):]
        section = section[: section.index("</section>")]
        assert "<code>summary</code> Invoices due" in section
        assert "<pre>3 invoices due; total 1,234.56</pre>" in section
        assert "<pre>Partner A\nPartner B\nPartner C</pre>" in section

    def test_a_stopped_run_has_no_messages_section(self, tmp_path: Path) -> None:
        make_project(tmp_path, fail=True)
        loaded = load_project(tmp_path)
        record = execute(loaded, loaded.pipelines[NAME], "preview")
        page = (record.directory / PAGE_NAME).read_text(encoding="utf8")
        assert 'class="messages"' not in page
        assert "total 1,234.56" not in page

    def test_a_pipeline_that_keeps_no_rows_has_no_messages_section(self, tmp_path: Path) -> None:
        make_project(tmp_path, settings=f"pipelines:\n  {NAME}:\n    save_rows: false\n")
        loaded = load_project(tmp_path)
        record = execute(loaded, loaded.pipelines[NAME], "preview")
        assert record.outcome == "finished" and record.rows_saved is False
        page = (record.directory / PAGE_NAME).read_text(encoding="utf8")
        assert 'class="messages"' not in page and "total 1,234.56" not in page

    def test_a_title_is_escaped_on_the_page(self, tmp_path: Path) -> None:
        make_project(tmp_path, title="<b>Due</b>")
        loaded = load_project(tmp_path)
        page = (execute(loaded, loaded.pipelines[NAME], "preview").directory / PAGE_NAME).read_text(encoding="utf8")
        assert "&lt;b&gt;Due&lt;/b&gt;" in page and "<b>Due</b>" not in page


class TestText:
    def test_blocks_follow_one_another_and_indent_when_asked(self) -> None:
        found = (Message("a", "Title", ("one", "two")), Message("b", None, ()))
        assert messages_text(found) == "Message from step a: Title\n  one\n  two\nMessage from step b"
        assert messages_text(found, indent="  ").splitlines()[0] == "  Message from step a: Title"
        assert messages_text(()) == ""
