"""Reading a project's env file: what a line may hold, and refusals that never show a value.

Rules pinned here, each with its mirror:

- ``NAME=value`` is read; ``export NAME=value`` is the same. Spaces around ``=`` are dropped, and
  spaces inside an unquoted value are kept.
- A blank line or a ``#`` line is skipped; a ``#`` with a space before it ends an unquoted value,
  and a ``#`` with none is part of it.
- A single-quoted value is kept exactly. A double-quoted value reads ``\\n``, ``\\"`` and ``\\\\``; any
  other backslash stays as written. ``${OTHER}`` is never filled in.
- A line that is not a variable, a bad name, an open quote and text after a closing quote are each
  refused by the file and the line number, and the message never holds the line's text.
- A name written twice is refused with both line numbers; written once it is read.
- A file that is not UTF-8 is refused by name; a UTF-8 byte-order mark is read past.
- ``apply_env_file`` sets a variable the environment lacks and keeps one it has, even an empty one.
  A missing file and a refused line set nothing at all.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dantron_etl.viewer.env_file import EnvFileError, apply_env_file, read_env_file

SECRET = "s3cr3t-Pa55w0rd"


def env(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".env"
    path.write_bytes(text.encode("utf-8"))
    return path


@pytest.mark.parametrize(
    ("line", "value"),
    [
        ("DB_URL=sqlite:///data.db", "sqlite:///data.db"),
        ("export DB_URL=sqlite:///data.db", "sqlite:///data.db"),
        ("  DB_URL   =   two words  ", "two words"),
        ("DB_URL=", ""),
        ("DB_URL=value # a comment", "value"),
        ("DB_URL=value#not-a-comment", "value#not-a-comment"),
        ("DB_URL= # only a comment", ""),
        ("DB_URL='kept # exactly \\n'", "kept # exactly \\n"),
        ('DB_URL="line one\\nline two"', "line one\nline two"),
        ('DB_URL="a \\"quoted\\" word and a \\\\ backslash"', 'a "quoted" word and a \\ backslash'),
        ('DB_URL="other \\t stays"', "other \\t stays"),
        ('DB_URL="value" # a comment after the quote', "value"),
        ("DB_URL=${OTHER}/more", "${OTHER}/more"),
        ('DB_URL="${OTHER}"', "${OTHER}"),
        ("DB_URL=it's", "it's"),
        ("_under_score1=x", "x"),
    ],
)
def test_a_line_is_read_as_written(tmp_path: Path, line: str, value: str) -> None:
    assert read_env_file(env(tmp_path, f"{line}\n")) == {line.split("=")[0].replace("export", "").strip(): value}


def test_blank_lines_and_comments_are_skipped_and_order_is_kept(tmp_path: Path) -> None:
    path = env(tmp_path, "\n# a comment\nB=2\n\n   # indented comment\nA=1\r\nC=3")
    assert list(read_env_file(path).items()) == [("B", "2"), ("A", "1"), ("C", "3")]


def test_a_byte_order_mark_is_read_past(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_bytes(b"\xef\xbb\xbfA=1\n")
    assert read_env_file(path) == {"A": "1"}


@pytest.mark.parametrize(
    "line",
    [
        SECRET,
        f"export {SECRET}",
        f"1BAD={SECRET}",
        f"BAD-NAME={SECRET}",
        f"has space={SECRET}",
        f"={SECRET}",
        f"A='{SECRET}",
        f'A="{SECRET}',
        f'A="{SECRET}" trailing',
        f"A='{SECRET}' trailing",
        f'A="{SECRET}\\"',
    ],
)
def test_a_line_that_is_not_a_variable_is_refused_by_line_number_without_its_text(tmp_path: Path, line: str) -> None:
    path = env(tmp_path, f"# first\nGOOD=1\n{line}\n")
    with pytest.raises(EnvFileError) as refused:
        read_env_file(path)
    message = str(refused.value)
    assert "line 3" in message and str(path) in message
    assert SECRET not in message
    assert line not in message


def test_a_name_written_twice_is_refused_with_both_lines_and_no_value(tmp_path: Path) -> None:
    path = env(tmp_path, f"A={SECRET}\nB=2\nA={SECRET}x\n")
    with pytest.raises(EnvFileError) as refused:
        read_env_file(path)
    message = str(refused.value)
    assert "line 1" in message and "line 3" in message and " A " in message
    assert SECRET not in message


def test_names_written_once_each_are_read(tmp_path: Path) -> None:
    assert read_env_file(env(tmp_path, "A=1\nB=1\n")) == {"A": "1", "B": "1"}


def test_a_file_that_is_not_utf8_is_refused_without_its_bytes(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_bytes(b"A=caf\xe9\n")
    with pytest.raises(EnvFileError, match="not UTF-8"):
        read_env_file(path)


class TestApply:
    def test_a_variable_not_set_is_set_and_one_set_keeps_its_value(self, tmp_path: Path) -> None:
        path = env(tmp_path, "NEW=from-file\nOLD=from-file\nEMPTY=from-file\n")
        environ = {"OLD": "from-environment", "EMPTY": ""}
        found = apply_env_file(path, ".env", environ)
        assert environ == {"NEW": "from-file", "OLD": "from-environment", "EMPTY": ""}
        assert found is not None
        assert found.from_file == ("NEW",) and found.kept == ("OLD", "EMPTY")
        assert found.shown == ".env"

    def test_what_it_returns_holds_no_value(self, tmp_path: Path) -> None:
        found = apply_env_file(env(tmp_path, f"A={SECRET}\n"), ".env", {})
        assert SECRET not in repr(found)

    def test_no_file_named_does_nothing(self) -> None:
        environ: dict[str, str] = {}
        assert apply_env_file(None, "", environ) is None
        assert environ == {}

    def test_a_missing_file_is_refused_and_sets_nothing(self, tmp_path: Path) -> None:
        environ: dict[str, str] = {}
        with pytest.raises(EnvFileError) as refused:
            apply_env_file(tmp_path / ".env", ".env", environ)
        assert "Create it" in str(refused.value) and "--no-env-file" in str(refused.value)
        assert environ == {}

    def test_a_refused_line_sets_nothing_not_even_the_lines_before_it(self, tmp_path: Path) -> None:
        environ: dict[str, str] = {}
        with pytest.raises(EnvFileError):
            apply_env_file(env(tmp_path, "A=1\nB=2\nnot a variable\n"), ".env", environ)
        assert environ == {}
