"""Running a project's pipeline and saving the run, without ever losing the last good one.

A preview runs every step except the writers and what comes after them, and never changes anything
outside the run it saves: a step that lands what it read, such as get_api with land_to, lands it in
the run's own folder. A real run also writes, and only after the reader has confirmed what it will write.

Each run is written into a hidden folder first and then renamed into place. A run that fails or is
refused goes into ``<name>.failed`` and leaves ``<name>``, the last good run, as it was.

A project whose runs are kept in storage, such as 's3://bucket/etl-runs', saves each run the same
way on this computer, then uploads it to a folder of its own there: see run_store.py.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import shutil
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import polars as pl

from ..db import describe_connection
from ..errors import ConfigError, DataError, ToolError
from ..expr import ExpressionError
from ..focus import EntityOption, FocusError, FocusSpec, available_entities
from ..preview import MANIFEST, PAGE_NAME, persist_panels, persist_trace
from ..preview_landing import LANDED, landed_folder_name, preview_lands_in
from ..runner import run_pipeline
from ..spec import Pipeline
from ..storage import is_remote
from ..trace import PipelineTrace, StepEvent, StepFailedError
from ..walk import walk_for
from . import run_store
from .live import FAILED, STOPPED, PipelineLive
from .messages import SHOWS_ONLY, Message, messages
from .project import LOCAL_WORK_FOLDER, SETTINGS_FILE, Project, PipelineEntry, ProjectError, load_entry, today_in
from .project_settings import parse_focus
from .render import build, build_panels

__all__ = [
    "ENTITIES_FILE",
    "FAILED_SUFFIX",
    "KINDS",
    "RUN_FILE",
    "UNSENT_SUFFIX",
    "Plan",
    "RunRecord",
    "Write",
    "execute",
    "last_runs",
    "latest",
    "open_run",
    "project_runs",
    "run_files",
    "preview_plan",
    "run_folder",
    "save_run",
    "writes",
    "writes_digest",
]

RUN_FILE = "run.json"
FAILED_SUFFIX = ".failed"
#: A run kept in storage whose upload failed stays on this computer in ``<runs folder>/<name>.unsent/<run id>``.
UNSENT_SUFFIX = ".unsent"
ENTITIES_FILE = "entities.json"
WRITER_CATEGORY = "output"
KINDS = ("preview", "real")
#: Between a pipeline's name and a random part: the hidden folder a preview's steps land in until it is saved.
_LANDING = ".landing-"

#: Held while a slot folder is moved aside and replaced, so a reader never puts back a folder a
#: save in this process has only just moved aside.
_SWAP_LOCK = threading.Lock()

#: A saved run can hold personal or financial rows, so what a run makes is for its owner only.
_OWNER_ONLY_FOLDER = 0o700
_OWNER_ONLY_FILE = 0o600


# ---------------------------------------------------------------------------
# What a preview runs, and what a real run writes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """The steps a preview runs, and the steps it holds back, both in run order."""

    runs: tuple[str, ...]
    held_back: tuple[str, ...]


def _is_writer(spec: Pipeline, step_id: str) -> bool:
    registry = spec.registry
    assert registry is not None  # a Pipeline always fills it in
    tool = spec.step(step_id).tool
    return registry.get(tool).category == WRITER_CATEGORY and tool not in SHOWS_ONLY


def preview_plan(spec: Pipeline) -> Plan:
    """Hold back every writer and every step fed by one. Everything else runs."""
    held: list[str] = []
    runs: list[str] = []
    for step_id in spec.order():
        fed_by_held = any(ref.step in held for ref in spec.step(step_id).inputs.values())
        if fed_by_held or _is_writer(spec, step_id):
            held.append(step_id)
        else:
            runs.append(step_id)
    return Plan(runs=tuple(runs), held_back=tuple(held))


@dataclass(frozen=True)
class Write:
    """One thing a writer step changes: a file, a table, or something else it names.

    ``settings`` is the writer step's whole configuration as compact JSON, so the digest changes
    when any setting does, not only the ones ``detail`` puts into words.
    """

    step: str
    tool: str
    kind: str
    target: str
    detail: str
    settings: str


def _plain(value: Any) -> Any:
    """A configuration value as plain JSON data."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


def _compact(value: Any) -> str:
    return json.dumps(_plain(value), sort_keys=True, separators=(",", ":"), default=str)


def _setting(config: Mapping[str, Any], template: Mapping[str, Any], key: str) -> Any:
    """The value a step sets for ``key``, or the tool's default for it."""
    if key in config:
        return config[key]
    field = template.get(key)
    return getattr(field, "default", None)


def _is_set(config: Mapping[str, Any], template: Mapping[str, Any], key: str) -> bool | None:
    """Whether an on-or-off setting is on, from the step or its tool's default; None if there is none."""
    if key not in config and key not in template:
        return None
    return bool(_setting(config, template, key))


def _what_is_there(config: Mapping[str, Any], template: Mapping[str, Any]) -> list[str]:
    """What a file writer does with a file, or a template tab, already at its target."""
    overwrite = _is_set(config, template, "overwrite")
    if overwrite is None:
        return []
    if not overwrite:
        return ["stops if the file is already there"]
    tabs = " and any template tab a sheet names" if config.get("template") else ""
    return [f"replaces the file if it is already there{tabs}"]


def _when_empty(config: Mapping[str, Any], template: Mapping[str, Any], *, file: bool) -> list[str]:
    """What a writer does when it is handed no rows."""
    allow = _is_set(config, template, "allow_empty")
    if allow is None:
        return []
    if not allow:
        return ["stops the run if there are no rows"]
    return ["writes headings only if there are no rows" if file else "loads even if there are no rows"]


def _sheets(config: Mapping[str, Any]) -> list[str]:
    """Each sheet a workbook writer makes, and what it does when its rows are empty."""
    parts = []
    for item in config.get("sheets") or ():
        if not isinstance(item, Mapping):
            continue
        name = item.get("sheet", item.get("port"))
        if item.get("allow_empty"):
            parts.append(f"sheet {name} is written with headings only if it has no rows")
        else:
            parts.append(f"sheet {name} stops the run if it has no rows")
    return parts


def _table_mode(config: Mapping[str, Any]) -> list[str]:
    """What a table writer does with the rows already in the table."""
    mode = config.get("mode")
    if mode == "replace":
        return ["empties the table, then loads the rows"]
    if mode == "append":
        return ["adds the rows to what is there"]
    if mode == "merge":
        keys = config.get("keys") or ()
        on = ", ".join(map(str, keys)) if isinstance(keys, list | tuple) else str(keys)
        parts = [f"updates the rows matching on {on} and adds the rest"]
        rule = config.get("when_incoming_is_null")
        if rule == "keep_published":
            parts.append("a blank incoming value keeps the published value")
        elif rule == "overwrite":
            parts.append("a blank incoming value blanks the published value")
        return parts
    return [f"mode {mode}"] if mode is not None else []


def _detail(config: Mapping[str, Any], template: Mapping[str, Any], *, file: bool) -> str:
    """In plain words: what the write does with what is already there, with no rows, and where it goes."""
    parts = _what_is_there(config, template)
    if config.get("template"):
        parts.append(f"starts from the template {config['template']}")
    parts += _sheets(config)
    parts += _table_mode(config)
    parts += _when_empty(config, template, file=file)
    if "connection" in config:
        # Which database the variable points at now, so a change of target before the run is a change of digest.
        parts.append(f"in {describe_connection(config['connection'])}")
    return "; ".join(parts)


def _web_address(config: Mapping[str, Any]) -> str:
    """The address a sending step names, as the file writes it: an environment variable stands for its value."""
    if isinstance(config.get("url"), str):
        return config["url"]
    path = config.get("url_path")
    return f"${{{config['url_from']}}}" + (f"/{str(path).lstrip('/')}" if isinstance(path, str) else "")


def _web_detail(config: Mapping[str, Any], template: Mapping[str, Any]) -> str:
    """In plain words: how a sending step sends, what a failed request does, and what no rows does."""
    send = _setting(config, template, "send")
    parts = ["sends all rows in one request" if send == "all_rows" else "sends each row as its own request"]
    on_error = _setting(config, template, "on_error")
    if on_error == "record":
        parts.append("records a failed request and carries on")
    elif on_error == "stop":
        parts.append("stops at the first failed request")
    allow = _is_set(config, template, "allow_empty")
    if allow is not None:
        parts.append("sends nothing if there are no rows" if allow else "stops the run if there are no rows")
    return "; ".join(parts)


def _table_name(schema: Any, table: Any) -> str:
    return f"{schema}.{table}" if schema else str(table)


def writes(spec: Pipeline, root: Path) -> tuple[Write, ...]:
    """Everything a real run would write, one entry per file or table, in run order."""
    registry = spec.registry
    assert registry is not None
    found: list[Write] = []
    for step_id in spec.order():
        step = spec.step(step_id)
        tool = registry.get(step.tool)
        if tool.category != WRITER_CATEGORY or step.tool in SHOWS_ONLY:
            continue
        config = step.config
        template = tool.config_template()
        settings = _compact(config)
        tables = config.get("tables")
        if isinstance(config.get("path"), str):
            # An address in cloud storage, such as 's3://bucket/key', is shown as written, not as a local path.
            target = config["path"] if "://" in config["path"] else str(Path(root) / config["path"])
            found.append(Write(step_id, step.tool, "file", target, _detail(config, template, file=True), settings))
        elif isinstance(config.get("folder"), str):
            target = config["folder"] if "://" in config["folder"] else str(Path(root) / config["folder"])
            found.append(Write(step_id, step.tool, "folder", target, _detail(config, template, file=True), settings))
        elif isinstance(config.get("table"), str):
            target = _table_name(config.get("schema"), config["table"])
            found.append(Write(step_id, step.tool, "table", target, _detail(config, template, file=False), settings))
        elif isinstance(tables, list | tuple) and tables and all(
            isinstance(item, Mapping) and isinstance(item.get("table"), str) for item in tables
        ):
            for item in tables:
                target = _table_name(item.get("schema", config.get("schema")), item["table"])
                item_template = getattr(template.get("tables"), "items", None)
                fields = dict(getattr(item_template, "fields", None) or {})
                detail = _detail({**config, **item}, {**template, **fields}, file=False)
                found.append(Write(step_id, step.tool, "table", target, detail, settings))
        elif isinstance(config.get("url"), str) or isinstance(config.get("url_from"), str):
            found.append(Write(step_id, step.tool, "web", _web_address(config), _web_detail(config, template), settings))
        else:
            found.append(Write(step_id, step.tool, "other", settings, "", settings))
    return tuple(found)


def writes_digest(found: Sequence[Write]) -> str:
    """A fingerprint of what a real run writes. It changes when any write or any writer setting changes."""
    text = json.dumps([asdict(one) for one in found], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf8")).hexdigest()


# ---------------------------------------------------------------------------
# The saved runs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunRecord:
    """What ``run.json`` says about one saved run, and where that run is."""

    pipeline: str
    kind: str
    outcome: str
    started: str
    finished: str | None
    steps_total: int
    steps_ran: int
    held_back: tuple[str, ...]
    failed_step: str | None
    message: str | None
    directory: Path
    focus: FocusSpec | None = None
    #: False when the pipeline's save_rows setting kept the rows out of this run.
    rows_saved: bool = True
    #: The moment the run started, which every run_started() in it gave, as ISO 8601 text with no zone.
    #: None for a run saved before it was recorded, or refused before it started.
    run_started: str | None = None
    #: The same moment in UTC, which every run_started_utc() in it gave, as ISO 8601 text. None for a
    #: run saved before it was recorded, or given a moment with no UTC offset.
    run_started_utc: str | None = None
    #: What the run's show_message steps showed, when it finished. Not saved in run.json: the lines
    #: are on each step's `shown` port, kept with the run's other frames.
    messages: tuple[Message, ...] = ()
    #: Where the run is kept: its folder on this computer, or its folder's address in storage, such as
    #: 's3://bucket/etl-runs/orders/2026-12-04T10-15-00-000000Z-1a2b3c'. The command's ``view --run`` opens it.
    #: For a run in storage, ``directory`` is the folder on this computer its files are fetched into.
    saved_to: str = ""


def _focus_data(focus: FocusSpec | None) -> dict[str, Any] | None:
    """A focus in the form the settings file takes, to save with a run."""
    if focus is None:
        return None
    via = {str(port): {"from": str(rule.from_port), "key": rule.key} for port, rule in focus.via.items()}
    return {"columns": list(focus.identity), "via": via}


def _saved_focus(data: Mapping[str, Any], name: str) -> FocusSpec | None:
    """The focus a run was saved with, or None when it had none or it does not read back."""
    try:
        return parse_focus(data.get("focus"), name, "a saved run")
    except ProjectError:
        return None


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _unknown(name: str, directory: Path, stamp: Path) -> RunRecord:
    """A run saved by something else: it has ports but no record of how it ran."""
    started = datetime.fromtimestamp(stamp.stat().st_mtime).astimezone().isoformat()
    return RunRecord(name, "unknown", "unknown", started, None, 0, 0, (), None, None, directory, saved_to=str(directory))


def _read(directory: Path, name: str) -> RunRecord | None:
    if not directory.is_dir():
        return None
    record_file = directory / RUN_FILE
    if record_file.is_file():
        try:
            data = json.loads(record_file.read_text(encoding="utf8"))
            return RunRecord(
                pipeline=str(data.get("pipeline", name)),
                kind=str(data.get("kind", "unknown")),
                outcome=str(data.get("outcome", "unknown")),
                started=str(data["started"]),
                finished=data.get("finished"),
                steps_total=int(data.get("steps_total", 0)),
                steps_ran=int(data.get("steps_ran", 0)),
                held_back=tuple(data.get("held_back") or ()),
                failed_step=data.get("failed_step"),
                message=data.get("message"),
                directory=directory,
                focus=_saved_focus(data, name),
                rows_saved=data.get("rows_saved", True) is not False,
                run_started=data["run_started"] if isinstance(data.get("run_started"), str) else None,
                run_started_utc=data["run_started_utc"] if isinstance(data.get("run_started_utc"), str) else None,
                saved_to=str(directory),
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            return _unknown(name, directory, record_file)
    if (directory / MANIFEST).is_file():
        return _unknown(name, directory, directory / MANIFEST)
    return None


def _recover(folder: Path, slot: str) -> None:
    """Put back a run a save moved aside and then stopped before putting the new one in."""
    with _SWAP_LOCK:
        if (folder / slot).exists():
            return
        aside = sorted(folder.glob(f".{slot}.old-*"), key=lambda path: path.stat().st_mtime)
        if aside:
            with contextlib.suppress(OSError):
                aside[-1].rename(folder / slot)


def last_runs(runs_folder: Path, name: str) -> tuple[RunRecord | None, RunRecord | None]:
    """The last good run and the last failed or refused one, each ``None`` when there is none."""
    folder = Path(runs_folder)
    slots = (name, f"{name}{FAILED_SUFFIX}")
    if folder.is_dir():
        for slot in slots:
            _recover(folder, slot)
    return _read(folder / slots[0], name), _read(folder / slots[1], name)


def _when(record: RunRecord) -> datetime:
    try:
        moment = datetime.fromisoformat(record.started)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return moment if moment.tzinfo else moment.astimezone()


def latest(good: RunRecord | None, failed: RunRecord | None) -> RunRecord | None:
    """Whichever of the two started last."""
    if good is None or failed is None:
        return good or failed
    return failed if _when(failed) >= _when(good) else good


def project_runs(project: Project, name: str) -> tuple[RunRecord | None, RunRecord | None]:
    """The last good run of pipeline ``name`` and the last failed or refused one, wherever the project keeps runs.

    In storage, the failed one is kept only when it is newer than the good one, as a good run saved to
    a folder deletes the failed one. A run whose upload did not finish is never one of them.
    """
    if project.runs_store is None:
        return last_runs(project.runs_folder, name)
    failed = None
    for address, marker in run_store.stored_runs(project.runs_store, project.runs_storage, name):
        record = _stored_record(address, marker)
        if record.outcome == "finished":
            return record, failed
        failed = failed or record
    return None, failed


def _stored_record(address: str, marker: Mapping[str, Any]) -> RunRecord:
    """The record of a run kept in storage, from its complete.json. Its files are fetched into ``directory``."""
    data = dict(marker["run"])
    data.setdefault("pipeline", run_store.file_name(address.rsplit("/", 1)[0]))
    try:
        return replace(_record(run_store.cache_folder(address), data), saved_to=address)
    except (ValueError, KeyError, TypeError, AttributeError):
        started = str(marker.get("uploaded") or "")
        directory = run_store.cache_folder(address)
        return RunRecord(str(data["pipeline"]), "unknown", "unknown", started, None, 0, 0, (), None, None, directory, saved_to=address)


def open_run(where: str, settings: Mapping[str, Any] | None = None) -> RunRecord:
    """The saved run at ``where``: a run's folder on this computer, or the address of one in storage.

    ``where`` is what a save reports as ``saved_to``. ``settings`` are the storage's sign-in settings,
    such as a project's runs_storage. Refused with a ProjectError when no saved run is there.
    """
    if is_remote(where):
        try:
            marker = run_store.read_marker(where, settings or {})
        except ConfigError as refusal:
            raise ProjectError(str(refusal)) from refusal
        if marker is None:
            raise ProjectError(
                f"There is no complete run at '{where}': its {run_store.COMPLETE_FILE} is not there. A run whose "
                f"upload did not finish is never shown. Check the address: it is the run's own folder, as the "
                f"run reported when it was saved."
            )
        return _stored_record(where.rstrip("/"), marker)
    folder = Path(where).resolve()
    record = _read(folder, folder.name)
    if record is None:
        raise ProjectError(
            f"There is no saved run in {where}: it holds neither {RUN_FILE} nor {MANIFEST}. Name the run's own "
            f"folder, as the run reported when it was saved."
        )
    return record


def run_files(record: RunRecord, settings: Mapping[str, Any] | None = None) -> Callable[[str], bool] | None:
    """For a run kept in storage, what fetches one of its files into ``record.directory``; None for a run here."""
    if not is_remote(record.saved_to):
        return None
    return run_store.fetcher(record.saved_to, settings or {})


def _swap_in(incoming: Path, target: Path) -> None:
    """Put ``incoming`` where ``target`` is. The old folder is moved aside first, then deleted."""
    aside = None
    with _SWAP_LOCK:
        if target.exists():
            aside = target.with_name(f".{target.name}.old-{secrets.token_hex(6)}")
            target.rename(aside)
        try:
            incoming.rename(target)
        except OSError:
            if aside is not None:
                aside.rename(target)
            raise
    if aside is not None:
        shutil.rmtree(aside, ignore_errors=True)


def _clear_incoming(folder: Path, name: str) -> None:
    """Delete folders an interrupted save or preview of this pipeline left behind."""
    if folder.is_dir():
        for pattern in (f".{name}.incoming-*", f".{name}{_LANDING}*"):
            for stale in folder.glob(pattern):
                shutil.rmtree(stale, ignore_errors=True)


def _owner_only(path: Path, mode: int) -> None:
    """Set ``path``'s permissions to ``mode``, or leave them where a system will not change them.

    Windows keeps only a read-only flag, and some shared or mounted drives refuse the change. A run
    is saved either way; docs/concepts.md says what is and is not done there.
    """
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def _make_folder(folder: Path) -> None:
    """Make ``folder`` and any folder above it that is missing, each for the owner only.

    A folder that is already there, made by the user or by an earlier run, is left as it is.
    """
    missing = []
    at = folder
    while not at.exists():
        missing.append(at)
        at = at.parent
    for one in reversed(missing):
        try:
            one.mkdir(mode=_OWNER_ONLY_FOLDER)
        except FileExistsError:
            continue  # made by another save at the same moment; left as it is
        _owner_only(one, _OWNER_ONLY_FOLDER)
        if one.name == LOCAL_WORK_FOLDER:
            # What a project keeps here is for this computer only, never for its repository.
            with contextlib.suppress(OSError):
                (one / ".gitignore").write_bytes(b"*\n")


def _keep_for_owner(incoming: Path) -> None:
    """Make every folder in a run being saved owner-only, and every file in it owner-only too."""
    for parent, folders, files in os.walk(incoming):
        for name in folders:
            _owner_only(Path(parent) / name, _OWNER_ONLY_FOLDER)
        for name in files:
            _owner_only(Path(parent) / name, _OWNER_ONLY_FILE)


def _slot(project: Project, name: str, good: bool) -> Path:
    """Where a run of pipeline ``name`` is saved: its good slot, or its failed slot."""
    return project.runs_folder / (name if good else f"{name}{FAILED_SUFFIX}")


@dataclass(frozen=True)
class _Where:
    """Where one run is saved: its slot folder here, or, in storage, its own folder's address.

    ``folder`` is where the run is, on this computer: the slot, or for a run in storage, the folder it is
    left in when its upload fails. ``address`` is None for a run saved to a folder.
    """

    folder: Path
    address: str | None = None

    @property
    def shown(self) -> str:
        return self.address or str(self.folder)


def _where(project: Project, name: str, good: bool) -> _Where:
    """Where the next run of pipeline ``name`` is saved, chosen before anything is written."""
    if project.runs_store is None:
        return _Where(_slot(project, name, good))
    run_id = run_store.new_run_id()
    unsent = project.runs_folder / f"{name}{UNSENT_SUFFIX}" / run_id
    return _Where(unsent, run_store.run_address(project.runs_store, name, run_id))


def _save(project: Project, name: str, where: _Where, good: bool, fill: Callable[[Path], None]) -> Path:
    """Write a run into a hidden folder, then move it into the good or the failed slot, or upload it.

    The hidden folder is made for the owner only before anything is written into it, so no one else
    can open a file in it at any point. Everything in it is made owner-only before it moves into place.
    Returns the folder the run is in on this computer, or for a run in storage, its cache folder.
    """
    folder = project.runs_folder
    _make_folder(folder)
    failed_slot = _slot(project, name, False)
    incoming = folder / f".{name}.incoming-{secrets.token_hex(6)}"
    incoming.mkdir(mode=_OWNER_ONLY_FOLDER)
    _owner_only(incoming, _OWNER_ONLY_FOLDER)
    try:
        fill(incoming)
        _keep_for_owner(incoming)
        if where.address is not None:
            _upload(project, name, where, incoming)
            return run_store.cache_folder(where.address)
        _swap_in(incoming, where.folder)
    except BaseException:
        shutil.rmtree(incoming, ignore_errors=True)
        raise
    # A good run makes the last failed one out of date, so it is deleted.
    if good and failed_slot.exists():
        shutil.rmtree(failed_slot)
    return where.folder


def _upload(project: Project, name: str, where: _Where, incoming: Path) -> None:
    """Upload a run saved in ``incoming`` to its folder in storage, complete.json last, then remove it here.

    When the upload fails, the run is moved to ``where.folder`` and kept, and the refusal says where.
    Why: docs/design/run-storage.md#saving-a-run
    """
    from ..cli import COMMAND

    assert where.address is not None
    try:
        run_store.upload_run(where.address, project.runs_storage, incoming)
    except ConfigError as refusal:
        _make_folder(where.folder.parent)
        os.replace(incoming, where.folder)
        raise ProjectError(
            f"The run of pipeline '{name}' was saved on this computer but could not be uploaded to "
            f"'{where.address}': {refusal}. The run is still at {where.folder}. Open it with: "
            f"{COMMAND} view --run {where.folder}"
        ) from refusal
    shutil.rmtree(incoming, ignore_errors=True)


def _write_record(directory: Path, record: Mapping[str, Any]) -> None:
    (directory / RUN_FILE).write_text(json.dumps(record, indent=2), encoding="utf8")


def _record(directory: Path, data: Mapping[str, Any], saved_to: str | None = None) -> RunRecord:
    # Kept in run.json for a reader, not on the record: the chain's values and the files each step read.
    fields = {key: value for key, value in data.items() if key not in ("chain", "files_read", "as_of", "landed")}
    fields.update(held_back=tuple(data["held_back"]), directory=directory, saved_to=saved_to or str(directory))
    fields["rows_saved"] = data.get("rows_saved", True) is not False
    fields["focus"] = _saved_focus(data, str(data["pipeline"]))
    return RunRecord(**fields)


def _as_text(trace: PipelineTrace, focus: FocusSpec, options: Sequence[EntityOption]) -> list[str]:
    """Each entity value as the text the row matching compares with: its column cast to String."""
    by_type: dict[pl.DataType, list[int]] = {}
    for at, option in enumerate(options):
        port = option.ports[0]
        column = focus.identity_column(trace.shapes[port].columns)
        by_type.setdefault(trace.frames[port].schema[column], []).append(at)
    texts = [""] * len(options)
    for dtype, places in by_type.items():
        values = pl.Series([options[at].value for at in places], dtype=dtype).cast(pl.String, strict=False)
        for at, text in zip(places, values.to_list(), strict=True):
            texts[at] = text
    return texts


def _entities(trace: PipelineTrace, focus: FocusSpec) -> dict[str, Any]:
    """Every entity the run can be followed by, as text. A focus that cannot list them says why."""
    found: dict[str, Any] = {"label": focus.label, "columns": list(focus.identity)}
    try:
        found["values"] = _as_text(trace, focus, available_entities(trace, focus))
    except FocusError as reason:
        found["values"] = []
        found["reason"] = str(reason)
    return found


def run_folder(project: Project) -> Path:
    """The folder a run reads a relative file path from: the project folder.

    The viewer's runs pass it to the runner as ``base_dir``, and the viewer's file lookups use it too,
    so a path shown on the page is the path the run uses.
    """
    return project.root


def _refuse(project: Project, entry: PipelineEntry, data: dict[str, Any], message: str) -> RunRecord:
    data.update(outcome="refused", message=message, finished=_now())
    where = _where(project, entry.name, False)
    target = _save(project, entry.name, where, False, lambda into: _write_record(into, data))
    return _record(target, data, where.address)


def execute(
    project: Project,
    entry: PipelineEntry,
    kind: str,
    *,
    sink: Callable[[StepEvent], None] | None = None,
    confirm_digest: str | None = None,
    given: Mapping[str, Any] | None = None,
    chain: str | None = None,
    as_of: date | None = None,
    as_of_zone: str | None = None,
    run_started: datetime | None = None,
    live_id: str | None = None,
) -> RunRecord:
    """Run one pipeline as a preview or for real, save the run, and return its record.

    A real run needs ``confirm_digest`` to equal the digest of what it writes now. Otherwise it is
    refused with a ProjectError before anything runs or is saved.

    ``given`` holds rule values a chain hands this run, which replace the pipeline's own; ``chain``
    names that chain. Both are saved with the run, so its record says where its values came from.

    ``as_of`` is the date today() gives. Left out, it is today in the project's time_zone. A pipeline
    that calls today() with neither is refused. The date, its zone and where it came from are saved;
    ``as_of_zone`` names the zone a chain read its date in, for a date that was not given by hand.

    ``run_started`` is the moment run_started() gives: a chain hands each of its pipelines the moment
    the chain started. Left out, the run reads the clock once when it starts. It is saved either way.

    While it runs, its live progress is kept in the ``.live`` folder of the project's runs folder, for
    the viewer (live.py). ``live_id`` names that file; a chain names it so it can find each pipeline's file.
    """
    import yaml

    if kind not in KINDS:
        raise ProjectError(f"a run is 'preview' or 'real', not {kind!r}")
    _clear_incoming(project.runs_folder, entry.name)
    data: dict[str, Any] = {
        "pipeline": entry.name,
        "kind": kind,
        "outcome": "finished",
        "started": _now(),
        "finished": None,
        "steps_total": entry.steps,
        "steps_ran": 0,
        "held_back": [],
        "failed_step": None,
        "message": None,
        "focus": _focus_data(entry.focus),
        "rows_saved": entry.save_rows,
    }
    if chain is not None:
        data["chain"] = {"name": chain, "values": json.loads(_compact(dict(given or {})))}
    try:
        day, zone = (as_of, as_of_zone) if as_of is not None else today_in(project)
        spec = load_entry(project, entry, given, day, run_started)
    except (ToolError, ExpressionError, yaml.YAMLError, OSError) as refusal:
        return _refuse(project, entry, data, str(refusal))
    data["steps_total"] = len(spec.steps)
    dated = spec.today_steps()
    if dated:
        if day is None:
            return _refuse(
                project, entry, data,
                f"step '{dated[0]}' calls today(), and the project states no time zone to read today's date in. "
                f"Add a line such as 'time_zone: America/New_York' to {SETTINGS_FILE}, or give the date with "
                f"--as-of 2026-11-30.",
            )
        data["as_of"] = {"date": day.isoformat(), "time_zone": zone, "given": zone is None}

    until: tuple[str, ...] | None = None
    if kind == "real":
        if confirm_digest != writes_digest(writes(spec, project.root)):
            raise ProjectError(
                f"what pipeline '{entry.name}' writes has changed since it was confirmed, or it was "
                "never confirmed. Look at what it writes again and confirm that."
            )
    else:
        plan = preview_plan(spec)
        data["held_back"] = list(plan.held_back)
        if not plan.runs:
            return _refuse(
                project, entry, data,
                f"every step in pipeline '{entry.name}' writes or follows a writer, so a preview has "
                "nothing to run. Run it for real to see it.",
            )
        until = plan.runs if plan.held_back else None

    # A preview never changes anything outside the viewer: a step that lands what it read, such as
    # get_api with land_to, lands it here, and the save moves it into the run's own folder.
    # Why: docs/design/viewer.md#a-preview-lands-in-its-own-run
    staging = project.runs_folder / f".{entry.name}{_LANDING}{secrets.token_hex(6)}" if kind == "preview" else None
    # Why: docs/design/viewer.md#live-progress
    live = PipelineLive(project.runs_folder, entry.name, kind, walk_for(spec, until)[1], chain=chain, live_id=live_id)

    def follow(event: StepEvent) -> None:
        live(event)
        if sink is not None:
            sink(event)

    try:
        if staging is not None:
            _make_folder(staging)
        with preview_lands_in(staging / LANDED) if staging is not None else contextlib.nullcontext():
            try:
                trace = run_pipeline(spec, until=until, sink=follow, base_dir=run_folder(project))
            except StepFailedError as failure:
                record = _save_trace(
                    project, spec, trace=failure.trace, data=data, focus=entry.focus, failure=failure, staging=staging
                )
            else:
                record = _save_trace(project, spec, trace=trace, data=data, focus=entry.focus, failure=None, staging=staging)
    except BaseException as error:
        live.end(FAILED if isinstance(error, Exception) else STOPPED)
        raise
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
    live.end(record.outcome, failed_step=record.failed_step, saved_to=record.saved_to)
    return record


def _save_trace(
    project: Project,
    spec: Pipeline,
    *,
    trace: PipelineTrace,
    data: dict[str, Any],
    focus: FocusSpec | None,
    failure: StepFailedError | None,
    staging: Path | None = None,
) -> RunRecord:
    """Save a trace with its record, in the good slot if it finished and the failed slot if not.

    When the pipeline keeps no rows, only the shape of each port is saved, and a failure's message
    loses the rows it lists. The sentence itself is kept: it is what says why the run stopped.

    ``staging`` is where a preview's steps landed what they read. Its 'landed' folder moves into the
    saved run, and the record says, for each step, where its folder is.
    """
    rows = data["rows_saved"]
    if failure is not None:
        data.update(outcome="failed", failed_step=failure.step_id, message=_failure_text(failure, rows))
    data["steps_ran"] = sum(1 for event in trace.events if event.step_id != data["failed_step"])
    if trace.run_started is not None:
        data["run_started"] = trace.run_started.isoformat()
    if trace.run_started_utc is not None:
        data["run_started_utc"] = trace.run_started_utc.isoformat()
    data["focus"] = _focus_data(focus)
    read = {
        event.step_id: [{"file": one.name, "rows": one.rows, "sha256": one.sha256} for one in event.files_read]
        for event in trace.events
        if event.files_read
    }
    if read:
        data["files_read"] = read
    landed = None if staging is None else staging / LANDED
    good = data["outcome"] == "finished"
    where = _where(project, str(data["pipeline"]), good)
    if landed is not None and landed.is_dir():
        data["landed"] = {
            event.step_id: (
                f"{where.address}/{LANDED}/{landed_folder_name(event.step_id)}"
                if where.address is not None
                else str(where.folder / LANDED / landed_folder_name(event.step_id))
            )
            for event in trace.events
            if (landed / landed_folder_name(event.step_id)).is_dir()
        }

    def fill(into: Path) -> None:
        if landed is not None and landed.is_dir():
            os.replace(landed, into / LANDED)
        persist_trace(trace, into, rows=rows)
        persist_panels(build_panels(spec, trace, focus, rows_saved=rows), into)
        total = None
        if focus is not None and rows:
            listed = _entities(trace, focus)
            total = len(listed["values"])
            (into / ENTITIES_FILE).write_text(json.dumps(listed), encoding="utf8")
        data["finished"] = _now()
        page = build(spec, trace, focus, run={**data, "entities": total})
        (into / PAGE_NAME).write_text(page, encoding="utf-8")
        _write_record(into, data)

    target = _save(project, str(data["pipeline"]), where, good, fill)
    record = _record(target, data, where.address)
    return record if failure is not None else replace(record, messages=messages(spec, trace))


def _failure_text(failure: StepFailedError, rows: bool) -> str:
    """The failure's message, without the example rows a refusal lists when rows are not kept."""
    text = str(failure)
    cause = failure.__cause__
    if not rows and isinstance(cause, DataError) and cause.examples_text:
        text = text.replace(cause.examples_text, " (the rows are not shown: this pipeline does not save rows)")
    return text


def _left_out(spec: Pipeline, until: tuple[str, ...]) -> list[str]:
    """The steps a run cut short by ``until`` did not run, in run order. Nothing when it ran whole.

    A step that ran to reach a named one is not left out, nor is a check a writer waited for.
    """
    if not until:
        return []
    ran = spec.run_closure(until)
    return [step for step in spec.order() if step not in ran]


def save_run(
    project: Project,
    name: str,
    spec: Pipeline,
    trace: PipelineTrace,
    *,
    failure: StepFailedError | None = None,
    focus: FocusSpec | None = None,
    kind: str = "real",
    started: str | None = None,
) -> RunRecord:
    """Save a run a project's own script made, so the viewer lists and shows it like its own runs.

    ``name`` must be one of the project's pipelines. Pass the ``StepFailedError`` as ``failure`` when
    the run stopped; it is then saved beside the last good run, which is kept. ``focus`` is the
    column to follow; left out, the project's setting for this pipeline is used. ``started`` is when
    the run began, as ISO 8601 text; left out, it is now.
    """
    entry = project.pipelines.get(name)
    if entry is None:
        known = ", ".join(project.pipelines) or "none"
        raise ProjectError(f"the project has no pipeline '{name}' to save a run for; it has: {known}")
    if kind not in KINDS:
        raise ProjectError(f"a run is 'preview' or 'real', not {kind!r}")
    _clear_incoming(project.runs_folder, name)
    data: dict[str, Any] = {
        "pipeline": name,
        "kind": kind,
        "outcome": "finished",
        "started": started or _now(),
        "finished": None,
        "steps_total": len(spec.steps),
        "steps_ran": 0,
        "held_back": _left_out(spec, trace.until),
        "failed_step": None,
        "message": None,
        "focus": None,
        "rows_saved": entry.save_rows,
    }
    if trace.as_of is not None:
        # The script gave the date when it loaded the pipeline, so no zone is known.
        data["as_of"] = {"date": trace.as_of.isoformat(), "time_zone": None, "given": True}
    return _save_trace(project, spec, trace=trace, data=data, focus=focus or entry.focus, failure=failure)
