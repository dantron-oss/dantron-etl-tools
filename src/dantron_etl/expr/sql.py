"""A condition in, the SQL that asks a database the same question out: for reading fewer rows.

Only a small part of the language is taken, the part a database answers the way this library does:

- a column compared with a value written in the condition, such as ``[posted_on] >= date'2026-01-01'``;
- a column compared with a value worked out from the run's date alone, such as
  ``[loaded_at] >= add_days(today(), -120)``. This library works the value out and sends it like a
  date written out, so the database's own clock is never read;
- ``in`` and ``not in`` over a list of values;
- ``is null`` and ``is not null``;
- a true/false column on its own;
- any of these joined with ``and``, ``or`` and ``not``.

Text can be tested for equal or not equal, never for order, because databases put text in an order
of their own. Anything else, such as a function, a sum or two columns compared, is refused, with the
advice to filter after the read.

Every value written in the condition becomes a bound parameter. A column name reaches the SQL text
only in double quotes, and the caller has already checked it is a column of the table.

Numbers are sent so the database compares them as this library does. A float column is compared
with floats, so a whole number is sent as a float. A whole-number column is compared only with whole
numbers: this library would compare it with a decimal as two floats, and the database exactly. An
exact decimal column is compared exactly, so a decimal goes to Postgres exactly as written.

Whether each column's type suits the comparison at all is checked by the caller, with the compiler,
against the table's declared types.

Why: docs/design/sql-target.md
"""

import ast
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any, Final, NamedTuple

import polars as pl

from .compiler import build, single_value
from .errors import error
from .parse import front_door
from .scan import COLUMN_FN, Scanned
from .spelling import MISSING, OPERATOR_SYMBOLS, Spelling
from .today import RUN_STARTED, RUN_STARTED_UTC, TODAY

#: The databases a condition can be written for.
SQL_DIALECTS: Final[tuple[str, ...]] = ("postgres", "sqlite")

_COMPARISONS: Final[dict[type[ast.AST], str]] = {
    ast.Eq: "=",
    ast.NotEq: "<>",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
}

_ORDERINGS: Final[frozenset[type[ast.AST]]] = frozenset({ast.Lt, ast.LtE, ast.Gt, ast.GtE})

_FILTER_AFTER: Final[str] = "Read the rows without it and put a filter step after the read"


class SqlCondition(NamedTuple):
    """A condition as SQL: the clause, with no ``WHERE`` of its own, and the values bound into it in order."""

    sql: str
    parameters: tuple[Any, ...]


def sql_condition(
    text: str, dialect: str, column_types: Mapping[str, pl.DataType] | None = None
) -> SqlCondition:
    """Turn ``text`` into a SQL clause for ``dialect`` and the values to bind into it, or refuse it.

    ``column_types`` gives the type each column is compared as. On SQLite a text column is compared
    byte for byte (``COLLATE BINARY``), as this library compares text, whatever collation the table
    declares. A float column gets its values as floats, and a whole-number column refuses a decimal.
    Without it only the shape is checked. Raises :class:`ExpressionError` for anything outside the
    part of the language a database is given, naming what was found.
    """
    if dialect not in SQL_DIALECTS:
        raise ValueError(f"dialect {dialect!r} is not one of {', '.join(SQL_DIALECTS)}")
    build(text, None)  # every refusal the language makes anywhere, such as [code] = null
    tree, scanned, _ = front_door(text, None)
    builder = _Builder(text, scanned, dialect, dict(column_types or {}))
    sql = builder.condition(tree.body)
    return SqlCondition(sql, tuple(builder.parameters))


class _Builder:
    """Walks a checked tree and writes the clause, collecting each bound value as it goes."""

    __slots__ = ("_column_types", "_dialect", "_scanned", "_spelling", "_text", "parameters")

    def __init__(self, text: str, scanned: Scanned, dialect: str, column_types: dict[str, pl.DataType]) -> None:
        self._text = text
        self._scanned = scanned
        self._spelling = Spelling(text, scanned)
        self._dialect = dialect
        self._column_types = column_types
        self.parameters: list[Any] = []

    # -- what can stand as a condition ------------------------------------

    def condition(self, node: ast.expr) -> str:
        if isinstance(node, ast.BoolOp):
            joiner = " and " if isinstance(node.op, ast.And) else " or "
            return "(" + joiner.join(self.condition(value) for value in node.values) + ")"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return f"(not {self.condition(node.operand)})"
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            return self._compare(node)
        if self._column_name(node) is not None:
            # A true/false column on its own. The caller's type check refuses any other kind of column.
            return self._column(node)
        if isinstance(node, ast.Call):
            self._value(node)  # names the function
        raise self._refuse(
            f"{self._spelling.render(node)} is not a condition a database can be asked. A condition read at the "
            f"database compares a column with a value, as in [posted_on] >= date'2026-01-01'"
        )

    def _compare(self, node: ast.Compare) -> str:
        operation = node.ops[0]
        right = node.comparators[0]
        if isinstance(operation, (ast.Is, ast.IsNot)):
            keyword = "is not null" if isinstance(operation, ast.IsNot) else "is null"
            return f"({self._column(node.left)} {keyword})"
        if isinstance(operation, (ast.In, ast.NotIn)):
            return self._membership(node.left, right, negated=isinstance(operation, ast.NotIn))
        symbol = _COMPARISONS[type(operation)]
        left_is_column = self._column_name(node.left) is not None
        right_is_column = self._column_name(right) is not None
        if left_is_column and right_is_column:
            raise self._refuse(
                f"{self._spelling.render(node)} compares two columns. A condition read at the database compares a "
                f"column with a value written in the condition"
            )
        if not (left_is_column or right_is_column):
            for side in (node.left, right):
                self._value(side)  # names a function or a calculation on either side
            raise self._refuse(
                f"{self._spelling.render(node)} names no column. A condition read at the database compares a "
                f"column with a value written in the condition"
            )
        column, value = (node.left, right) if left_is_column else (right, node.left)
        written = self._value(value)
        if isinstance(written, str) and type(operation) in _ORDERINGS:
            raise self._refuse(
                f"{self._spelling.render(node)} puts text in order. Each database orders text its own way, so "
                f"'{OPERATOR_SYMBOLS[type(operation)]}' on text is not asked of it. Text can be tested with '=', "
                f"'!=', 'in' and 'not in'"
            )
        column_sql, value_sql = self._column(column), self._bind(written, value, column)
        if left_is_column:
            return f"({column_sql} {symbol} {value_sql})"
        return f"({value_sql} {symbol} {column_sql})"

    def _membership(self, left: ast.expr, right: ast.expr, *, negated: bool) -> str:
        column = self._column(left)
        candidates = right.elts if isinstance(right, ast.Tuple) else [right]
        if not candidates:
            # No value to match: 'in' is false and 'not in' true, and both are null on a null, as they
            # are in memory. Why: docs/design/sql-target.md#an-empty-list
            answer = "1 = 1" if negated else "1 = 0"
            return f"(case when {column} is null then null else {answer} end)"
        marks = []
        for candidate in candidates:
            value = self._value(candidate)
            if value is None:
                # 'not in' with a null in the list keeps no row at all in SQL, and every row that does
                # not match in this library. Why: docs/design/sql-target.md#null-in-a-list
                raise self._refuse(
                    "a null inside a list of values cannot be asked of a database: there, 'not in' with a null in "
                    "the list keeps no row at all. Write the null test on its own, as in [code] is null or "
                    "[code] in ('A', 'B')"
                )
            marks.append(self._bind(value, candidate, left))
        keyword = "not in" if negated else "in"
        return f"({column} {keyword} ({', '.join(marks)}))"

    # -- leaves ------------------------------------------------------------

    def _column_name(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == COLUMN_FN:
            return self._spelling.column_name(node)
        return None

    def _column(self, node: ast.expr) -> str:
        name = self._column_name(node)
        if name is None:
            raise self._refuse(
                f"{self._spelling.render(node)} is not a column. A condition read at the database tests a column, "
                f"as in [code] is null"
            )
        quoted = '"' + name.replace('"', '""') + '"'
        if self._dialect == "postgres":
            # psycopg reads every '%' in the statement as the start of a placeholder.
            quoted = quoted.replace("%", "%%")
        if self._dialect == "sqlite" and self._column_types.get(name) == pl.String:
            # A column declared NOCASE would otherwise match 'a' to 'A'. Why: docs/design/sql-target.md#text
            quoted += " COLLATE BINARY"
        return quoted

    def _value(self, node: ast.expr) -> Any:
        value = self._spelling.literal(node)
        clocked = _calls(node, RUN_STARTED) or _calls(node, RUN_STARTED_UTC)
        if value is MISSING and _calls(node, TODAY) and not _calls(node, COLUMN_FN) and not clocked:
            # The run's date is one value for the whole run. A value worked out from it alone, such as
            # add_days(today(), -120), is worked out here, by this library, and sent like a date written out.
            # Why: docs/design/sql-target.md#the-runs-date
            return self._worked_out(node)
        if value is MISSING and isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            raise self._refuse(
                f"{self._spelling.render(node)} uses the function {node.func.id}(). Functions are not asked of a "
                f"database, because each one answers some values differently from this library"
            )
        if value is MISSING and isinstance(node, (ast.BinOp, ast.UnaryOp)):
            raise self._refuse(
                f"{self._spelling.render(node)} is a calculation. Calculations are not asked of a database, because "
                f"each one rounds and overflows its own way"
            )
        if value is MISSING:
            raise self._refuse(
                f"{self._spelling.render(node)} is not a value written in the condition. A condition read at the "
                f"database compares a column with a number, text, a date, true or false, written as it is"
            )
        return value

    def _worked_out(self, node: ast.expr) -> Any:
        """The one value ``node`` gives, worked out from the run's date the way a step works it out."""
        shown = self._spelling.render(node)
        try:
            found = single_value(self._text, self._scanned, node)
        except pl.exceptions.PolarsError as failure:
            raise self._refuse(f"{shown} cannot be worked out: {failure}") from None
        value = found.item()
        if value is None:
            raise self._refuse(f"{shown} gives no value, and a condition read at the database needs one")
        if isinstance(value, float):
            raise self._refuse(
                f"{shown} gives {value!r}, a float. Each database rounds a float its own way, so only a whole "
                f"number, text, a date or true or false worked out from today() is sent"
            )
        return value

    def _bind(self, value: Any, node: ast.expr, column: ast.expr) -> str:
        """A placeholder for ``value``, sent as the kind of number the column is compared with here.

        Why: docs/design/sql-target.md#numbers
        """
        dtype = self._column_types.get(self._column_name(column) or "")
        number = isinstance(value, (int, float)) and not isinstance(value, bool)
        if number and dtype is not None and dtype.is_float():
            value = float(value)
        elif isinstance(value, float) and dtype is not None and dtype.is_integer():
            raise self._refuse(
                f"{self._spelling.render(column)} holds whole numbers and {self._spelling.render(node)} is not "
                f"written as one. This library compares the two as floats and a database compares them exactly, "
                f"so they can keep different rows. Write a whole number, such as [qty] >= 2 for [qty] > 1.5"
            )
        elif isinstance(value, float) and self._dialect == "postgres":
            # An exact decimal column is compared exactly, so the value is sent exactly as written.
            value = self._spelling.written_number(node)
        elif not number and not isinstance(value, (bool, str, date, Decimal)):  # pragma: no cover
            raise self._refuse(f"{self._spelling.render(node)} cannot be sent to a database")
        self.parameters.append(value)
        return "%s" if self._dialect == "postgres" else "?"

    def _refuse(self, problem: str) -> Exception:
        return error(self._text, f"{problem}. {_FILTER_AFTER}")


def _calls(node: ast.expr, name: str) -> bool:
    """Whether ``node`` calls the function ``name`` anywhere inside it."""
    return any(
        isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name) and inner.func.id == name
        for inner in ast.walk(node)
    )
