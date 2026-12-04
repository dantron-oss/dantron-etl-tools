"""The expression language: text a person writes, such as `[amount] > 0`, in; a polars expression out.

The text is scanned, parsed with `ast`, checked against a whitelist of tree nodes and functions, and
only then compiled. Nothing in it is ever executed. Mistakes are refused here, in the author's words.

The modules, each depending only on those below it: `sql` (a condition as SQL, for a read that
keeps fewer rows), `compiler` (tree to expression), `functions`
(every function, defined once), `today` (the run's clock: the date `today()` gives and the moment `run_started()` and `run_started_utc()` give), `arguments` (checking a function's arguments), `spelling` (quoting
the author's text back), `parse` (text to checked tree; the limits and node whitelist), `scan`
(rewriting the author's syntax first), `families` (what a value holds), `formatting` (format_number's
writer), `quoting` (spelling a value as text of the language), `once` (working out a value once,
however often a builder reads it), `errors` (`ExpressionError`, and `ExpressionTooLarge` for one
too large for the engine).

Why: docs/design/expressions.md
"""

from collections.abc import Collection, Mapping
from typing import Any

import polars as pl

from decimal import Decimal

from .compiler import MAX_COMPILED_PARTS, Division, RowCheck, build
from .compiler import compile_exact as _compile_exact
from .compiler import exact_constant as _exact_constant
from .compiler import exact_places as _exact_places
from .compiler import divisions as _divisions
from .compiler import row_checks as _row_checks
from .errors import ExpressionError, ExpressionTooLarge
from .functions import ALLOWED_FUNCTIONS
from .parse import ALLOWED_NODES, MAX_DEPTH, MAX_NODES, MAX_TEXT_LENGTH, front_door
from .quoting import escape_text, quote_text
from .scan import ROW_REACH, RowReference, read_row_reference, scan
from .sql import SQL_DIALECTS, SqlCondition, sql_condition
from .today import (
    calls_run_started,
    calls_run_started_utc,
    calls_today,
    check_moment,
    moment_now,
    no_offset_refusal,
    run_date,
    run_moment,
    the_run_date,
    the_run_moment,
    utc_instant,
    wall_time,
)

__all__ = [
    "ALLOWED_FUNCTIONS",
    "ALLOWED_NODES",
    "MAX_COMPILED_PARTS",
    "MAX_DEPTH",
    "MAX_NODES",
    "MAX_TEXT_LENGTH",
    "Division",
    "ExpressionError",
    "ExpressionTooLarge",
    "parse_tree",
    "ROW_REACH",
    "RowCheck",
    "RowReference",
    "SQL_DIALECTS",
    "SqlCondition",
    "calls_run_started",
    "calls_run_started_utc",
    "calls_today",
    "check_moment",
    "compile_exact",
    "compile_expr",
    "divisions",
    "escape_text",
    "exact_constant",
    "exact_places",
    "moment_now",
    "no_offset_refusal",
    "quote_text",
    "references",
    "row_checks",
    "row_references",
    "run_date",
    "run_moment",
    "sql_condition",
    "the_run_date",
    "the_run_moment",
    "utc_instant",
    "wall_time",
]


def compile_expr(text: str, columns: Mapping[str, pl.DataType] | Collection[str] | None = None) -> pl.Expr:
    """Compile author-written `text` into a polars expression.

    `columns` decides how much is checked before a row is read: a schema (name to dtype) checks that each
    column exists and that each operation suits it; a collection of names checks existence only; None
    checks neither, for a caller with no frame. An empty schema is a schema with no columns.

    Without column types, the size is not checked either: an expression too large for the engine is
    refused (as :class:`ExpressionTooLarge`) only when it is compiled on a schema. So compile on a
    schema before running an expression.

    With a schema, a Categorical or Enum column is cast to String where it is read, so the result is a
    plain String column and will not pair with the uncast column as a join key.
    """
    expression, _ = build(text, columns)
    return expression


def divisions(text: str, columns: Mapping[str, pl.DataType] | Collection[str] | None = None) -> tuple[Division, ...]:
    """Every '/' in `text`, in order: the divisor as written, and its column.

    Tools use this to stop on a row whose divisor is zero (`refuse_rows_without_an_answer`). The text is checked
    exactly as `compile_expr` checks it.
    """
    return _divisions(text, columns)


def row_checks(text: str, columns: Mapping[str, pl.DataType] | Collection[str] | None = None) -> tuple[RowCheck, ...]:
    """Every function call in `text` with rows it has no answer for, such as text parse_date() cannot read.

    Tools use this to stop on such a row (`refuse_rows_without_an_answer`). The text is checked
    exactly as `compile_expr` checks it.
    """
    return _row_checks(text, columns)


def exact_places(text: str, columns: Mapping[str, pl.DataType]) -> int | None:
    """The places `text` gives as an exact value against these columns, or None when it gives none.

    An exact decimal column gives its places, a whole number 0, a typed number the places written.
    """
    return _exact_places(text, columns)


def compile_exact(text: str, columns: Mapping[str, pl.DataType], places: int) -> tuple[pl.Expr, pl.Expr]:
    """`text` compiled as an exact decimal with `places` places, beside other exact values.

    Gives the expression and a true/false expression, true on a row whose value has too many whole
    digits to be written with those places. A float is refused.
    """
    return _compile_exact(text, columns, places)


def exact_constant(text: str) -> Decimal | None:
    """The exact value of a typed number, as written: `1.10` is 1.10 with its 2 places, `-0.5` is -0.5.

    None when `text` is anything else. The text is checked exactly as `compile_expr` checks it.
    """
    return _exact_constant(text)


def references(text: str) -> frozenset[str]:
    """The column names `text` reads, for a caller checking them before a run.

    Runs the same checks as `compile_expr` and raises on anything invalid, so a check and a compile can
    never disagree.
    """
    _, names = build(text, None)
    return names


def parse_tree(text: str) -> tuple[Any, tuple[str, ...], tuple[Any, ...]]:
    """The checked tree of `text`, with the column names and literal values its `col(i)` and `lit(i)` point to.

    For a caller that turns an expression into something else, such as a spreadsheet formula. The
    same checks as `compile_expr` run first, so a tree handed back is one the language accepts.
    """
    build(text, None)
    tree, scanned, _ = front_door(text, None)
    return tree.body, scanned.columns, scanned.literals


def row_references(text: str) -> tuple[RowReference, ...]:
    """Every distinct ``[Row-N:column]`` and ``[Row+N:column]`` in `text`, in the order first written.

    Only the multi_row_formula tool reads these. Every other tool reads the brackets as a column of
    that whole name, which the frame does not have, and refuses it. A reach of 0 rows or past
    ``ROW_REACH`` is refused here.
    """
    found = (read_row_reference(text, name) for name in scan(text).columns)
    return tuple(reference for reference in found if reference is not None)
