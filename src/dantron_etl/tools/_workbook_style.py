"""write_excel: how a tab looks: a font, heading and row styles, frozen panes, a filter, gridlines.

A style sets a font, a fill, a border or an alignment, never a value or a number format. Rows and
cells are styled from a true/false column the flow computes (`when`); that column is not written.

Why: docs/design/tools.md#write_excel
"""

import re
from collections.abc import Mapping, Sequence
from copy import copy
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError
from ..column_types import DECLARED_TYPES

#: The largest font size a spreadsheet accepts, in points.
MAX_FONT_SIZE: Final[float] = 409
#: The tallest a spreadsheet row can be, in points.
MAX_ROW_HEIGHT: Final[float] = 409
_COLOUR: Final[re.Pattern[str]] = re.compile(r"^#[0-9A-Fa-f]{6}$")
_CELL: Final[re.Pattern[str]] = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*)$")
_BORDERS: Final[tuple[str, ...]] = ("thin", "medium", "thick")
_ALIGNS: Final[tuple[str, ...]] = ("left", "center", "right")
_VALIGNS: Final[tuple[str, ...]] = ("top", "center", "bottom")
#: The properties of a style, in the order a refusal lists them.
STYLE_PROPERTIES: Final[tuple[str, ...]] = (
    "bold", "italic", "size", "font_colour", "fill", "border", "top_border", "bottom_border", "align", "valign", "wrap",
)


def style_fields() -> dict[str, ConfigField]:
    """The properties a heading, row or cell style may set. Each is optional; a style sets at least one."""
    return {
        "bold": ConfigField(type="boolean", description="Bold text."),
        "italic": ConfigField(type="boolean", description="Italic text."),
        "size": ConfigField(type="number", description="The font size in points: at least 1, at most 409."),
        "font_colour": ConfigField(type="string", description="The text colour, as '#RRGGBB', such as '#9C0006'."),
        "fill": ConfigField(type="string", description="The cell's background colour, as '#RRGGBB', such as '#DDEBF7'."),
        "border": ConfigField(type="string", description="A line on every side of the cell.", enum=_BORDERS),
        "top_border": ConfigField(type="string", description="A line above the cell.", enum=_BORDERS),
        "bottom_border": ConfigField(type="string", description="A line below the cell.", enum=_BORDERS),
        "align": ConfigField(type="string", description="Where the text sits across the cell.", enum=_ALIGNS),
        "valign": ConfigField(type="string", description="Where the text sits up and down the cell.", enum=_VALIGNS),
        "wrap": ConfigField(type="boolean", description="Wrap long text onto several lines."),
    }


def tab_look_fields() -> dict[str, ConfigField]:
    """The sheet-entry settings this module owns, beside 'header'."""
    return {
        "font": ConfigField(
            type="object",
            description="The font of every text written on the tab: headings, values, title rows, fixed cells and bands.",
            fields={
                "name": ConfigField(type="string", description="The font's name, such as 'Arial'.", non_empty=True),
                "size": ConfigField(type="number", description="The size in points: at least 1, at most 409."),
            },
        ),
        "body": ConfigField(
            type="object",
            description="A style for every data cell on the tab, such as {border: thin} for a boxed "
            "grid. A row or cell style beats it.",
            fields=style_fields(),
        ),
        "header_styles": ConfigField(
            type="array",
            description="Heading styles for one column, or every column of a type. Each beats 'header' "
            "for its headings.",
            items=ConfigField(
                type="object",
                description="One rule: a type or a column, and the style of its heading.",
                fields={
                    "type": ConfigField(type="string", description="Style the heading of every column of this type.", enum=DECLARED_TYPES),
                    "column": ConfigField(type="string", description="Style this one column's heading.", non_empty=True),
                    **style_fields(),
                },
            ),
        ),
        "freeze": ConfigField(
            type="string",
            description="Keep the rows above and the columns left of this cell in view while scrolling, "
            "such as 'A2' for the heading row or 'B2' for the heading row and the first column.",
            non_empty=True,
        ),
        "autofilter": ConfigField(
            type="boolean",
            description="Put filter dropdowns on the headings without making a table.",
        ),
        "gridlines": ConfigField(
            type="boolean",
            description="Set false to hide the grey lines between cells on this tab.",
        ),
        "tab_colour": ConfigField(
            type="string",
            description="The colour of the tab's name at the bottom of the workbook, as '#RRGGBB'.",
            non_empty=True,
        ),
        "row_height": ConfigField(
            type="number",
            description="The height of every row on the tab, in points, such as 18. Left out, the "
            "spreadsheet's own height. On a notes tab it is the least a paragraph's row is given.",
        ),
        "row_styles": ConfigField(
            type="array",
            description="Styles for whole rows, each applied where a true/false column is true.",
            items=ConfigField(
                type="object",
                description="One rule: the true/false column that picks the rows, and the style.",
                fields={
                    "when": ConfigField(
                        type="string",
                        description="A true/false column. The style goes on rows where it is true. "
                        "The column itself is not written to the tab.",
                        required=True,
                        non_empty=True,
                    ),
                    **style_fields(),
                },
            ),
        ),
        "cell_styles": ConfigField(
            type="array",
            description="Styles for one column, or every column of a type, optionally only where a "
            "true/false column is true.",
            items=ConfigField(
                type="object",
                description="One rule: a type or a column, an optional true/false column, and the style.",
                fields={
                    "type": ConfigField(type="string", description="Style every column of this type.", enum=DECLARED_TYPES),
                    "column": ConfigField(type="string", description="Style this one column.", non_empty=True),
                    "when": ConfigField(
                        type="string",
                        description="A true/false column. Left out, every row's cell is styled. The "
                        "column itself is not written to the tab.",
                        non_empty=True,
                    ),
                    **style_fields(),
                },
            ),
        ),
        "omit_when_empty": ConfigField(
            type="boolean",
            description="Set true to leave the tab out of the workbook when its port has no rows; set on two entries, they may share one tab name. Left "
            "out, an empty port stops the run, or writes headings only with 'allow_empty'.",
        ),
    }


# ---------------------------------------------------------------------------
# Checks on the configuration
# ---------------------------------------------------------------------------


def validate_style(sheet: str, where: str, style: Mapping[str, Any]) -> None:
    """Refuse a style that sets nothing, a colour not written '#RRGGBB', or a size a spreadsheet rejects."""
    if not any(style.get(name) is not None for name in STYLE_PROPERTIES):
        raise ConfigError(
            f"write_excel was given {where} on tab {sheet!r} that styles nothing; give at least one of "
            f"{', '.join(STYLE_PROPERTIES)}, or take it out."
        )
    for name in ("font_colour", "fill"):
        colour = style.get(name)
        if colour is not None and _COLOUR.match(colour) is None:
            raise ConfigError(
                f"write_excel was given {name!r} {colour!r} in {where} on tab {sheet!r}; write a colour "
                f"as '#' and six hexadecimal digits, such as '#DDEBF7'."
            )
    size = style.get("size")
    if size is not None and not 1 <= size <= MAX_FONT_SIZE:
        raise ConfigError(
            f"write_excel was given a 'size' of {size!r} in {where} on tab {sheet!r}; a font size must be "
            f"at least 1 and at most {MAX_FONT_SIZE:g} points."
        )


def validate_row_height(where: str, height: Any) -> None:
    """Refuse a row height a spreadsheet does not take: more than 0, at most 409 points."""
    if height is not None and not 0 < height <= MAX_ROW_HEIGHT:
        raise ConfigError(f"write_excel was given a row height of {height!r} in {where}; a row is more than 0 and at most {MAX_ROW_HEIGHT:g} points high.")


def validate_tab_look(entry: Mapping[str, Any], *, only_tab: bool) -> None:
    """Refuse a tab-look setting that cannot mean one thing, before any frame is seen."""
    sheet = entry["sheet"]
    font = entry.get("font")
    if font is not None:
        if font.get("name") is None and font.get("size") is None:
            raise ConfigError(f"write_excel was given a 'font' on tab {sheet!r} that states nothing; give 'name', 'size' or both.")
        validate_style(sheet, "'font'", {"size": font.get("size"), "bold": True})

    if entry.get("body") is not None:
        validate_style(sheet, "'body'", entry["body"])

    named: set[tuple[Any, Any]] = set()
    for index, rule in enumerate(entry.get("header_styles") or ()):
        where = f"'header_styles' rule {index + 1}"
        stated = [name for name in ("type", "column") if rule.get(name) is not None]
        if len(stated) != 1:
            raise ConfigError(
                f"write_excel was given {where} on tab {sheet!r} carrying {'both' if stated else 'neither'} "
                f"'type' and 'column'; a rule applies to exactly one of them."
            )
        validate_style(sheet, where, rule)
        target = (rule.get("type"), rule.get("column"))
        if target in named:
            raise ConfigError(
                f"write_excel was given two 'header_styles' rules about {stated[0]} {rule[stated[0]]!r} on tab "
                f"{sheet!r}; put everything for that heading in one rule."
            )
        named.add(target)

    colour = entry.get("tab_colour")
    if colour is not None and re.fullmatch(r"#[0-9A-Fa-f]{6}", colour) is None:
        raise ConfigError(f"write_excel was given 'tab_colour' {colour!r} on tab {sheet!r}; write a colour as '#RRGGBB'.")
    height = entry.get("row_height")
    if height is not None and not 0 < height <= MAX_ROW_HEIGHT:
        raise ConfigError(
            f"write_excel was given 'row_height' {height!r} on tab {sheet!r}; a row is more than 0 and at most "
            f"{MAX_ROW_HEIGHT:g} points high."
        )

    freeze = entry.get("freeze")
    if freeze is not None:
        if _CELL.match(freeze) is None:
            raise ConfigError(
                f"write_excel was given 'freeze' {freeze!r} on tab {sheet!r}; name one cell in capitals, "
                f"such as 'A2' or 'B2'."
            )
        if freeze == "A1":
            raise ConfigError(
                f"write_excel was given 'freeze' 'A1' on tab {sheet!r}, which keeps nothing in view; "
                f"write 'A2' to keep the heading row, or leave 'freeze' out."
            )

    if entry.get("autofilter") and entry.get("table") is not None:
        raise ConfigError(
            f"write_excel was given both 'autofilter' and 'table' on tab {sheet!r}; a table already "
            f"has filter dropdowns. Keep one of them."
        )

    omit = entry.get("omit_when_empty")
    if omit and entry.get("allow_empty"):
        raise ConfigError(
            f"write_excel was given both 'omit_when_empty' and 'allow_empty' on tab {sheet!r}; an empty "
            f"port would be left out by one and written as headings by the other. Keep the one you mean."
        )
    if omit and only_tab:
        raise ConfigError(
            f"write_excel was given 'omit_when_empty' on tab {sheet!r}, the only tab of a workbook with no "
            f"template, so an empty port would leave a workbook with no tabs. Use 'allow_empty' instead."
        )

    for index, rule in enumerate(entry.get("row_styles") or ()):
        validate_style(sheet, f"'row_styles' rule {index + 1}", rule)
    _refuse_clashing_styles(sheet, "row_styles", _row_targets(entry))

    cell_rules = entry.get("cell_styles") or ()
    for index, rule in enumerate(cell_rules):
        where = f"'cell_styles' rule {index + 1}"
        stated = [name for name in ("type", "column") if rule.get(name) is not None]
        if len(stated) != 1:
            raise ConfigError(
                f"write_excel was given {where} on tab {sheet!r} carrying {'both' if stated else 'neither'} "
                f"'type' and 'column'; a rule applies to exactly one of them."
            )
        validate_style(sheet, where, rule)
    _refuse_clashing_styles(sheet, "cell_styles", _cell_targets(entry))


def _row_targets(entry: Mapping[str, Any]) -> list[tuple[Any, Mapping[str, Any]]]:
    """Every row rule, under the one target they share: the whole row."""
    return [("row", rule) for rule in entry.get("row_styles") or ()]


def _cell_targets(entry: Mapping[str, Any]) -> list[tuple[Any, Mapping[str, Any]]]:
    """Every cell rule, under its target: the type or the column it names."""
    return [((rule.get("type"), rule.get("column")), rule) for rule in entry.get("cell_styles") or ()]


def _clashes(rules: Sequence[tuple[Any, Mapping[str, Any]]]) -> list[tuple[str, Mapping[str, Any], Mapping[str, Any]]]:
    """Each pair of rules on one target, both picked by a 'when', that set one property two ways.

    A rule with no 'when' is the default for its cells and one with a 'when' overrides it, so those
    never clash. Two rules picked by the same column are both true on the same rows; two picked by
    different columns clash only on a row where both are true.
    """
    found = []
    picked = [(target, rule) for target, rule in rules if rule.get("when") is not None]
    for index, (target, first) in enumerate(picked):
        for other_target, second in picked[index + 1 :]:
            if other_target != target:
                continue
            for name in STYLE_PROPERTIES:
                if first.get(name) is not None and second.get(name) is not None and first[name] != second[name]:
                    found.append((name, first, second))
    return found


def _refuse_clashing_styles(sheet: str, field: str, rules: Sequence[tuple[Any, Mapping[str, Any]]]) -> None:
    """Refuse two rules picked by the same column that set one property two ways on the same cells.

    They are true on the same rows, so which one wins would be a guess. Two rules picked by different
    columns are checked against the rows when the step runs.
    """
    for name, first, second in _clashes(rules):
        if first["when"] == second["when"]:
            raise ConfigError(
                f"write_excel was given two rules in '{field}' on tab {sheet!r}, both where {first['when']!r} is "
                f"true, that set {name!r} to {first[name]!r} and to {second[name]!r} on the same cells. Keep "
                f"the one you meant."
            )


# ---------------------------------------------------------------------------
# Checks on the frame
# ---------------------------------------------------------------------------


def when_columns(entry: Mapping[str, Any]) -> tuple[str, ...]:
    """The true/false columns the style rules read, in the order first named. None of them is written."""
    names: list[str] = []
    for field in ("row_styles", "cell_styles", "formulas", "formats"):
        for rule in entry.get(field) or ():
            when = rule.get("when")
            if when is not None and when not in names:
                names.append(when)
    return tuple(names)


def written_columns(entry: Mapping[str, Any], frame: pl.DataFrame) -> pl.DataFrame:
    """The frame as it goes on the tab: every column but the ones that only pick rows or steer a formula."""
    from ._workbook_formulas import formula_hidden_columns

    hidden = [*when_columns(entry), *formula_hidden_columns(entry)]
    return frame.drop([name for name in dict.fromkeys(hidden) if name in frame.columns])


def validate_tab_look_columns(entry: Mapping[str, Any], frame: pl.DataFrame) -> None:
    """Refuse a `when` column that is missing or not true/false, a cell style naming a column not
    written, and a frozen column past the last written one. All read from the columns alone."""
    sheet, port = entry["sheet"], entry["port"]
    for when in when_columns(entry):
        if when not in frame.columns:
            raise ConfigError(
                f"write_excel was told to style rows of tab {sheet!r} where {when!r} is true, but port "
                f"{port!r} does not carry {when!r}; it carries: {', '.join(frame.columns)}"
            )
        if frame.schema[when] != pl.Boolean:
            raise ConfigError(
                f"write_excel was told to style rows of tab {sheet!r} where {when!r} is true, but {when!r} "
                f"holds {frame.schema[when]}, not true/false. Make it true/false upstream, such as with "
                f"formula '[amount] < 0'."
            )
    _refuse_rows_both_styles_pick(entry, frame)
    _refuse_rows_two_formats_pick(entry, frame)
    written = written_columns(entry, frame)
    for field in ("cell_styles", "header_styles"):
        for rule in entry.get(field) or ():
            column = rule.get("column")
            if column is not None and column not in written.columns:
                reason = "is only used to pick styled rows, so it is not written" if column in frame.columns else "is not on the port"
                raise ConfigError(
                    f"write_excel was given a '{field}' rule about the column {column!r} on tab {sheet!r}, "
                    f"which {reason}; the tab's columns are: {', '.join(written.columns)}"
                )
    freeze = entry.get("freeze")
    if freeze is not None:
        from openpyxl.utils import column_index_from_string

        letters = _CELL.match(freeze).group(1)  # type: ignore[union-attr]
        if column_index_from_string(letters) > written.width + 1:
            raise ConfigError(
                f"write_excel was given 'freeze' {freeze!r} on tab {sheet!r}, past the tab's "
                f"{written.width} column(s); freeze at a column no further right than one past the last."
            )


def _refuse_rows_two_formats_pick(entry: Mapping[str, Any], frame: pl.DataFrame) -> None:
    """Refuse a row where two format rules on the same column, picked by different columns, are both true."""
    rules = [rule for rule in entry.get("formats") or () if rule.get("when") is not None]
    for index, first in enumerate(rules):
        for second in rules[index + 1 :]:
            same_target = (first.get("type"), first.get("column")) == (second.get("type"), second.get("column"))
            if not same_target or first["format"] == second["format"] or first["when"] == second["when"]:
                continue
            both = frame.filter(pl.col(first["when"]) & pl.col(second["when"]))
            if both.height:
                raise DataError(
                    f"write_excel was given two 'formats' rules on tab {entry['sheet']!r} that show the same cells as "
                    f"{first['format']!r} where {first['when']!r} is true and as {second['format']!r} where {second['when']!r} "
                    f"is true, and some rows have both true. Fix the two columns upstream so no row is both",
                    offending=both,
                    total=frame.height,
                )


def apply_row_formats(worksheet: Any, written: pl.DataFrame, frame: pl.DataFrame, entry: Mapping[str, Any], top: int, left: int) -> None:
    """Set the number format of the rows a 'when' picks, a type rule first so a column rule beats it."""
    from ._workbook_rules import resolve_rules, row_format_rules

    rules = row_format_rules(entry)
    for rule in [r for r in rules if r.get("type") is not None] + [r for r in rules if r.get("column") is not None]:
        for name in resolve_rules(written.schema, [rule], "format"):
            column = written.columns.index(name) + left
            for row in _rows_where(frame, rule["when"], top):
                worksheet.cell(row=row, column=column).number_format = rule["format"]


def _refuse_rows_both_styles_pick(entry: Mapping[str, Any], frame: pl.DataFrame) -> None:
    """Refuse rows where two clashing rules are both true, naming them, before anything is written.

    Rules picked by different columns may never meet: a verdict green where 'is_pass' and red where
    'is_fail' is fine while no row is both. A row that is both would take either colour.
    """
    for field, rules in (("row_styles", _row_targets(entry)), ("cell_styles", _cell_targets(entry))):
        for name, first, second in _clashes(rules):
            both = frame.filter(pl.col(first["when"]) & pl.col(second["when"]))
            if both.height:
                raise DataError(
                    f"write_excel was given two rules in '{field}' on tab {entry['sheet']!r} that set {name!r} "
                    f"to {first[name]!r} where {first['when']!r} is true and to {second[name]!r} where "
                    f"{second['when']!r} is true, and some rows have both true, so they could take either. "
                    f"Fix the two columns upstream so no row is both",
                    offending=both,
                    total=frame.height,
                )


# ---------------------------------------------------------------------------
# Applying it
# ---------------------------------------------------------------------------


def style_tab(worksheet: Any, written: pl.DataFrame, frame: pl.DataFrame, entry: Mapping[str, Any], top: int = 1, left: int = 1) -> None:
    """Apply the tab's font, heading style, row and cell styles, frozen panes, filter and gridlines.

    The headings are in row `top` from column `left`. `written` is what is on the tab; `frame` still
    holds the `when` columns. For a property set twice,
    a cell style beats a row style, which beats 'body'; 'header_styles' beats 'header'; and a column
    rule beats a type rule.
    """
    from openpyxl.utils import get_column_letter

    last_row = top + written.height
    columns = range(left, left + written.width)
    font = entry.get("font")
    if font is not None:
        whole_tab = {"font_name": font.get("name"), "size": font.get("size")}
        # Not the heading row of a table with 'headings: false': it may be another table's last row.
        for row in range(top if entry.get("headings") is not False else top + 1, last_row + 1):
            for column in columns:
                apply_style(worksheet.cell(row=row, column=column), whole_tab)

    body = entry.get("body")
    if body is not None:
        for row in range(top + 1, last_row + 1):
            for column in columns:
                apply_style(worksheet.cell(row=row, column=column), body)

    header = entry.get("header")
    if header is not None:
        for column in columns:
            apply_style(worksheet.cell(row=top, column=column), header)
    heading_rules = entry.get("header_styles") or ()
    # A type rule first, then a column rule, so the column rule wins whatever the order written.
    for rule in [r for r in heading_rules if r.get("type") is not None] + [r for r in heading_rules if r.get("column") is not None]:
        for name in _columns_reached(written, rule):
            apply_style(worksheet.cell(row=top, column=written.columns.index(name) + left), rule)

    for rule in entry.get("row_styles") or ():
        for row in _rows_where(frame, rule["when"], top):
            for column in columns:
                apply_style(worksheet.cell(row=row, column=column), rule)

    for rule in _cell_rules_by_precedence(entry):
        rows = _rows_where(frame, rule["when"], top) if rule.get("when") is not None else range(top + 1, last_row + 1)
        for name in _columns_reached(written, rule):
            column = written.columns.index(name) + left
            for row in rows:
                apply_style(worksheet.cell(row=row, column=column), rule)

    freeze = entry.get("freeze")
    if freeze is not None:
        worksheet.freeze_panes = freeze
    if entry.get("autofilter"):
        worksheet.auto_filter.ref = (
            f"{get_column_letter(left)}{top}:{get_column_letter(left + written.width - 1)}{last_row}"
        )
    if entry.get("gridlines") is False:
        worksheet.sheet_view.showGridLines = False


def _rows_where(frame: pl.DataFrame, when: str, top: int) -> list[int]:
    """The sheet row numbers whose `when` value is true. A null is not true, as in filter."""
    return (frame[when].fill_null(False).arg_true() + top + 1).to_list()


def _cell_rules_by_precedence(entry: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The cell rules in the order they are applied, so the later one wins whatever the order written:
    a column rule beats a type rule, and within each a rule with 'when' beats one without."""
    rules = list(entry.get("cell_styles") or ())

    def rank(rule: Mapping[str, Any]) -> int:
        return 2 * (rule.get("column") is not None) + (rule.get("when") is not None)

    return sorted(rules, key=rank)


def _columns_reached(written: pl.DataFrame, rule: Mapping[str, Any]) -> list[str]:
    from ._workbook_rules import resolve_rules

    return list(resolve_rules(written.schema, [rule]))


def apply_style(cell: Any, style: Mapping[str, Any]) -> None:
    """Merge a style onto a cell's font, fill, border and alignment. A property not stated is kept."""
    from openpyxl.styles import Alignment, Border, PatternFill, Side

    font = copy(cell.font)
    for name, attribute in (("bold", "b"), ("italic", "i"), ("size", "sz"), ("font_name", "name")):
        if style.get(name) is not None:
            setattr(font, attribute, style[name])
    if style.get("font_colour") is not None:
        font.color = "FF" + style["font_colour"][1:].upper()
    cell.font = font

    if style.get("fill") is not None:
        colour = "FF" + style["fill"][1:].upper()
        cell.fill = PatternFill(fill_type="solid", fgColor=colour, bgColor=colour)

    # 'border' draws every side; 'top_border' and 'bottom_border' draw one, and beat 'border' there.
    weights = {
        "left": style.get("border"),
        "right": style.get("border"),
        "top": style.get("top_border") or style.get("border"),
        "bottom": style.get("bottom_border") or style.get("border"),
    }
    if any(weights.values()):
        kept = cell.border
        cell.border = Border(
            **{side: Side(style=weight) if weight else copy(getattr(kept, side)) for side, weight in weights.items()}
        )

    if any(style.get(name) is not None for name in ("align", "valign", "wrap")):
        alignment = copy(cell.alignment)
        cell.alignment = Alignment(
            horizontal=style.get("align") or alignment.horizontal,
            vertical=style.get("valign") or alignment.vertical,
            wrap_text=style["wrap"] if style.get("wrap") is not None else alignment.wrap_text,
        )
