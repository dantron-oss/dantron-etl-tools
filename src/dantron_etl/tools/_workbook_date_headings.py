"""write_excel: heading cells written as real dates ('date_headings').

A column name is always text, so a cross_tab's period columns, such as '2026-03-31', reach the tab as
text headings. 'date_headings: {format: "mmm yy"}' writes each heading that reads as an ISO date
(YYYY-MM-DD) as a date cell in that number format instead. 'columns' limits it to the ones listed.
Only the cell changes: the column keeps its name for every rule and formula.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField

DATE_HEADINGS: Final[str] = "date_headings"
_ISO_DATE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

DATE_HEADINGS_NOTES: Final[tuple[str, ...]] = (
    "'date_headings: {format: \"mmm yy\"}' writes each heading that reads as an ISO date (YYYY-MM-DD), such as a "
    "cross_tab's '2026-03-31', as a real date in that number format, so it shows 'Mar 26'. 'columns: [...]' "
    "limits it to those columns, and each must read as a date. Without 'columns', a table with no such heading "
    "is refused. Only the heading cell changes: the column keeps its name for every rule, formula and ref.",
    "A heading with a label from 'heading_labels' or 'heading_labels_from' is written as its label, as text, and "
    "a blank heading stays blank. 'date_headings' is refused with 'table', since a spreadsheet table needs text "
    "headings; on a column an 'across' formula fills, since it matches the heading's text; with 'headings: false' "
    "and 'orientation: columns'; and on a tab a template's pivot table reads.",
)


def date_headings_field() -> ConfigField:
    """The 'date_headings' setting of a sheet entry or a block."""
    return ConfigField(
        type="object",
        description="Write each heading that reads as an ISO date, such as '2026-03-31', as a real date in "
        "this number format. The column keeps its name.",
        fields={
            "format": ConfigField(
                type="string",
                description="The number format of the date headings, such as 'mmm yy'.",
                required=True,
                non_empty=True,
            ),
            "columns": ConfigField(
                type="array",
                description="Only these columns. Left out, every heading that reads as an ISO date.",
                non_empty=True,
                items=ConfigField(type="string", description="One column.", non_empty=True),
            ),
        },
    )


def _where(spec: Mapping[str, Any]) -> str:
    return f"the table from port {spec['port']!r} on tab {spec['sheet']!r}"


def as_date(text: str) -> date | None:
    """The date a heading reads as, written YYYY-MM-DD; None when it reads as none."""
    if not _ISO_DATE.match(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def validate_date_headings(spec: Mapping[str, Any]) -> None:
    """Refuse 'date_headings' with a spreadsheet table, on a turned table, and a column listed twice."""
    setting = spec.get(DATE_HEADINGS)
    if setting is None:
        return
    if spec.get("table") is not None:
        raise ConfigError(
            f"write_excel was given 'date_headings' with 'table' on {_where(spec)}; a spreadsheet table needs text "
            f"headings. Leave one of them out."
        )
    if spec.get("orientation") == "columns":
        raise ConfigError(
            f"write_excel was given 'date_headings' with 'orientation: columns' on {_where(spec)}; a turned table "
            f"writes its names down a column. Leave one of them out."
        )
    listed = list(setting.get("columns") or ())
    twice = sorted({name for name in listed if listed.count(name) > 1})
    if twice:
        raise ConfigError(f"write_excel was given 'date_headings' columns {twice} twice on {_where(spec)}; list each column once.")


def date_heading_columns(spec: Mapping[str, Any], written: pl.DataFrame) -> list[str]:
    """The written columns whose heading 'date_headings' reaches: those listed, or every one that reads as a date."""
    setting = spec.get(DATE_HEADINGS)
    if setting is None:
        return []
    listed = setting.get("columns")
    if listed is not None:
        return [name for name in written.columns if name in listed]
    return [name for name in written.columns if as_date(name) is not None]


def validate_date_heading_columns(spec: Mapping[str, Any], written: pl.DataFrame, across: Sequence[str]) -> None:
    """Refuse, from the columns alone, a listed column the table does not write or that does not read as a
    date, a setting that reaches no heading, and a heading an 'across' formula matches by its text.

    `across` holds the columns an 'across' formula fills.
    """
    setting = spec.get(DATE_HEADINGS)
    if setting is None:
        return
    listed = list(setting.get("columns") or ())
    missing = [name for name in listed if name not in written.columns]
    if missing:
        raise ConfigError(
            f"write_excel was given 'date_headings' columns {missing} on {_where(spec)}, which it does not write; it "
            f"writes: {', '.join(written.columns)}"
        )
    not_dates = [name for name in listed if as_date(name) is None]
    if not_dates:
        raise ConfigError(
            f"write_excel was given 'date_headings' columns {not_dates} on {_where(spec)}, which do not read as a date "
            f"written YYYY-MM-DD, such as '2026-03-31'. Take them out of 'columns'."
        )
    reached = date_heading_columns(spec, written)
    if not reached:
        raise ConfigError(
            f"write_excel was given 'date_headings' on {_where(spec)}, but none of its headings reads as a date written "
            f"YYYY-MM-DD, such as '2026-03-31'; it writes: {', '.join(written.columns)}. Take 'date_headings' out, or "
            f"name the columns upstream as dates."
        )
    clash = [name for name in reached if name in across]
    if clash:
        raise ConfigError(
            f"write_excel was given 'date_headings' on {_where(spec)} over {clash}, which 'across' formulas match by "
            f"their heading's text; a date heading would match nothing. Leave those columns out with 'columns'."
        )


def write_date_headings(worksheet: Any, spec: Mapping[str, Any], written: pl.DataFrame, top: int, left: int, labels: Mapping[str, str]) -> None:
    """Write each heading 'date_headings' reaches as a date in its format. A labelled or blank heading is left as it is."""
    setting = spec.get(DATE_HEADINGS)
    if setting is None:
        return
    blank = set(spec.get("blank_headings") or ())
    for name in date_heading_columns(spec, written):
        found = as_date(name)
        if found is None or name in labels or name in blank:
            continue
        cell = worksheet.cell(row=top, column=left + written.columns.index(name))
        cell.value = found
        cell.number_format = setting["format"]


def refuse_date_headings_under_pivots(sheets: Sequence[str], entries: Mapping[str, Mapping[str, Any]]) -> None:
    """Refuse 'date_headings' on a tab a template's pivot table reads: the pivot reads its headings as field names.

    `sheets` are the tabs a pivot reads; `entries` the sheet entry of each tab written.
    """
    for sheet in sheets:
        entry = entries.get(sheet)
        if entry is not None and entry.get(DATE_HEADINGS) is not None:
            raise ConfigError(
                f"write_excel was given 'date_headings' on tab {sheet!r}, which a pivot table in the template reads; a "
                f"pivot reads its headings as the names of its fields, as text. Leave 'date_headings' out on that tab."
            )
