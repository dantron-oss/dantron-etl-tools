"""write_excel: formulas in the cells, so a reader sees where a figure comes from.

The flow still works out every figure. A formula rule names a column whose cells get a spreadsheet
formula instead of a plain value; the library writes the formula, works out what it gives on the
rows written, and refuses the workbook when that differs from the figure the flow gave the cell.
The figure is also saved in the cell, so a program reading the file before a spreadsheet opens it
sees it.

Some of the kinds of rule:
- `value`: a formula over the same row, written in the expression language: `round([gross] * [rate], 2)`
  becomes `=ROUND(B5*C5,2)`.
- `total`: on rows where `when` is true, `sum` or `weighted_average` (with `weight`) of the rows
  above, back to the previous such row: `=SUM(D2:D9)`.
- `sum_from`: the sum of a column of another table in the workbook, over its rows whose `match`
  columns match this row's: `=SUMIFS('Sales log'!$D$2:$D$40,'Sales log'!$A$2:$A$40,A5)`. Its
  `where` adds fixed criteria, such as `'Sales log'!$B$2:$B$40,"Partner A"`, with a match or alone.
- `across`: in a grid whose columns are periods, a SUMIFS over another table's rows whose heading
  column equals the cell's heading and, with `match`, whose keys equal the row's:
  `=SUMIFS(Data!$C$2:$C$99,Data!$B$2:$B$99,D$4,Data!$A$2:$A$99,$A5)`.
- `count_from`: how many rows of another table match this row's `match` columns:
  `=COUNTIFS('Sales log'!$A$2:$A$40,A5)`, or 0 when that table has no rows.
- `sum_of`: the sum of a whole column of another table in the workbook: `=SUM('Lines'!$C$2:$C$40)`.

Why: docs/design/tools.md#write_excel
"""

import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError, ExpressionError, compile_for, parse_tree
from ..column_types import DECLARED_TYPES
from ._workbook_fill import template_cell_at

#: The language's functions a formula may use, and the spreadsheet's name for each.
_FUNCTIONS: Final[Mapping[str, str]] = {"round": "ROUND", "abs": "ABS", "least": "MIN", "greatest": "MAX"}
#: The language's text functions a formula may use, and the spreadsheet's name for each. concat is written with &.
_TEXT_FUNCTIONS: Final[Mapping[str, str]] = {"len": "LEN", "left": "LEFT", "right": "RIGHT", "concat": "&"}
#: The text functions that count characters. A spreadsheet counts a character past U+FFFF as two.
_COUNTING: Final[tuple[str, ...]] = ("len", "left", "right")
_PAST_FFFF: Final[str] = r"[\x{10000}-\x{10FFFF}]"
#: Text such as _x0041_, which a spreadsheet reads back from the file as one character.
_ESCAPE_LIKE: Final[str] = r"_x[0-9A-Fa-f]{4}_"
#: The longest text a spreadsheet takes written inside a formula.
_FORMULA_TEXT_LIMIT: Final[int] = 255
_OPERATORS: Final[Mapping[type[ast.AST], tuple[str, int]]] = {
    ast.Add: ("+", 1), ast.Sub: ("-", 1), ast.Mult: ("*", 2), ast.Div: ("/", 2),
}
_TOTALS: Final[tuple[str, ...]] = ("sum", "weighted_average", "subtotal")
_KINDS: Final[tuple[str, ...]] = (
    "value", "total", "sum_from", "row_total", "terms", "across", "average_from", "lookup", "count", "sum_of", "count_from",
)
#: The kinds over the rows of another table that match this row's keys, and the spreadsheet function each writes.
_MATCHED_FUNCTIONS: Final[Mapping[str, str]] = {"sum_from": "SUMIFS", "average_from": "AVERAGEIFS", "count_from": "COUNTIFS"}
#: Of those kinds, the ones whose columns are checked as soon as the frames are known, whatever their rows.
_MATCHED_CHECKED_EARLY: Final[tuple[str, ...]] = ("sum_from", "average_from", "count_from", "across")
#: What a weighted 'across' does where the weights add up to 0.
_ZERO_WEIGHT: Final[tuple[str, ...]] = ("refuse", "blank")
#: Within this of the flow's figure a formula's result counts as the same, unless 'formula_tolerance' says otherwise.
DEFAULT_TOLERANCE: Final[float] = 0.000001
#: Text a spreadsheet's SUMIFS reads as a pattern or a comparison rather than as itself.
_CRITERIA_MARKS: Final[str] = r"^[<>=]|[*?~]"
_CRITERIA_PATTERN: Final[re.Pattern[str]] = re.compile(_CRITERIA_MARKS)


def _where_field() -> ConfigField:
    """The 'where' of 'sum_from', 'average_from' and 'count_from': fixed criteria over the other table."""
    return ConfigField(
        type="object",
        description="Column and value pairs every row counted must hold, such as {partner: Partner A}: text, a "
        "whole number or true/false. With 'match', or alone for one figure such as a total beside a label.",
    )


def _key_fields(described: str) -> dict[str, ConfigField]:
    """The 'match', 'match_this' and 'match_other' of an 'across'."""
    return {
        "match": ConfigField(
            type="array",
            description=described,
            non_empty=True,
            items=ConfigField(type="string", description="One column to match.", non_empty=True),
        ),
        "match_this": ConfigField(
            type="array",
            description="Instead of 'match': this table's columns, matched in order with 'match_other'.",
            non_empty=True,
            items=ConfigField(type="string", description="One column of this table.", non_empty=True),
        ),
        "match_other": ConfigField(
            type="array",
            description="The other table's columns, matched in order with 'match_this'.",
            non_empty=True,
            items=ConfigField(type="string", description="One column of the other table.", non_empty=True),
        ),
    }


def formula_fields() -> dict[str, ConfigField]:
    """The 'formulas' and 'formula_tolerance' settings of a table."""
    return {
        "formulas": ConfigField(
            type="array",
            description="Columns whose cells hold a spreadsheet formula showing how the figure is reached. "
            "The flow still works out every figure; a formula that gives a different one is refused.",
            items=ConfigField(
                type="object",
                description="One rule: the column, where it applies, and one of 'value', 'total' or 'sum_from'.",
                fields={
                    "column": ConfigField(type="string", description="The column whose cells get the formula.", non_empty=True),
                    "columns": ConfigField(
                        type="array",
                        description="Instead of 'column': several columns, each getting the formula in its own cells.",
                        non_empty=True,
                        items=ConfigField(type="string", description="One column.", non_empty=True),
                    ),
                    "column_type": ConfigField(
                        type="string",
                        description="Instead of 'column': every column of this type, such as Float64 for the columns a "
                        "cross_tab made.",
                        enum=DECLARED_TYPES,
                    ),
                    "when": ConfigField(
                        type="string",
                        description="A true/false column: the formula goes only on rows where it is true. "
                        "Required with 'total'. The column is not written.",
                        non_empty=True,
                    ),
                    "value": ConfigField(
                        type="string",
                        description="A formula over the same row, in the expression language, such as "
                        "'round([gross] * [rate], 2)'.",
                        non_empty=True,
                    ),
                    "total": ConfigField(
                        type="string",
                        description="'sum' or 'weighted_average' of the column over the rows above, back to "
                        "the previous row where 'when' is true.",
                        enum=_TOTALS,
                    ),
                    "weight": ConfigField(type="string", description="With 'total: weighted_average': the column of weights.", non_empty=True),
                    "sum_from": ConfigField(
                        type="object",
                        description="The sum of a column of another table in the workbook over its rows whose "
                        "'match' columns match this row's, and whose 'where' columns hold the values given.",
                        fields={
                            "port": ConfigField(type="string", description="The port of the other table.", required=True, non_empty=True),
                            "column": ConfigField(type="string", description="Its column to add up.", required=True, non_empty=True),
                            "match": ConfigField(
                                type="array",
                                description="The columns to match, named the same on both tables.",
                                non_empty=True,
                                items=ConfigField(type="string", description="One column to match.", non_empty=True),
                            ),
                            "match_this": ConfigField(
                                type="array",
                                description="Instead of 'match': this table's columns, matched in order with 'match_other'.",
                                non_empty=True,
                                items=ConfigField(type="string", description="One column of this table.", non_empty=True),
                            ),
                            "match_other": ConfigField(
                                type="array",
                                description="The other table's columns, matched in order with 'match_this', such as "
                                "['Debit'] for this table's ['account'].",
                                non_empty=True,
                                items=ConfigField(type="string", description="One column of the other table.", non_empty=True),
                            ),
                            "where": _where_field(),
                        },
                    ),
                    "average_from": ConfigField(
                        type="object",
                        description="The average of a column of another table in the workbook over its rows whose "
                        "'match' columns match this row's, and whose 'where' columns hold the values given.",
                        fields={
                            "port": ConfigField(type="string", description="The port of the other table.", required=True, non_empty=True),
                            "column": ConfigField(type="string", description="Its column to add up.", required=True, non_empty=True),
                            "match": ConfigField(
                                type="array",
                                description="The columns to match, named the same on both tables.",
                                non_empty=True,
                                items=ConfigField(type="string", description="One column to match.", non_empty=True),
                            ),
                            "match_this": ConfigField(
                                type="array",
                                description="Instead of 'match': this table's columns, matched in order with 'match_other'.",
                                non_empty=True,
                                items=ConfigField(type="string", description="One column of this table.", non_empty=True),
                            ),
                            "match_other": ConfigField(
                                type="array",
                                description="The other table's columns, matched in order with 'match_this', such as "
                                "['Debit'] for this table's ['account'].",
                                non_empty=True,
                                items=ConfigField(type="string", description="One column of the other table.", non_empty=True),
                            ),
                            "where": _where_field(),
                        },
                    ),
                    "count_from": ConfigField(
                        type="object",
                        description="How many rows of another table in the workbook match this row's 'match' columns "
                        "and hold the values 'where' gives: =COUNTIFS(...).",
                        fields={
                            "port": ConfigField(type="string", description="The port of the other table.", required=True, non_empty=True),
                            "match": ConfigField(
                                type="array",
                                description="The columns to match, named the same on both tables.",
                                non_empty=True,
                                items=ConfigField(type="string", description="One column to match.", non_empty=True),
                            ),
                            "match_this": ConfigField(
                                type="array",
                                description="Instead of 'match': this table's columns, matched in order with 'match_other'.",
                                non_empty=True,
                                items=ConfigField(type="string", description="One column of this table.", non_empty=True),
                            ),
                            "match_other": ConfigField(
                                type="array",
                                description="The other table's columns, matched in order with 'match_this', such as "
                                "['Debit'] for this table's ['account'].",
                                non_empty=True,
                                items=ConfigField(type="string", description="One column of the other table.", non_empty=True),
                            ),
                            "where": _where_field(),
                        },
                    ),
                    "lookup": ConfigField(
                        type="object",
                        description="A column of the one row of another table whose key equals this row's, text or "
                        "numbers: =IFNA(INDEX(...,MATCH(...,0)),default).",
                        fields={
                            "port": ConfigField(type="string", description="The other table's port.", required=True, non_empty=True),
                            "match": ConfigField(type="string", description="The key column, named the same on both tables.", non_empty=True),
                            "match_this": ConfigField(type="string", description="Instead of 'match': this table's key column.", non_empty=True),
                            "match_other": ConfigField(type="string", description="With 'match_this': the other table's key column.", non_empty=True),
                            "column": ConfigField(type="string", description="The other table's column to return.", required=True, non_empty=True),
                            "default_number": ConfigField(type="number", description="The figure where no row matches, such as 0."),
                            "default_text": ConfigField(type="string", description="The text where no row matches."),
                        },
                    ),
                    "count": ConfigField(
                        type="object",
                        description="How many rows another table in the workbook has: =ROWS(...).",
                        fields={"port": ConfigField(type="string", description="The table's port.", required=True, non_empty=True)},
                    ),
                    "sum_of": ConfigField(
                        type="object",
                        description="The sum of a whole column of another table in the workbook: =SUM(...), or 0 "
                        "when it has no rows. Such as a total row under a table.",
                        fields={
                            "port": ConfigField(type="string", description="The table's port.", required=True, non_empty=True),
                            "column": ConfigField(
                                type="string",
                                description="Its column to add up. Left out, the column the formula is in.",
                                non_empty=True,
                            ),
                        },
                    ),
                    "refs": ConfigField(
                        type="array",
                        description="With 'value': names in the expression that stand for one cell of a table "
                        "written in this workbook, such as a rate in a parameters table or another tab's total, "
                        "or for one cell of a template tab the step keeps.",
                        items=ConfigField(
                            type="object",
                            description="One name, and the cell it stands for.",
                            fields={
                                "name": ConfigField(type="string", description="The name, written [name] in the value.", required=True, non_empty=True),
                                "port": ConfigField(type="string", description="The port of the table holding the cell.", non_empty=True),
                                "same_column": ConfigField(
                                    type="boolean",
                                    description="The cell is in this table, in the column the formula is in, on the row "
                                    "'where' picks: a figure from another row of the same column.",
                                ),
                                "where": ConfigField(
                                    type="object",
                                    description="Column and value pairs picking exactly one row of that table, such as "
                                    "{name: fee_rate} or {is_total: true}. Needed unless 'template_cell' is given.",
                                ),
                                "column": ConfigField(type="string", description="The column of that row. Left out with 'same_column'.", non_empty=True),
                                "template_cell": ConfigField(
                                    type="string",
                                    description="Instead of a table: one cell of a template tab this step keeps or fills, "
                                    "such as \"'Ledger'!L2\". The formula reads that cell, and is checked against the "
                                    "figure the template last saved in it.",
                                    non_empty=True,
                                ),
                            },
                        ),
                    ),
                    "row_total": ConfigField(
                        type="object",
                        description="The sum of other columns on the same row, such as a total across quarters; "
                        "or, with 'port' and 'where', across one row of another table.",
                        fields={
                            "port": ConfigField(type="string", description="Another table, whose row is added up.", non_empty=True),
                            "where": ConfigField(type="object", description="With 'port': column and value pairs picking its one row."),
                            "columns": ConfigField(
                                type="array",
                                description="The columns to add up.",
                                non_empty=True,
                                items=ConfigField(type="string", description="One column.", non_empty=True),
                            ),
                            "type": ConfigField(
                                type="string",
                                description="Add up every column of this type but the total itself, such as Float64 for "
                                "the columns a cross_tab made.",
                                enum=DECLARED_TYPES,
                            ),
                        },
                    ),
                    "terms": ConfigField(
                        type="object",
                        description="A sum of SUMIFS terms read from a port, one row per term, matched to this row by "
                        "a column both carry: each term adds up a column of a table on a named tab over the rows "
                        "its criteria pick, times a coefficient and, if named, a rate cell.",
                        fields={
                            "port": ConfigField(type="string", description="The port of the terms.", required=True, non_empty=True),
                            "match": ConfigField(type="string", description="The column on both this table and the terms that ties a term to its row.", required=True, non_empty=True),
                            "tab": ConfigField(type="string", description="The terms' column naming the tab of the table to add up.", required=True, non_empty=True),
                            "sum": ConfigField(type="string", description="The terms' column naming the column to add up.", required=True, non_empty=True),
                            "coef": ConfigField(type="string", description="The terms' column of coefficients, such as 1 or -1. Left out, 1.", non_empty=True),
                            "criteria": ConfigField(
                                type="array",
                                description="The terms' columns that pick rows: each is named after a column of the table "
                                "added up, and holds the value to match, or nothing when not used.",
                                items=ConfigField(type="string", description="One criteria column.", non_empty=True),
                            ),
                            "rate": ConfigField(type="string", description="The terms' column naming a rate to multiply by, or nothing.", non_empty=True),
                            "rates": ConfigField(
                                type="object",
                                description="Where the rates are: a table written in the workbook, its name column and its value column.",
                                fields={
                                    "port": ConfigField(type="string", description="The rates table's port.", required=True, non_empty=True),
                                    "name": ConfigField(type="string", description="Its column of rate names.", required=True, non_empty=True),
                                    "value": ConfigField(type="string", description="Its column of rates.", required=True, non_empty=True),
                                },
                            ),
                            "negate_when": ConfigField(
                                type="string",
                                description="A true/false column of this table: where it is true the whole sum is negated, "
                                "=ROUND(-(...),2). It is not written.",
                                non_empty=True,
                            ),
                        },
                    ),
                    "across": ConfigField(
                        type="object",
                        description="For a table whose columns are periods: each cell adds up, or weights, a column of "
                        "another table over its rows whose 'heading_match' equals the cell's column heading and, "
                        "with 'match', whose key columns equal the cell's row.",
                        fields={
                            "port": ConfigField(type="string", description="The other table's port.", required=True, non_empty=True),
                            "heading_match": ConfigField(type="string", description="Its column matched against each column heading.", required=True, non_empty=True),
                            **_key_fields(
                                "Columns matched on the row too, named the same on both tables, such as [partner]: "
                                "each cell then takes only the rows of its own row's partner."
                            ),
                            "sum": ConfigField(type="string", description="Its column to add up, the same on every row.", non_empty=True),
                            "sum_from": ConfigField(
                                type="string",
                                description="Instead of 'sum': this table's column naming, row by row, the column to add "
                                "up. A row where it is empty keeps its plain value. It is not written.",
                                non_empty=True,
                            ),
                            "weight": ConfigField(
                                type="string",
                                description="Its column of weights: the cell is the weighted average, SUMPRODUCT over SUMIFS.",
                                non_empty=True,
                            ),
                            "zero_weight": ConfigField(
                                type="string",
                                description="With 'weight': what a cell whose weights add up to 0 does. 'refuse' "
                                "(left out) stops the run. 'blank' writes =IF(...=0,\"\",...), and the flow's figure "
                                "there must be empty.",
                                enum=_ZERO_WEIGHT,
                            ),
                        },
                    ),
                    "round": ConfigField(
                        type="integer",
                        description="With any kind but 'value': round the result to this many decimal places.",
                    ),
                },
            ),
        ),
        "formula_tolerance": ConfigField(
            type="number",
            description="How far a formula's result may be from the flow's figure and still count as the "
            "same. Left out, 0.000001.",
        ),
    }


@dataclass(frozen=True)
class Placement:
    """Where a table's rows are on the sheet: its tab, its headings' row and first column, its columns."""

    sheet: str
    top: int
    left: int
    written: pl.DataFrame
    frame: pl.DataFrame
    #: Each column's letter, where it is not its place in `written`, as in a fields list.
    letters: Mapping[str, str] | None = None

    def letter(self, column: str) -> str:
        from openpyxl.utils import get_column_letter

        if self.letters is not None:
            return self.letters[column]
        return get_column_letter(self.left + self.written.columns.index(column))

    def row(self, index: int) -> int:
        """The sheet row of data row `index`, counted from 0."""
        return self.top + 1 + index


@dataclass(frozen=True)
class Formula:
    """One formula cell: its sheet row and column, its formula without '=', and the flow's figure."""

    row: int
    column: int
    text: str
    figure: Any


# ---------------------------------------------------------------------------
# Checks on the configuration
# ---------------------------------------------------------------------------


def validate_formula_rules(spec: Mapping[str, Any], table_ports: Sequence[str]) -> None:
    """Refuse a rule that is not exactly one kind, a kind missing what it needs, and a formula the
    spreadsheet cannot be given."""
    sheet = spec["sheet"]
    tolerance = spec.get("formula_tolerance")
    if tolerance is not None and tolerance < 0:
        raise ConfigError(f"write_excel was given 'formula_tolerance' {tolerance} on tab {sheet!r}; it must be 0 or more.")
    for index, rule in enumerate(spec.get("formulas") or ()):
        where = f"'formulas' rule {index + 1} on tab {sheet!r}"
        aimed = [name for name in ("column", "columns", "column_type") if rule.get(name) is not None]
        if len(aimed) != 1:
            raise ConfigError(
                f"write_excel was given {where} with {', '.join(map(repr, aimed)) if aimed else 'none'} of 'column', "
                f"'columns' and 'column_type'; give exactly one."
            )
        kinds = [name for name in _KINDS if rule.get(name) is not None]
        if len(kinds) != 1:
            raise ConfigError(
                f"write_excel was given {where} with {', '.join(map(repr, kinds)) if kinds else 'none'} of "
                f"{', '.join(map(repr, _KINDS))}; give exactly one."
            )
        kind = kinds[0]
        if kind == "total" and rule.get("when") is None:
            raise ConfigError(f"write_excel was given {where} with 'total' but no 'when'; name the true/false column of the total rows.")
        if (rule.get("total") == "weighted_average") != (rule.get("weight") is not None):
            raise ConfigError(f"write_excel was given {where}: 'weight' goes with 'total: weighted_average', and only with it.")
        if rule.get("round") is not None:
            if kind == "value":
                raise ConfigError(f"write_excel was given 'round' with 'value' in {where}; write round(...) inside the value.")
            if not 0 <= rule["round"] <= 15:
                raise ConfigError(f"write_excel was given 'round' {rule['round']} in {where}; it must be 0 to 15 places.")
        if rule.get("refs") is not None and kind != "value":
            raise ConfigError(f"write_excel was given 'refs' with {kind!r} in {where}; refs name cells in a 'value'.")
        if kind == "across":
            source = [name for name in ("sum", "sum_from") if rule["across"].get(name) is not None]
            if len(source) != 1:
                raise ConfigError(f"write_excel was given 'across' in {where} with {'both' if source else 'neither'} of 'sum' and 'sum_from'; give one.")
            if rule["across"]["port"] not in table_ports:
                raise ConfigError(f"write_excel was given 'across' port {rule['across']['port']!r} in {where}, which is not a table this step writes.")
            _refuse_match_forms("across", rule["across"], where, optional=True)
            if rule["across"].get("zero_weight") is not None and rule["across"].get("weight") is None:
                raise ConfigError(
                    f"write_excel was given 'zero_weight' {rule['across']['zero_weight']!r} in {where} without 'weight'; it "
                    f"says what a weighted average does where the weights add up to 0. Add 'weight', or take it out."
                )
        if kind == "terms":
            if (rule["terms"].get("rate") is None) != (rule["terms"].get("rates") is None):
                raise ConfigError(f"write_excel was given 'terms' in {where}: 'rate' and 'rates' go together.")
            rates = rule["terms"].get("rates")
            if rates is not None and rates["port"] not in table_ports:
                raise ConfigError(f"write_excel was given 'rates' port {rates['port']!r} in {where}, which is not a table this step writes.")
        if kind == "row_total":
            stated = [name for name in ("columns", "type") if rule["row_total"].get(name) is not None]
            if len(stated) != 1:
                raise ConfigError(f"write_excel was given 'row_total' in {where} with {'both' if stated else 'neither'} of 'columns' and 'type'; give one.")
            elsewhere = rule["row_total"].get("port"), rule["row_total"].get("where")
            if (elsewhere[0] is None) != (elsewhere[1] is None):
                raise ConfigError(f"write_excel was given 'row_total' in {where}: 'port' and 'where' go together.")
            if elsewhere[0] is not None and elsewhere[0] not in table_ports:
                raise ConfigError(f"write_excel was given 'row_total' port {elsewhere[0]!r} in {where}, which is not a table this step writes.")
        if kind == "value":
            try:
                _, used, _ = parse_tree(rule["value"])
                to_formula(rule["value"], lambda name: "A1")
            except (ConfigError, ExpressionError) as error:
                raise ConfigError(f"write_excel cannot write {where} as a formula: {error}") from None
            names = [ref["name"] for ref in rule.get("refs") or ()]
            if len(set(names)) != len(names):
                raise ConfigError(f"write_excel was given two refs of one name in {where}.")
            unused = [name for name in names if name not in used]
            if unused:
                raise ConfigError(f"write_excel was given refs {', '.join(map(repr, unused))} in {where} that the value never reads; write [{unused[0]}] in it, or take the ref out.")
            for ref in rule.get("refs") or ():
                if ref.get("template_cell") is not None:
                    beside = [name for name in ("port", "column", "where", "same_column") if ref.get(name) not in (None, False)]
                    if beside:
                        raise ConfigError(
                            f"write_excel was given a ref {ref['name']!r} in {where} with 'template_cell' and {beside[0]!r}; a "
                            f"template cell is one cell already, so give it with the name alone."
                        )
                    template_cell_at(ref["template_cell"], f"the ref {ref['name']!r} in {where}")
                    continue
                if ref.get("where") is None:
                    raise ConfigError(
                        f"write_excel was given a ref {ref['name']!r} in {where} without a 'where' or a 'template_cell'; name the "
                        f"column and value that pick its row, or the template cell."
                    )
                if ref.get("same_column"):
                    if ref.get("port") is not None or ref.get("column") is not None:
                        raise ConfigError(f"write_excel was given a ref {ref['name']!r} in {where} with 'same_column' and a 'port' or 'column'; a same-column ref is in this table, in the formula's own column.")
                    continue
                if ref.get("port") is None or ref.get("column") is None:
                    raise ConfigError(f"write_excel was given a ref {ref['name']!r} in {where} without a 'port' and a 'column'; give both, or 'same_column: true'.")
                if ref["port"] not in table_ports:
                    raise ConfigError(f"write_excel was given a ref {ref['name']!r} to port {ref['port']!r} in {where}, which is not a table this step writes.")
                if not ref["where"]:
                    raise ConfigError(f"write_excel was given a ref {ref['name']!r} in {where} with an empty 'where'; name the column and value that pick its row.")
        if kind == "lookup":
            source = rule["lookup"]
            if (source.get("match") is not None) == (source.get("match_this") is not None or source.get("match_other") is not None) or (
                source.get("match") is None and (source.get("match_this") is None or source.get("match_other") is None)
            ):
                raise ConfigError(f"write_excel was given 'lookup' in {where}: give 'match', or both 'match_this' and 'match_other'.")
            if source.get("default_number") is not None and source.get("default_text") is not None:
                raise ConfigError(f"write_excel was given 'lookup' in {where} with both a number and a text default; give one.")
        if kind in ("lookup", "count", "average_from", "sum_of") and rule[kind]["port"] not in table_ports:
            raise ConfigError(f"write_excel was given {kind!r} port {rule[kind]['port']!r} in {where}, which is not a table this step writes.")
        if kind in _MATCHED_FUNCTIONS:
            fixed = rule[kind].get("where")
            _refuse_match_forms(kind, rule[kind], where, optional=fixed is not None)
            if fixed is not None:
                _refuse_fixed_criteria(kind, fixed, where)
        if kind in ("sum_from", "count_from") and rule[kind]["port"] not in table_ports:
            raise ConfigError(
                f"write_excel was given {kind!r} port {rule[kind]['port']!r} in {where}, which is not a table "
                f"this step writes; the tables are from ports: {', '.join(table_ports)}"
            )


def _refuse_match_forms(kind: str, source: Mapping[str, Any], where: str, *, optional: bool) -> None:
    """Refuse two match forms, half a pair and pairs of different lengths; and no match at all unless `optional`."""
    pairs = source.get("match_this") is not None, source.get("match_other") is not None
    given = source.get("match") is not None
    if (given and any(pairs)) or (any(pairs) and not all(pairs)) or (not optional and not given and not any(pairs)):
        alone = "" if kind == "across" else ", or 'where' alone for a fixed criterion"
        raise ConfigError(
            f"write_excel was given {kind!r} in {where}: give 'match', or both "
            f"'match_this' and 'match_other', never both forms{alone}."
        )
    if all(pairs) and len(source["match_this"]) != len(source["match_other"]):
        raise ConfigError(f"write_excel was given 'match_this' and 'match_other' of different lengths in {where}; they pair in order.")


def _refuse_fixed_criteria(kind: str, fixed: Mapping[Any, Any], where: str) -> None:
    """Refuse a 'where' that is empty, or holds a value a spreadsheet criterion cannot match exactly."""
    if not fixed:
        raise ConfigError(f"write_excel was given an empty 'where' in {kind!r} in {where}; name a column and the value its rows must hold.")
    for column, value in fixed.items():
        entry = f"'where' entry {column!r}: {value!r} in {kind!r} in {where}"
        if not isinstance(column, str) or not column:
            raise ConfigError(f"write_excel was given {entry}; the column must be named as text.")
        if isinstance(value, float):
            raise ConfigError(
                f"write_excel was given {entry}, a figure with a fraction, which a spreadsheet may hold a last place apart "
                f"and so not match; match text, a whole number or true/false."
            )
        if not isinstance(value, (str, int)):
            raise ConfigError(
                f"write_excel was given {entry}; give text, a whole number or true/false. Put quotes round a date or "
                f"a month in the pipeline file, so it stays text."
            )
        if isinstance(value, str):
            if not value:
                raise ConfigError(f"write_excel was given {entry}, empty text, which a spreadsheet matches against every empty cell; give the text to match.")
            written = _fixed_text(value)
            if len(written) > _FORMULA_TEXT_LIMIT:
                raise ConfigError(
                    f"write_excel was given 'where' entry {column!r}: {value[:40]!r}... in {kind!r} in {where}; written into the "
                    f"formula it is {len(written)} characters, and a spreadsheet takes no more than {_FORMULA_TEXT_LIMIT} there."
                )


def _per_column(spec: Mapping[str, Any], written: pl.DataFrame) -> list[dict[str, Any]]:
    """Each formula rule once per column it fills, with that column as its 'column'."""
    from ._workbook_rules import resolve_rules

    expanded = []
    for rule in spec.get("formulas") or ():
        if rule.get("column") is not None:
            targets = [rule["column"]]
        elif rule.get("columns") is not None:
            targets = list(rule["columns"])
        else:
            targets = list(resolve_rules(written.schema, [{"type": rule["column_type"]}]))
        expanded.extend({**rule, "column": target} for target in targets)
    return expanded


def formula_when_columns(spec: Mapping[str, Any]) -> list[str]:
    """The true/false columns the formula rules read. None of them is written."""
    return [rule["when"] for rule in spec.get("formulas") or () if rule.get("when") is not None]


def formula_hidden_columns(spec: Mapping[str, Any]) -> list[str]:
    """The columns that only steer a formula, and are not written: a sign flag and a source column."""
    hidden = []
    for rule in spec.get("formulas") or ():
        negate = (rule.get("terms") or {}).get("negate_when")
        source = (rule.get("across") or {}).get("sum_from")
        hidden.extend(name for name in (negate, source) if name is not None)
    return hidden


def formula_ports(spec: Mapping[str, Any]) -> list[str]:
    """The ports the formula rules read that are not tables: the terms."""
    return [rule["terms"]["port"] for rule in spec.get("formulas") or () if rule.get("terms") is not None]


# ---------------------------------------------------------------------------
# Turning an expression into a formula
# ---------------------------------------------------------------------------


def to_formula(text: str, cell_of: Any) -> str:
    """The spreadsheet formula, without '=', for an expression over one row. `cell_of(column)` gives a cell.

    Only what a spreadsheet works out the same way is allowed: numbers, columns, + - * /, a minus
    sign, round, abs, least and greatest, and the text functions len, left, right and concat.
    Anything else is refused, naming it.
    """
    try:
        body, columns, literals = parse_tree(text)
    except ExpressionError as error:
        raise ConfigError(str(error)) from None
    return _Emitter(columns, literals, cell_of, _counts_characters(body)).emit(body, 0, text=False)


def _function_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return node.func.id
    return None


def _counts_characters(body: ast.AST) -> bool:
    """Whether an expression uses len, left or right, which count characters."""
    return any(_function_name(node) in _COUNTING for node in ast.walk(body))


def gives_text(text: str) -> bool:
    """Whether a 'value' expression gives text: its outermost function is left, right or concat."""
    body, _, _ = parse_tree(text)
    return _function_name(body) in ("left", "right", "concat")


def _text_arguments(node: ast.AST) -> list[ast.AST]:
    """The arguments of a text function that hold text: every one of concat's, the first of the others."""
    name = _function_name(node)
    if name == "concat":
        return list(node.args)  # type: ignore[attr-defined]
    if name in _COUNTING:
        return list(node.args[:1])  # type: ignore[attr-defined]
    return []


def text_columns(text: str) -> list[str]:
    """The columns a 'value' expression reads as text: those written straight into a text function."""
    body, columns, _ = parse_tree(text)
    found = [
        columns[argument.args[0].value]  # type: ignore[attr-defined]
        for node in ast.walk(body)
        for argument in _text_arguments(node)
        if _function_name(argument) == "col"
    ]
    return list(dict.fromkeys(found))


def number_columns(text: str) -> list[str]:
    """The columns a 'value' expression reads as numbers: every column not written straight into a text function."""
    body, columns, _ = parse_tree(text)
    in_text = {id(argument) for node in ast.walk(body) for argument in _text_arguments(node)}
    found = [
        columns[node.args[0].value]  # type: ignore[attr-defined]
        for node in ast.walk(body)
        if _function_name(node) == "col" and id(node) not in in_text
    ]
    return list(dict.fromkeys(found))


@dataclass(frozen=True)
class _Emitter:
    """Writes one checked expression tree as a spreadsheet formula."""

    columns: tuple[str, ...]
    literals: tuple[Any, ...]
    cell_of: Any
    counting: bool

    def emit(self, node: ast.AST, outer: int, *, text: bool) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return repr(node.value).upper() if isinstance(node.value, float) else str(node.value)
        name = _function_name(node)
        if name == "col":
            return self.cell_of(self.columns[node.args[0].value])  # type: ignore[attr-defined]
        if name == "lit":
            return self._text_literal(self.literals[node.args[0].value], text=text)  # type: ignore[attr-defined]
        if name in _FUNCTIONS:
            if name == "round" and not (len(node.args) == 2 and isinstance(node.args[1], ast.Constant)):  # type: ignore[attr-defined]
                raise ConfigError("round needs a whole number of places written out, such as round([amount], 2)")
            arguments = ",".join(self.emit(argument, 0, text=False) for argument in node.args)  # type: ignore[attr-defined]
            return f"{_FUNCTIONS[name]}({arguments})"
        if name == "concat":
            # & joins text as concat does. Text never meets + - * /, so no brackets are needed.
            return "&".join(self.emit(argument, 0, text=True) for argument in node.args)  # type: ignore[attr-defined]
        if name == "len":
            return f"LEN({self.emit(node.args[0], 0, text=True)})"  # type: ignore[attr-defined]
        if name in ("left", "right"):
            subject, count = node.args  # type: ignore[attr-defined]
            return f"{_TEXT_FUNCTIONS[name]}({self.emit(subject, 0, text=True)},{_character_count(name, count)})"
        if name is not None:
            raise ConfigError(
                f"a formula cannot use {name}(); it may use {', '.join([*_FUNCTIONS, *_TEXT_FUNCTIONS])}, + - * / and columns"
            )
        if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
            symbol, level = _OPERATORS[type(node.op)]
            left = self.emit(node.left, level, text=False)
            # The right side of - and / needs brackets at its own level: a-(b-c) is not a-b-c.
            right = self.emit(node.right, level + (symbol in "-/"), text=False)
            written = f"{left}{symbol}{right}"
            return f"({written})" if level < outer else written
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return f"-{self.emit(node.operand, 3, text=False)}"
        raise ConfigError(
            "a formula may use numbers, columns, + - * /, a minus sign, "
            f"{', '.join(_FUNCTIONS)}, and {', '.join(_TEXT_FUNCTIONS)} on text; comparisons, dates and other "
            "functions have no spreadsheet twin here"
        )

    def _text_literal(self, value: Any, *, text: bool) -> str:
        """A text written into a formula, in quotes. Only inside a text function."""
        if not isinstance(value, str):
            raise ConfigError(f"a formula cannot hold the value {value!r}; it may hold numbers, and text inside {', '.join(_TEXT_FUNCTIONS)}")
        if not text:
            raise ConfigError(f"a formula may hold text such as {value!r} only inside {', '.join(_TEXT_FUNCTIONS)}")
        if len(value) > _FORMULA_TEXT_LIMIT:
            raise ConfigError(f"a formula cannot hold text longer than {_FORMULA_TEXT_LIMIT} characters, which a spreadsheet refuses; {value[:40]!r}... has {len(value)}")
        if re.search(_ESCAPE_LIKE, value) or (self.counting and any(ord(character) > 0xFFFF for character in value)):
            raise ConfigError(
                f"a formula cannot hold the text {value!r}: a spreadsheet reads _x0041_ as one character, and counts a "
                f"character past U+FFFF, such as an emoji, as two"
            )
        return '"' + value.replace('"', '""') + '"'


def _character_count(name: str, node: ast.AST) -> int:
    """The count of a left or right, which must be 0 or more: a spreadsheet refuses a negative count."""
    value = node.value if isinstance(node, ast.Constant) else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
        value = -node.operand.value
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{name} needs a whole number of characters written out, such as {name}([code], 3)")
    if value < 0:
        raise ConfigError(
            f"a formula cannot use {name}() with the count {value}: the language reads a negative count as all but that "
            f"many characters, and a spreadsheet's {_TEXT_FUNCTIONS[name]} refuses it"
        )
    return value


# ---------------------------------------------------------------------------
# The cells of each rule, checked against the flow's figures
# ---------------------------------------------------------------------------


def validate_formula_columns(spec: Mapping[str, Any], written: pl.DataFrame) -> None:
    """Refuse a formula column or a column it reads that is not a written number, and a formula that reads itself.

    A 'value' giving text, through left, right or concat, goes in a text column, and the columns
    written straight into a text function are text.
    """
    sheet = spec["sheet"]
    for rule in _per_column(spec, written):
        reads = [rule["column"]]
        text_result = False
        if rule.get("value") is not None:
            _, columns, _ = parse_tree(rule["value"])
            if rule["column"] in columns:
                raise ConfigError(f"write_excel was given a formula for {rule['column']!r} on tab {sheet!r} that reads {rule['column']!r} itself.")
            named = {ref["name"] for ref in rule.get("refs") or ()}
            reads.extend(name for name in number_columns(rule["value"]) if name not in named)
            for name in text_columns(rule["value"]):
                if name not in written.columns or written.schema[name] != pl.String:
                    raise ConfigError(
                        f"write_excel was given a formula on tab {sheet!r} reading {name!r} as text, which is "
                        f"{'not written there' if name not in written.columns else f'{written.schema[name]}, not text'}; "
                        f"a formula reads cells. The tab's columns are: {', '.join(written.columns)}"
                    )
            text_result = gives_text(rule["value"])
            target = written.schema.get(rule["column"])
            if text_result and target is not None and target != pl.String:
                raise ConfigError(
                    f"write_excel was given the formula {rule['value']!r} for {rule['column']!r} on tab {sheet!r}: it gives "
                    f"text, and {rule['column']!r} holds {target}."
                )
        if rule.get("row_total") is not None and rule["row_total"].get("port") is None:
            reads.extend(_row_total_columns(rule, written))
        if rule.get("weight") is not None:
            reads.append(rule["weight"])
        for name in reads:
            if name not in written.columns:
                raise ConfigError(
                    f"write_excel was given a formula on tab {sheet!r} over the column {name!r}, which is not written there; "
                    f"a formula reads cells. The tab's columns are: {', '.join(written.columns)}"
                )
            if not written.schema[name].is_numeric() and not ((rule.get("lookup") is not None or text_result) and name == rule["column"]):
                raise ConfigError(
                    f"write_excel was given a formula on tab {sheet!r} over the column {name!r}, which holds "
                    f"{written.schema[name]}, not numbers."
                )


def formula_cells(
    table: Placement,
    spec: Mapping[str, Any],
    tables: Mapping[str, Placement],
    frames: Mapping[str, pl.DataFrame] | None = None,
    template_cells: Mapping[str, tuple[str, float]] | None = None,
) -> list[Formula]:
    """Every formula cell of one table, each checked against the figure the flow gave it.

    `tables` holds every table in the workbook by port, for 'sum_from'; `frames` every port, for
    'terms'; `template_cells` each template cell a ref names, as written and with its saved figure.
    Refuses, naming the rows, a
    formula that would read an empty cell, divide by zero, total nothing, or give another figure.
    """
    cells: list[Formula] = []
    tolerance = spec.get("formula_tolerance")
    tolerance = DEFAULT_TOLERANCE if tolerance is None else tolerance
    taken: dict[tuple[int, int], str] = {}
    for rule in _per_column(spec, table.written):
        picked = _picked_rows(table, rule)
        column = table.written.columns.index(rule["column"]) + table.left
        for index in picked:
            earlier = taken.setdefault((index, column), rule.get("when") or "every row")
            if earlier != (rule.get("when") or "every row"):
                raise DataError(
                    f"write_excel was given two formulas for column {rule['column']!r} on tab {table.sheet!r} on the same "
                    f"row, picked by {earlier!r} and {rule.get('when') or 'every row'!r}; a cell holds one formula",
                    offending=table.frame[index : index + 1],
                    total=table.frame.height,
                )
        if not picked:
            continue
        # Positions in `picked` of cells written blank on purpose, whose figure is empty.
        blanks: list[int] = []
        if rule.get("value") is not None:
            texts, results = _row_formulas(table, rule, picked, tables, template_cells or {})
        elif rule.get("total") is not None:
            texts, results = _totals(table, rule, picked)
        elif rule.get("row_total") is not None:
            texts, results = _row_totals(table, rule, picked, tables)
        elif rule.get("terms") is not None:
            texts, results = _terms(table, rule, picked, tables, frames)
        elif rule.get("average_from") is not None:
            texts, results = _sums_from(table, rule, picked, tables, "average_from")
        elif rule.get("count_from") is not None:
            texts, results = _sums_from(table, rule, picked, tables, "count_from")
        elif rule.get("lookup") is not None:
            texts, results = _lookup(table, rule, picked, tables)
        elif rule.get("count") is not None:
            texts, results = _count(table, rule, picked, tables)
        elif rule.get("sum_of") is not None:
            texts, results = _sum_of(table, rule, picked, tables)
        elif rule.get("across") is not None:
            # Rounds its own cells, so a blank cell's IF stays outside the ROUND.
            picked, texts, results, blanks = _across(table, rule, picked, tables)
            if not picked:
                continue
        else:
            texts, results = _sums_from(table, rule, picked, tables)
        if rule.get("round") is not None and rule.get("across") is None:
            texts = [f"ROUND({text},{rule['round']})" for text in texts]
            results = _spreadsheet_round(results, rule["round"])
        if len(texts) == 0:
            continue
        held = table.written[rule["column"]].gather(picked)
        figures = held if held.dtype == pl.String else held.cast(pl.Float64)
        # An exact result is compared with an exact figure as it is: two exact values of one amount can
        # turn into floats a last place apart. Anything else is compared as floats.
        exact = isinstance(results.dtype, pl.Decimal) and isinstance(held.dtype, pl.Decimal)
        if isinstance(results.dtype, pl.Decimal) and not exact:
            results = results.cast(pl.Float64)
        _refuse_other_figures(table, rule, picked, texts, results, held if exact else figures, tolerance, blanks)
        # A blank cell is saved as the empty text its formula gives. An exact figure is saved as held,
        # and turned into the nearest float only as it is written.
        kept = held if isinstance(held.dtype, pl.Decimal) else figures
        saved = ["" if position in blanks else figure for position, figure in enumerate(kept.to_list())]
        cells.extend(Formula(table.row(index), column, text, figure) for index, text, figure in zip(picked, texts, saved, strict=True))
    return cells


def _picked_rows(table: Placement, rule: Mapping[str, Any]) -> list[int]:
    """The data rows, counted from 0, where the rule writes a formula."""
    if rule.get("when") is None:
        return list(range(table.frame.height))
    return table.frame[rule["when"]].fill_null(False).arg_true().to_list()


def _row_formulas(
    table: Placement, rule: Mapping[str, Any], picked: list[int], tables: Mapping[str, Placement], template_cells: Mapping[str, tuple[str, float]]
) -> tuple[list[str], pl.Series]:
    # Each ref: its address, its figure and the type it is read as. A template cell has no column type, so it is a float.
    refs = {
        ref["name"]: (*template_cells[ref["template_cell"]], pl.Float64)
        if ref.get("template_cell") is not None
        else _referenced_cell(table, ref, tables, rule["column"])
        for ref in rule.get("refs") or ()
    }
    _, used, _ = parse_tree(rule["value"])
    columns = tuple(name for name in used if name not in refs)
    rows = table.written[picked]
    empty = rows.filter(pl.any_horizontal(pl.col(name).is_null() for name in columns)) if columns else rows.head(0)
    if empty.height:
        raise DataError(
            f"write_excel cannot write the formula {rule['value']!r} for column {rule['column']!r} on tab {table.sheet!r} "
            f"where {', '.join(columns)} is empty: a spreadsheet counts an empty cell as 0, the flow as missing. Fill "
            f"them upstream, or pick the rows with 'when'",
            offending=empty,
            total=len(picked),
        )
    _refuse_text_read_differently(table, rule, rows, len(picked))
    # Each ref is the figure in its cell, the same on every row, of the type of the column it is in.
    rows = rows.with_columns(pl.lit(value, dtype=dtype).alias(name) for name, (_, value, dtype) in refs.items())
    # with_columns, not select, so a formula of numbers only still gives one result per row.
    results = rows.with_columns(compile_for(rows, rule["value"], "formulas").alias("__result"))["__result"]
    # An exact result stays exact, so it is compared with an exact figure without rounding either.
    if gives_text(rule["value"]):
        results = results.cast(pl.String)
    elif not isinstance(results.dtype, pl.Decimal):
        results = results.cast(pl.Float64)
    # Turned into a formula once, with a mark where each row number goes.
    template = to_formula(rule["value"], lambda name: refs[name][0] if name in refs else f"{table.letter(name)}#ROW#")
    texts = [template.replace("#ROW#", str(table.row(index))) for index in picked]
    return texts, results


def _refuse_text_read_differently(table: Placement, rule: Mapping[str, Any], rows: pl.DataFrame, total: int) -> None:
    """Refuse rows whose text a spreadsheet reads or counts differently from the flow.

    A spreadsheet reads text such as _x0041_ in a cell as one character. Under len, left or right it
    also counts a character past U+FFFF, such as an emoji, as two, where the flow counts one.
    """
    columns = text_columns(rule["value"])
    if not columns:
        return
    body, _, _ = parse_tree(rule["value"])
    marks = f"{_ESCAPE_LIKE}|{_PAST_FFFF}" if _counts_characters(body) else _ESCAPE_LIKE
    unread = rows.filter(pl.any_horizontal(pl.col(name).str.contains(marks) for name in columns))
    if unread.height:
        raise DataError(
            f"write_excel cannot write the formula {rule['value']!r} for column {rule['column']!r} on tab {table.sheet!r} "
            f"over the text in {', '.join(map(repr, columns))} on these rows: a spreadsheet reads text such as _x0041_ as "
            f"one character, and LEN, LEFT and RIGHT count a character past U+FFFF, such as an emoji, as two, so the "
            f"formula would give another figure than the flow's. Write a plain value there instead",
            offending=unread,
            total=total,
        )


def _referenced_cell(
    table: Placement, ref: Mapping[str, Any], tables: Mapping[str, Placement], column: str
) -> tuple[str, Any, pl.DataType]:
    """The cell a ref stands for, as an absolute address on its tab, the figure in it, and its type.

    A same-column ref is in this table, in `column`, the column the formula is being written in. The
    figure keeps the type of its column: an exact decimal stays exact, a whole number whole. A float
    column is read as Float64.
    """
    if ref.get("same_column"):
        ref = {**ref, "column": column, "port": "(this table)"}
        other: Placement | None = table
    else:
        other = tables.get(ref["port"])
    where = f"the ref {ref['name']!r} on tab {table.sheet!r}"
    if other is None:
        raise ConfigError(f"write_excel was given {where} to port {ref.get('port')!r}, which is not one table in this workbook.")
    missing = [name for name in [*ref["where"], ref["column"]] if name not in other.frame.columns]
    if missing:
        raise ConfigError(f"write_excel was given {where} naming {', '.join(map(repr, missing))}, which port {ref['port']!r} does not carry.")
    if ref["column"] not in other.written.columns or not other.written.schema[ref["column"]].is_numeric():
        raise ConfigError(f"write_excel was given {where} to column {ref['column']!r} of port {ref['port']!r}, which is not a written column of numbers.")
    picked = other.frame.with_row_index("__row").filter(pl.all_horizontal(pl.col(name) == value for name, value in ref["where"].items()))
    if picked.height != 1:
        raise DataError(
            f"write_excel was given {where}, whose 'where' {dict(ref['where'])} picks {picked.height} rows of port {ref['port']!r}; "
            f"it must pick exactly one",
            offending=picked.drop("__row"),
            total=other.frame.height,
        )
    index = picked["__row"][0]
    figure = other.written[ref["column"]][index]
    if figure is None:
        raise DataError(f"write_excel was given {where} to an empty cell, which a spreadsheet counts as 0", offending=picked.drop("__row"), total=1)
    quoted = "'" + other.sheet.replace("'", "''") + "'!"
    dtype = other.written.schema[ref["column"]]
    if not (isinstance(dtype, pl.Decimal) or dtype.is_integer()):
        figure, dtype = float(figure), pl.Float64
    return f"{quoted}${other.letter(ref['column'])}${other.row(index)}", figure, dtype


def _row_total_columns(rule: Mapping[str, Any], written: pl.DataFrame) -> list[str]:
    """The columns a row total adds up: those listed, or every column of the type but the total itself."""
    chosen = rule["row_total"]
    if chosen.get("columns") is not None:
        return list(chosen["columns"])
    from ._workbook_rules import resolve_rules

    return [name for name in resolve_rules(written.schema, [{"type": chosen["type"]}]) if name != rule["column"]]


def _row_totals(table: Placement, rule: Mapping[str, Any], picked: list[int], tables: Mapping[str, Placement]) -> tuple[list[str], pl.Series]:
    """Each row's sum across its columns: =SUM(B9:E9) when they sit side by side, else each listed.

    With 'port' and 'where', the sum is across one row of another table, the same on every row picked.
    """
    setting = rule["row_total"]
    if setting.get("port") is not None:
        return _other_row_total(table, rule, picked, tables)
    columns = _row_total_columns(rule, table.written)
    if not columns:
        raise ConfigError(f"write_excel was given a 'row_total' for {rule['column']!r} on tab {table.sheet!r} that adds up no column.")
    if rule["column"] in columns:
        raise ConfigError(f"write_excel was given a 'row_total' for {rule['column']!r} on tab {table.sheet!r} that adds up {rule['column']!r} itself.")
    positions = sorted(table.written.columns.index(name) for name in columns)
    side_by_side = positions == list(range(positions[0], positions[0] + len(positions)))
    first, last = table.written.columns[positions[0]], table.written.columns[positions[-1]]
    texts = []
    for index in picked:
        row = table.row(index)
        if side_by_side:
            texts.append(f"SUM({table.letter(first)}{row}:{table.letter(last)}{row})")
        else:
            texts.append(f"SUM({','.join(f'{table.letter(name)}{row}' for name in columns)})")
    rows = table.written[picked]
    results = rows.select(pl.sum_horizontal(pl.col(name).cast(pl.Float64) for name in columns).alias("__sum"))["__sum"]
    return texts, results


def _other_row_total(table: Placement, rule: Mapping[str, Any], picked: list[int], tables: Mapping[str, Placement]) -> tuple[list[str], pl.Series]:
    """The sum across one row of another table, picked by 'where': =SUM('Summary'!$B$10:$G$10)."""
    setting = rule["row_total"]
    other = tables.get(setting["port"])
    where = f"the 'row_total' for {rule['column']!r} on tab {table.sheet!r}"
    if other is None:
        raise ConfigError(f"write_excel was given {where} over port {setting['port']!r}, which is not one table in this workbook.")
    columns = _row_total_columns({"row_total": setting, "column": None}, other.written)
    for name in columns:
        _numbers_column(other, name, where)
    found = other.frame.with_row_index("__row").filter(pl.all_horizontal(pl.col(name) == value for name, value in setting["where"].items()))
    if found.height != 1:
        raise DataError(
            f"write_excel was given {where}, whose 'where' {dict(setting['where'])} picks {found.height} rows of port {setting['port']!r}; "
            f"it must pick exactly one",
            offending=found.drop("__row"),
            total=other.frame.height,
        )
    index = found["__row"][0]
    quoted = "'" + other.sheet.replace("'", "''") + "'!"
    row = other.row(index)
    positions = sorted(other.written.columns.index(name) for name in columns)
    if positions == list(range(positions[0], positions[0] + len(positions))):
        first, last = other.written.columns[positions[0]], other.written.columns[positions[-1]]
        text = f"SUM({quoted}${other.letter(first)}${row}:${other.letter(last)}${row})"
    else:
        text = f"SUM({','.join(f'{quoted}${other.letter(name)}${row}' for name in columns)})"
    figure = other.written[index].select(pl.sum_horizontal(pl.col(name).cast(pl.Float64) for name in columns))[0, 0]
    return [text] * len(picked), pl.Series([figure] * len(picked), dtype=pl.Float64)


def _totals(table: Placement, rule: Mapping[str, Any], picked: list[int]) -> tuple[list[str], pl.Series]:
    """Each total row's formula and result: the rows above it, back to the previous total row."""
    letter, weight = table.letter(rule["column"]), rule.get("weight")
    starts = [0, *(index + 1 for index in picked[:-1])]
    nothing = [index for index, start in zip(picked, starts, strict=True) if start > index - 1]
    if nothing:
        raise DataError(
            f"write_excel was given a total for column {rule['column']!r} on tab {table.sheet!r} on a row with no rows "
            f"above it to total, back to the previous row where {rule['when']!r} is true",
            offending=table.frame[nothing[0] : nothing[0] + 1],
            total=table.frame.height,
        )
    sections = pl.DataFrame({"start": starts, "end": [index - 1 for index in picked]}, schema={"start": pl.Int64, "end": pl.Int64})
    values = table.written[rule["column"]].cast(pl.Float64)
    texts, results = [], []
    if weight is None:
        sums = values.cum_sum().fill_null(strategy="forward").fill_null(0.0)
        prefix = pl.concat([pl.Series([0.0]), sums])
        results = (prefix.gather(sections["end"] + 1) - prefix.gather(sections["start"])).to_list()
        # SUBTOTAL(9, ...) is a sum a filtered view takes only the shown rows of.
        function = "SUBTOTAL(9," if rule["total"] == "subtotal" else "SUM("
        texts = [f"{function}{letter}{table.row(start)}:{letter}{table.row(end)})" for start, end in sections.iter_rows()]
    else:
        weights = table.written[weight].cast(pl.Float64)
        weight_letter = table.letter(weight)
        for start, end in sections.iter_rows():
            total_weight = weights[start : end + 1].sum()
            if not total_weight:
                raise DataError(
                    f"write_excel was given a weighted average for column {rule['column']!r} on tab {table.sheet!r} over "
                    f"rows whose weights {weight!r} add up to 0, so it would divide by zero",
                    offending=table.frame[start : end + 1],
                    total=table.frame.height,
                )
            results.append((values[start : end + 1] * weights[start : end + 1]).sum() / total_weight)
            span = f"{letter}{table.row(start)}:{letter}{table.row(end)}"
            weights_span = f"{weight_letter}{table.row(start)}:{weight_letter}{table.row(end)}"
            texts.append(f"SUMPRODUCT({span},{weights_span})/SUM({weights_span})")
    return texts, pl.Series(results, dtype=pl.Float64)


def _matched_columns(kind: str, source: Mapping[str, Any], here: pl.DataFrame, there: pl.DataFrame, sheet: str) -> tuple[list[str], list[str]]:
    """This table's and the other table's key columns of a 'sum_from', 'average_from', 'count_from' or 'across'.

    Refuses a key or a summed column either table does not write, a summed column that is not numbers,
    and keys of different types or of a type a spreadsheet does not match as the flow does. A count
    adds nothing up, so it names no column; an 'across' checks its own. Refuses a 'where' column the
    other table does not write, or whose type does not fit its value. Either list is empty for a rule
    without keys.
    """
    keys = list(source.get("match") or source.get("match_this") or ())
    other_keys = list(source.get("match") or source.get("match_other") or ())
    summed = [source["column"]] if kind in ("sum_from", "average_from") else []
    for frame, side, names in ((here, f"tab {sheet!r}", keys), (there, f"port {source['port']!r}", [*other_keys, *summed])):
        missing = [name for name in names if name not in frame.columns]
        if missing:
            raise ConfigError(f"write_excel was given {kind!r} matching on {', '.join(map(repr, missing))}, which {side} does not write.")
    if summed and not there.schema[summed[0]].is_numeric():
        raise ConfigError(f"write_excel was given {kind!r} adding up {summed[0]!r} of port {source['port']!r}, which is not numbers.")
    for key, other_key in zip(keys, other_keys, strict=True):
        this_type, other_type = here.schema[key], there.schema[other_key]
        if this_type != other_type or not (this_type == pl.String or this_type.is_integer() or this_type == pl.Date):
            raise ConfigError(
                f"write_excel was given {kind!r} matching {key!r} with {other_key!r}, which hold {this_type} here and {other_type} on "
                f"port {source['port']!r}; match on text, whole numbers or dates of one type."
            )
    for column, value in (source.get("where") or {}).items():
        if column not in there.columns:
            raise ConfigError(
                f"write_excel was given {kind!r} 'where' on {column!r}, which port {source['port']!r} does not write; a formula "
                f"reads cells. It writes: {', '.join(there.columns)}"
            )
        held = there.schema[column]
        if isinstance(value, bool):
            fits, wanted = held == pl.Boolean, "a true/false column"
        elif isinstance(value, int):
            fits, wanted = held.is_integer(), "a column of whole numbers"
        else:
            fits, wanted = held == pl.String, "a text column"
        if not fits:
            raise ConfigError(
                f"write_excel was given {kind!r} 'where' {column!r}: {value!r}, which needs {wanted}, and {column!r} holds "
                f"{held} on port {source['port']!r}."
            )
    return keys, other_keys


def validate_matched_columns(spec: Mapping[str, Any], written: pl.DataFrame, others: Mapping[str, pl.DataFrame]) -> None:
    """Refuse a 'sum_from', 'average_from', 'count_from' or 'across' whose keys or 'where' cannot work, from the
    columns alone, so no rows and many rows are refused alike.

    `written` is this table as written; `others` each table port's columns as written. A port not
    there is refused where the formulas are worked out.
    """
    for rule in spec.get("formulas") or ():
        for kind in _MATCHED_CHECKED_EARLY:
            source = rule.get(kind)
            if source is not None and source["port"] in others:
                _matched_columns(kind, source, written, others[source["port"]], spec["sheet"])


def _sums_from(
    table: Placement, rule: Mapping[str, Any], picked: list[int], tables: Mapping[str, Placement], kind: str = "sum_from"
) -> tuple[list[str], pl.Series]:
    """Each row's SUMIFS, AVERAGEIFS or COUNTIFS over another table, and what it gives: matching as a
    spreadsheet does, ignoring capitals in text. An average with no matching row is refused, since a
    spreadsheet shows #DIV/0! there; a count with none is 0."""
    source = rule[kind]
    counting = kind == "count_from"
    other = tables.get(source["port"])
    if other is None:
        raise ConfigError(f"write_excel was given {kind!r} port {source['port']!r} on tab {table.sheet!r}, which is not one table in this workbook.")
    keys, other_keys = _matched_columns(kind, source, table.written, other.written, table.sheet)
    # A sum or an average over a table with no rows is refused: its formula names the range it adds
    # up, and such a table has none. A count of no rows is 0, so it is written as the figure 0 below.
    if other.written.height == 0 and not counting:
        raise DataError(
            f"write_excel was given {kind!r} port {source['port']!r} on tab {table.sheet!r}, which has no rows to add up",
            offending=None,
            total=0,
        )
    rows = table.written[picked].with_row_index("__row")
    _refuse_empty_keys(rows, keys, kind, table.sheet, len(picked))
    if other.written.height == 0:
        # As 'count' writes it: no range to name, and nothing to count.
        return ["0"] * len(picked), pl.Series([0.0] * len(picked), dtype=pl.Float64)
    exactly = {key: _exact_criterion(rows[key]) for key in keys if table.written.schema[key] == pl.String}
    fixed = source.get("where") or {}
    # Only the rows holding every 'where' value count, compared as a spreadsheet compares them.
    pool = other.written.filter(*(_matching(other.written, column, value) for column, value in fixed.items())) if fixed else other.written

    summed = [] if counting else [pl.col(source["column"])]
    renamed = pool.select([*(pl.col(there).alias(here) for here, there in zip(keys, other_keys, strict=True)), *summed])
    if counting:
        aggregate = pl.len().cast(pl.Float64)
    elif kind == "average_from":
        aggregate = pl.col(source["column"]).cast(pl.Float64).mean()
    else:
        aggregate = pl.col(source["column"]).cast(pl.Float64).sum()
    if keys:
        sums = _folded(renamed, keys).group_by(keys).agg(aggregate.alias("__sum"))
        joined = _folded(rows, keys).join(sums, on=keys, how="left").sort("__row")
    else:
        # 'where' alone: one figure, the same on every row picked.
        joined = rows.join(pool.select(aggregate.alias("__sum")), how="cross").sort("__row")
    if kind == "average_from":
        unmatched = joined.filter(pl.col("__sum").is_null())
        if unmatched.height:
            raise DataError(
                f"write_excel was given 'average_from' on tab {table.sheet!r} for rows no row of port {source['port']!r} matches; "
                f"a spreadsheet's AVERAGEIFS shows #DIV/0! there. Pick the rows with 'when'",
                offending=unmatched.drop("__row", "__sum"),
                total=len(picked),
            )
    results = joined["__sum"].fill_null(0.0)
    last = other.row(other.written.height - 1)
    quoted = "'" + other.sheet.replace("'", "''") + "'!"

    def span(name: str) -> str:
        letter = other.letter(name)
        return f"{quoted}${letter}${other.top + 1}:${letter}${last}"

    # SUMIFS and AVERAGEIFS take the range they add up first; COUNTIFS only the criteria.
    added = [] if counting else [span(source["column"])]
    constant = [f"{span(column)},{_fixed_criterion(value)}" for column, value in fixed.items()]
    texts = []
    for index in picked:
        criteria = [
            f"{span(there)},{exactly.get(here, '{}').format(f'{table.letter(here)}{table.row(index)}')}"
            for here, there in zip(keys, other_keys, strict=True)
        ]
        texts.append(f"{_MATCHED_FUNCTIONS[kind]}({','.join([*added, *criteria, *constant])})")
    return texts, results


def _folded(frame: pl.DataFrame, keys: Sequence[str]) -> pl.DataFrame:
    """The frame with its text keys in small letters, so they match ignoring capitals, as a spreadsheet does."""
    return frame.with_columns(pl.col(key).str.to_lowercase() for key in keys if frame.schema[key] == pl.String)


def _refuse_empty_keys(rows: pl.DataFrame, keys: Sequence[str], kind: str, sheet: str, total: int) -> None:
    """Refuse a row whose key is empty: a spreadsheet's criterion matches an empty cell differently from the flow."""
    if not keys:
        return
    unusable = rows.filter(pl.any_horizontal([pl.col(key).is_null() for key in keys]))
    if unusable.height:
        raise DataError(
            f"write_excel cannot match {', '.join(keys)} for {kind!r} on tab {sheet!r}: an empty key, which a "
            f"spreadsheet does not match as the flow does",
            offending=unusable.drop("__row"),
            total=total,
        )


def _fixed_text(value: str) -> str:
    """A 'where' text as a criterion matching only itself: * ? ~ escaped with ~, and "=" in front of a leading < > =."""
    text = value.replace("~", "~~").replace("*", "~*").replace("?", "~?")
    return f"={text}" if text[:1] in ("<", ">", "=") else text


def _fixed_criterion(value: Any) -> str:
    """A 'where' value written into a formula: text in quotes, a whole number as it is, true/false as TRUE or FALSE."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    return '"' + _fixed_text(value).replace('"', '""') + '"'


def _exact_criterion(keys: pl.Series) -> str:
    """How a text key's cell is written as a SUMIFS criterion so it matches only itself, with {} for the cell.

    A spreadsheet reads * and ? as wildcards, ~ as their escape, and a leading < > = as a comparison.
    When a key holds a wildcard or ~, each is escaped with ~; when one starts with < > =, "=" goes in
    front. A key column holding neither is written as the cell alone, as before.
    """
    template = "{}"
    if keys.str.contains(r"[*?~]").any():
        template = f'SUBSTITUTE(SUBSTITUTE(SUBSTITUTE({template},"~","~~"),"*","~*"),"?","~?")'
    if keys.str.contains(r"^[<>=]").any():
        template = f'"="&{template}'
    return template


def _lookup(table: Placement, rule: Mapping[str, Any], picked: list[int], tables: Mapping[str, Placement]) -> tuple[list[str], pl.Series]:
    """Each row's value from the one row of another table whose key equals this row's key, as
    =IFNA(INDEX(column,MATCH(key,keys,0)),default). A key the other table holds twice is refused."""
    source = rule["lookup"]
    other = tables.get(source["port"])
    if other is None:
        raise ConfigError(f"write_excel was given 'lookup' port {source['port']!r} on tab {table.sheet!r}, which is not one table in this workbook.")
    here = source.get("match") or source["match_this"]
    there = source.get("match") or source["match_other"]
    where = f"the 'lookup' for {rule['column']!r} on tab {table.sheet!r}"
    for frame, side, name in ((table.written, f"tab {table.sheet!r}", here), (other.written, f"port {source['port']!r}", there), (other.written, f"port {source['port']!r}", source["column"])):
        if name not in frame.columns:
            raise ConfigError(f"write_excel was given {where} naming {name!r}, which {side} does not write.")
    returned, target = other.written.schema[source["column"]], table.written.schema[rule["column"]]
    if (returned == pl.String) != (target == pl.String):
        raise ConfigError(f"write_excel was given {where} returning {source['column']!r} ({returned}) into {rule['column']!r} ({target}); both must be text, or both numbers.")
    key_type = table.written.schema[here]
    if key_type != other.written.schema[there] or not (key_type == pl.String or key_type.is_integer() or key_type == pl.Date):
        raise ConfigError(f"write_excel was given {where} matching {here!r} with {there!r} of types {key_type} and {other.written.schema[there]}; match on text, whole numbers or dates of one type.")
    keys = other.written.select(pl.col(there).alias("__key"), pl.col(source["column"]).alias("__value"))
    if key_type == pl.String:
        keys = keys.with_columns(pl.col("__key").str.to_lowercase())
    twice = keys.filter(pl.col("__key").is_duplicated() & pl.col("__key").is_not_null())
    if twice.height:
        raise DataError(
            f"write_excel was given {where} into port {source['port']!r}, which holds the key {twice['__key'][0]!r} twice; a lookup "
            f"returns the first, which would hide the second. Make the key unique upstream",
            offending=twice,
            total=other.written.height,
        )
    rows = table.written[picked].select(pl.col(here).alias("__key")).with_row_index("__row")
    if key_type == pl.String:
        unusable = rows.filter(pl.col("__key").is_null() | pl.col("__key").str.contains(_CRITERIA_MARKS))
        rows = rows.with_columns(pl.col("__key").str.to_lowercase())
    else:
        unusable = rows.filter(pl.col("__key").is_null())
    if unusable.height:
        raise DataError(f"write_excel cannot look up an empty key, or one with * ? ~ or a leading < > =, for {where}", offending=unusable, total=len(picked))
    joined = rows.join(keys, on="__key", how="left").sort("__row")
    default = source.get("default_text") if returned == pl.String else source.get("default_number")
    missing = joined.filter(pl.col("__value").is_null())
    if missing.height and default is None:
        raise DataError(
            f"write_excel was given {where} for keys port {source['port']!r} does not hold, with no default; a spreadsheet "
            f"shows #N/A there. Give 'default_number' or 'default_text', or pick the rows with 'when'",
            offending=missing,
            total=len(picked),
        )
    results = joined["__value"].fill_null(default) if default is not None else joined["__value"]
    if returned != pl.String:
        results = results.cast(pl.Float64)
    fallback = '"' + str(default).replace('"', '""') + '"' if isinstance(default, str) else (repr(default) if default is not None else None)
    texts = []
    for index in picked:
        found = f"INDEX({_span(other, source['column'])},MATCH({table.letter(here)}{table.row(index)},{_span(other, there)},0))"
        texts.append(f"IFNA({found},{fallback})" if fallback is not None else found)
    return texts, results


def _count(table: Placement, rule: Mapping[str, Any], picked: list[int], tables: Mapping[str, Placement]) -> tuple[list[str], pl.Series]:
    """How many rows another table has, as =ROWS(...) over its first column, or 0 when it has none."""
    other = tables.get(rule["count"]["port"])
    if other is None:
        raise ConfigError(f"write_excel was given 'count' port {rule['count']['port']!r} on tab {table.sheet!r}, which is not one table in this workbook.")
    text = f"ROWS({_span(other, other.written.columns[0])})" if other.written.height else "0"
    return [text] * len(picked), pl.Series([float(other.written.height)] * len(picked), dtype=pl.Float64)


def _sum_of(table: Placement, rule: Mapping[str, Any], picked: list[int], tables: Mapping[str, Placement]) -> tuple[list[str], pl.Series]:
    """The sum of a whole column of another table, as =SUM(...) over its rows, or 0 when it has none."""
    setting = rule["sum_of"]
    other = tables.get(setting["port"])
    where = f"the 'sum_of' for {rule['column']!r} on tab {table.sheet!r}"
    if other is None:
        raise ConfigError(f"write_excel was given {where} over port {setting['port']!r}, which is not one table in this workbook.")
    if other.letters is not None:
        raise ConfigError(f"write_excel was given {where} over port {setting['port']!r}, which is a fields list, not a table of rows.")
    column = _numbers_column(other, setting.get("column") or rule["column"], where)
    if (other.sheet, other.top, other.left) == (table.sheet, table.top, table.left) and column == rule["column"]:
        raise ConfigError(f"write_excel was given {where} adding up {column!r} of its own table, a sum that would hold itself.")
    text = f"SUM({_span(other, column)})" if other.written.height else "0"
    figure = other.written[column].cast(pl.Float64).sum()
    return [text] * len(picked), pl.Series([figure] * len(picked), dtype=pl.Float64)


def _span(table: Placement, column: str) -> str:
    """A column's rows on its tab, as an absolute range a formula on any tab can use."""
    if table.written.height == 0:
        raise DataError(f"write_excel was told to add up column {column!r} on tab {table.sheet!r}, which has no rows", offending=None, total=0)
    quoted = "'" + table.sheet.replace("'", "''") + "'!"
    letter = table.letter(column)
    return f"{quoted}${letter}${table.row(0)}:${letter}${table.row(table.written.height - 1)}"


def _literal(value: Any, where: str) -> str:
    """A criteria value written into a formula: text in quotes, a number as it is."""
    if isinstance(value, str):
        if _CRITERIA_PATTERN.search(value):
            raise ConfigError(f"write_excel cannot match {value!r} in {where}: a spreadsheet reads * ? ~ or a leading < > = as a pattern or a comparison")
        return '"' + value.replace('"', '""') + '"'
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"write_excel can match text or numbers in {where}, not {value!r}")
    return repr(value).upper() if isinstance(value, float) else str(value)


def _matching(frame: pl.DataFrame, column: str, value: Any) -> pl.Expr:
    """Rows whose `column` equals `value` as a spreadsheet compares them: text ignoring capitals."""
    if isinstance(value, str):
        return pl.col(column).cast(pl.String).str.to_lowercase() == value.lower()
    return pl.col(column) == value


def _numbers_column(table: Placement, column: Any, where: str) -> str:
    if not isinstance(column, str) or column not in table.written.columns or not table.written.schema[column].is_numeric():
        raise ConfigError(
            f"write_excel was told to add up {column!r} of tab {table.sheet!r} in {where}, which is not a written column of "
            f"numbers there; its columns are: {', '.join(table.written.columns)}"
        )
    return column


def _terms(
    table: Placement, rule: Mapping[str, Any], picked: list[int], tables: Mapping[str, Placement], frames: Mapping[str, pl.DataFrame] | None
) -> tuple[list[str], pl.Series]:
    """Each row's signed sum of SUMIFS terms, some times a rate cell, and what it gives."""
    setting = rule["terms"]
    terms = (frames or {})[setting["port"]]
    named = [setting[name] for name in ("match", "tab", "sum", "coef", "rate") if setting.get(name) is not None]
    criteria = list(setting.get("criteria") or ())
    missing = [name for name in [*named, *criteria] if name not in terms.columns]
    if missing:
        raise ConfigError(f"write_excel was given 'terms' port {setting['port']!r} without the columns {', '.join(map(repr, missing))}; it carries: {', '.join(terms.columns)}")
    if setting["match"] not in table.frame.columns:
        raise ConfigError(f"write_excel was given 'terms' matching on {setting['match']!r}, which tab {table.sheet!r} does not carry.")
    negate = setting.get("negate_when")
    if negate is not None and (negate not in table.frame.columns or table.frame.schema[negate] != pl.Boolean):
        raise ConfigError(f"write_excel was given 'negate_when' {negate!r} on tab {table.sheet!r}, which is not a true/false column there.")
    by_tab: dict[str, list[Placement]] = {}
    for placement in tables.values():
        by_tab.setdefault(placement.sheet, []).append(placement)
    rates: dict[Any, tuple[str, float]] = {}
    if setting.get("rates") is not None:
        source = setting["rates"]
        holder = tables.get(source["port"])
        if holder is None or source["name"] not in holder.frame.columns:
            raise ConfigError(f"write_excel was given 'rates' from port {source['port']!r}, which is not one table with a column {source['name']!r}.")
        _numbers_column(holder, source["value"], "'rates'")
        quoted = "'" + holder.sheet.replace("'", "''") + "'!"
        for index, name in enumerate(holder.frame[source["name"]].to_list()):
            rates[name] = (f"{quoted}${holder.letter(source['value'])}${holder.row(index)}", float(holder.written[source["value"]][index] or 0.0))
    grouped = terms.partition_by(setting["match"], as_dict=True, maintain_order=True)
    texts, results = [], []
    for index in picked:
        key = table.frame[setting["match"]][index]
        rows = grouped.get((key,))
        if rows is None:
            raise DataError(
                f"write_excel has no terms in port {setting['port']!r} for {setting['match']!r} {key!r} on tab {table.sheet!r}; "
                f"each row the rule picks needs at least one",
                offending=table.frame[index : index + 1],
                total=len(picked),
            )
        pieces, total = [], 0.0
        for term in rows.iter_rows(named=True):
            where = f"the term for {key!r} on tab {table.sheet!r}"
            homes = by_tab.get(term[setting["tab"]], [])
            if len(homes) != 1:
                raise DataError(
                    f"write_excel was given {where} adding up a table on tab {term[setting['tab']]!r}, which this workbook "
                    f"writes {len(homes)} tables on; name a tab holding exactly one",
                    offending=rows,
                    total=terms.height,
                )
            home = homes[0]
            column = _numbers_column(home, term[setting["sum"]], where)
            used = [(name, term[name]) for name in criteria if term[name] is not None]
            mask = pl.lit(True)
            pairs = []
            for name, value in used:
                if name not in home.written.columns:
                    raise ConfigError(f"write_excel was given {where} matching on {name!r}, which tab {home.sheet!r} does not write.")
                mask = mask & _matching(home.written, name, value)
                pairs.append(f"{_span(home, name)},{_literal(value, where)}")
            figure = home.written.filter(mask)[column].cast(pl.Float64).sum() or 0.0
            text = f"SUMIFS({_span(home, column)},{','.join(pairs)})" if pairs else f"SUM({_span(home, column)})"
            rate = term.get(setting["rate"]) if setting.get("rate") else None
            if rate is not None:
                if rate not in rates:
                    raise ConfigError(f"write_excel was given {where} with rate {rate!r}, which the rates table does not name.")
                address, rate_figure = rates[rate]
                text, figure = f"{text}*{address}", figure * rate_figure
            coef = term[setting["coef"]] if setting.get("coef") else 1
            if coef is None or isinstance(coef, bool) or not isinstance(coef, (int, float)):
                raise ConfigError(f"write_excel was given {where} with coefficient {coef!r}; give a number such as 1 or -1.")
            magnitude = "" if abs(coef) == 1 else f"{abs(coef)!r}*"
            sign = "-" if coef < 0 else ("+" if pieces else "")
            pieces.append(f"{sign}{magnitude}{text}")
            total += coef * figure
        expression = "".join(pieces)
        if negate is not None and table.frame[negate][index]:
            expression, total = f"-({expression})", -total
        texts.append(expression)
        results.append(total)
    return texts, pl.Series(results, dtype=pl.Float64)


def _across(
    table: Placement, rule: Mapping[str, Any], picked: list[int], tables: Mapping[str, Placement]
) -> tuple[list[int], list[str], pl.Series, list[int]]:
    """Each cell's SUMIFS, or weighted average, of another table over its rows whose heading column
    equals this cell's column heading. A row with no source keeps its plain value.

    With 'match', each key is one more criterion: the row's own cell, such as $A5, escaped as
    'sum_from' escapes it. Inside SUMPRODUCT it is compared with =, which reads no pattern.

    Rounds each cell itself, when 'round' says so. With 'zero_weight: blank', a weighted cell whose
    weights add up to 0 is =IF(<weights>=0,"",<weighted average>), and the flow's figure there must be
    empty. Returns the rows kept, their formulas and results, and the positions of the blank cells.
    """
    places = rule.get("round")

    def rounded(text: str) -> str:
        return text if places is None else f"ROUND({text},{places})"

    setting = rule["across"]
    other = tables.get(setting["port"])
    if other is None:
        raise ConfigError(f"write_excel was given 'across' port {setting['port']!r} on tab {table.sheet!r}, which is not one table in this workbook.")
    heading = setting["heading_match"]
    if heading not in other.written.columns or other.written.schema[heading] != pl.String:
        raise ConfigError(f"write_excel was given 'heading_match' {heading!r}, which port {setting['port']!r} does not write as text.")
    if setting.get("sum_from") is not None:
        source = setting["sum_from"]
        if source not in table.frame.columns or table.frame.schema[source] != pl.String:
            raise ConfigError(f"write_excel was given 'sum_from' {source!r} on tab {table.sheet!r}, which is not a text column there.")
        sources = [table.frame[source][index] for index in picked]
    else:
        sources = [setting["sum"]] * len(picked)
    weight = setting.get("weight")
    if weight is not None:
        _numbers_column(other, weight, "'across'")
    keys, other_keys = _matched_columns("across", setting, table.written, other.written, table.sheet)
    header = f"{table.letter(rule['column'])}${table.top}"
    matched = other.written.filter(_matching(other.written, heading, rule["column"]))
    keyed = _keyed_figures(table, other, matched, keys, other_keys, picked, sources, weight) if keys else None
    exactly = {key: _exact_criterion(keyed["rows"][key]) for key in keys if table.written.schema[key] == pl.String} if keyed else {}
    kept, texts, results, blanks = [], [], [], []
    for index, column in zip(picked, sources, strict=True):
        if column is None:
            continue
        _numbers_column(other, column, "'across'")
        # The row's own keys, each one more criterion: its cell, column fixed and row free, like the rest of the grid.
        cells = [(there, f"${table.letter(here)}{table.row(index)}") for here, there in zip(keys, other_keys, strict=True)]
        criteria = "".join(f",{_span(other, there)},{exactly.get(here, '{}').format(cell)}" for here, (there, cell) in zip(keys, cells, strict=True))
        conditions = "".join(f"*({_span(other, there)}={cell})" for there, cell in cells)
        if keyed is not None:
            total, weighted, weight_total = keyed["figures"][len(kept)][column]
        if weight is None:
            texts.append(rounded(f"SUMIFS({_span(other, column)},{_span(other, heading)},{header}{criteria})"))
            results.append(total if keyed is not None else matched[column].cast(pl.Float64).sum() or 0.0)
        else:
            if keyed is None:
                weights = matched[weight].cast(pl.Float64)
                weight_total = weights.sum()
                weighted = (matched[column].cast(pl.Float64) * weights).sum()
            total_weight = f"SUMIFS({_span(other, weight)},{_span(other, heading)},{header}{criteria})"
            average = f"SUMPRODUCT(({_span(other, heading)}={header}){conditions}*{_span(other, column)}*{_span(other, weight)})/{total_weight}"
            if weight_total:
                results.append(weighted / weight_total)
                texts.append(rounded(average))
            elif setting.get("zero_weight") == "blank":
                figure = table.written[rule["column"]][index]
                if figure is not None:
                    raise DataError(
                        f"write_excel was given a weighted 'across' with 'zero_weight: blank' on tab {table.sheet!r}: the weights "
                        f"{weight!r} for column {rule['column']!r} add up to 0, so its cell on row {table.row(index)} is blank, but "
                        f"the flow's figure there is {figure}. Make the figure empty upstream where the weights add up to 0",
                        offending=table.frame[index : index + 1],
                        total=len(picked),
                    )
                blanks.append(len(kept))
                results.append(None)
                texts.append(f'IF({total_weight}=0,"",{rounded(average)})')
            else:
                raise DataError(
                    f"write_excel was given a weighted 'across' on tab {table.sheet!r} for column {rule['column']!r}, whose weights "
                    f"{weight!r} add up to 0, so it would divide by zero. Set 'zero_weight: blank' to leave such a cell blank",
                    offending=table.frame[index : index + 1],
                    total=len(picked),
                )
        kept.append(index)
    figures = pl.Series(results, dtype=pl.Float64)
    return kept, texts, figures if places is None else _spreadsheet_round(figures, places), blanks


def _keyed_figures(
    table: Placement,
    other: Placement,
    matched: pl.DataFrame,
    keys: Sequence[str],
    other_keys: Sequence[str],
    picked: Sequence[int],
    sources: Sequence[str | None],
    weight: str | None,
) -> dict[str, Any]:
    """What each cell of an 'across' with keys gives, worked out by the flow.

    `matched` holds the other table's rows under this column's heading. For each row that gets a
    formula, in order, and each column it may add up: the sum over the rows whose keys equal the
    row's, ignoring capitals in text, the weighted sum and the sum of the weights. A row's empty key
    is refused. Returns those rows as written, under "rows", and the figures, under "figures".
    """
    kept = [index for index, column in zip(picked, sources, strict=True) if column is not None]
    rows = table.written[kept].with_row_index("__row")
    _refuse_empty_keys(rows, keys, "across", table.sheet, len(kept))
    columns = list(dict.fromkeys(column for column in sources if column is not None))
    for column in columns:
        _numbers_column(other, column, "'across'")
    renamed = matched.select(
        *(pl.col(there).alias(here) for here, there in zip(keys, other_keys, strict=True)),
        *(pl.col(column).cast(pl.Float64).alias(f"__value{at}") for at, column in enumerate(columns)),
        *([pl.col(weight).cast(pl.Float64).alias("__weight")] if weight is not None else []),
    )
    sums = [pl.col(f"__value{at}").sum().alias(f"__sum{at}") for at in range(len(columns))]
    if weight is not None:
        sums += [(pl.col(f"__value{at}") * pl.col("__weight")).sum().alias(f"__weighted{at}") for at in range(len(columns))]
        sums.append(pl.col("__weight").sum().alias("__weights"))
    grouped = _folded(renamed, keys).group_by(keys).agg(sums)
    joined = _folded(rows.select("__row", *keys), keys).join(grouped, on=keys, how="left").sort("__row")
    # A row no other row matches adds up nothing: 0, as a spreadsheet's SUMIFS gives.
    figures = joined.select(pl.exclude("__row", *keys).fill_null(0.0)).to_dicts()
    return {
        "rows": rows,
        "figures": [
            {column: (row[f"__sum{at}"], row.get(f"__weighted{at}"), row.get("__weights")) for at, column in enumerate(columns)}
            for row in figures
        ],
    }


def _spreadsheet_round(results: pl.Series, places: int) -> pl.Series:
    """Round as the spreadsheet's ROUND does, with the expression language's round, which follows it."""
    frame = pl.DataFrame({"result": results})
    return frame.select(compile_for(frame, f"round([result], {places})", "formulas"))["result"]


def _refuse_other_figures(
    table: Placement,
    rule: Mapping[str, Any],
    picked: list[int],
    texts: list[str],
    results: pl.Series,
    figures: pl.Series,
    tolerance: float,
    blanks: Sequence[int] = (),
) -> None:
    """Refuse rows where the formula gives another figure than the flow's, or divides by zero.

    `blanks` are the positions of cells written blank on purpose, where an empty result and an empty
    figure agree.
    """
    blank = pl.Series([position in blanks for position in range(len(results))], dtype=pl.Boolean)
    check = pl.DataFrame({"result": results, "figure": figures, "blank": blank})
    if results.dtype == pl.String:
        wrong = check.with_row_index("__i").filter(pl.col("result").ne_missing(pl.col("figure")))
    elif isinstance(results.dtype, pl.Decimal) and isinstance(figures.dtype, pl.Decimal):
        # Exact against exact: the difference is worked out exactly, and only then set against the tolerance.
        wrong = check.with_row_index("__i").filter(
            pl.col("result").is_null()
            | pl.col("figure").is_null()
            | ((pl.col("result") - pl.col("figure")).abs().cast(pl.Float64) > tolerance)
        )
    else:
        wrong = check.with_row_index("__i").filter(
            ~(pl.col("blank") & pl.col("result").is_null() & pl.col("figure").is_null())
            & (
                ~pl.col("result").is_finite().fill_null(False)
                | pl.col("figure").is_null()
                | ((pl.col("result") - pl.col("figure")).abs() > tolerance)
            )
        )
    if wrong.height:
        first = wrong.row(0, named=True)
        index = picked[first["__i"]]
        raise DataError(
            f"write_excel would write ={texts[first['__i']]} in column {rule['column']!r} of tab {table.sheet!r}, row "
            f"{table.row(index)}, and it gives {first['result']} where the flow's figure is {first['figure']}. A "
            f"workbook must show the flow's figure; fix the formula rule, or the figure upstream",
            offending=table.frame[[picked[i] for i in wrong["__i"].to_list()]],
            total=len(picked),
        )
