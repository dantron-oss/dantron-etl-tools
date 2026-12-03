"""What files and tables a pipeline reads and writes, so a chain can check its order against them.

A file is matched by its full path, from the project folder; a pattern by the files it could match.
An address in storage, such as 's3://bucket/key', is matched as written, never joined to the folder. A table is matched by the environment
variable naming its connection, its schema and its name; a connection written as parts is matched by its
host and database, each as written or by the variable named, whatever the port, user or password. Both are compared without regard to
capitals, and a table written without a schema matches the same table in any schema: a hand-off
taken for one that is not there costs a refusal to read, while one missed costs a wrong figure.
For the same reason, a list_files step given its patterns in rows ('patterns_from'), and a reader
given its paths in rows ('paths_from'), is taken to read any file at all: its patterns or paths are
not known until it runs, so it must run after every pipeline in the chain that writes a file. With
'reads_under', it reads every file under the folders listed, and only those: the step refuses, as
it runs, a row naming a file anywhere else. A step that reads from the web, such as get_api, or sends to it, such as
post_api and put_api, names no file or table of the project, so it touches nothing here, except a
landing folder: get_api's 'land_to' and land_files' 'folder' write every file in the folder, and
get_api's 'replay_from' reads every file in it. land_files' 'manifest_to' is one more file it writes.
A read of a file or a pattern inside a landing folder,
such as read_json of its manifest, meets the landing that writes it. A file inside a zip archive,
'sent/2026-03.zip!ledger.xlsx', is a read of the archive, 'sent/2026-03.zip'; a pattern
'sent/*.zip!*.xlsx' is a read of the archives 'sent/*.zip' matches.

Why: docs/design/chains.md#after-is-written-down-and-checked-against-the-hand-offs
"""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..spec import Pipeline
from ..tools._archives import archive_of
from ..tools._storage import is_remote

__all__ = ["READER_CATEGORY", "WRITER_CATEGORY", "Target", "Touch", "touches"]

READER_CATEGORY = "input"
# The settings that name a file or a table. A reader or writer with none of them touches nothing.
_TARGET_FIELDS = frozenset({"path", "paths_matching", "patterns_from", "paths_from", "connection"})
WRITER_CATEGORY = "output"
# The settings that name a landing folder, by tool, and whether the step writes or reads the files in it.
_LANDING_FOLDERS: dict[str, dict[str, str]] = {
    "get_api": {"land_to": "writes", "replay_from": "reads"},
    "land_files": {"folder": "writes"},
}
# The settings that name one file a landing step writes outside its folder.
_LANDING_FILES: dict[str, tuple[str, ...]] = {"land_files": ("manifest_to",)}


@dataclass(frozen=True)
class Target:
    """A file or a table, as a pipeline names it.

    ``kind`` is ``"file"`` or ``"table"``. ``shown`` is how a person would write it. For a file,
    ``where`` is its full path; for a table, it is the connection's environment variable name, or its
    host and database when the connection is written as parts.
    """

    kind: str
    shown: str
    where: str
    schema: str | None = None
    table: str | None = None
    #: A file named by a pattern, such as ``in/bank_*.csv``, rather than one name.
    pattern: bool = False
    #: Any file at all, for a step whose patterns come in rows and are not known before it runs.
    anywhere: bool = False

    def matches(self, other: Target) -> bool:
        """Whether the two name the same file or the same table, or a pattern could take in the other's file.

        Two patterns are taken to meet when either could match the other as written, or when they
        name files in the same folder with the same ending: a hand-off taken for one that is not
        there costs a refusal, one missed costs a wrong figure.
        """
        if self.kind == "file" and other.kind == "file" and (self.pattern or other.pattern):
            return _files_meet(self, other)
        if self.kind != other.kind or self.where.casefold() != other.where.casefold():
            return False
        if self.kind == "file":
            return True
        assert self.table is not None and other.table is not None
        if self.table.casefold() != other.table.casefold():
            return False
        return self.schema is None or other.schema is None or self.schema.casefold() == other.schema.casefold()


@dataclass(frozen=True)
class Touch:
    """One step reading or writing one file or table."""

    step: str
    tool: str
    target: Target


def touches(spec: Pipeline, root: Path) -> tuple[tuple[Touch, ...], tuple[Touch, ...], tuple[str, ...]]:
    """What a loaded pipeline reads and what it writes, and the steps whose target cannot be told.

    Only tools that read (category ``input``) and tools that write (``output``) touch files and
    tables, and only those with a setting that names one. A writer's ``template`` is a file it reads.
    """
    registry = spec.registry
    assert registry is not None  # a Pipeline always fills it in
    reads: list[Touch] = []
    written: list[Touch] = []
    unknown: list[str] = []
    for step_id in spec.order():
        step = spec.step(step_id)
        tool = registry.get(step.tool)
        if step.tool in _LANDING_FOLDERS:
            # land_files' own sources come in rows, from a step before it that reads them.
            for field, how in _LANDING_FOLDERS[step.tool].items():
                folder = step.config.get(field)
                if isinstance(folder, str) and folder:
                    (written if how == "writes" else reads).append(Touch(step_id, step.tool, _folder(folder, root)))
            for field in _LANDING_FILES.get(step.tool, ()):
                path = step.config.get(field)
                if isinstance(path, str) and path:
                    written.append(Touch(step_id, step.tool, _file(path, root)))
            continue
        category = tool.category
        if category not in (READER_CATEGORY, WRITER_CATEGORY):
            continue
        if not _TARGET_FIELDS & set(tool.config_template()):
            # A tool with nowhere to name a file or table, such as list_to_rows, touches nothing.
            continue
        config = step.config
        found = _targets(config, root)
        if not found:
            unknown.append(step_id)
            continue
        into = reads if category == READER_CATEGORY else written
        into.extend(Touch(step_id, step.tool, target) for target in found)
        template = config.get("template")
        if category == WRITER_CATEGORY and isinstance(template, str) and template:
            reads.append(Touch(step_id, step.tool, _file(template, root)))
    return tuple(reads), tuple(written), tuple(unknown)


def _files_meet(one: Target, other: Target) -> bool:
    """Whether a pattern could take in the other file, or two patterns could take in one file."""
    first, second = one.where.casefold(), other.where.casefold()
    if fnmatch.fnmatchcase(second, first) or fnmatch.fnmatchcase(first, second):
        return True
    if not (one.pattern and other.pattern):
        return False
    return os.path.dirname(first) == os.path.dirname(second) and os.path.splitext(first)[1] == os.path.splitext(second)[1]


def _targets(config: Mapping[str, Any], root: Path) -> list[Target]:
    """The files or tables one step's settings name."""
    port = config.get("patterns_from")
    if isinstance(port, str) and port:
        under = _under(config.get("reads_under"), f"patterns on port '{port}'", root)
        if under:
            return under
        # '*' matches every path, so every file written in the chain is a hand-off to this step.
        return [Target("file", f"any file the patterns on port '{port}' match", "*", pattern=True, anywhere=True)]
    listed = config.get("paths_from")
    port = listed.get("port") if isinstance(listed, Mapping) else None
    if isinstance(port, str) and port:
        under = _under(config.get("reads_under"), f"paths on port '{port}'", root)
        if under:
            return under
        # The same for a reader whose paths come in rows: any file written in the chain may be one of them.
        return [Target("file", f"any file the paths on port '{port}' name", "*", pattern=True, anywhere=True)]
    if isinstance(config.get("paths_matching"), str) and config["paths_matching"]:
        # Inside an archive, the archive is the file read; it is a pattern only when its own name holds one.
        written = archive_of(config["paths_matching"])
        return [_file(written, root, pattern=written == config["paths_matching"] or any(mark in written for mark in "*?["))]
    if isinstance(config.get("path"), str) and config["path"]:
        # A writer's path holding '*' writes one file per value of a column. A file inside an archive reads the archive.
        written = archive_of(config["path"])
        return [_file(written, root, pattern="*" in written)]
    connection = _connection_key(config.get("connection"))
    if connection is None:
        return []
    if isinstance(config.get("table"), str) and config["table"]:
        return [_table(connection, config.get("schema"), config["table"])]
    tables = config.get("tables")
    if isinstance(tables, list | tuple) and tables:
        found = []
        for item in tables:
            if not (isinstance(item, Mapping) and isinstance(item.get("table"), str)):
                return []
            found.append(_table(connection, item.get("schema", config.get("schema")), item["table"]))
        return found
    return []


def _file(written: str, root: Path, *, pattern: bool = False) -> Target:
    if is_remote(written):
        # An address in storage, such as 's3://bucket/key', is the same wherever the project is.
        return Target("file", written, written, pattern=pattern)
    full = os.path.normpath(Path(root) / written)
    shown = full if Path(written).is_absolute() else Path(os.path.normpath(written)).as_posix()
    return Target("file", shown, full, pattern=pattern)


def _folder(written: str, root: Path) -> Target:
    """Every file in a landing folder, as a pattern: 'landed/2026-01/*'."""
    if is_remote(written):
        return _file(f"{written.rstrip('/')}/*", root, pattern=True)
    found = _file(written, root)
    return Target("file", f"{Path(found.shown).as_posix()}/*", os.path.join(found.where, "*"), pattern=True)


def _under(folders: Any, rows: str, root: Path) -> list[Target]:
    """Every file under each folder 'reads_under' lists, as a pattern; none when it is left out.

    ``rows`` says where the patterns or paths come from, such as "patterns on port 'plan'". A step
    with 'reads_under' refuses a row outside its folders as it runs, so these are all it can read.
    """
    if not isinstance(folders, list | tuple) or not all(isinstance(one, str) and one for one in folders):
        return []
    found = []
    for folder in folders:
        every = _folder(folder, root)
        shown = every.shown[: -len("*")]
        found.append(Target("file", f"any file under {shown} ({rows})", every.where, pattern=True))
    return found


def _connection_key(setting: Any) -> str | None:
    """How a table's connection is written, so two steps naming the same database match; None when it names none.

    A variable's name for the string form. For parts, the host and the database, each as written or as the
    variable named. The port, user and password are left out: two steps reaching one database as different
    users, or one leaving the port out, still meet, because a hand-off missed costs a wrong figure.
    """
    if isinstance(setting, str):
        return setting or None
    if not isinstance(setting, Mapping):
        return None
    shown = []
    for part in ("host", "database"):
        if isinstance(setting.get(part), str) and setting[part]:
            shown.append(f"{part} {setting[part]}")
        elif isinstance(setting.get(f"{part}_from"), str) and setting[f"{part}_from"]:
            shown.append(f"{part} from {setting[f'{part}_from']}")
        else:
            return None
    return ", ".join(shown)


def _table(connection: str, schema: Any, table: str) -> Target:
    schema = schema if isinstance(schema, str) and schema else None
    name = f"{schema}.{table}" if schema else table
    return Target("table", f"table {name} ({connection})", connection, schema, table)
