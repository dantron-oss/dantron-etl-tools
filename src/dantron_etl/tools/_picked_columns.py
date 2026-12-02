"""Only some columns from each file a reader reads: the 'columns' and 'missing_columns' settings.

read_csv and read_excel keep only the columns 'columns' lists, in that order, from every file. A
column a file has and the list does not is left out. A listed column a file lacks is refused,
naming the file, unless 'missing_columns: fill_blank', which gives that file's rows a blank in it.
A listed column no file has is refused either way: it is a typo, not a file made by hand.
read_json picks keys with its own 'fields' and shares 'missing_columns' (see _json_records).
"""

from collections.abc import Mapping, Sequence
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField
from ._files import stacked_type

COLUMNS: Final[str] = "columns"
MISSING_COLUMNS: Final[str] = "missing_columns"
#: A listed column a file lacks stops the run.
REFUSE: Final[str] = "refuse"
#: A listed column a file lacks is blank on that file's rows.
FILL_BLANK: Final[str] = "fill_blank"


def columns_field(what: str) -> ConfigField:
    """The 'columns' setting of a reader whose files are ``what``, such as 'file' or 'workbook'."""
    return ConfigField(
        type="array",
        description=f"Only these columns, in this order, from every {what}. Other columns are left out. Left out, "
        "every column is read.",
        required=False,
        default=None,
        non_empty=True,
        items=ConfigField(type="string", description="One column name, exactly as the header has it.", non_empty=True),
    )


def missing_columns_field(setting: str = COLUMNS) -> ConfigField:
    """The 'missing_columns' setting: what to do when a file lacks a column ``setting`` lists."""
    return ConfigField(
        type="string",
        description=f"With '{setting}': what to do when a file lacks one of them. 'refuse' (left out) stops the run, "
        "naming the file; 'fill_blank' leaves that file's rows blank in it.",
        default=REFUSE,
        enum=(REFUSE, FILL_BLANK),
    )


def columns_notes(what: str) -> tuple[str, ...]:
    """The help notes on 'columns' and 'missing_columns', for a reader whose files are ``what``."""
    return (
        f"columns: [invoice, amount] keeps only those columns, in that order, from every {what}. A column a {what} "
        "has and the list does not is left out: its values are not checked or typed, so a hand-made extra column, "
        "such as a note, does not stop the run. The header is still checked whole.",
        f"A listed column a {what} lacks stops the run, naming the {what}, the column and the columns it has. With "
        f"missing_columns: fill_blank, that {what}'s rows are blank in it instead, and take the type the other "
        f"{what}s give it. A column no {what} has is refused even then: it is most likely a typo.",
    )


def check_columns_settings(tool: str, config: Mapping[str, Any], *, added: Sequence[str] = ()) -> None:
    """Refuse a column listed twice, 'fill_blank' without 'columns', and a listed column a setting adds.

    ``added`` are the settings that name a column the step adds itself, such as 'file_column'.
    """
    wanted = config.get(COLUMNS)
    if wanted is None:
        check_fill_blank_has_a_list(tool, config, COLUMNS)
        return
    for index, name in enumerate(wanted):
        if name in wanted[:index]:
            raise ConfigError(
                f"{tool} config field '{COLUMNS}' names {name!r} twice, as entries {wanted.index(name) + 1} and "
                f"{index + 1}; list each column once"
            )
    for field in added:
        name = config.get(field)
        if isinstance(name, str) and name in wanted:
            raise ConfigError(
                f"{tool} config field '{COLUMNS}' lists {name!r}, the column config field '{field}' adds; a file "
                f"cannot give that column too. Rename one of them"
            )
    declared = [entry.get("column") for entry in config.get("column_types") or [] if isinstance(entry, Mapping)]
    unknown = [name for name in declared if name not in wanted]
    if unknown:
        raise ConfigError(
            f"{tool} declares column_types for column(s) {', '.join(map(repr, unknown))} that '{COLUMNS}' does not "
            f"keep; columns: {', '.join(wanted)}. Add them to '{COLUMNS}', or leave them out of column_types"
        )


def check_fill_blank_has_a_list(tool: str, config: Mapping[str, Any], setting: str) -> None:
    """Refuse 'missing_columns: fill_blank' when ``setting``, the list of columns it is about, is left out."""
    if config.get(setting) is None and config.get(MISSING_COLUMNS) == FILL_BLANK:
        raise ConfigError(
            f"{tool} config field '{MISSING_COLUMNS}' is '{FILL_BLANK}', but it is only used with '{setting}'; "
            f"without '{setting}' every column a file has is read. List the columns, or leave '{MISSING_COLUMNS}' out"
        )


def check_has_columns(tool: str, where: str, wanted: Sequence[str] | None, has: Sequence[Any], missing: str) -> None:
    """Refuse a file lacking a column 'columns' lists, unless 'missing_columns' is 'fill_blank'.

    ``where`` names the file in the refusal, such as "'in/a.csv'" or "sheet 'Data' of 'in/a.xlsx'".
    ``has`` is every column the file has, kept or not.
    """
    if wanted is None or missing == FILL_BLANK:
        return
    lacking = [column for column in wanted if column not in has]
    if lacking:
        raise ConfigError(
            f"{tool} found no column {', '.join(map(repr, lacking))} in {where}, which config field '{COLUMNS}' "
            f"lists; it has: {', '.join(repr(column) for column in has) or 'no columns'}. Correct the name, or set "
            f"'{MISSING_COLUMNS}: {FILL_BLANK}' when a file may lack it"
        )


#: One file read: the name it is shown by, its rows, and the listed columns it lacked.
Picked = tuple[str, pl.DataFrame, frozenset[str]]


def kept(frame: pl.DataFrame, wanted: Sequence[str] | None) -> tuple[pl.DataFrame, frozenset[str]]:
    """``frame`` cut down to the listed columns, in the listed order, and the listed columns it lacked.

    A lacked column is there, blank, until ``filled`` gives it its type. ``frame`` is the whole file as
    read, so the rows are kept even when it has none of the listed columns. Without a list, the
    frame as it is.
    """
    if wanted is None:
        return frame, frozenset()
    lacking = frozenset(column for column in wanted if column not in frame.columns)
    # with_columns, not select: a blank column then has the frame's rows, never one row.
    return frame.with_columns([pl.lit(None).alias(column) for column in wanted if column in lacking]).select(wanted), lacking


def filled(tool: str, files: Sequence[Picked], wanted: Sequence[str] | None) -> list[tuple[str, pl.DataFrame]]:
    """Each file's rows, a column it lacked given the type the files that have it give it.

    The type follows the rule for stacking files (see stacked_type). A listed column no file has is
    refused, naming the files, whatever 'missing_columns' says. Without a list, the frames as read.
    """
    if wanted is None:
        return [(name, frame) for name, frame, _ in files]
    nowhere = [column for column in wanted if all(column in lacking for _, _, lacking in files)]
    if nowhere:
        names = ", ".join(repr(name) for name, _, _ in files[:5])
        more = f", and {len(files) - 5} more" if len(files) > 5 else ""
        raise ConfigError(
            f"{tool} found no column {', '.join(map(repr, nowhere))} in any of the {len(files)} file(s) read "
            f"({names}{more}), which config field '{COLUMNS}' lists. A column no file has is most likely a typo, "
            f"so it is refused even with '{MISSING_COLUMNS}: {FILL_BLANK}'"
        )
    lacked = [column for column in wanted if any(column in lacking for _, _, lacking in files)]
    types = {
        column: stacked_type(tool, column, [(name, frame) for name, frame, lacking in files if column not in lacking], "file")
        for column in lacked
    }
    return [
        (name, frame.with_columns([pl.col(column).cast(types[column]) for column in lacking]) if lacking else frame)
        for name, frame, lacking in files
    ]
