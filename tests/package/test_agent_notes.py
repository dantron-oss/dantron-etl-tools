"""An AI agent is sent to the manual: ``dantron-etl manual``, and the AGENTS.md and CLAUDE.md that
``new`` and ``init`` write.

The manual is the agent's rule book, and it only helps if the agent reads it. So the command prints
it exactly, wherever it is installed and whatever the terminal can show, and the notes an agent reads
first in a project name that command. ``init`` adds the notes to a repo's own AGENTS.md and CLAUDE.md
at the end, keeping every byte already there, and only when they do not send an agent to the manual
already.
"""

import io
import os
import re
import sys
from pathlib import Path

import pytest

import dantron_etl
from dantron_etl.cli import _parser, main
from dantron_etl.viewer.scaffold import agents_section, init_project, write_project

COMMAND = "dantron-etl"
MANUAL = Path(dantron_etl.__file__).with_name("MANUAL.md")
AGENTS = "AGENTS.md"
CLAUDE = "CLAUDE.md"


def call(argv: list[str]) -> int:
    try:
        return main(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)


def subcommands() -> set[str]:
    """The words the command answers to, read from its parser."""
    parser = _parser()
    found: set[str] = set()
    for action in parser._actions:
        choices = getattr(action, "choices", None)
        if isinstance(choices, dict):
            found.update(choices)
    return found


# ---------------------------------------------------------------------------
# The manual command
# ---------------------------------------------------------------------------


class TestManualCommand:
    def test_it_prints_the_manual_exactly(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert call(["manual"]) == 0
        assert capsys.readouterr().out == MANUAL.read_text(encoding="utf-8") + "\n"

    def test_path_prints_where_the_manual_is_and_nothing_else(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert call(["manual", "--path"]) == 0
        out = capsys.readouterr().out
        assert out.count("\n") == 1
        path = Path(out.strip())
        assert path.is_absolute() and path.is_file()
        assert path.read_bytes() == MANUAL.read_bytes()

    @pytest.mark.parametrize("encoding", ["ascii", "cp437", "utf-8"])
    def test_a_terminal_whatever_it_can_show_gets_every_character(
        self, monkeypatch: pytest.MonkeyPatch, encoding: str
    ) -> None:
        text = MANUAL.read_text(encoding="utf-8")
        assert any(ord(character) > 127 for character in text), "the case needs a character outside ASCII"
        raw = io.BytesIO()
        monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding=encoding, write_through=True))
        assert call(["manual"]) == 0
        sys.stdout.flush()
        # A text stream writes each line ending as this system's own, on Windows "\r\n", and the
        # fallback must too: one file, one kind of line ending.
        assert raw.getvalue().decode("utf-8") == (text + "\n").replace("\n", os.linesep)

    def test_on_windows_every_line_ends_the_windows_way_whatever_the_terminal_can_show(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for encoding in ("ascii", "utf-8"):
            raw = io.BytesIO()
            stream = io.TextIOWrapper(raw, encoding=encoding, newline="\r\n", write_through=True)
            monkeypatch.setattr(sys, "stdout", stream)
            assert call(["manual"]) == 0
            sys.stdout.flush()
            printed = raw.getvalue().decode("utf-8")
            assert printed.count("\n") == printed.count("\r\n") > 1000, encoding

    def test_a_reader_that_stops_early_ends_it_quietly(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        class Closed(io.StringIO):
            encoding = "utf-8"

            def write(self, text: str) -> int:
                raise BrokenPipeError(32, "Broken pipe")

            def fileno(self) -> int:
                return held.fileno()

        held = (tmp_path / "stand_in").open("w")
        monkeypatch.setattr(sys, "stdout", Closed())
        try:
            assert call(["manual"]) == 0
        finally:
            held.close()

    def test_the_command_help_tells_an_agent_to_read_it(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert call(["--help"]) == 0
        out = capsys.readouterr().out
        assert f"{COMMAND} manual" in out and "agent" in out.lower()

    def test_the_manual_says_how_to_print_itself(self) -> None:
        text = MANUAL.read_text(encoding="utf-8")
        assert f"`{COMMAND} manual`" in text and f"`{COMMAND} manual --path`" in text


# ---------------------------------------------------------------------------
# What the notes say
# ---------------------------------------------------------------------------


class TestTheNotes:
    def test_every_command_the_section_names_is_one_the_command_answers_to(self) -> None:
        section = agents_section()
        named = set(re.findall(rf"{COMMAND} ([a-z][a-z-]*)", section))
        assert {"manual", "check", "run", "tools", "help", "functions"} <= named
        assert named <= subcommands(), f"the section names commands that do not exist: {named - subcommands()}"

    def test_the_section_is_filled_in_and_sends_the_agent_to_the_manual_first(self) -> None:
        section = agents_section()
        assert "@@" not in section and section.endswith("\n")
        assert section.index(f"{COMMAND} manual") < section.index(f"{COMMAND} check")

    def test_new_writes_agents_md_with_the_section_and_a_claude_md_that_reads_it_in(self, tmp_path: Path) -> None:
        written = write_project(tmp_path / "demo")
        root = tmp_path / "demo"
        assert {root / AGENTS, root / CLAUDE} <= set(written)
        agents = (root / AGENTS).read_text(encoding="utf-8")
        assert agents.endswith(agents_section()) and "@@" not in agents
        claude = (root / CLAUDE).read_text(encoding="utf-8")
        assert "@@" not in claude
        assert "@AGENTS.md" in claude.splitlines(), "Claude reads another file in only from a line of its own"

    def test_new_and_init_write_the_same_notes(self, tmp_path: Path) -> None:
        write_project(tmp_path / "new")
        (tmp_path / "init").mkdir()
        init_project(tmp_path / "init")
        for name in (AGENTS, CLAUDE):
            assert (tmp_path / "init" / name).read_bytes() == (tmp_path / "new" / name).read_bytes(), name


# ---------------------------------------------------------------------------
# init and the notes a repo already has
# ---------------------------------------------------------------------------


class TestInitWithNotesAlreadyThere:
    @pytest.mark.parametrize("name", [AGENTS, CLAUDE])
    @pytest.mark.parametrize("ending", ["\n", "", "\r\n"])
    def test_notes_that_do_not_mention_the_manual_gain_the_section_and_keep_every_byte(
        self, tmp_path: Path, name: str, ending: str
    ) -> None:
        between = "\r\n" if ending == "\r\n" else "\n"
        original = f"# Our repo{between}{between}Use tabs.{ending}".encode()
        (tmp_path / name).write_bytes(original)
        report = init_project(tmp_path)
        after = (tmp_path / name).read_bytes()
        assert after.startswith(original)
        assert after.endswith(agents_section().encode("utf-8"))
        assert after.count(f"{COMMAND} manual --path".encode()) == 1
        lines = after.decode("utf-8").splitlines()
        added = next(number for number, line in enumerate(lines) if line.startswith("<!-- Added by"))
        assert lines[added - 1] == "" and lines[added - 2] == "Use tabs.", "the section starts after a blank line"
        assert tmp_path / name in report.added
        assert tmp_path / name not in report.written + report.skipped

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            (AGENTS, f"Read the manual: `{COMMAND} manual`.\n"),
            (CLAUDE, f"Run {COMMAND} manual first.\n"),
            (CLAUDE, "# Ours\n\n@AGENTS.md\n"),
        ],
        ids=["agents-names-the-command", "claude-names-the-command", "claude-reads-agents-in"],
    )
    def test_notes_that_already_send_an_agent_to_the_manual_are_left_byte_for_byte(
        self, tmp_path: Path, name: str, text: str
    ) -> None:
        (tmp_path / name).write_bytes(text.encode("utf-8"))
        report = init_project(tmp_path)
        assert (tmp_path / name).read_bytes() == text.encode("utf-8")
        assert tmp_path / name in report.skipped

    def test_a_second_run_adds_nothing_more(self, tmp_path: Path) -> None:
        (tmp_path / AGENTS).write_text("# Ours\n", encoding="utf-8")
        (tmp_path / CLAUDE).write_text("# Ours\n", encoding="utf-8")
        init_project(tmp_path)
        before = {name: (tmp_path / name).read_bytes() for name in (AGENTS, CLAUDE)}
        second = init_project(tmp_path)
        assert {name: (tmp_path / name).read_bytes() for name in (AGENTS, CLAUDE)} == before
        assert {tmp_path / AGENTS, tmp_path / CLAUDE} <= set(second.skipped)
        assert second.added == [] and second.written == []

    @pytest.mark.skipif(sys.platform == "win32", reason="making a symbolic link needs extra rights on Windows")
    def test_agents_md_that_links_to_claude_md_gains_the_section_once(self, tmp_path: Path) -> None:
        (tmp_path / CLAUDE).write_text("# Ours\n", encoding="utf-8")
        (tmp_path / AGENTS).symlink_to(CLAUDE)
        init_project(tmp_path)
        assert (tmp_path / CLAUDE).read_text(encoding="utf-8").count(f"{COMMAND} manual --path") == 1

    def test_the_command_says_what_it_added_to_the_notes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / AGENTS).write_text("# Ours\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        assert call(["init"]) == 0
        out = capsys.readouterr().out
        added = out.split("Added to:\n", 1)[1]
        line = next(line for line in added.splitlines() if line.strip().startswith(AGENTS))
        assert "manual" in line and "viewer target" not in line
