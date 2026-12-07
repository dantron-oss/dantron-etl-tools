"""The project's env file: environment variables the command reads from a file before it runs anything.

``env_file: .env`` in ``etl-project.yaml`` names the file. The command reads it once, when it starts,
and puts each variable into its own environment. Steps, a chain's pipelines and the project's actions
all run with that environment, so they see the variables too.

- A variable already set in the environment wins. The file never replaces it.
- Only the command reads the file. The Python API, a scheduler and the flow Prefect runs never do:
  they bring their own environment.
- A value is never shown, printed or saved. A refusal names the file and the line, never what the
  line holds, because it may hold a password.

The file is plain ``NAME=value`` lines. See :func:`read_env_file` for what a line may hold.

Why: docs/design/database.md#the-env-file
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import MutableMapping
from dataclasses import dataclass
from pathlib import Path

from .project import ENV_FILE
from .project_settings import SETTINGS_FILE, ProjectError

__all__ = ["ENV_FILE", "EnvFileError", "EnvFileRead", "apply_env_file", "read_env_file", "refuse_tracked"]

#: The option that skips the file, on every command that would read it.
SKIP_OPTION = "--no-env-file"

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_EXPORT = re.compile(r"export\s+")
#: What a backslash means inside double quotes. Any other backslash is kept as it is written.
_ESCAPES = {"n": "\n", '"': '"', "\\": "\\"}


class EnvFileError(ProjectError):
    """The env file cannot be used. The message names the file and the line, never a value."""


@dataclass(frozen=True)
class EnvFileRead:
    """What reading the env file did: the variables it set, and the ones the environment already had.

    Names only. A value is never kept here.
    """

    path: Path
    #: The setting as written, such as '.env', for messages and the viewer.
    shown: str
    #: The variables the file put into the environment.
    from_file: tuple[str, ...]
    #: The variables the file names that were already set, so the environment's value was kept.
    kept: tuple[str, ...]


def read_env_file(path: Path) -> dict[str, str]:
    """The variables in the env file at ``path``, by name, in the order written.

    Each line is one of:

    - blank, or a comment starting with ``#``;
    - ``NAME=value``, with ``export `` before it if you like. Spaces around ``=`` are ignored.

    A value may be in single quotes, kept exactly as written, or in double quotes, where ``\\n`` is a
    new line, ``\\"`` a quote and ``\\\\`` a backslash. A value without quotes ends at a ``#`` that has a
    space before it, and spaces at its end are dropped. ``${OTHER}`` is kept as written: nothing is
    filled in from another variable.

    Anything else is refused by the file and the line number. A name written twice is refused too.
    """
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as error:
        raise EnvFileError(f"The env file {path} could not be read: {error.strerror or error}") from None
    except UnicodeDecodeError:
        raise EnvFileError(f"The env file {path} is not UTF-8 text. Save it as UTF-8.") from None
    found: dict[str, str] = {}
    first_line: dict[str, int] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parsed = _line(line)
        if parsed is None:
            # Never the line itself: it may hold a password.
            raise EnvFileError(
                f"The env file {path}, line {number}, is not a variable. Write each line as NAME=value: a name of "
                f"letters, digits and '_', not starting with a digit, then '=', then the value. A value with ' #' in "
                f"it goes in quotes, and a quote is closed on the same line with nothing but a comment after it."
            )
        name, value = parsed
        if name in found:
            raise EnvFileError(
                f"The env file {path} sets {name} twice, on line {first_line[name]} and line {number}. Keep one."
            )
        found[name] = value
        first_line[name] = number
    return found


def _line(line: str) -> tuple[str, str] | None:
    """The name and value on one line, already stripped, or None when it is not ``NAME=value``."""
    exported = _EXPORT.match(line)
    if exported:
        line = line[exported.end():]
    name, equals, rest = line.partition("=")
    name = name.strip()
    if not equals or not _NAME.fullmatch(name):
        return None
    if rest.strip()[:1] in ("'", '"'):
        value = _quoted(rest.strip())
    else:
        value = _unquoted(rest)
    return None if value is None else (name, value)


def _quoted(rest: str) -> str | None:
    """A quoted value, or None when its quote is not closed or something other than a comment follows it."""
    quote = rest[0]
    value: list[str] = []
    at = 1
    while at < len(rest):
        char = rest[at]
        if quote == '"' and char == "\\" and at + 1 < len(rest):
            following = rest[at + 1]
            value.append(_ESCAPES.get(following, "\\" + following))
            at += 2
            continue
        if char == quote:
            after = rest[at + 1:].strip()
            return "".join(value) if not after or after.startswith("#") else None
        value.append(char)
        at += 1
    return None


def _unquoted(rest: str) -> str:
    """A value without quotes, from just after the ``=``: it ends at a ``#`` with a space before it."""
    comment = re.search(r"\s#", rest)
    return (rest[: comment.start()] if comment else rest).strip()


def refuse_tracked(path: Path, shown: str) -> None:
    """Refuse an env file that git tracks: its values would be in the repository for anyone who clones it.

    Asked of git, found on the PATH and run without a shell. Without git, or outside a git
    repository, there is nothing to ask and nothing is refused.
    """
    git = shutil.which("git")
    if git is None:
        return
    try:
        asked = subprocess.run(  # noqa: S603 -- git from the PATH and a path, never a shell
            [git, "ls-files", "--error-unmatch", "--", path.name],
            cwd=path.parent,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return
    if asked.returncode == 0:
        raise EnvFileError(
            f"The env file {path} ('{ENV_FILE}: {shown}' in {SETTINGS_FILE}) is tracked by git, so the values in it "
            f"are in the repository. Nothing was run. Take it out of git and keep it out:\n"
            f"  git rm --cached {path.name}\n"
            f"  then add {path.name} to .gitignore, and commit both.\n"
            f"Change any password it held: the old one is still in the repository's history."
        )


def apply_env_file(
    path: Path | None, shown: str = "", environ: MutableMapping[str, str] | None = None
) -> EnvFileRead | None:
    """Read the env file at ``path`` and put each variable into ``environ`` (the process's own when left out).

    A variable already in ``environ`` keeps its value. Returns which variables were set and which were
    kept, by name, or None when ``path`` is None. Refuses a missing file, a file git tracks, and a line
    that is not ``NAME=value``, before anything is set. Only the command calls this.
    """
    if path is None:
        return None
    environ = os.environ if environ is None else environ
    if not path.is_file():
        raise EnvFileError(
            f"{SETTINGS_FILE} names the env file '{shown or path}' ('{ENV_FILE}'), and there is no file at {path}. "
            f"Create it, with one NAME=value line per variable, or take '{ENV_FILE}' out of {SETTINGS_FILE}. "
            f"Where the environment is set another way, such as in CI, add {SKIP_OPTION}."
        )
    refuse_tracked(path, shown or str(path))
    variables = read_env_file(path)
    set_now = tuple(name for name in variables if name not in environ)
    kept = tuple(name for name in variables if name in environ)
    for name in set_now:
        environ[name] = variables[name]
    return EnvFileRead(path=path, shown=shown or str(path), from_file=set_now, kept=kept)
