"""write_excel: formulas in the cells, so a reader sees where a figure comes from.

The flow still works out every figure. A formula rule names a column whose cells get a spreadsheet
formula instead of a plain value; the library writes the formula, works out what it gives on the
rows written, and refuses the workbook when that differs from the figure the flow gave the cell.
The figure is also saved in the cell, so a program reading the file before a spreadsheet opens it
sees it.

Three kinds of rule:
- `value`: a formula over the same row, written in the expression language: `round([gross] * [rate], 2)`
  becomes `=ROUND(B5*C5,2)`.
- `total`: on rows where `when` is true, `sum` or `weighted_average` (with `weight`) of the rows
  above, back to the previous such row: `=SUM(D2:D9)`.
- `sum_from`: the sum of a column of another table in the workbook, over its rows whose `match`
  columns match this row's: `=SUMIFS('Sales log'!$D$2:$D$40,'Sales log'!$A$2:$A$40,A5)`.

Why: docs/design/tools.md#write_excel
"""

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError, ExpressionError, compile_for, parse_tree

#: The language's functions a formula may use, and the spreadsheet's name for each.
_FUNCTIONS: Final[Mapping[str, str]] = {"round": "ROUND", "abs": "ABS", "least": "MIN", "greatest": "MAX"}
_OPERATORS: Final[Mapping[type[ast.AST], tuple[str, int]]] = {
    ast.Add: ("+", 1), ast.Sub: ("-", 1), ast.Mult: ("*", 2), ast.Div: ("/", 2),
}
_TOTALS: Final[tuple[str, ...]] = ("sum", "weighted_average")
#: Within this of the flow's figure a formula's result counts as the same, unless 'formula_tolerance' says otherwise.
DEFAULT_TOLERANCE: Final[float] = 0.000001
#: Text a spreadsheet's SUMIFS reads as a pattern or a comparison rather than as itself.
_CRITERIA_MARKS: Final[str] = r"^[<>=]|[*?~]"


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
                    "column": ConfigField(type="string", description="The column whose cells get the formula.", required=True, non_empty=True),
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
                        "'match' columns match this row's.",
                        fields={
                            "port": ConfigField(type="string", description="The port of the other table.", required=True, non_empty=True),
                            "column": ConfigField(type="string", description="Its column to add up.", required=True, non_empty=True),
                            "match": ConfigField(
                                type="array",
                                description="The columns to match, named the same on both tables.",
                                required=True,
                                non_empty=True,
                                items=ConfigField(type="string", description="One column to match.", non_empty=True),
                            ),
                        },
                    ),
                    "round": ConfigField(
                        type="integer",
                        description="With 'total' or 'sum_from': round the result to this many decimal places.",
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

    def letter(self, column: str) -> str:
        from openpyxl.utils import get_column_letter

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
    figure: float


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
        where = f"'formulas' rule {index + 1} (column {rule['column']!r}) on tab {sheet!r}"
        kinds = [name for name in ("value", "total", "sum_from") if rule.get(name) is not None]
        if len(kinds) != 1:
            raise ConfigError(
                f"write_excel was given {where} with {', '.join(map(repr, kinds)) if kinds else 'none'} of 'value', "
                f"'total' and 'sum_from'; give exactly one."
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
        if kind == "value":
            try:
                to_formula(rule["value"], lambda name: "A1")
            except ConfigError as error:
                raise ConfigError(f"write_excel cannot write {where} as a formula: {error}") from None
        if kind == "sum_from" and rule["sum_from"]["port"] not in table_ports:
            raise ConfigError(
                f"write_excel was given 'sum_from' port {rule['sum_from']['port']!r} in {where}, which is not a table "
                f"this step writes; the tables are from ports: {', '.join(table_ports)}"
            )


def formula_when_columns(spec: Mapping[str, Any]) -> list[str]:
    """The true/false columns the formula rules read. None of them is written."""
    return [rule["when"] for rule in spec.get("formulas") or () if rule.get("when") is not None]


# ---------------------------------------------------------------------------
# Turning an expression into a formula
# ---------------------------------------------------------------------------


def to_formula(text: str, cell_of: Any) -> str:
    """The spreadsheet formula, without '=', for an expression over one row. `cell_of(column)` gives a cell.

    Only what a spreadsheet works out the same way is allowed: numbers, columns, + - * /, a minus
    sign, and round, abs, least and greatest. Anything else is refused, naming it.
    """
    try:
        body, columns, _ = parse_tree(text)
    except ExpressionError as error:
        raise ConfigError(str(error)) from None
    return _emit(body, columns, cell_of, 0)


def _emit(node: ast.AST, columns: tuple[str, ...], cell_of: Any, outer: int) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return repr(node.value).upper() if isinstance(node.value, float) else str(node.value)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        name = node.func.id
        if name == "col":
            return cell_of(columns[node.args[0].value])  # type: ignore[attr-defined]
        if name in _FUNCTIONS:
            if name == "round" and not (len(node.args) == 2 and isinstance(node.args[1], ast.Constant)):
                raise ConfigError("round needs a whole number of places written out, such as round([amount], 2)")
            arguments = ",".join(_emit(argument, columns, cell_of, 0) for argument in node.args)
            return f"{_FUNCTIONS[name]}({arguments})"
        raise ConfigError(f"a formula cannot use {name}(); it may use {', '.join(_FUNCTIONS)}, + - * / and columns")
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        symbol, level = _OPERATORS[type(node.op)]
        left = _emit(node.left, columns, cell_of, level)
        # The right side of - and / needs brackets at its own level: a-(b-c) is not a-b-c.
        right = _emit(node.right, columns, cell_of, level + (symbol in "-/"))
        text = f"{left}{symbol}{right}"
        return f"({text})" if level < outer else text
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return f"-{_emit(node.operand, columns, cell_of, 3)}"
    raise ConfigError(
        "a formula may use numbers, columns, + - * /, a minus sign, and "
        f"{', '.join(_FUNCTIONS)}; comparisons, text, dates and other functions have no spreadsheet twin here"
    )


# ---------------------------------------------------------------------------
# The cells of each rule, checked against the flow's figures
# ---------------------------------------------------------------------------


def validate_formula_columns(spec: Mapping[str, Any], written: pl.DataFrame) -> None:
    """Refuse a formula column or a column it reads that is not a written number, and a formula that reads itself."""
    sheet = spec["sheet"]
    for rule in spec.get("formulas") or ():
        reads = [rule["column"]]
        if rule.get("value") is not None:
            _, columns, _ = parse_tree(rule["value"])
            if rule["column"] in columns:
                raise ConfigError(f"write_excel was given a formula for {rule['column']!r} on tab {sheet!r} that reads {rule['column']!r} itself.")
            reads.extend(columns)
        if rule.get("weight") is not None:
            reads.append(rule["weight"])
        for name in reads:
            if name not in written.columns:
                raise ConfigError(
                    f"write_excel was given a formula on tab {sheet!r} over the column {name!r}, which is not written there; "
                    f"a formula reads cells. The tab's columns are: {', '.join(written.columns)}"
                )
            if not written.schema[name].is_numeric():
                raise ConfigError(
                    f"write_excel was given a formula on tab {sheet!r} over the column {name!r}, which holds "
                    f"{written.schema[name]}, not numbers."
                )


def formula_cells(table: Placement, spec: Mapping[str, Any], tables: Mapping[str, Placement]) -> list[Formula]:
    """Every formula cell of one table, each checked against the figure the flow gave it.

    `tables` holds every table in the workbook by port, for 'sum_from'. Refuses, naming the rows, a
    formula that would read an empty cell, divide by zero, total nothing, or give another figure.
    """
    cells: list[Formula] = []
    tolerance = spec.get("formula_tolerance")
    tolerance = DEFAULT_TOLERANCE if tolerance is None else tolerance
    taken: dict[tuple[int, int], str] = {}
    for rule in spec.get("formulas") or ():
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
        if rule.get("value") is not None:
            texts, results = _row_formulas(table, rule, picked)
        elif rule.get("total") is not None:
            texts, results = _totals(table, rule, picked)
        else:
            texts, results = _sums_from(table, rule, picked, tables)
        if rule.get("round") is not None:
            texts = [f"ROUND({text},{rule['round']})" for text in texts]
            results = _spreadsheet_round(results, rule["round"])
        figures = table.written[rule["column"]].cast(pl.Float64).gather(picked)
        _refuse_other_figures(table, rule, picked, texts, results, figures, tolerance)
        cells.extend(Formula(table.row(index), column, text, figure) for index, text, figure in zip(picked, texts, figures.to_list(), strict=True))
    return cells


def _picked_rows(table: Placement, rule: Mapping[str, Any]) -> list[int]:
    """The data rows, counted from 0, where the rule writes a formula."""
    if rule.get("when") is None:
        return list(range(table.frame.height))
    return table.frame[rule["when"]].fill_null(False).arg_true().to_list()


def _row_formulas(table: Placement, rule: Mapping[str, Any], picked: list[int]) -> tuple[list[str], pl.Series]:
    _, columns, _ = parse_tree(rule["value"])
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
    # with_columns, not select, so a formula of numbers only still gives one result per row.
    results = rows.with_columns(compile_for(rows, rule["value"], "formulas").cast(pl.Float64).alias("__result"))["__result"]
    # Turned into a formula once, with a mark where each row number goes.
    template = to_formula(rule["value"], lambda name: f"{table.letter(name)}#ROW#")
    texts = [template.replace("#ROW#", str(table.row(index))) for index in picked]
    return texts, results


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
        texts = [f"SUM({letter}{table.row(start)}:{letter}{table.row(end)})" for start, end in sections.iter_rows()]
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


def _sums_from(table: Placement, rule: Mapping[str, Any], picked: list[int], tables: Mapping[str, Placement]) -> tuple[list[str], pl.Series]:
    """Each row's SUMIFS over another table, and what it gives: matching as a spreadsheet does,
    ignoring capitals in text."""
    source = rule["sum_from"]
    other = tables.get(source["port"])
    if other is None:
        raise ConfigError(f"write_excel was given 'sum_from' port {source['port']!r} on tab {table.sheet!r}, which is not one table in this workbook.")
    keys = list(source["match"])
    for frame, side in ((table.written, f"tab {table.sheet!r}"), (other.written, f"port {source['port']!r}")):
        missing = [name for name in [*keys, *([source["column"]] if frame is other.written else [])] if name not in frame.columns]
        if missing:
            raise ConfigError(f"write_excel was given 'sum_from' matching on {', '.join(map(repr, missing))}, which {side} does not write.")
    if not other.written.schema[source["column"]].is_numeric():
        raise ConfigError(f"write_excel was given 'sum_from' adding up {source['column']!r} of port {source['port']!r}, which is not numbers.")
    for key in keys:
        here, there = table.written.schema[key], other.written.schema[key]
        if here != there or not (here == pl.String or here.is_integer() or here == pl.Date):
            raise ConfigError(
                f"write_excel was given 'sum_from' matching {key!r}, which holds {here} here and {there} on port "
                f"{source['port']!r}; match on text, whole numbers or dates of one type."
            )
    if other.written.height == 0:
        raise DataError(
            f"write_excel was given 'sum_from' port {source['port']!r} on tab {table.sheet!r}, which has no rows to add up",
            offending=None,
            total=0,
        )
    rows = table.written[picked].with_row_index("__row")
    unusable = rows.filter(
        pl.any_horizontal(
            [pl.col(key).is_null() for key in keys]
            + [pl.col(key).str.contains(_CRITERIA_MARKS) for key in keys if table.written.schema[key] == pl.String]
        )
    )
    if unusable.height:
        raise DataError(
            f"write_excel cannot match {', '.join(keys)} for 'sum_from' on tab {table.sheet!r}: an empty key, or one with "
            f"* ? ~ or a leading < > =, which a spreadsheet reads as a pattern or a comparison",
            offending=unusable.drop("__row"),
            total=len(picked),
        )

    def folded(frame: pl.DataFrame) -> pl.DataFrame:
        return frame.with_columns(pl.col(key).str.to_lowercase() for key in keys if frame.schema[key] == pl.String)

    sums = folded(other.written).group_by(keys).agg(pl.col(source["column"]).cast(pl.Float64).sum().alias("__sum"))
    joined = folded(rows).join(sums, on=keys, how="left").sort("__row")
    results = joined["__sum"].fill_null(0.0)
    last = other.row(other.written.height - 1)
    quoted = "'" + other.sheet.replace("'", "''") + "'!"

    def span(name: str) -> str:
        letter = other.letter(name)
        return f"{quoted}${letter}${other.top + 1}:${letter}${last}"

    texts = []
    for index in picked:
        criteria = ",".join(f"{span(key)},{table.letter(key)}{table.row(index)}" for key in keys)
        texts.append(f"SUMIFS({span(source['column'])},{criteria})")
    return texts, results


def _spreadsheet_round(results: pl.Series, places: int) -> pl.Series:
    """Round as the spreadsheet's ROUND does, with the expression language's round, which follows it."""
    frame = pl.DataFrame({"result": results})
    return frame.select(compile_for(frame, f"round([result], {places})", "formulas"))["result"]


def _refuse_other_figures(
    table: Placement, rule: Mapping[str, Any], picked: list[int], texts: list[str], results: pl.Series, figures: pl.Series, tolerance: float
) -> None:
    """Refuse rows where the formula gives another figure than the flow's, or divides by zero."""
    check = pl.DataFrame({"result": results, "figure": figures})
    wrong = check.with_row_index("__i").filter(
        ~pl.col("result").is_finite().fill_null(False)
        | pl.col("figure").is_null()
        | ((pl.col("result") - pl.col("figure")).abs() > tolerance)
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
