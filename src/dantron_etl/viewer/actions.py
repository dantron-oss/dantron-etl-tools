"""Project actions: named commands a project declares, which the viewer shows as forms and runs.

An action is a project's own script, written in ``etl-project.yaml`` under ``actions:`` as a list of
words with typed inputs. The viewer draws a form for it, runs it with the values typed, shows its
output as it comes, and keeps the output of its last preview and its last real run.

The script stays the one way the work is done, so every check it makes still applies. The viewer
never reads or shows the script's environment, and never builds a shell line: the command and each
input are separate words.

Why: docs/design/viewer.md#actions-a-projects-own-scripts-started-from-the-viewer
"""

from __future__ import annotations

import codecs
import contextlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .project_settings import ProjectError, refuse_unknown

__all__ = [
    "ACTION_KEYS",
    "ACTION_RUNS_SUFFIX",
    "INPUT_KEYS",
    "INPUT_TYPES",
    "KINDS",
    "Action",
    "ActionInput",
    "ActionRecord",
    "command_words",
    "last_action_runs",
    "parse_actions",
    "run_action",
    "still_running",
]

#: The keys an action may have.
ACTION_KEYS = ("title", "chain", "command", "inputs", "preview", "confirm")
#: The keys each of an action's inputs may have.
INPUT_KEYS = ("name", "flag", "type", "optional", "default", "choices", "help")
#: What an input may hold. Each is a word YAML keeps as written.
INPUT_TYPES = ("text", "number", "date", "choice", "switch", "folder")
#: How a real run is confirmed. Typing the action's name is the only way for now.
CONFIRMS = ("type_name",)
#: A preview runs the command with the ``preview`` words added; a real run runs it as written.
KINDS = ("preview", "real")
#: An action's runs are saved in ``<runs folder>/<action><suffix>/``. A pipeline name has no dot.
ACTION_RUNS_SUFFIX = ".action"
#: A first word that means "the Python the viewer runs on", so one settings file works on every computer.
PYTHON = "python"
#: How many lines of output are kept. The oldest go first; the page says how many went.
MAX_LINES = 5000
#: The longest line kept. A longer one is cut, and says so.
MAX_LINE = 4000
#: The marker a run leaves in its action's runs folder while it goes.
RUNNING_FILE = "running.json"

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_INPUT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FLAG = re.compile(r"--?[A-Za-z0-9][A-Za-z0-9_-]*")
_NUMBER = re.compile(r"[-+]?(\d+\.?\d*|\.\d+)")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

_EXAMPLE = (
    "actions:\n"
    "  month_end:\n"
    "    title: Month-end close\n"
    "    command: [python, scripts/run_month_end.py]\n"
    "    inputs:\n"
    "      - {name: period, flag: --period, type: text}\n"
    "    preview: [--dry-run]"
)


@dataclass(frozen=True)
class ActionInput:
    """One field of an action's form, and the flag its value is passed with."""

    name: str
    flag: str
    type: str
    optional: bool
    default: Any
    choices: tuple[str, ...]
    help: str | None


@dataclass(frozen=True)
class Action:
    """One action a project declares. ``problem`` says why it cannot run, when it cannot."""

    name: str
    title: str
    chain: str | None
    command: tuple[str, ...]
    inputs: tuple[ActionInput, ...]
    #: The words added to the command for a preview, or None when the action has no preview.
    preview: tuple[str, ...] | None
    confirm: str
    problem: str | None = None


# ---------------------------------------------------------------------------
# Reading the settings
# ---------------------------------------------------------------------------


def parse_actions(section: Any, path: Path | None, chains: Collection[str]) -> dict[str, Action]:
    """The ``actions:`` section of the settings, by name.

    A section that is not a mapping is refused outright. A problem with one action is kept on that
    action, so the others still show and run.
    """
    if section is None:
        return {}
    if not isinstance(section, Mapping):
        raise ProjectError(f"'actions' in {path} is {section!r}. Write one entry per action name, for example\n{_EXAMPLE}")
    found: dict[str, Action] = {}
    for name, written in section.items():
        name = str(name)
        try:
            found[name] = _action(name, written, path, chains)
        except ProjectError as problem:
            title = written.get("title") if isinstance(written, Mapping) else None
            shown = title if isinstance(title, str) and title.strip() else name
            found[name] = Action(name, shown, None, (), (), None, CONFIRMS[0], str(problem))
    return found


def _action(name: str, written: Any, path: Path | None, chains: Collection[str]) -> Action:
    where = f"the action '{name}' in {path}"
    if not _NAME.fullmatch(name):
        raise ProjectError(
            f"'{name}' in 'actions' in {path} is not an action name. Use letters, digits, '_' and '-' only, "
            f"starting with a letter or digit."
        )
    if not isinstance(written, Mapping):
        raise ProjectError(f"{where} is {written!r}. Write its settings under its name, for example\n{_EXAMPLE}")
    refuse_unknown(written, ACTION_KEYS, where)
    title = written.get("title", name)
    if not isinstance(title, str) or not title.strip():
        raise ProjectError(f"'title' of {where} is {title!r}. Write a short name for the action.")
    chain = written.get("chain")
    if chain is not None:
        if not isinstance(chain, str) or chain not in chains:
            listed = ", ".join(chains) or "none"
            raise ProjectError(
                f"'chain' of {where} is {chain!r}, which is not a chain in this project. Its chains: {listed}."
            )
    command = _words(written.get("command"), "command", where)
    preview = _words(written.get("preview"), "preview", where) if "preview" in written else None
    confirm = written.get("confirm", CONFIRMS[0])
    if confirm not in CONFIRMS:
        raise ProjectError(
            f"'confirm' of {where} is {confirm!r}. Write 'confirm: type_name': a real run asks for the action's "
            f"name to be typed."
        )
    inputs = _inputs(written.get("inputs"), where)
    return Action(name, title, chain, command, inputs, preview, confirm)


def _words(value: Any, key: str, where: str) -> tuple[str, ...]:
    if key == "preview" and value == []:
        raise ProjectError(
            f"'preview' of {where} is an empty list, which would make Preview a real run. Write the words that "
            f"make the script only show what it would do, such as 'preview: [--dry-run]', or leave 'preview' out."
        )
    if isinstance(value, list) and value and all(isinstance(word, str) and word for word in value):
        if key == "command" and value[0].lower().endswith((".bat", ".cmd")):
            raise ProjectError(
                f"'command' of {where} starts with {value[0]!r}, a Windows batch file. Windows reads a batch file's "
                f"words through its shell, so a typed value could run something else. Run the script the batch "
                f"file runs instead, such as [python, scripts/run_month_end.py]."
            )
        return tuple(value)
    shown = "[python, scripts/run_month_end.py, --yes]" if key == "command" else "[--dry-run]"
    raise ProjectError(
        f"'{key}' of {where} is {value!r}. Write it as a list of words, for example '{key}: {shown}'. "
        f"It is run as it is written, never through a shell."
    )


def _inputs(value: Any, where: str) -> tuple[ActionInput, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ProjectError(
            f"'inputs' of {where} is {value!r}. List one field per entry, for example\n"
            f"inputs:\n  - {{name: period, flag: --period, type: text}}"
        )
    found: list[ActionInput] = []
    seen: set[str] = set()
    for at, item in enumerate(value, start=1):
        place = f"input {at} of {where}"
        if not isinstance(item, Mapping):
            raise ProjectError(f"{place} is {item!r}. Write it as {{name: ..., flag: ..., type: ...}}.")
        refuse_unknown(item, INPUT_KEYS, place)
        name = item.get("name")
        if not isinstance(name, str) or not _INPUT_NAME.fullmatch(name):
            raise ProjectError(f"'name' of {place} is {name!r}. Write a name of letters, digits and '_'.")
        if name in seen:
            raise ProjectError(f"{where} has two inputs called '{name}'. Give each its own name.")
        seen.add(name)
        place = f"the input '{name}' of {where}"
        flag = item.get("flag")
        if not isinstance(flag, str) or not _FLAG.fullmatch(flag):
            raise ProjectError(
                f"'flag' of {place} is {flag!r}. Write the option the script takes it with, such as '--period'."
            )
        kind = item.get("type", "text")
        if kind not in INPUT_TYPES:
            raise ProjectError(f"'type' of {place} is {kind!r}. Write one of: {', '.join(INPUT_TYPES)}.")
        optional = item.get("optional", kind == "switch")
        if not isinstance(optional, bool):
            raise ProjectError(f"'optional' of {place} is {optional!r}. Write true or false.")
        choices = _choices(item.get("choices"), kind, place)
        help_text = item.get("help")
        if help_text is not None and not isinstance(help_text, str):
            raise ProjectError(f"'help' of {place} is {help_text!r}. Write a sentence.")
        entry = ActionInput(name, flag, kind, optional, None, choices, help_text)
        default = item.get("default")
        if default is not None:
            try:
                default = _checked(entry, default)
            except ProjectError as error:
                raise ProjectError(f"'default' of {place}: {error}") from None
        found.append(ActionInput(name, flag, kind, optional, default, choices, help_text))
    return tuple(found)


def _choices(value: Any, kind: str, place: str) -> tuple[str, ...]:
    if kind != "choice":
        if value is not None:
            raise ProjectError(f"{place} has 'choices', which only an input of type 'choice' takes.")
        return ()
    if not isinstance(value, list) or not value or not all(isinstance(one, str | int) for one in value):
        raise ProjectError(f"'choices' of {place} is {value!r}. List the values to pick from, such as [weekly, monthly].")
    return tuple(str(one) for one in value)


# ---------------------------------------------------------------------------
# From typed values to the command's words
# ---------------------------------------------------------------------------


def _checked(entry: ActionInput, value: Any) -> Any:
    """``value`` for ``entry`` as the text passed to the script (or a bool for a switch), or a refusal.

    Blank text is None: the input is left out. A value must not start with '-', so it can never be
    read by the script as another option.
    """
    if entry.type == "switch":
        if isinstance(value, bool):
            return value
        if value in ("true", "false"):
            return value == "true"
        raise ProjectError(f"{entry.name} is a switch: on or off. It was given {value!r}.")
    if isinstance(value, date) and not isinstance(value, datetime):
        value = value.isoformat()
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise ProjectError(f"{entry.name} was given {value!r}. Give text.")
    text = str(value).strip()
    if not text:
        return None
    if _CONTROL.search(text):
        raise ProjectError(f"{entry.name} was given text with a line break or another control character. Give one line.")
    if text.startswith("-") and not (entry.type == "number" and _NUMBER.fullmatch(text)):
        raise ProjectError(
            f"{entry.name} was given {text!r}, which starts with '-' and would be read as another option. "
            f"Give a value that does not start with '-'."
        )
    if entry.type == "number" and not _NUMBER.fullmatch(text):
        raise ProjectError(f"{entry.name} is a number, and {text!r} is not. Write digits, such as 30 or 12.5.")
    if entry.type == "date":
        try:
            if len(text) != 10:
                raise ValueError(text)
            date.fromisoformat(text)
        except ValueError:
            raise ProjectError(f"{entry.name} is a date, and {text!r} is not. Write it as 2026-11-30.") from None
    if entry.type == "choice" and text not in entry.choices:
        raise ProjectError(f"{entry.name} is one of {', '.join(entry.choices)}, and {text!r} is not.")
    return text


def arguments(action: Action, values: Mapping[str, Any]) -> tuple[str, ...]:
    """The words each typed value adds to the command, in the order the inputs are declared.

    Refuses a value for an input the action does not have, a value that does not fit its input, and
    a blank for an input that is not optional.
    """
    known = {entry.name for entry in action.inputs}
    unknown = sorted(str(key) for key in values if key not in known)
    if unknown:
        listed = ", ".join(sorted(known)) or "none"
        raise ProjectError(f"The action '{action.name}' has no input {', '.join(unknown)}. Its inputs: {listed}.")
    words: list[str] = []
    for entry in action.inputs:
        value = _checked(entry, values.get(entry.name, "")) if entry.name in values else None
        if value is None or value is False:
            if not entry.optional:
                raise ProjectError(f"{entry.name} needs a value: the action '{action.name}' cannot run without it.")
            continue
        words += [entry.flag] if value is True else [entry.flag, value]
    return tuple(words)


def command_words(action: Action, kind: str, values: Mapping[str, Any]) -> tuple[str, ...]:
    """The whole command a run of ``kind`` starts, as written in the settings: the command, the preview's
    words for a preview, then the inputs. Refuses a preview of an action that has none."""
    if action.problem:
        raise ProjectError(action.problem)
    if kind not in KINDS:
        raise ProjectError(f"kind must be 'preview' or 'real'; got {kind!r}")
    if kind == "preview" and action.preview is None:
        raise ProjectError(f"The action '{action.name}' has no preview. Add 'preview: [--dry-run]' to give it one.")
    extra = action.preview if kind == "preview" else ()
    return (*action.command, *(extra or ()), *arguments(action, values))


# ---------------------------------------------------------------------------
# Running an action and keeping what it printed
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActionRecord:
    """One run of an action, as saved: what was run, how it ended, and the lines it printed."""

    action: str
    kind: str
    outcome: str
    started: str
    finished: str | None
    command: tuple[str, ...]
    exit_code: int | None
    lines: tuple[str, ...]
    #: How many of the first lines were left out to keep the record small.
    dropped: int = 0
    message: str | None = None


def run_action(
    root: Path,
    runs_folder: Path,
    action: Action,
    kind: str,
    words: tuple[str, ...],
    on_line: Callable[[str], None] | None = None,
) -> ActionRecord:
    """Run ``words`` (from :func:`command_words`) in the project folder and save how it went.

    Each line the command prints goes to ``on_line`` as it comes. Its environment is the viewer's,
    passed on unread. The command runs apart from the viewer and prints into a file, not into the
    viewer: stopping the viewer neither signals it nor breaks the place it prints to, so it is never
    cut off half way through its writes. While it runs, a marker in the action's runs folder says so,
    so a viewer started meanwhile knows (:func:`still_running`). Refuses, before starting anything,
    when the runs folder cannot be written.
    """
    from .runs import _make_folder, _now, _owner_only

    started = _now()
    kept = _Kept(on_line)
    folder = _folder(runs_folder, action.name)
    log = folder / f".{kind}.{secrets.token_hex(3)}.log"
    try:
        _make_folder(folder)
        printed = open(log, "wb")  # noqa: SIM115 -- handed to the command, closed below
    except OSError as error:
        raise ProjectError(
            f"The viewer cannot write in {folder}, where it keeps what an action prints, so nothing was run: "
            f"{error.strerror or error}"
        ) from error
    argv = [sys.executable if at == 0 and word == PYTHON else word for at, word in enumerate(words)]
    with printed:
        _owner_only(log, 0o600)
        try:
            process = subprocess.Popen(  # noqa: S603 -- a list of words from the settings, never a shell
                argv,
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=printed,
                stderr=subprocess.STDOUT,
                env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
                **_own_session(),
            )
        except OSError as error:
            process = None
            message = f"The command could not be started: {words[0]}: {error.strerror or error}"
    if process is None:
        log.unlink(missing_ok=True)
        kept.keep(message)
        record = ActionRecord(action.name, kind, "refused", started, _now(), words, None, *kept.saved(), message)
        return _saved(runs_folder, record)
    marker = {"kind": kind, "pid": process.pid, "started": started, "log": log.name, "command": list(words)}
    _write_owner_only(folder / RUNNING_FILE, json.dumps(marker))
    code = _follow(log, lambda: process.poll() is not None, kept.keep)
    code = process.wait() if code is None else code
    outcome = "finished" if code == 0 else "failed"
    message = None if code == 0 else f"The command ended with exit code {code}."
    record = ActionRecord(action.name, kind, outcome, started, _now(), words, code, *kept.saved(), message)
    record = _saved(runs_folder, record)
    log.unlink(missing_ok=True)
    (folder / RUNNING_FILE).unlink(missing_ok=True)
    return record


class _Kept:
    """The lines a run printed, cut to size, each handed on as it comes."""

    def __init__(self, on_line: Callable[[str], None] | None = None) -> None:
        self.lines: list[str] = []
        self.dropped = 0
        self.on_line = on_line

    def keep(self, line: str) -> None:
        line = line.rstrip("\r")
        if len(line) > MAX_LINE:
            line = line[:MAX_LINE] + " [line cut]"
        self.lines.append(line)
        if len(self.lines) > MAX_LINES:
            del self.lines[0]
            self.dropped += 1
        if self.on_line is not None:
            self.on_line(line)

    def saved(self) -> tuple[tuple[str, ...], int]:
        return tuple(self.lines), self.dropped


def _follow(log: Path, ended: Callable[[], bool], keep: Callable[[str], None]) -> None:
    """Hand each whole line written to ``log`` to ``keep`` until ``ended()`` and nothing more is written.

    A line is handed on once its line break is written, or at the end. The bytes are decoded as they
    come, so a character written in two halves is still one character.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    with open(log, "rb") as reading:
        waiting = ""
        while True:
            over = ended()
            chunk = reading.read()
            if chunk:
                waiting += decoder.decode(chunk)
                *whole, waiting = waiting.split("\n")
                for line in whole:
                    keep(line)
            elif over:
                break
            else:
                time.sleep(0.05)
        waiting += decoder.decode(b"", final=True)
        if waiting:
            keep(waiting)


def _saved(runs_folder: Path, record: ActionRecord) -> ActionRecord:
    """Save ``record``, or say in it that it could not be saved. The run itself has happened either way."""
    try:
        _save(runs_folder, record)
    except OSError as error:
        told = f"The viewer could not keep this run's record in {runs_folder}: {error.strerror or error}"
        return replace(record, message=f"{record.message} {told}" if record.message else told)
    return record


def _own_session() -> dict[str, Any]:
    """Popen settings that start the command apart from the viewer: its ctrl-c, and on Windows its window.

    On Windows the command gets a console of its own with no window, so closing the window the viewer
    runs in does not close the command too.
    """
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


# ---------------------------------------------------------------------------
# A run that outlived the viewer that started it
# ---------------------------------------------------------------------------


def _write_owner_only(path: Path, text: str) -> None:
    from .runs import _owner_only

    incoming = path.with_name(f".{path.name}.{secrets.token_hex(3)}.incoming")
    incoming.write_text(text, encoding="utf8")
    _owner_only(incoming, 0o600)
    os.replace(incoming, path)


def _alive(pid: int) -> bool:
    """Whether a process ``pid`` is running. Never signals it: on Windows, ``os.kill`` would end it."""
    if sys.platform == "win32":
        import ctypes

        kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def still_running(runs_folder: Path, name: str) -> Mapping[str, Any] | None:
    """The run of action ``name`` a viewer started and is no longer watching, while it still runs.

    Each run leaves a marker while it goes. When its viewer stopped first, the marker stays. While the
    command still runs, this answers its kind, start, command and the lines printed so far. Once it
    has ended, its record is saved from what it printed, with no exit code (none was seen), the
    marker goes, and this answers None. A viewer's own run in progress also answers here: the server
    asks only once it knows of no run of its own.
    """
    folder = _folder(runs_folder, name)
    marker_path = folder / RUNNING_FILE
    try:
        marker = json.loads(marker_path.read_text(encoding="utf8"))
        pid, kind, log = int(marker["pid"]), str(marker["kind"]), folder / str(marker["log"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError):
        marker_path.unlink(missing_ok=True)
        return None
    kept = _Kept()
    if log.is_file():
        _follow(log, lambda: True, kept.keep)
    if _alive(pid):
        lines, dropped = kept.saved()
        return {**marker, "lines": lines, "dropped": dropped}
    from .runs import _now

    message = (
        "The viewer that started this run stopped while it ran, so its exit code is not known. Its output is "
        "below: check what it wrote."
    )
    words = tuple(str(word) for word in marker.get("command") or ())
    record = ActionRecord(name, kind, "unknown", str(marker.get("started")), _now(), words, None, *kept.saved(), message)
    _saved(runs_folder, record)
    # On Windows a file still open elsewhere cannot be removed; the next look tries again.
    with contextlib.suppress(OSError):
        log.unlink(missing_ok=True)
        marker_path.unlink(missing_ok=True)
    return None


def _folder(runs_folder: Path, name: str) -> Path:
    return runs_folder / f"{name}{ACTION_RUNS_SUFFIX}"


def _save(runs_folder: Path, record: ActionRecord) -> None:
    """Keep ``record`` as its action's last run of its kind, for the owner only."""
    from .runs import _make_folder, _owner_only

    folder = _folder(runs_folder, record.action)
    _make_folder(folder)
    target = folder / f"{record.kind}.json"
    incoming = folder / f".{record.kind}.{secrets.token_hex(3)}.incoming"
    data = {**record.__dict__, "command": list(record.command), "lines": list(record.lines)}
    incoming.write_text(json.dumps(data, indent=1), encoding="utf8")
    _owner_only(incoming, 0o600)
    os.replace(incoming, target)


def last_action_runs(runs_folder: Path, name: str) -> Mapping[str, ActionRecord]:
    """The action's last saved run of each kind, by kind. A file that does not read back is skipped."""
    found: dict[str, ActionRecord] = {}
    for kind in KINDS:
        path = _folder(runs_folder, name) / f"{kind}.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf8"))
            data["command"] = tuple(data["command"])
            data["lines"] = tuple(data["lines"])
            found[kind] = ActionRecord(**data)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return MappingProxyType(found)

