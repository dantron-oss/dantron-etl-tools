"""write_excel: which columns a table writes in each file, and what its heading cells say.

'drop_empty_columns' leaves out a listed column that holds nothing on any row of one workbook's or
one tab's table, so a partner with figures in one quarter gets one quarter column. 'heading_labels'
and 'heading_labels_from' put other text in a heading cell; the column keeps its name for every
rule, formula and ref. 'orientation: columns' writes a table turned, its names down one column.
'hidden_columns' hides written columns: each keeps its width and its cells, and is marked hidden.

Why: docs/design/tools.md#write_excel
"""

import dataclasses
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError, parse_tree
from ..column_types import DECLARED_TYPES
from ._workbook_rules import resolve_rules
from ._workbook_style import written_columns

#: How a table is laid out: each row of the port on a row, or each row of the port in a column.
ORIENTATIONS: Final[tuple[str, ...]] = ("rows", "columns")
#: What a turned table cannot take, since each one is about the usual layout of rows under headings.
_NOT_TURNED: Final[tuple[str, ...]] = (
    "table", "autofilter", "formulas", "header_band", "blank_headings", "row_styles", "wrap", "widths",
    "fit_widths", "fit_max_width", "fit_min_width", "drop_empty_columns", "hidden_columns",
)
HIDDEN_COLUMNS: Final[str] = "hidden_columns"
#: The formula kinds that name another table by its port, under their own key.
_NAMING_KINDS: Final[tuple[str, ...]] = ("sum_from", "average_from", "lookup", "count", "across", "row_total", "count_from")


def column_fields() -> dict[str, ConfigField]:
    """The settings a table takes about its columns and headings."""
    return {
        "drop_empty_columns": ConfigField(
            type="array",
            description="Columns to leave out of a workbook or tab where they hold nothing on any of its rows: "
            "null, or blank text. One rule per entry, each for a type or one column.",
            non_empty=True,
            items=ConfigField(
                type="object",
                description="One rule: a type, or one column.",
                fields={
                    "type": ConfigField(type="string", description="Every column of this type, such as Float64.", enum=DECLARED_TYPES),
                    "column": ConfigField(type="string", description="This one column.", non_empty=True),
                },
            ),
        ),
        HIDDEN_COLUMNS: ConfigField(
            type="array",
            description="Columns written but hidden, such as a key a formula reads. Each keeps its width and its "
            "cells; a reader can show it again in the spreadsheet.",
            non_empty=True,
            items=ConfigField(type="string", description="One column, by its name.", non_empty=True),
        ),
        "heading_labels": ConfigField(
            type="array",
            description="Text for a heading cell in place of the column's name, such as 'Gross (EUR)' over "
            "'gross'. The column keeps its name for every other setting.",
            non_empty=True,
            items=ConfigField(
                type="object",
                description="One heading: the column and the text its heading cell shows.",
                fields={
                    "column": ConfigField(type="string", description="The column, by its name.", required=True, non_empty=True),
                    "label": ConfigField(type="string", description="The text its heading cell shows.", required=True, non_empty=True),
                },
            ),
        ),
        "heading_labels_from": ConfigField(
            type="string",
            description="A port of heading labels: its text columns 'column' and 'label' give a column's name "
            "and the text its heading cell shows. With file_name_from, a port carrying that column is split "
            "per workbook.",
            non_empty=True,
        ),
        "orientation": ConfigField(
            type="string",
            description="'rows' (left out) writes each row of the port on a row under the headings. 'columns' "
            "writes it turned: the column names down the first column, each row of the port in the next column.",
            enum=ORIENTATIONS,
        ),
    }


def is_turned(spec: Mapping[str, Any]) -> bool:
    """Whether a table is written turned: its column names down its first column."""
    return spec.get("orientation") == "columns"


def _where(spec: Mapping[str, Any]) -> str:
    return f"the table from port {spec['port']!r} on tab {spec['sheet']!r}"


# ---------------------------------------------------------------------------
# Checks on the configuration
# ---------------------------------------------------------------------------


def validate_columns(spec: Mapping[str, Any]) -> None:
    """Refuse a drop rule naming both, neither or one target twice; two labels for one column; a
    label over a blank heading or an 'across' column; repeated labels on a spreadsheet table; and a
    turned table with a setting that needs rows under headings."""
    where = _where(spec)
    seen: set[tuple[str, str]] = set()
    for rule in spec.get("drop_empty_columns") or ():
        stated = [name for name in ("type", "column") if rule.get(name) is not None]
        if len(stated) != 1:
            raise ConfigError(
                f"write_excel was given a 'drop_empty_columns' rule on {where} carrying {'both' if stated else 'neither'} "
                f"of 'type' and 'column'; a rule names exactly one of them."
            )
        key = (stated[0], rule[stated[0]])
        if key in seen:
            raise ConfigError(f"write_excel was given two 'drop_empty_columns' rules about {key[0]} {key[1]!r} on {where}; keep one.")
        seen.add(key)
    hidden = list(spec.get(HIDDEN_COLUMNS) or ())
    twice = [name for index, name in enumerate(hidden) if name in hidden[:index]]
    if twice:
        raise ConfigError(f"write_excel was given the column {twice[0]!r} twice in 'hidden_columns' on {where}; list it once.")
    pairs = [(label["column"], label["label"]) for label in spec.get("heading_labels") or ()]
    problem = _labels_problem(spec, None, pairs)
    if problem is not None:
        raise ConfigError(f"write_excel was given 'heading_labels' on {where}: {problem}.")
    if is_turned(spec):
        stated = [repr(name) for name in _NOT_TURNED if spec.get(name) not in (None, False)]
        stated += ["'headings: false'"] if spec.get("headings") is False else []
        stated += ["a 'header' 'height'"] if (spec.get("header") or {}).get("height") is not None else []
        stated += [f"a {field!r} rule with 'when'" for field in ("formats", "cell_styles") if any(rule.get("when") for rule in spec.get(field) or ())]
        if stated:
            raise ConfigError(
                f"write_excel was given 'orientation: columns' with {stated[0]} on {where}; a turned table has its "
                f"names down one column and a row of the port in each column after it, and that setting is about "
                f"rows under a heading row. Take one of the two out."
            )


def refuse_formulas_on_turned(specs: Sequence[Mapping[str, Any]]) -> None:
    """Refuse a formula or ref naming a turned table: a formula finds a cell by row and column."""
    turned = {spec["port"] for spec in specs if is_turned(spec)}
    for spec in specs:
        for rule in spec.get("formulas") or ():
            named = [port for port in formula_ports_named(rule) if port in turned]
            if named:
                raise ConfigError(
                    f"write_excel was given a formula on {_where(spec)} naming port {named[0]!r}, which is written "
                    f"turned ('orientation: columns'); a formula finds its cells in rows under headings. Write that "
                    f"table the usual way, or take the formula out."
                )


def validate_column_columns(spec: Mapping[str, Any], frame: pl.DataFrame, labels: pl.DataFrame | None) -> None:
    """Refuse, from the columns alone, a drop rule naming a column not written, a label for a column not
    written, labels a spreadsheet table cannot take, a label over an 'across' column, and a labels port
    without text columns 'column' and 'label'.

    `frame` still holds the columns that only pick rows; `labels` is the 'heading_labels_from' port.
    """
    where = _where(spec)
    written = written_columns(spec, frame)
    for rule in spec.get("drop_empty_columns") or ():
        column = rule.get("column")
        if column is not None and column not in written.columns:
            reason = "is only used to pick rows or steer a formula, so it is not written" if column in frame.columns else "is not on the port"
            raise ConfigError(
                f"write_excel was given a 'drop_empty_columns' rule about the column {column!r} on {where}, which {reason}; "
                f"the columns written are: {', '.join(written.columns)}"
            )
    for column in spec.get(HIDDEN_COLUMNS) or ():
        if column not in written.columns:
            reason = "is only used to pick rows or steer a formula, so it is not written" if column in frame.columns else "is not on the port"
            raise ConfigError(
                f"write_excel was given the column {column!r} in 'hidden_columns' on {where}, which {reason}; "
                f"a column is hidden only where it is written. The columns written are: {', '.join(written.columns)}"
            )
    pairs = [(label["column"], label["label"]) for label in spec.get("heading_labels") or ()]
    problem = _labels_problem(spec, written, pairs)
    if problem is not None:
        raise ConfigError(f"write_excel was given 'heading_labels' on {where}: {problem}.")
    if labels is not None:
        port = spec["heading_labels_from"]
        for name in ("column", "label"):
            if name not in labels.columns or labels.schema[name] != pl.String:
                raise ConfigError(
                    f"write_excel needs text columns 'column' and 'label' on port {port!r}, the heading labels of {where}; "
                    f"it carries: {', '.join(f'{c} ({t})' for c, t in labels.schema.items())}"
                )


def _across_columns(spec: Mapping[str, Any], written: pl.DataFrame | None) -> set[str]:
    """The columns an 'across' formula fills, which it matches by their heading cells. Without `written`,
    only those named; a 'column_type' rule needs the columns."""
    filled: set[str] = set()
    for rule in spec.get("formulas") or ():
        if rule.get("across") is None:
            continue
        if rule.get("column_type") is not None:
            if written is not None:
                filled.update(resolve_rules(written.schema, [{"type": rule["column_type"]}]))
            continue
        filled.update(rule.get("columns") or [rule.get("column")])
    return filled


def _labels_problem(spec: Mapping[str, Any], written: pl.DataFrame | None, pairs: Sequence[tuple[str, str]]) -> str | None:
    """What is wrong with these (column, label) pairs on this table, or None. Without `written`, only
    what the configuration alone shows."""
    columns = [column for column, _ in pairs]
    twice = [column for index, column in enumerate(columns) if column in columns[:index]]
    if twice:
        return f"two labels for the column {twice[0]!r}; a heading cell shows one"
    if written is not None:
        stray = [column for column in columns if column not in written.columns]
        if stray:
            return f"a label for the column {stray[0]!r}, which is not written there; the columns written are: {', '.join(written.columns)}"
    blank = [column for column in columns if column in (spec.get("blank_headings") or ())]
    if blank:
        return f"a label for the column {blank[0]!r}, whose heading 'blank_headings' leaves empty; keep one of the two"
    across = [column for column in columns if column in _across_columns(spec, written)]
    if across:
        return (
            f"a label for the column {across[0]!r}, which an 'across' formula fills by matching its heading cell; a "
            f"label would change what it matches. Name the column as it should read upstream instead"
        )
    if spec.get("table") is not None:
        relabelled = dict(pairs)
        headings = [relabelled.get(name, name) for name in written.columns] if written is not None else [label for _, label in pairs]
        seen: dict[str, str] = {}
        for heading in headings:
            if heading.casefold() in seen:
                return (
                    f"the heading {heading!r} twice with 'table' (as {seen[heading.casefold()]!r} and {heading!r}); a spreadsheet "
                    f"table needs headings that differ, ignoring capitals"
                )
            seen[heading.casefold()] = heading
    return None


# ---------------------------------------------------------------------------
# Settling each table's columns and headings in one workbook
# ---------------------------------------------------------------------------


def settle_columns(tab: Any, path: str, label_frames: Mapping[str, pl.DataFrame]) -> Any:
    """A planned tab with each table's empty listed columns left out and its heading labels worked out.

    `label_frames` holds each 'heading_labels_from' port's rows for this workbook. Refuses a labels
    port whose labels a table cannot take, and a table left with no column to write.
    """
    specs = [tab.entry, *_block_specs(tab.entry)]
    frames = [tab.frame, *tab.blocks]
    labels: dict[str, dict[str, str]] = {}
    dropped: dict[str, tuple[str, ...]] = {}
    kept: list[pl.DataFrame] = []
    for spec, frame in zip(specs, frames, strict=True):
        if spec.get("kind") in ("notes", "fields") or (frame.height == 0 and spec.get("omit_when_empty")):
            # Paragraphs and fields have no columns to leave out; a table left out has nothing to settle.
            kept.append(frame)
            continue
        written = written_columns(spec, frame)
        pairs = [(label["column"], label["label"]) for label in spec.get("heading_labels") or ()]
        source = spec.get("heading_labels_from")
        if source is not None:
            pairs.extend(_port_labels(spec, written, label_frames[source], path, tab.sheet, pairs))
        gone = empty_columns(spec, written)
        if gone and len(gone) == written.width:
            raise DataError(
                f"write_excel would leave every column of {_where(spec)} out of '{Path(path).name}', since "
                f"'drop_empty_columns' reaches them all and none holds a value there; a table needs a column. List "
                f"fewer columns, or leave the table out with 'omit_when_empty'",
                offending=frame.head(0),
                total=frame.height,
            )
        labels[spec["port"]] = {column: label for column, label in pairs if column not in gone}
        dropped[spec["port"]] = tuple(gone)
        kept.append(frame.drop(gone))
    return dataclasses.replace(tab, frame=kept[0], blocks=tuple(kept[1:]), labels=labels, dropped=dropped)


def _block_specs(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    from ._workbook_place import block_spec

    return [block_spec(entry, block) for block in entry.get("blocks") or ()]


def empty_columns(spec: Mapping[str, Any], written: pl.DataFrame) -> list[str]:
    """The written columns 'drop_empty_columns' reaches that hold nothing on any row: null, or blank text.

    On a table with no rows every column it reaches holds nothing, so each is left out.
    """
    rules = spec.get("drop_empty_columns") or ()
    if not rules:
        return []
    reached = resolve_rules(written.schema, rules)
    return [name for name in written.columns if name in reached and _holds_nothing(written[name])]


def _holds_nothing(column: pl.Series) -> bool:
    """Whether a column holds nothing on any row: every value null, or text that is blank, as select_columns' drop_when_empty."""
    if column.dtype == pl.String:
        return bool(column.str.strip_chars().fill_null("").eq("").all())
    return column.null_count() == column.len()


def _port_labels(
    spec: Mapping[str, Any], written: pl.DataFrame, rows: pl.DataFrame, path: str, sheet: str, inline: Sequence[tuple[str, str]]
) -> list[tuple[str, str]]:
    """The (column, label) pairs a labels port gives one table in one workbook, refused as a whole when one is wrong."""
    port = spec["heading_labels_from"]
    empty = rows.filter(pl.col("column").is_null() | pl.col("label").is_null())
    if empty.height:
        raise DataError(
            f"write_excel was given a row with no 'column' or no 'label' on port {port!r}, the heading labels of "
            f"{_where(spec)} in '{Path(path).name}'; each row names a column and its label",
            offending=empty,
            total=rows.height,
        )
    pairs = list(zip(rows["column"].to_list(), rows["label"].to_list(), strict=True))
    problem = _labels_problem(spec, written, [*inline, *pairs])
    if problem is not None:
        raise DataError(
            f"write_excel was given heading labels on port {port!r} for {_where(spec)} in '{Path(path).name}' with {problem}",
            offending=rows,
            total=rows.height,
        )
    return pairs


def label_ports(config: Mapping[str, Any]) -> list[str]:
    """Every 'heading_labels_from' port the sheet entries and their blocks name."""
    return [
        part["heading_labels_from"]
        for entry in config["sheets"]
        for part in (entry, *(entry.get("blocks") or ()))
        if part.get("heading_labels_from") is not None
    ]


def label_frames(config: Mapping[str, Any], frames: Mapping[str, pl.DataFrame], column: str | None, value: str | None) -> dict[str, pl.DataFrame]:
    """Each labels port's rows for one workbook: with file_name_from, the rows of its value when the port
    carries that column, without it; otherwise every row."""
    found = {}
    for port in label_ports(config):
        rows = frames[port]
        if column is not None and column in rows.columns:
            rows = rows.filter(pl.col(column) == value).drop(column)
        found[port] = rows
    return found


# ---------------------------------------------------------------------------
# Hidden columns
# ---------------------------------------------------------------------------


def hide_columns(worksheet: Any, written: pl.DataFrame, spec: Mapping[str, Any], left: int) -> None:
    """Mark each of a table's 'hidden_columns' as hidden, its width kept. A column 'drop_empty_columns'
    left out of this file is not there to hide.

    A column with no width of its own keeps the spreadsheet's default: looking it up makes one 13
    wide, so that width is taken off again and none is stored.
    """
    from openpyxl.utils import get_column_letter

    for name in spec.get(HIDDEN_COLUMNS) or ():
        if name not in written.columns:
            continue
        letter = get_column_letter(left + written.columns.index(name))
        had_width = letter in worksheet.column_dimensions and worksheet.column_dimensions[letter].customWidth
        dimension = worksheet.column_dimensions[letter]
        if not had_width:
            dimension.width = 0
        dimension.hidden = True


def refuse_hiding_other_tables(path: str, sheet: str, tables: Sequence[Any]) -> None:
    """Refuse a hidden column that another table on the tab writes into without hiding it there.

    A hidden column is hidden from the top of the tab to the bottom, so it would hide that table's
    cells too. `tables` are the tab's placed tables, each as it is written in this file.
    """
    from openpyxl.utils import get_column_letter

    hiding: dict[int, tuple[str, str]] = {}
    showing: dict[int, str] = {}
    for table in tables:
        what = "the paragraphs" if table.notes else "the fields" if table.fields else f"the table from port {table.spec['port']!r}"
        if table.notes or table.fields or table.turned:
            width = 1 if table.notes else 2 if table.fields else table.frame.height + 1
            for column in range(table.left, table.left + width):
                showing.setdefault(column, what)
            continue
        hidden = set(table.spec.get(HIDDEN_COLUMNS) or ())
        for offset, name in enumerate(written_columns(table.spec, table.frame).columns):
            if name in hidden:
                hiding.setdefault(table.left + offset, (what, name))
            else:
                showing.setdefault(table.left + offset, what)
    for column, (what, name) in hiding.items():
        other = showing.get(column)
        if other is not None:
            raise DataError(
                f"write_excel would hide column {get_column_letter(column)} of tab {sheet!r} in '{Path(path).name}' for "
                f"the column {name!r} of {what}, but {other} also writes into that column and does not hide it; a hidden "
                f"column is hidden from the top of the tab to the bottom. Hide it in both, or move one table with 'at'",
                offending=None,
                total=0,
            )


# ---------------------------------------------------------------------------
# Formulas over a workbook whose tables lost a column or a block
# ---------------------------------------------------------------------------


def formula_ports_named(rule: Mapping[str, Any]) -> list[str]:
    """The tables a formula rule names by port: its refs', its kind's, its rates'. Not a terms port."""
    named = [ref["port"] for ref in rule.get("refs") or () if ref.get("port") is not None and not ref.get("same_column")]
    named += [rule[kind]["port"] for kind in _NAMING_KINDS if rule.get(kind) is not None and rule[kind].get("port") is not None]
    rates = (rule.get("terms") or {}).get("rates")
    named += [rates["port"]] if rates is not None else []
    return named


def without_dropped(spec: Mapping[str, Any], dropped: Sequence[str]) -> Mapping[str, Any]:
    """A table's settings with each formula rule's dropped columns taken off it, and a rule left with none skipped."""
    if not dropped or not spec.get("formulas"):
        return spec
    rules = []
    for rule in spec["formulas"]:
        if rule.get("column") in dropped:
            continue
        if rule.get("columns") is not None:
            columns = [name for name in rule["columns"] if name not in dropped]
            if not columns:
                continue
            rule = {**rule, "columns": columns}
        rules.append(rule)
    return {**spec, "formulas": rules}


def rules_in_use(spec: Mapping[str, Any], frame: pl.DataFrame) -> Mapping[str, Any]:
    """A table's settings less each formula rule whose 'when' is true on none of the table's rows in this workbook.

    Such a rule fills no cell there, so the tables it names need not be in that workbook. A null is not true.
    A rule without 'when' always stays. `frame` still holds the 'when' columns.
    """
    rules = spec.get("formulas")
    if not rules:
        return spec
    kept = [
        rule for rule in rules
        if rule.get("when") is None or rule["when"] not in frame.columns or bool(frame[rule["when"]].fill_null(False).any())
    ]
    return spec if len(kept) == len(rules) else {**spec, "formulas": kept}


def refuse_formulas_on_left_out(
    path: str,
    tables: Sequence[tuple[str, Mapping[str, Any], pl.DataFrame]],
    ports: Sequence[str],
    dropped: Mapping[str, Sequence[str]],
    frames: Mapping[str, pl.DataFrame],
) -> None:
    """Refuse a formula that reads a column left out of this workbook, or names a table left out of it.

    `tables` holds each table written in the workbook as (tab, settings, rows); `ports` every table
    port the step writes; `dropped` each port's columns left out here. Checked before any file is written.
    """
    name = Path(path).name
    placed = {spec["port"] for _, spec, _ in tables}
    on_tab: dict[str, list[str]] = {}
    for sheet, spec, _ in tables:
        on_tab.setdefault(sheet, []).append(spec["port"])
    for sheet, spec, frame in tables:
        # A rule whose 'when' picks none of this workbook's rows fills nothing here, so what it names does not matter.
        trimmed = rules_in_use(without_dropped(spec, dropped.get(spec["port"], ())), frame)
        for rule in trimmed.get("formulas") or ():
            gone = [port for port in formula_ports_named(rule) if port in ports and port not in placed]
            if gone:
                raise DataError(
                    f"write_excel was given a formula on tab {sheet!r} of '{name}' naming port {gone[0]!r}, which has no rows "
                    f"for that workbook, so its table is left out of it ('omit_when_empty'); a formula cannot read a table "
                    f"that is not there. Pick the formula's rows with 'when', or write the empty table with 'allow_empty'",
                    offending=None,
                    total=0,
                )
            for port, column in _reads(rule, spec["port"], frame, frames, on_tab):
                if column in dropped.get(port, ()):
                    raise DataError(
                        f"write_excel was given a formula on tab {sheet!r} of '{name}' that reads column {column!r} of port "
                        f"{port!r}, which 'drop_empty_columns' leaves out of that workbook since it is empty there; a "
                        f"formula cannot read a column that is not written. Leave it off 'drop_empty_columns', or pick the "
                        f"formula's rows with 'when'",
                        offending=None,
                        total=0,
                    )


def _reads(
    rule: Mapping[str, Any], own: str, frame: pl.DataFrame, frames: Mapping[str, pl.DataFrame], on_tab: Mapping[str, Sequence[str]]
) -> list[tuple[str, str]]:
    """Each (port, column) a formula rule reads, beside the column it fills."""
    reads: list[tuple[str, str]] = []
    if rule.get("value") is not None:
        _, used, _ = parse_tree(rule["value"])
        named = {ref["name"] for ref in rule.get("refs") or ()}
        reads += [(own, name) for name in used if name not in named]
        for ref in rule.get("refs") or ():
            home = own if ref.get("same_column") else ref.get("port")
            reads += [(home, column) for column in ref.get("where") or {}]
            reads += [(home, ref["column"])] if ref.get("column") is not None else []
    if rule.get("weight") is not None:
        reads.append((own, rule["weight"]))
    total = rule.get("row_total")
    if total is not None:
        home = total.get("port") or own
        reads += [(home, column) for column in [*(total.get("columns") or ()), *(total.get("where") or {})]]
    for kind in ("sum_from", "average_from", "lookup", "count_from"):
        source = rule.get(kind)
        if source is not None:
            # A count_from adds nothing up, so it reads only its keys.
            summed = [source["column"]] if source.get("column") is not None else []
            reads += [(own, column) for column in _as_list(source.get("match") or source.get("match_this"))]
            reads += [(source["port"], column) for column in [*_as_list(source.get("match") or source.get("match_other")), *summed]]
            reads += [(source["port"], column) for column in source.get("where") or {}]
    total_of = rule.get("sum_of")
    if total_of is not None:
        # The column summed: its own 'column', or the one the rule fills, of the same name in that table.
        summed = [total_of["column"]] if total_of.get("column") else _as_list(rule.get("column") or rule.get("columns"))
        reads += [(total_of["port"], column) for column in summed]
    across = rule.get("across")
    if across is not None:
        sums = [across["sum"]] if across.get("sum") is not None else []
        if across.get("sum_from") is not None and across["sum_from"] in frame.columns:
            sums += [value for value in frame[across["sum_from"]].unique(maintain_order=True).to_list() if isinstance(value, str)]
        reads += [(across["port"], column) for column in [across["heading_match"], *sums, *([across["weight"]] if across.get("weight") else [])]]
        reads += [(own, column) for column in _as_list(across.get("match") or across.get("match_this"))]
        reads += [(across["port"], column) for column in _as_list(across.get("match") or across.get("match_other"))]
    terms = rule.get("terms")
    if terms is not None:
        reads.append((own, terms["match"]))
        rates = terms.get("rates")
        if rates is not None:
            reads += [(rates["port"], rates["name"]), (rates["port"], rates["value"])]
        reads += _terms_reads(terms, frames, on_tab)
    return reads


def _terms_reads(terms: Mapping[str, Any], frames: Mapping[str, pl.DataFrame], on_tab: Mapping[str, Sequence[str]]) -> list[tuple[str, str]]:
    """The columns a terms port's rows add up and match on, each on the one table of its tab."""
    if terms["port"] not in frames or terms.get("tab") not in frames[terms["port"]].columns:
        return []
    rows = frames[terms["port"]]
    reads: list[tuple[str, str]] = []
    criteria = [name for name in terms.get("criteria") or () if name in rows.columns]
    named = [name for name in dict.fromkeys([terms["tab"], terms.get("sum"), *criteria]) if name in rows.columns]
    # Each distinct combination once: a terms port repeats the same tab and columns on many rows.
    for term in rows.select(named).unique(maintain_order=True).iter_rows(named=True):
        homes = on_tab.get(term[terms["tab"]], [])
        if len(homes) != 1:
            continue
        if terms.get("sum") in term and isinstance(term[terms["sum"]], str):
            reads.append((homes[0], term[terms["sum"]]))
        reads += [(homes[0], name) for name in criteria if term[name] is not None]
    return reads


def _as_list(value: Any) -> list[str]:
    """A setting naming columns as a list, or a lookup's one column as text, as a list of names."""
    if value is None:
        return []
    return [value] if isinstance(value, str) else list(value)
