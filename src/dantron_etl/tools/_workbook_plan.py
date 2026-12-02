"""write_excel: which workbooks a step writes, and which tabs go in each.

One sheet entry is one tab, or one tab per value of a column ('sheet_name_from'). One step is one
workbook, or one workbook per value of a column ('file_name_from'), each sheet entry's port giving
that workbook its rows, or one workbook named by the one row of 'file_name_port'. Every name is worked out, and refused if a workbook cannot hold it, before
anything is written.

Why: docs/design/tools.md#write_excel
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, DataError, require_columns
from ._per_value import FILE_NAME_FROM, FILE_NAME_PORT, name_key, named, one_file_name, split
from ._spreadsheet import FORBIDDEN_SHEET_CHARACTERS, MAX_SHEET_NAME_LENGTH
from ._workbook_columns import label_frames, settle_columns

SHEET_NAME_FROM: Final[str] = "sheet_name_from"
SHEET_NAME_FROM_PORT: Final[str] = "sheet_name_from_port"


@dataclass(frozen=True)
class Tab:
    """One tab to write: its sheet entry, its name, its rows (the 'when' columns still in), and the
    rows of each of its blocks, in the order the entry lists them.

    The rows have lost the columns 'drop_empty_columns' leaves out of this file, listed by port in
    `dropped`. `labels` holds each table's heading labels by port: column name to the text shown.
    """

    entry: Mapping[str, Any]
    sheet: str
    frame: pl.DataFrame
    blocks: tuple[pl.DataFrame, ...] = ()
    labels: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    dropped: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class Book:
    """One workbook to write: where it goes, and its tabs in the order the sheet entries give them."""

    path: str
    tabs: tuple[Tab, ...]


def plan(config: Mapping[str, Any], frames: Mapping[str, pl.DataFrame]) -> list[Book]:
    """Every workbook this step writes, with its tabs. Refuses a file or tab name a workbook cannot take."""
    column = config.get(FILE_NAME_FROM)
    books: list[tuple[str, dict[str, pl.DataFrame], str | None]]
    if column is None:
        books = [(config["path"], {port: frames[port] for port in table_ports(config)}, None)]
    elif config.get(FILE_NAME_PORT) is not None:
        # One workbook, named by the naming port's one row. No other port is split by the column, and
        # the naming port, written as a tab too, leaves the column out as a split port does.
        naming = config[FILE_NAME_PORT]
        value = one_file_name("write_excel", frames[naming], column, naming)
        rows = {port: frames[port].drop(column) if port == naming else frames[port] for port in table_ports(config)}
        books = [(named(config["path"], value), rows, None)]
        column = None
    else:
        books = list(_per_file(config, frames, column))
    planned = []
    for path, rows, value in books:
        labels = label_frames(config, frames, column, value)
        tabs: list[Tab] = []
        for entry in config["sheets"]:
            blocks = tuple(rows[block["port"]] for block in entry.get("blocks") or ())
            if entry.get(SHEET_NAME_FROM_PORT) is not None:
                sheet = _name_from_port(entry, frames, column, value, path)
                tabs.append(settle_columns(Tab(entry, sheet, rows[entry["port"]], blocks), path, labels))
                continue
            tabs.extend(settle_columns(tab, path, labels) for tab in _tabs_of(entry, rows[entry["port"]], path, blocks))
        tabs = _one_tab_per_shared_name(path, tabs)
        _refuse_tabs_of_one_name(path, tabs)
        planned.append(Book(path, tuple(tabs)))
    return planned


def _one_tab_per_shared_name(path: str, tabs: Sequence[Tab]) -> list[Tab]:
    """The tabs, with each tab name that several sheet entries share given to the one entry with rows here.

    Entries share a name only with 'omit_when_empty' on each, as the config check makes sure. The tab
    takes the first entry's place. With no rows in any of them, the first entry's tab stays, left out,
    so a template tab of that name is still removed. Two with rows are refused, naming both ports.
    """
    groups: dict[str, list[Tab]] = {}
    for tab in tabs:
        groups.setdefault(tab.sheet.casefold(), []).append(tab)
    kept: list[Tab] = []
    for tab in tabs:
        group = groups[tab.sheet.casefold()]
        shared = len(group) > 1 and len({id(each.entry) for each in group}) == len(group) and all(
            each.entry.get("omit_when_empty") and each.entry["sheet"].casefold() == tab.sheet.casefold() for each in group
        )
        if not shared:
            kept.append(tab)
            continue
        if tab is not group[0]:
            continue
        with_rows = [each for each in group if each.frame.height]
        if len(with_rows) > 1:
            raise DataError(
                f"write_excel would write tab {tab.sheet!r} of '{Path(path).name}' from both port {with_rows[0].entry['port']!r} "
                f"and port {with_rows[1].entry['port']!r}: both have rows for that workbook, and the tab holds one of them. "
                f"Two ports share a tab only where at most one of them has rows; give each its own tab, or join them upstream",
                offending=None,
                total=sum(each.frame.height for each in with_rows),
            )
        kept.append(with_rows[0] if with_rows else tab)
    return kept


def table_ports(config: Mapping[str, Any]) -> list[str]:
    """Every port whose rows make a table: each sheet entry's, then each of its blocks'."""
    ports = []
    for entry in config["sheets"]:
        ports.append(entry["port"])
        ports.extend(block["port"] for block in entry.get("blocks") or ())
    return ports


def _per_file(config: Mapping[str, Any], frames: Mapping[str, pl.DataFrame], column: str) -> list[tuple[str, dict[str, pl.DataFrame], str]]:
    """Each value of 'file_name_from' across every port, with its file and each port's rows for it.

    The values come in the order they first appear, port by port. A port with no row for a value
    gives that workbook's tab no rows.
    """
    path = config["path"]
    split_ports = {port: split("write_excel", frames[port], column, path, port) for port in table_ports(config)}
    values: list[str] = []
    folded: dict[str, str] = {}
    for parts in split_ports.values():
        for value, _, _ in parts:
            key = name_key(value)
            if key in folded and folded[key] != value:
                raise DataError(
                    f"write_excel refuses column {column!r} as file names: {folded[key]!r} and {value!r} differ "
                    f"only in capitals, and on Windows and macOS they name one file",
                    offending=pl.DataFrame({column: [folded[key], value]}),
                    total=len(values) + 1,
                )
            if key not in folded:
                folded[key] = value
                values.append(value)
    books = []
    for value in values:
        rows = {}
        for port in table_ports(config):
            found = [part for part_value, _, part in split_ports[port] if part_value == value]
            rows[port] = found[0] if found else frames[port].drop(column).head(0)
        books.append((named(path, value), rows, value))
    return books


def _tabs_of(entry: Mapping[str, Any], frame: pl.DataFrame, path: str, blocks: tuple[pl.DataFrame, ...]) -> list[Tab]:
    """The tabs one sheet entry gives: one, or one per value of 'sheet_name_from'. Blocks go only on a tab of its own."""
    column = entry.get(SHEET_NAME_FROM)
    if column is None:
        return [Tab(entry, entry["sheet"], frame, blocks)]
    require_columns(frame, [column], SHEET_NAME_FROM, entry["port"])
    if frame.schema[column] != pl.String:
        raise ConfigError(
            f"config field '{SHEET_NAME_FROM}' on tab {entry['sheet']!r} names column {column!r}, which holds "
            f"{frame.schema[column]}, but a tab name is text. Make the names with a formula first"
        )
    blank = frame.filter(pl.col(column).is_null() | (pl.col(column).str.strip_chars() == ""))
    if blank.height:
        raise DataError(
            f"write_excel cannot name tabs in '{Path(path).name}' from column {column!r}: some rows have no value "
            f"there, and a tab needs a name",
            offending=blank,
            total=frame.height,
        )
    tabs = []
    for (value,), rows in frame.partition_by(column, maintain_order=True, as_dict=True).items():
        sheet = entry["sheet"].replace("*", value)
        reason = tab_name_problem(sheet)
        if reason is not None:
            raise DataError(
                f"write_excel cannot name a tab {sheet!r} in '{Path(path).name}', from the value {value!r} of "
                f"column {column!r}: {reason}. Make the names in a step before this one",
                offending=rows.head(1),
                total=frame.height,
            )
        tabs.append(Tab(entry, sheet, rows.drop(column)))
    return tabs


def _name_from_port(entry: Mapping[str, Any], frames: Mapping[str, pl.DataFrame], column: str | None, value: str | None, path: str) -> str:
    """The tab's name: 'sheet' with its '*' replaced by the one value the names port gives this workbook.

    With file_name_from, a names port carrying that column gives each workbook the rows of its own
    value; otherwise every workbook reads all of its rows. Exactly one name must come out.
    """
    source = entry[SHEET_NAME_FROM_PORT]
    port, name = source["port"], source["column"]
    rows = frames[port]
    require_columns(rows, [name], f"{SHEET_NAME_FROM_PORT}.column", port)
    if rows.schema[name] not in (pl.String, pl.Null):
        raise ConfigError(
            f"config field '{SHEET_NAME_FROM_PORT}' on tab {entry['sheet']!r} names column {name!r} of port {port!r}, "
            f"which holds {rows.schema[name]}, but a tab name is text. Make the name with a formula first"
        )
    if column is not None and column in rows.columns:
        rows = rows.filter(pl.col(column) == value)
    names = rows[name].drop_nulls().unique(maintain_order=True).to_list()
    where = f"'{Path(path).name}'" if column is None else f"'{Path(path).name}' ({column} {value!r})"
    if len(names) != 1 or rows[name].null_count() or not names[0].strip():
        found = "no name" if not names else f"{len(names)} names, {names[:3]}" if len(names) > 1 else "a missing or blank name"
        raise DataError(
            f"write_excel cannot name tab {entry['sheet']!r} in {where} from port {port!r}: it gives {found}, and the tab "
            f"needs exactly one",
            offending=rows.head(5),
            total=rows.height,
        )
    sheet = entry["sheet"].replace("*", names[0])
    reason = tab_name_problem(sheet)
    if reason is not None:
        raise DataError(
            f"write_excel cannot name a tab {sheet!r} in {where}, from the value {names[0]!r} of port {port!r}: {reason}. "
            f"Make the name in a step before this one",
            offending=rows.head(1),
            total=rows.height,
        )
    return sheet


def tab_name_problem(sheet: str) -> str | None:
    """Why a workbook cannot have a tab called `sheet`, or None if it can."""
    if len(sheet) > MAX_SHEET_NAME_LENGTH:
        return f"a tab name may be at most {MAX_SHEET_NAME_LENGTH} characters, and it has {len(sheet)}"
    for character in FORBIDDEN_SHEET_CHARACTERS:
        if character in sheet:
            return f"a tab name may not contain the character {character}"
    return None


def _refuse_tabs_of_one_name(path: str, tabs: Sequence[Tab]) -> None:
    """Refuse two tabs whose names differ only in capitals: a workbook takes them as one."""
    seen: dict[str, str] = {}
    for tab in tabs:
        key = tab.sheet.casefold()
        if key in seen:
            raise DataError(
                f"write_excel would write two tabs named {seen[key]!r} and {tab.sheet!r} in '{Path(path).name}'; a "
                f"workbook compares tab names ignoring capitals, so one would replace the other",
                offending=None,
                total=len(tabs),
            )
        seen[key] = tab.sheet
