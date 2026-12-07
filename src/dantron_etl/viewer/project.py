"""Finding a project folder and the pipelines in it.

A project is a folder. Its pipelines are YAML files in one or more pipeline folders. Its chains,
which run several pipelines in order, are YAML files in chain folders. An optional settings file,
``etl-project.yaml``, says where those folders are, where runs are saved, and which rules and focus
each pipeline uses.

Reading a project only reads YAML. Project code runs only when a pipeline's rules are asked for,
and only when the settings name a rules loader.
"""

from __future__ import annotations

import contextlib
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..cli import COMMAND
from ..config import ConfigField, validate_against_template
from ..errors import ConfigError
from ..focus import FocusSpec
from ..loader import read_pipeline
from ..paths import project_root
from ..spec import Pipeline
from ..storage import STORAGE_SCHEME, backend_for, supported_addresses
from .actions import Action, parse_actions
from .project_settings import (
    SETTINGS_FILE,
    ProjectError,
    parse_focus,
    read_yaml,
    refuse_unknown,
    rule_mapping,
    rules_from_code,
    rules_from_file,
)

__all__ = [
    "DEFAULT_CHAIN_FOLDERS",
    "DEFAULT_PIPELINE_FOLDERS",
    "DEFAULT_RUNS_FOLDER",
    "LOCAL_WORK_FOLDER",
    "PIPELINE_NAME",
    "RESERVED_NAMES",
    "ROWS_NOT_SAVED",
    "SAVE_ROWS",
    "SETTINGS_FILE",
    "ChainEntry",
    "PipelineEntry",
    "Project",
    "ProjectError",
    "combine_rules",
    "find_project",
    "load_entry",
    "load_project",
    "own_rules",
    "pipeline_rules",
    "read_entry",
]

DEFAULT_PIPELINE_FOLDERS = ("pipelines",)
DEFAULT_CHAIN_FOLDERS = ("chains",)
DEFAULT_RUNS_FOLDER = "output_files/runs"
#: The project's own folder for what stays on this computer when its runs are kept in storage: each
#: run while it is saved and uploaded, a run whose upload failed, chain locks and the actions' records.
LOCAL_WORK_FOLDER = "." + COMMAND.split("-")[0]
RUNS_STORAGE = "runs_storage"
PIPELINE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")

#: Names the viewer uses for its own addresses, so a pipeline cannot have them.
RESERVED_NAMES = frozenset({"api", "catalog", "actions"})

#: The older settings file, kept beside a pipeline's inputs: ``<folder>/<name>/settings.yaml``.
OLD_SETTINGS_FILE = "settings.yaml"

SAVE_ROWS = "save_rows"
#: What the viewer says wherever it would show rows of a pipeline that keeps none.
ROWS_NOT_SAVED = (
    f"Rows are not saved for this pipeline: {SAVE_ROWS} is false in {SETTINGS_FILE}. "
    "Its steps, row counts and columns are."
)
TIME_ZONE = "time_zone"
#: The file of environment variables the command reads when it starts. See env_file.py.
ENV_FILE = "env_file"
_TOP_KEYS = (
    "pipeline_folders", "chain_folders", "runs_folder", RUNS_STORAGE, SAVE_ROWS, TIME_ZONE, ENV_FILE, "pipelines", "actions"
)
_ENTRY_KEYS = ("rules", "rules_file", "rules_loader", "focus", SAVE_ROWS)
_RULES_KEYS = ("rules", "rules_file", "rules_loader")
_OLD_KEYS = ("rules", "focus")
_RULE_REFERENCE = re.compile(r"\$\{rules\.([^}]*)\}")
_LOADER_NAME = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_]\w*")
_SUFFIXES = (".yaml", ".yml")

#: Held while a pipeline is read with the working folder changed. The working folder belongs to the
#: whole process, and the server loads pipelines from several threads.
_CHDIR_LOCK = threading.Lock()


@dataclass(frozen=True)
class PipelineEntry:
    """One pipeline file, as read from its YAML. Nothing here has been checked by the loader."""

    name: str
    path: Path
    title: str
    steps: int
    rules_needed: tuple[str, ...]
    rules_source: str | None
    focus: FocusSpec | None
    settings: Mapping[str, Any]
    problem: str | None
    #: Whether a run keeps the rows at every port. False keeps the steps, counts and columns only.
    save_rows: bool = True


@dataclass(frozen=True)
class ChainEntry:
    """One chain file, found in a chain folder. Nothing in it has been checked yet."""

    name: str
    path: Path
    title: str
    problem: str | None


@dataclass(frozen=True)
class Project:
    """A project folder, its settings and the pipelines and chains found in it."""

    root: Path
    settings_path: Path | None
    pipeline_folders: tuple[Path, ...]
    #: The folder runs are saved in on this computer. When they are kept in storage, the project's own
    #: work folder for what stays here: a run while it uploads, chain locks, the actions' records.
    runs_folder: Path
    pipelines: Mapping[str, PipelineEntry]
    problems: tuple[str, ...]
    chain_folders: tuple[Path, ...] = ()
    # A factory, not a shared default: Python 3.11 refuses a mapping as a dataclass default.
    chains: Mapping[str, ChainEntry] = field(default_factory=lambda: MappingProxyType({}))
    #: The time zone today() is read in, such as 'America/New_York'. None when the settings state none.
    time_zone: str | None = None
    #: The project's own commands the viewer can start, by name. Each says why it cannot run, when it cannot.
    actions: Mapping[str, Action] = field(default_factory=lambda: MappingProxyType({}))
    #: Where runs are kept in storage, such as 's3://bucket/etl-runs', or None when runs_folder is a folder.
    runs_store: str | None = None
    #: The settings that storage signs in with, such as {'aws_profile': 'reporting'}. Never a key.
    runs_storage: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    #: The env file the command reads when it starts, or None when the settings name none. Loading a
    #: project never reads it: only the command does.
    env_file: Path | None = None
    #: The env file as the settings write it, such as '.env'.
    env_file_shown: str | None = None


def find_project(start: Path | str) -> Project:
    """The project holding ``start``, found by searching upward for a project marker."""
    return load_project(project_root(start))


def load_project(root: Path) -> Project:
    """Read a project's settings and list its pipelines.

    This reads YAML and nothing else. It never imports project code and never resolves rules. A
    problem with one pipeline is kept on that entry, so the others still show.
    """
    root = Path(root).resolve()
    settings_path = root / SETTINGS_FILE
    if not settings_path.is_file():
        settings_path = None
    settings = _read_settings(settings_path)
    folders = tuple(root / folder for folder in _text_list(settings, "pipeline_folders", settings_path))
    chain_folders = tuple(
        root / folder for folder in _text_list(settings, "chain_folders", settings_path, DEFAULT_CHAIN_FOLDERS)
    )
    runs, store = _runs_folder(_text(settings, "runs_folder", DEFAULT_RUNS_FOLDER, settings_path), settings_path)
    storage = _runs_storage(settings.get(RUNS_STORAGE), store, settings_path)
    save_rows = _save_rows(settings.get(SAVE_ROWS, True), f"'{SAVE_ROWS}' in {settings_path}")
    time_zone = _time_zone(settings.get(TIME_ZONE), settings_path)
    env_file = _env_file(settings.get(ENV_FILE), root, settings_path)
    configured = _configured_pipelines(settings, settings_path)

    problems: list[str] = []
    found = _discover(root, folders, problems)
    entries = {
        name: _entry(root, name, path, configured.get(name), save_rows) for name, path in sorted(found.items())
    }
    for name in configured:
        if name not in entries:
            problems.append(
                f"{SETTINGS_FILE} has settings for pipeline '{name}', but no pipeline file is called "
                f"{name}.yaml in {', '.join(_shown(folder, root) for folder in folders)}. "
                f"Rename the entry or add the file."
            )
    # A chain folder that is missing is a problem only when the settings name it.
    chains = _discover_chains(root, chain_folders, entries, problems, named="chain_folders" in settings)
    actions = parse_actions(settings.get("actions"), settings_path, tuple(chains))
    return Project(
        root=root,
        settings_path=settings_path,
        pipeline_folders=folders,
        runs_folder=root / runs,
        pipelines=MappingProxyType(entries),
        problems=tuple(problems),
        chain_folders=chain_folders,
        chains=MappingProxyType(chains),
        time_zone=time_zone,
        actions=MappingProxyType(actions),
        runs_store=store,
        runs_storage=MappingProxyType(storage),
        env_file=env_file,
        env_file_shown=settings[ENV_FILE] if env_file is not None else None,
    )


def _env_file(value: Any, root: Path, path: Path | None) -> Path | None:
    """Where the env file is: a path from the project folder, or a full path. None when none is named.

    The file is not looked at here. Only the command reads it, and refuses it there when it is missing.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ProjectError(
            f"'{ENV_FILE}' in {path} is {value!r}. Write the path of the file of environment variables, from the "
            f"project folder or in full, for example '{ENV_FILE}: .env'."
        )
    return root / value


def _time_zone(value: Any, path: Path | None) -> str | None:
    """The settings' time zone, checked to be one the computer knows, or None when none is stated."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ProjectError(f"'{TIME_ZONE}' in {path} is {value!r}. Write a time zone name, such as America/New_York.")
    zone_info(value, f"'{TIME_ZONE}' in {path}")
    return value


def zone_info(name: str, where: str) -> Any:
    """The time zone called ``name``, or a refusal naming ``where`` it was written."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ProjectError(
            f"{where} is {name!r}, which is not a time zone this computer knows. Write a name from the time zone "
            f"database, such as America/New_York or Europe/London. On Windows, install the 'tzdata' package."
        ) from error


def today_in(project: Project) -> tuple[date | None, str | None]:
    """Today's date in the project's time zone, with the zone, or (None, None) when the settings state none.

    This is the one place a clock is read for today(). Why: docs/design/expressions.md#today
    """
    if project.time_zone is None:
        return None, None
    return datetime.now(zone_info(project.time_zone, f"'{TIME_ZONE}' in {project.settings_path}")).date(), project.time_zone


def own_rules(project: Project, entry: PipelineEntry) -> dict[str, Any]:
    """The rule values a pipeline's own settings give it, or nothing when its settings give none.

    This may run project code: a ``rules_loader`` in the settings is imported and called here.
    """
    if entry.problem:
        raise ProjectError(entry.problem)
    settings = entry.settings
    if "rules" in settings:
        return rule_mapping(settings["rules"] or {}, f"'rules' for pipeline '{entry.name}'")
    if "rules_file" in settings:
        return rules_from_file(project.root, entry.name, settings["rules_file"])
    if "rules_loader" in settings:
        return rules_from_code(project.root, entry.name, settings["rules_loader"])
    return {}


def pipeline_rules(
    project: Project, entry: PipelineEntry, given: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The values for a pipeline's ``${rules.*}`` references.

    ``given`` holds values a chain hands this run. Each replaces the pipeline's own value of the same
    name, and a rule the chain gives needs no value of the pipeline's own. This may run project code:
    see :func:`own_rules`.
    """
    return combine_rules(entry, own_rules(project, entry), given)


def combine_rules(entry: PipelineEntry, own: Mapping[str, Any], given: Mapping[str, Any] | None) -> dict[str, Any]:
    """A pipeline's own rule values with a chain's ``given`` values on top.

    Refuses a pipeline whose settings give no rules at all when it uses one the chain does not give.
    """
    given = dict(given or {})
    if not any(key in entry.settings for key in _RULES_KEYS) and [r for r in entry.rules_needed if r not in given]:
        raise ProjectError(_missing_rules_hint(entry, given))
    return {**own, **given}


def read_entry(
    project: Project,
    entry: PipelineEntry,
    rules: Mapping[str, Any],
    as_of: date | None = None,
    run_started: datetime | None = None,
) -> Pipeline:
    """Load a pipeline with the rule values given, from the project's folder.

    The pipeline is read with the working folder set to the project root. A writer checks its output
    folder relative to the working folder, so this makes a relative path mean the project's folder.
    The working folder belongs to the whole process, so a lock is held while it is changed.
    """
    with _CHDIR_LOCK, contextlib.chdir(project.root):
        return read_pipeline(entry.path, rules=dict(rules), as_of=as_of, run_started=run_started)


def load_entry(
    project: Project,
    entry: PipelineEntry,
    given: Mapping[str, Any] | None = None,
    as_of: date | None = None,
    run_started: datetime | None = None,
) -> Pipeline:
    """Load a pipeline with its rules, ready to run.

    ``given`` holds rule values a chain hands this run; see :func:`pipeline_rules`. ``as_of`` is the
    date today() gives, and ``run_started`` the moment run_started() gives. This may run project code.
    See :func:`read_entry` for the folder the pipeline is read from.
    """
    return read_entry(project, entry, pipeline_rules(project, entry, given), as_of, run_started)


# ---------------------------------------------------------------------------
# Reading the settings file
# ---------------------------------------------------------------------------


def _read_settings(path: Path | None) -> Mapping[str, Any]:
    """The project settings file as a mapping. A missing or empty file is no settings."""
    if path is None:
        return {}
    # Its pipelines' 'rules' keep each number as written, as a rules file does.
    document = read_yaml(path, number_text=True)
    if document is None:
        return {}
    if not isinstance(document, Mapping):
        raise ProjectError(
            f"{path} holds {type(document).__name__}, not settings. Write settings as 'name: value' lines, "
            f"for example 'pipeline_folders: [pipelines]'."
        )
    refuse_unknown(document, _TOP_KEYS, str(path))
    return document


def _text_list(
    settings: Mapping[str, Any], key: str, path: Path | None, default: tuple[str, ...] = DEFAULT_PIPELINE_FOLDERS
) -> tuple[str, ...]:
    value = settings.get(key, list(default))
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
        raise ProjectError(
            f"'{key}' in {path} is {value!r}. Write a list of folder names, for example '{key}: [pipelines]'."
        )
    return tuple(value)


def _text(settings: Mapping[str, Any], key: str, default: str, path: Path | None) -> str:
    value = settings.get(key, default)
    if not isinstance(value, str) or not value:
        raise ProjectError(f"'{key}' in {path} is {value!r}. Write a folder name, for example '{key}: {default}'.")
    return value


#: Characters a storage address of runs may not hold: they would read as a pattern elsewhere.
_WILDCARDS = "*?["


def _runs_folder(value: str, path: Path | None) -> tuple[str, str | None]:
    """The runs folder on this computer, and the storage address runs are kept in, or None.

    An address such as 's3://bucket/etl-runs' is checked and kept without a '/' at the end. The folder
    is then the project's own work folder. An address no backend serves is refused by name: joined to
    the project folder, it would quietly become a local folder named 'gs:'.
    Why: docs/design/run-storage.md#where-runs-are-kept
    """
    found = STORAGE_SCHEME.match(value)
    if found is None:
        return value, None
    scheme = found.group(1).lower()
    examples = (
        f"Write a folder in the project, such as '{DEFAULT_RUNS_FOLDER}', a full path, such as '/mnt/etl-runs' "
        f"or a mounted drive, or an address in {supported_addresses()}, such as 's3://bucket/etl-runs'."
    )
    if backend_for(scheme) is None:
        raise ProjectError(
            f"'runs_folder' in {path} is {value!r}, an address in '{found.group(1)}://' storage, which runs cannot be "
            f"kept in yet. {examples}"
        )
    rest = value[found.end():]
    bucket, _, prefix = rest.partition("/")
    if not bucket or any(mark in rest for mark in _WILDCARDS):
        raise ProjectError(
            f"'runs_folder' in {path} is {value!r}, which names no bucket after '{scheme}://', or holds a wildcard. "
            f"Write it as '{scheme}://bucket' or '{scheme}://bucket/folder'."
        )
    folder = "/".join(part for part in prefix.split("/") if part)
    return f"{LOCAL_WORK_FOLDER}/runs", f"{scheme}://{bucket}" + (f"/{folder}" if folder else "")


def _runs_storage(value: Any, store: str | None, path: Path | None) -> dict[str, Any]:
    """The sign-in settings for the storage runs are kept in, checked against what its backend takes."""
    if value is None:
        return {}
    if store is None:
        raise ProjectError(
            f"'{RUNS_STORAGE}' in {path} is given, but 'runs_folder' is a folder, not an address in storage, so it "
            f"would do nothing. Leave '{RUNS_STORAGE}' out, or write 'runs_folder' as an address, such as "
            f"'s3://bucket/etl-runs'."
        )
    backend = backend_for(store.partition("://")[0])
    assert backend is not None  # _runs_folder refused any other address
    fields = dict(backend.settings(writes=True))
    template = {RUNS_STORAGE: ConfigField(type="object", description="The sign-in settings of the runs' storage.", fields=fields)}
    try:
        if not isinstance(value, Mapping):
            raise ConfigError(f"config field '{RUNS_STORAGE}' must be a mapping, such as 'aws_profile: reporting'")
        validate_against_template(template, {RUNS_STORAGE: value})
        backend.check_settings(f"'{RUNS_STORAGE}'", value, True)
    except ConfigError as refusal:
        raise ProjectError(f"'{RUNS_STORAGE}' in {path}: {refusal}") from refusal
    return dict(value)


def _save_rows(value: Any, where: str) -> bool:
    """The save_rows setting, refused unless it is true or false."""
    if not isinstance(value, bool):
        raise ProjectError(
            f"{where} is {value!r}. Write {SAVE_ROWS}: true to keep each run's rows for the viewer, or "
            f"{SAVE_ROWS}: false to keep only the steps, counts and columns."
        )
    return value


def _configured_pipelines(settings: Mapping[str, Any], path: Path | None) -> dict[str, Any]:
    """The ``pipelines:`` section, by name. Each value is checked later, on its own entry."""
    section = settings.get("pipelines") or {}
    if not isinstance(section, Mapping):
        raise ProjectError(
            f"'pipelines' in {path} is {section!r}. Write one entry per pipeline name, for example\n"
            f"pipelines:\n  orders:\n    focus: customer"
        )
    return {str(name): value for name, value in section.items()}


# ---------------------------------------------------------------------------
# Finding pipeline files
# ---------------------------------------------------------------------------


def _shown(path: Path, root: Path) -> str:
    """``path`` relative to the root when it is inside it, for messages."""
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)


def _discover(root: Path, folders: tuple[Path, ...], problems: list[str]) -> dict[str, Path]:
    """Pipeline files by name, directly inside each folder. The first folder wins a shared name."""
    found: dict[str, Path] = {}
    by_folded: dict[str, Path] = {}
    for folder in folders:
        if not folder.is_dir():
            problems.append(f"The pipeline folder {_shown(folder, root)} does not exist.")
            continue
        for path in sorted(p for p in folder.iterdir() if p.is_file() and p.suffix in _SUFFIXES):
            name = path.stem
            if not PIPELINE_NAME.fullmatch(name):
                problems.append(
                    f"Skipped {_shown(path, root)}: '{name}' is not a pipeline name. "
                    f"Use letters, digits, '_' and '-' only, starting with a letter or digit."
                )
            elif name in RESERVED_NAMES:
                problems.append(
                    f"Skipped {_shown(path, root)}: '{name}' is reserved for the viewer's own pages. Rename the file."
                )
            elif name.casefold() in by_folded:
                first = by_folded[name.casefold()]
                same = "" if first.stem == name else " (names that differ only in capitals are the same name)"
                problems.append(
                    f"Skipped {_shown(path, root)}: a pipeline called '{first.stem}' was already found at "
                    f"{_shown(first, root)}{same}. Rename one of them."
                )
            elif _is_pipeline_or_unreadable(path):
                found[name] = path.resolve()
                by_folded[name.casefold()] = path
            else:
                problems.append(f"Skipped {_shown(path, root)}: it has no 'steps' list, so it is not a pipeline.")
    return found


def _is_pipeline_or_unreadable(path: Path) -> bool:
    """Whether the file is a pipeline, or is not readable YAML (listed with a problem)."""
    try:
        document = read_yaml(path)
    except ProjectError:
        return True
    return isinstance(document, Mapping) and isinstance(document.get("steps"), list)


# ---------------------------------------------------------------------------
# One pipeline entry
# ---------------------------------------------------------------------------


def _entry(root: Path, name: str, path: Path, configured: Any, save_rows: bool = True) -> PipelineEntry:
    """The entry for one pipeline file. A problem is kept on the entry, never raised.

    ``save_rows`` is the project's setting; the pipeline's own entry overrides it.
    """
    try:
        text = path.read_text(encoding="utf8")
        document = read_yaml(path)
    except (OSError, UnicodeDecodeError, ProjectError) as error:
        return PipelineEntry(name, path, name, 0, (), None, None, MappingProxyType({}), str(error))
    title = document.get("name")
    needed = tuple(sorted(set(_RULE_REFERENCE.findall(text))))
    base = {
        "name": name,
        "path": path,
        "title": title if isinstance(title, str) and title else name,
        "steps": len(document["steps"]),
        "rules_needed": needed,
    }
    try:
        settings, source = _entry_settings(root, name, path, configured)
        focus = parse_focus(settings.get("focus"), name, source)
        if SAVE_ROWS in settings:
            save_rows = _save_rows(settings[SAVE_ROWS], f"'{SAVE_ROWS}' for {source}")
    except ProjectError as error:
        return PipelineEntry(**base, rules_source=None, focus=None, settings=MappingProxyType({}), problem=str(error))
    return PipelineEntry(
        **base,
        rules_source=_rules_source(settings, source),
        focus=focus,
        settings=MappingProxyType(dict(settings)),
        problem=None,
        save_rows=save_rows,
    )


def _entry_settings(root: Path, name: str, path: Path, configured: Any) -> tuple[Mapping[str, Any], str]:
    """The pipeline's settings and where they were written. Settings in two places are refused."""
    old_path = path.parent / name / OLD_SETTINGS_FILE
    old_shown = _shown(old_path, root)
    if configured is not None and old_path.is_file():
        raise ProjectError(
            f"Pipeline '{name}' has settings in {SETTINGS_FILE} and in {old_shown}. "
            f"Keep one: move what {old_shown} holds under 'pipelines: {name}:' in {SETTINGS_FILE} and delete it."
        )
    if old_path.is_file():
        old = read_yaml(old_path, number_text=True) or {}
        if not isinstance(old, Mapping):
            raise ProjectError(f"{old_shown} holds {type(old).__name__}. Write 'rules:' and 'focus:' in it.")
        refuse_unknown(old, _OLD_KEYS, old_shown)
        return old, old_shown
    where = f"pipeline '{name}' in {SETTINGS_FILE}"
    if configured is None:
        return {}, where
    if not isinstance(configured, Mapping):
        raise ProjectError(f"{where} is {configured!r}. Write its settings as 'rules:' and 'focus:' under the name.")
    refuse_unknown(configured, _ENTRY_KEYS, where)
    used = [key for key in _RULES_KEYS if key in configured]
    if len(used) > 1:
        raise ProjectError(
            f"{where} sets {' and '.join(used)}. A pipeline takes its rules from one place: keep one of "
            f"{', '.join(_RULES_KEYS)}."
        )
    if "rules" in configured:
        rule_mapping(configured["rules"] or {}, f"'rules' for {where}")
    if "rules_file" in configured:
        rules_from_file(root, name, configured["rules_file"])
    if "rules_loader" in configured and not (
        isinstance(configured["rules_loader"], str) and _LOADER_NAME.fullmatch(configured["rules_loader"])
    ):
        raise ProjectError(
            f"'rules_loader' for {where} is {configured['rules_loader']!r}. "
            f"Write the module and function as 'package.module:function'."
        )
    return configured, where


def _rules_source(settings: Mapping[str, Any], source: str) -> str | None:
    """Where the rules come from, in plain words, or None when no rules are set."""
    if "rules" in settings:
        return "settings: inline" if source.startswith("pipeline ") else source
    if "rules_file" in settings:
        return f"file {settings['rules_file']}"
    if "rules_loader" in settings:
        return f"project code {settings['rules_loader']}"
    return None


def _missing_rules_hint(entry: PipelineEntry, given: Mapping[str, Any] | None = None) -> str:
    """The refusal for a pipeline that uses rules when none are set, with the YAML to add.

    Rules a chain gives (``given``) are left out: they need no value of the pipeline's own.
    """
    missing = [rule for rule in entry.rules_needed if rule not in (given or {})]
    names = [f"${{rules.{rule}}}" for rule in missing]
    used = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    lines = "\n".join(f"      {rule}: <value>" for rule in missing)
    return (
        f"pipeline '{entry.name}' uses {used} and no rules are set for it. Add to {SETTINGS_FILE}:\n"
        f"pipelines:\n  {entry.name}:\n    rules:\n{lines}"
    )


# ---------------------------------------------------------------------------
# Finding chain files
# ---------------------------------------------------------------------------


def _discover_chains(
    root: Path,
    folders: tuple[Path, ...],
    pipelines: Mapping[str, PipelineEntry],
    problems: list[str],
    *,
    named: bool,
) -> dict[str, ChainEntry]:
    """Chain files by name, directly inside each chain folder. The first folder wins a shared name.

    A chain is run by its name, the same way a pipeline is, so a chain may not share a name with a
    pipeline. ``named`` says whether the settings name the folders; a missing default folder is
    simply a project with no chains.
    """
    found: dict[str, ChainEntry] = {}
    by_folded: dict[str, str] = {}
    pipeline_names = {name.casefold(): name for name in pipelines}
    for folder in folders:
        if not folder.is_dir():
            if named:
                problems.append(f"The chain folder {_shown(folder, root)} does not exist.")
            continue
        for path in sorted(p for p in folder.iterdir() if p.is_file() and p.suffix in _SUFFIXES):
            name, shown = path.stem, _shown(path, root)
            if not PIPELINE_NAME.fullmatch(name):
                problems.append(
                    f"Skipped {shown}: '{name}' is not a chain name. "
                    f"Use letters, digits, '_' and '-' only, starting with a letter or digit."
                )
            elif name in RESERVED_NAMES:
                problems.append(f"Skipped {shown}: '{name}' is reserved for the viewer's own pages. Rename the file.")
            elif name.casefold() in pipeline_names:
                problems.append(
                    f"Skipped {shown}: a pipeline is already called '{pipeline_names[name.casefold()]}', and a "
                    f"chain is run by its name the same way. Rename the chain file."
                )
            elif name.casefold() in by_folded:
                problems.append(
                    f"Skipped {shown}: a chain called '{by_folded[name.casefold()]}' was already found. "
                    f"Rename one of them."
                )
            else:
                found[name] = _chain_entry(name, path.resolve())
                by_folded[name.casefold()] = name
    return found


def _chain_entry(name: str, path: Path) -> ChainEntry:
    """The entry for one chain file: its title, or the problem reading it. Never raises."""
    try:
        document = read_yaml(path)
    except ProjectError as error:
        return ChainEntry(name, path, name, str(error))
    title = document.get("title") if isinstance(document, Mapping) else None
    return ChainEntry(name, path, title if isinstance(title, str) and title else name, None)
