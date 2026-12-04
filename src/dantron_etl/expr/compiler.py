"""A checked tree in, one polars column expression out.

This is the tree walk: operators, comparisons, ``in``, null tests, column references, literals and
function calls. Every type check is made here, against the schema when the caller has one. Every
refusal names the part of the expression at fault.
"""

import ast
import operator
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, NamedTuple

import polars as pl

from ..column_types import EXACT_DIGITS, exact_dtype
from ..renames import FUNCTION_RENAMES
from . import exact
from .arguments import POSITIONS, Param, Value, ordinal
from .errors import ExpressionTooLarge, Refusal, error
from .families import (
    WILDCARD_FAMILIES,
    Family,
    Typed,
    arithmetic_dtype,
    combined_dtype,
    compatible,
    dtype_of_value,
    family_of_dtype,
    family_of_value,
    holding_phrase,
)
from .functions import ALLOWED_FUNCTIONS, FUNCTIONS, Function
from .once import once
from .parse import front_door, node_refusal
from .scan import COLUMN_FN, LITERAL_FN, Scanned
from .spelling import KEYWORD_LITERALS, MISSING, OPERATOR_SYMBOLS, Spelling, render_value


_BINARY_OPERATORS: Final[dict[type[ast.AST], Callable[[Any, Any], Any]]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}

_COMPARISONS: Final[dict[type[ast.AST], Callable[[Any, Any], Any]]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}

# Bounds that keep polars' own errors from escaping: a whole number must fit Int64, and a place or
# group count must be small. Measured on the value as written, sign included.
_WHOLE_NUMBER_MIN: Final[int] = -(2**63)
_WHOLE_NUMBER_MAX: Final[int] = 2**63 - 1

#: The most parts a compiled expression may have, counted in the engine's own tree. Each operation
#: costs the engine at most about 120 parts per part of the text, so the longest expression the
#: parse limits allow needs about 60,000. An expression past this has grown faster than its text,
#: and the engine could take minutes and gigabytes over it, so it is refused before a row is read.
MAX_COMPILED_PARTS: Final[int] = 100_000


class Division(NamedTuple):
    """One '/' in an expression: its divisor as the author wrote it, and the divisor's column."""

    divisor: str
    expr: pl.Expr


class RowCheck(NamedTuple):
    """One function call's rule for the rows it has no answer for, ready to run on a frame.

    `failing` is true on such a row; `shown` gives the values a refusal quotes back. `problem` and
    `remedy` are the function's wording, filled in by :meth:`refusal` with `written`, the arguments as
    the author wrote them.
    """

    failing: pl.Expr
    shown: pl.Expr
    problem: str
    remedy: str
    written: tuple[str, ...]

    def refusal(self, found: Sequence[Any]) -> tuple[str, str]:
        """What is wrong, quoting back the values found, and what to do."""
        listed = ", ".join(render_value(value) for value in found)

        def fill(match: re.Match[str]) -> str:
            return listed if match[1] == "found" else self.written[int(match[1])]

        return _PLACEHOLDER.sub(fill, self.problem), _PLACEHOLDER.sub(fill, self.remedy)


# {0}, {1} ... and {found} in a function's wording; filled in one pass, so an argument that happens to
# be spelled like a placeholder stays as written.
_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(r"\{(\d+|found)\}")


def build(text: str, columns: Mapping[str, pl.DataType] | Collection[str] | None) -> tuple[pl.Expr, frozenset[str]]:
    """The front door, then the column expression for what survived it."""
    tree, scanned, schema = front_door(text, columns)
    expression = _Compiler(text, scanned, schema).compile(tree.body)
    return expression, frozenset(scanned.columns)


def single_value(text: str, scanned: Scanned, node: ast.expr) -> pl.Series:
    """What one part of ``text`` that reads no column works out to, as a one-row column.

    Worked out exactly as a step would work it out. Raises :class:`ExpressionError` for a part the
    language refuses, or one a function has no answer for, such as a date moved past what the engine
    holds, as a step would stop on it. Lets a polars error through for one the engine cannot work out.
    """
    compiler = _Compiler(text, scanned, {})
    expression = compiler.compile(node)
    for check in compiler.row_checks:
        found = pl.select(check.failing.alias("failing"), check.shown.alias("shown"))
        if found["failing"].any():
            problem, remedy = check.refusal(found["shown"].to_list())
            raise error(text, f"{problem}. {remedy}")
    return pl.select(expression.alias("value")).to_series()


def divisions(text: str, columns: Mapping[str, pl.DataType] | Collection[str] | None) -> tuple[Division, ...]:
    """Every '/' in ``text``, in the order written, each with its divisor's own column expression."""
    tree, scanned, schema = front_door(text, columns)
    compiler = _Compiler(text, scanned, schema)
    compiler.compile(tree.body)
    return tuple(compiler.divisions)


def exact_places(text: str, columns: Mapping[str, pl.DataType]) -> int | None:
    """The places ``text`` gives as an exact value, or None when it gives no exact value.

    An exact decimal gives its places, a whole number 0, and a typed number, or a calculation of
    typed numbers, the places it is written with. A float, text, a date or a null gives None.
    """
    tree, scanned, schema = front_door(text, columns)
    typed = _Compiler(text, scanned, schema)._typed(tree.body)
    if typed.constant is not None:
        return exact.places_of(dtype_of_value(typed.constant))
    if isinstance(typed.dtype, pl.Decimal) or (typed.dtype is not None and typed.dtype.is_integer()):
        return exact.places_of(typed.dtype)
    return None


def compile_exact(text: str, columns: Mapping[str, pl.DataType], places: int) -> tuple[pl.Expr, pl.Expr]:
    """``text`` as an exact decimal with ``places`` places, and where a value has too many whole digits for that.

    For a value that sits beside exact values, such as one branch of a ladder. A typed number is exact
    as written. A float is refused, as everywhere an exact value meets one.
    """
    tree, scanned, schema = front_door(text, columns)
    compiler = _Compiler(text, scanned, schema)
    typed = compiler._typed(tree.body)
    if typed.constant is not None:
        typed = compiler._exact_literal(typed, None)
    elif typed.dtype is not None and typed.dtype.is_float():
        raise error(
            text,
            f"{compiler._describe(typed)}, a float, where it sits beside an exact decimal: an exact value meeting a "
            f"float would give a float without a word. Convert one side first with the cast_columns tool",
        )
    assert typed.dtype is not None
    return exact.at_places(compiler.within_size(typed.expr), typed.dtype, places)


def exact_constant(text: str) -> Decimal | None:
    """The exact value of ``text`` when it is a typed number, as written; None for anything else."""
    tree, scanned, schema = front_door(text, None)
    return _Compiler(text, scanned, schema)._typed(tree.body).constant


def row_checks(text: str, columns: Mapping[str, pl.DataType] | Collection[str] | None) -> tuple[RowCheck, ...]:
    """Every function call in ``text`` that has rows with no answer, in the order written."""
    tree, scanned, schema = front_door(text, columns)
    compiler = _Compiler(text, scanned, schema)
    compiler.compile(tree.body)
    return tuple(compiler.row_checks)


class _Compiler:
    """Translates a checked tree into a polars expression. Every refusal about the language is made here.

    Recursive, which is safe only because the depth limit has already bounded the tree; only ever built
    on a tree `front_door` has returned.
    """

    __slots__ = ("_schema", "_spelling", "_text", "divisions", "row_checks")

    def __init__(
        self,
        text: str,
        scanned: Scanned,
        schema: dict[str, pl.DataType] | None,
    ) -> None:
        self._text = text
        self._spelling = Spelling(text, scanned)
        self._schema = schema
        #: Every '/' compiled, in the order written, so a tool can stop on a divisor of zero.
        self.divisions: list[Division] = []
        #: Every function call with rows it has no answer for, so a tool can stop on such a row.
        self.row_checks: list[RowCheck] = []

    def compile(self, node: ast.expr) -> Any:
        """What one node builds to, with its type discarded once it has been checked."""
        return self.within_size(self._typed(node).expr)

    def within_size(self, expression: pl.Expr) -> pl.Expr:
        """``expression`` as it is, or a refusal when it has more parts than the engine should be handed.

        Counted by walking it, and the walk stops at the limit, so even a vast one is counted quickly.
        Counted only when the column types are known. Without them a value cannot be worked out once,
        so the tree is larger than the one a step runs, and it is never run: a step compiles on its
        frame's types, and is counted then.
        Why: docs/design/expressions.md#each-value-worked-out-once
        """
        if self._schema is None:
            return expression
        counted, waiting = 0, [expression]
        while waiting:
            counted += 1
            if counted > MAX_COMPILED_PARTS:
                raise error(
                    self._text,
                    f"the expression works out to more than {MAX_COMPILED_PARTS:,} parts for the engine, too many to "
                    f"work out safely. Split it across formula steps: work out part of it into a column of its "
                    f"own in one step, and read that column in the next",
                    ExpressionTooLarge,
                )
            waiting.extend(waiting.pop().meta.pop())
        return expression

    def _typed(self, node: ast.expr) -> Typed:
        """The expression for one node and the family it belongs to, dispatching on its type."""
        if isinstance(node, ast.BoolOp):
            return self._bool_op(node)
        if isinstance(node, ast.UnaryOp):
            return self._unary_op(node)
        if isinstance(node, ast.BinOp):
            return self._binary_op(node)
        if isinstance(node, ast.Compare):
            return self._compare(node)
        if isinstance(node, ast.Call):
            return self._call(node)
        if isinstance(node, ast.Name):
            return self._name(node)
        if isinstance(node, ast.Constant):
            return self._constant(node)
        if isinstance(node, ast.Tuple):
            raise error(
                self._text,
                "a list of values in parentheses is only meaningful on the right of 'in', as in [code] in ('A', 'B')",
            )
        raise node_refusal(self._text, node)

    # -- shapes ------------------------------------------------------------

    def _bool_op(self, node: ast.BoolOp) -> Typed:
        """`and` / `or`, left to polars so its three-valued logic applies.

        Each operand must be true/false; on numbers polars would do bitwise arithmetic, so `[qty] and [flag]`
        is refused and the author writes `[qty] > 0`.
        """
        spelling = OPERATOR_SYMBOLS[type(node.op)]
        operands: list[Typed] = []
        for value in node.values:
            part = self._typed(value)
            self._require(part, Family.BOOLEAN, f"'{spelling}' needs a truth value on both sides")
            operands.append(part)
        combine = operator.and_ if isinstance(node.op, ast.And) else operator.or_
        result = operands[0].expr.cast(pl.Boolean)
        for operand in operands[1:]:
            result = combine(result, operand.expr.cast(pl.Boolean))
        return Typed(result, Family.BOOLEAN, node, "gives a truth value")

    def _unary_op(self, node: ast.UnaryOp) -> Typed:
        if isinstance(node.op, ast.Not):
            operand = self._typed(node.operand)
            self._require(operand, Family.BOOLEAN, "'not' needs a truth value")
            return Typed(~operand.expr.cast(pl.Boolean), Family.BOOLEAN, node, "gives a truth value")

        # A signed number is one literal, so the most negative Int64 is spellable.
        folded = self._spelling.literal(node)
        if isinstance(folded, (int, float)) and not isinstance(folded, bool):
            self._check_whole_number(folded)
            return self._typed_value(folded, node)._replace(constant=self._spelling.written_number(node))

        operand = _signed(self._typed(node.operand))
        self._require(operand, Family.NUMBER, "a minus sign needs a number")
        # A null of no type at all has no negation in this engine, which raises rather than
        # answering. So the null is handed back as it stands. There is nothing in it to negate, and
        # the answer is the same null either way.
        negative = operand.expr if operand.dtype == pl.Null else -operand.expr
        if operand.family is Family.NULL:
            # A minus sign in front of a null has nothing to negate, so the answer is still null.
            # It stays in the family that meets anything, the way the null it was written from
            # does, and every check below reads it as the null it is.
            return Typed(negative, Family.NULL, node, operand.holds, operand.dtype)
        # The type comes along, because a minus sign does not change it: the negative of a whole
        # number is a whole number, and the negative of a decimal is a decimal.
        constant = None if operand.constant is None else operand.constant.copy_negate()
        return Typed(negative, Family.NUMBER, node, "gives a number", operand.dtype, constant)

    def _binary_op(self, node: ast.BinOp) -> Typed:
        operation = type(node.op)
        if operation not in _BINARY_OPERATORS:  # pragma: no cover - the whitelist refused the rest
            raise node_refusal(self._text, node.op)
        symbol = OPERATOR_SYMBOLS[operation]
        left = self._typed(node.left)
        right = self._typed(node.right)
        for operand in (left, right):
            self._require_arithmetic(operand, symbol)
        left, right = _signed(left), _signed(right)
        exact_pair = self._exact_operands([left, right])
        if exact_pair is not None and operation in (ast.Add, ast.Sub):
            first, second = exact_pair
            answer = exact.add(first.expr, first.dtype, second.expr, second.dtype, subtract=operation is ast.Sub)
            return self._exact_answer(answer, node, exact_pair)
        if exact_pair is not None and operation is ast.Mult:
            first, second = exact_pair
            self._refuse_too_many_places(first, second)
            return self._exact_answer(exact.multiply(first.expr, first.dtype, second.expr, second.dtype), node, exact_pair)
        if operation is ast.Div:
            self._record_division(node.right, right)
        if exact_pair is not None and operation is ast.Div:
            return self._exact_quotient(node, exact_pair)
        built = _BINARY_OPERATORS[operation](left.expr, right.expr)
        dtype = arithmetic_dtype(operation, left.dtype, right.dtype)
        # A calculation made only of typed numbers is worked out exactly too, for use beside an exact column.
        constant = None
        if left.constant is not None and right.constant is not None:
            constant = exact.constant(symbol, left.constant, right.constant)
        return Typed(built, Family.NUMBER, node, "gives a number", dtype, constant)

    def _compare(self, node: ast.Compare) -> Typed:
        if len(node.ops) != 1:
            raise error(
                self._text,
                "a chained comparison like 1 < [qty] < 3 is not part of this language: write the two comparisons "
                "joined with 'and', as in 1 < [qty] and [qty] < 3",
            )
        operation = node.ops[0]
        right_node = node.comparators[0]

        if isinstance(operation, (ast.Is, ast.IsNot)):
            return self._null_test(node, right_node, negated=isinstance(operation, ast.IsNot))
        if isinstance(operation, (ast.In, ast.NotIn)):
            return self._membership(node, right_node, negated=isinstance(operation, ast.NotIn))

        if type(operation) not in _COMPARISONS:  # pragma: no cover - the whitelist refused the rest
            raise node_refusal(self._text, operation)
        for side in (node.left, right_node):
            if isinstance(side, ast.Name) and side.id == "null":
                negated = isinstance(operation, ast.NotEq)
                raise error(
                    self._text,
                    f"comparing with null with '{OPERATOR_SYMBOLS[type(operation)]}' is never true: it gives null on "
                    f"every row, so a filter keeps nothing. To find a missing value write "
                    f"'is {'not ' if negated else ''}null', as in [code] is {'not ' if negated else ''}null",
                )
        left = self._typed(node.left)
        right = self._typed(right_node)
        if not compatible(left.family, right.family):
            raise error(
                self._text,
                f"a comparison needs both sides in the same type family, but {self._describe(left)} and "
                f"{self._describe(right)}",
            )
        if isinstance(left.dtype, pl.Datetime) and isinstance(right.dtype, pl.Datetime):
            # Two timestamps only: a date beside one is the next check's business, as it always was.
            self._refuse_two_clocks(f"'{OPERATOR_SYMBOLS[type(operation)]}'", [left, right], called=False)
        self._refuse_timestamp_against_date(left, right, operation)
        exact_pair = self._exact_operands([left, right])
        if exact_pair is not None:
            first, second = exact_pair
            built = exact.compare(_COMPARISONS[type(operation)], (first.expr, first.dtype), (second.expr, second.dtype))
            return Typed(built, Family.BOOLEAN, node, "gives a truth value")
        built = _COMPARISONS[type(operation)](left.expr, right.expr)
        return Typed(built, Family.BOOLEAN, node, "gives a truth value")

    def _refuse_timestamp_against_date(self, left: Typed, right: Typed, operation: ast.cmpop | None) -> None:
        """Refuse a timestamp compared with a date where reading the date as midnight gives a wrong answer.

        Right for `>=` and `<`; wrong for `=`, `in`, `<=` (misses the day itself), `>` and `!=`.
        `operation` is None for `in`.
        """
        if isinstance(left.dtype, pl.Datetime) and right.dtype == pl.Date:
            timestamp, calendar_date, safe = left, right, (ast.GtE, ast.Lt)
        elif isinstance(right.dtype, pl.Datetime) and left.dtype == pl.Date:
            timestamp, calendar_date, safe = right, left, (ast.LtE, ast.Gt)
        else:
            return
        if operation is not None and isinstance(operation, safe):
            return
        raise error(
            self._text,
            f"{self._describe(timestamp)}, a timestamp, and {self._describe(calendar_date)}: a date compared with "
            f"a timestamp is read as midnight at its start, so a time later that day is not equal to it and "
            f"falls outside '<='. Cast the timestamp to Date first with the cast_columns tool, or write the "
            f"range as [ts] >= date'2025-01-01' and [ts] < date'2025-02-01'",
        )

    def _null_test(self, node: ast.Compare, right_node: ast.expr, *, negated: bool) -> Typed:
        """`is null` / `is not null`: the only tests never null themselves, so the way to find a missing value."""
        if not (isinstance(right_node, ast.Name) and right_node.id == "null"):
            raise error(
                self._text,
                "'is' may only be written as 'is null' or 'is not null': to compare values, use '=' or '!='",
            )
        left = self._typed(node.left)
        built = left.expr.is_not_null() if negated else left.expr.is_null()
        return Typed(built, Family.BOOLEAN, node, "gives a truth value")

    def _membership(self, node: ast.Compare, right_node: ast.expr, *, negated: bool) -> Typed:
        """`in` / `not in` over a bracketed list of literals.

        Only literals: a column on the right would be a hidden row-by-row join. A list mixing families is
        refused; a list mixing whole numbers and decimals is widened here, since polars types it from its
        first value.
        """
        candidates = right_node.elts if isinstance(right_node, ast.Tuple) else [right_node]
        values: list[Any] = []
        parts: list[Typed] = []
        for candidate in candidates:
            value = self._spelling.literal(candidate)
            if value is MISSING:
                raise error(
                    self._text,
                    "'in' needs a list of fixed values in parentheses, as in [code] in ('A', 'B')",
                )
            if isinstance(value, int) and not isinstance(value, bool):
                self._check_whole_number(value)
            values.append(value)
            parts.append(self._typed_value(value, candidate)._replace(constant=self._spelling.written_number(candidate)))

        listed = self._one_family(parts, "a list of values to match needs every value in the same type family")
        left = self._typed(node.left)
        if not compatible(left.family, listed):
            raise error(
                self._text,
                f"a membership test needs the listed values in the same type family as what they are matched "
                f"against, but {self._describe(left)} and the list is {listed.value}",
            )
        for part in parts:
            self._refuse_timestamp_against_date(left, part, None)
        if not values:
            # Built by hand: polars drops the null test from `~is_in([])` inside a filter, so a null
            # row would pass 'not in ()' there and fail it everywhere else.
            # Why: docs/design/expressions.md#an-empty-list
            answer = pl.lit(negated, dtype=pl.Boolean)
            built = pl.when(left.expr.is_null()).then(pl.lit(None, dtype=pl.Boolean)).otherwise(answer)
            return Typed(built, Family.BOOLEAN, node, "gives a truth value")
        if self._schema is not None and isinstance(left.dtype, pl.Decimal):
            numbers = [part.constant for part in parts]
            for part in parts:
                if part.constant is not None:
                    self._exact_literal(part, left)  # refuses a number no exact decimal holds
            built = exact.member((left.expr, left.dtype), numbers)
            return Typed(~built if negated else built, Family.BOOLEAN, node, "gives a truth value")
        if listed is Family.NUMBER and any(isinstance(value, float) for value in values):
            values = [value if value is None else float(value) for value in values]
        built = left.expr.is_in(list(values))
        if negated:
            built = ~built
        return Typed(built, Family.BOOLEAN, node, "gives a truth value")

    # -- leaves ------------------------------------------------------------

    def _name(self, node: ast.Name) -> Typed:
        if node.id in KEYWORD_LITERALS:
            return self._typed_value(KEYWORD_LITERALS[node.id], node)
        if node.id.lower() in KEYWORD_LITERALS:
            raise error(self._text, f"{node.id!r} is written {node.id.lower()!r} here, in lower case")
        raise error(
            self._text,
            f"{node.id!r} is not something this language knows: write a column as [{node.id}], text as 'value', or "
            f"one of true, false and null",
        )

    def _constant(self, node: ast.Constant) -> Typed:
        value = node.value
        if value is None or isinstance(value, bool):
            raise error(
                self._text,
                f"the Python literal {value!r} is not part of this language: write true, false or null in lower case",
            )
        if isinstance(value, int):
            self._check_whole_number(value)
        if isinstance(value, (int, float)):
            return self._typed_value(value, node)._replace(constant=self._spelling.written_number(node))
        raise error(
            self._text,
            f"{value!r} is not a literal this language supports (it is a {type(value).__name__}): the literals are "
            f"whole numbers, decimals, single-quoted text, true, false, null and date'2026-01-01'",
        )

    def _column(self, node: ast.Call) -> Typed:
        name = self._spelling.column_name(node)
        if self._schema is None:
            return Typed(pl.col(name), Family.UNKNOWN, node, "holds an unknown type")
        dtype = self._schema[name]
        family = family_of_dtype(dtype)
        # A Categorical or Enum column is cast to String here, at the leaf, so every operation on it
        # meets a plain string. Why: docs/design/expressions.md#types-and-widths
        expression = pl.col(name)
        if family is Family.TEXT and dtype is not None and dtype != pl.String:
            expression = expression.cast(pl.String)
        return Typed(expression, family, node, f"holds {dtype}", dtype)

    def _typed_value(self, value: Any, node: ast.expr) -> Typed:
        """One literal, whose family is knowable from the text with or without a schema."""
        return Typed(
            pl.lit(value),
            family_of_value(value),
            node,
            holding_phrase(value),
            dtype_of_value(value),
        )

    # -- calls -------------------------------------------------------------

    def _call(self, node: ast.Call) -> Typed:
        if not isinstance(node.func, ast.Name):  # pragma: no cover - the whitelist refuses any other callee
            raise node_refusal(self._text, node.func)
        name = node.func.id

        if name == COLUMN_FN:
            return self._column(node)
        if name == LITERAL_FN:
            return self._typed_value(self._spelling.interned(node), node)
        function = FUNCTIONS.get(name)
        if function is None:
            available = ", ".join(sorted(ALLOWED_FUNCTIONS))
            renamed = FUNCTION_RENAMES.get(name)
            was = f"; it was renamed to {renamed!r}" if renamed is not None else ""
            raise error(self._text, f"{name!r} is not a function this language has{was}: the functions are {available}")

        arguments = node.args
        if function.repeats:
            head = len(function.params) - function.repeats
            if len(arguments) < len(function.params) or (len(arguments) - head) % function.repeats:
                group = "pairs of arguments" if function.repeats == 2 else f"groups of {function.repeats} arguments"
                counts = ", ".join(str(head + function.repeats * times) for times in (1, 2, 3))
                raise error(
                    self._text,
                    f"{name}() takes {head} argument{'s' if head != 1 else ''} and then one or more {group}, so "
                    f"{counts} ... in all, but was given {len(arguments)}",
                )
        elif function.variadic:
            if len(arguments) < 2:
                raise error(
                    self._text,
                    f"{name}() takes at least 2 arguments, but was given {len(arguments)}",
                )
        elif function.optional and not len(function.params) - function.optional <= len(arguments) <= len(
            function.params
        ):
            fewest, most = len(function.params) - function.optional, len(function.params)
            between = f"{fewest} or {most}" if most == fewest + 1 else f"{fewest} to {most}"
            raise error(self._text, f"{name}() takes {between} arguments, but was given {len(arguments)}")
        elif not function.optional and len(arguments) != len(function.params):
            arity = len(function.params)
            raise error(
                self._text,
                f"{name}() takes exactly {arity} argument{'s' if arity != 1 else ''}, but was given {len(arguments)}",
            )
        try:
            return self._apply(function, node)
        except Refusal as refusal:
            raise error(self._text, refusal.problem) from None

    def _apply(self, function: Function, node: ast.Call) -> Typed:
        """One whitelisted function: every argument read and checked, then the column built.

        A function with a fixed number of arguments reads them in order, and checks each one before
        reading the next, so the first argument at fault is the one reported. A variadic function
        compiles every argument first and then checks them, in order.
        """
        name = function.name
        if function.variadic:
            (param,) = function.params
            params: list[Param] = [param] * len(node.args)
            arguments = [self._typed(argument) for argument in node.args]
            if param.family is not None:
                for argument in arguments:
                    self._require(argument, param.family, f"{name}() {param.requirement}")
        else:
            params = list(function.params[: len(node.args)])
            if function.repeats:
                head = len(function.params) - function.repeats
                group = function.params[head:]
                params = [*function.params[:head], *(group * ((len(node.args) - head) // function.repeats))]
            arguments = [
                self._argument(name, param, argument, position)
                for position, (param, argument) in enumerate(zip(params, node.args, strict=True))
            ]

        if function.check_written is not None:
            literals = [self._spelling.literal(argument) for argument in node.args]
            function.check_written(*(None if literal is MISSING else literal for literal in literals))

        operands = [argument for argument in arguments if isinstance(argument, Typed)]
        if function.result == "common":
            family = self._one_family(operands, f"{name}() {params[0].requirement}")
        else:
            family = function.result
        exact_operands = self._exact_operands(operands) if function.on_exact is not None else None
        if function.on_exact is not None and exact_operands is not None:
            if function.divides_by is not None:
                divisor = function.divides_by
                self._record_division(node.args[divisor], exact_operands[divisor], f"{name}()")
            met = iter(exact_operands)
            given = [(lambda part: (part.expr, part.dtype))(next(met)) if isinstance(argument, Typed) else argument for argument in arguments]
            answer = function.on_exact(*given)
            return self._exact_answer(answer, node, exact_operands)
        if function.meets is not None:
            arguments = self._meet(function, arguments)
            operands = [argument for argument in arguments if isinstance(argument, Typed)]
        if function.divides_by is not None:
            divisor = function.divides_by
            self._record_division(node.args[divisor], arguments[divisor], f"{name}()")
        typed = {}
        if function.typed:
            common = function.result_dtype == "common"
            typed["dtype"] = combined_dtype([operand.dtype for operand in operands]) if common else operands[0].dtype
        given = [self._built(param, argument) for param, argument in zip(params, arguments)]
        built = self._built_once(function, params, given, typed)
        if function.no_answer is not None:
            self._record_row_check(function, node, given, typed.get("dtype"))

        if function.result_dtype == "common":
            dtype = combined_dtype([operand.dtype for operand in operands])
        elif function.result_dtype == "subject":
            dtype = operands[0].dtype
        elif function.result_dtype is None or isinstance(function.result_dtype, pl.DataType):
            dtype = function.result_dtype
        else:
            written = [argument for argument in arguments if not isinstance(argument, Typed)]
            dtype = function.result_dtype(operands[0].dtype, *written)
        holds = f"gives {family.value}" if family not in WILDCARD_FAMILIES else "holds an unknown type"
        return Typed(built, family, node, holds, dtype)

    def _built_once(self, function: Function, params: Sequence[Param], given: list[Any], typed: dict[str, Any]) -> pl.Expr:
        """The function's column, with no large value copied into it twice (see `once`)."""
        positions = [index for index, param in enumerate(params) if isinstance(param, Value)]

        def build(*values: tuple[pl.Expr, Any]) -> dict[str, pl.Expr]:
            arguments = list(given)
            for position, (value, _) in zip(positions, values):
                arguments[position] = value
            return {"value": function.to_polars(*arguments, **typed)}

        return once(build, [(given[position], None) for position in positions], schema=self._schema)["value"]

    def _meet(self, function: Function, arguments: list[Any]) -> list[Any]:
        """Check how a function's value arguments meet each other, as its `meets` says; see Function."""
        operands = [argument for argument in arguments if isinstance(argument, Typed)]
        if function.meets == "arithmetic":
            return [_widened(argument) if isinstance(argument, Typed) else argument for argument in arguments]
        self._refuse_two_clocks(function.name, operands)
        if function.meets == "compared":
            self._refuse_timestamp_against_date(operands[0], operands[1], None)
        return arguments

    def _refuse_two_clocks(self, name: str, operands: Sequence[Typed], *, called: bool = True) -> None:
        """Refuse timestamps in different time zones, or one in a zone beside a date: no one order fits both.

        A timestamp with no zone beside one with a zone is refused too: which instant the plain one means
        is not written anywhere. ``called`` says whether ``name`` is a function or an operator.
        """

        def zone(typed: Typed) -> str | None:
            return typed.dtype.time_zone if isinstance(typed.dtype, pl.Datetime) else None

        clocked = [operand for operand in operands if operand.family is Family.DATE and operand.dtype is not None]
        for other in clocked[1:]:
            if zone(other) != zone(clocked[0]):
                raise error(
                    self._text,
                    f"{self._describe(clocked[0])} and {self._describe(other)}, but {name}{'()' if called else ''} "
                    f"compares timestamps only on one clock. Give them the same time zone first: with_zone([t], 'UTC') "
                    f"says which zone a timestamp with no zone was written in, and local_time([t], 'UTC') moves one "
                    f"with a zone onto that zone's clock",
                )

    def _argument(self, name: str, param: Param, node: ast.expr, position: int) -> Any:
        """One argument of a fixed-arity function: a checked operand, or a value read from the file."""
        if isinstance(param, Value):
            typed = self._typed(node)
            if param.family is not None:
                self._require(typed, param.family, f"{name}() {param.requirement}")
            if param.whole is not None:
                self._require_whole(typed, f"{name}() {param.whole}")
            if param.no_time_zone and isinstance(typed.dtype, pl.Datetime) and typed.dtype.time_zone is not None:
                raise error(
                    self._text,
                    f"{self._describe(typed)}, a timestamp in time zone {typed.dtype.time_zone!r}, but {name}() works "
                    f"on dates, and which day such a timestamp falls on depends on the zone. Cast it to Date "
                    f"first with the cast_columns tool and its in_zone setting, so the day is the one you choose",
                )
            return typed
        return param.read(name, self._spelling.literal(node), ordinal(position))

    def _built(self, param: Param, argument: Any) -> Any:
        """What a function's builder is given for one argument; text is cast to a plain String.

        Needed when no schema was given, so a compact text column cannot reach a string function uncast.
        """
        if not isinstance(param, Value):
            return argument
        if param.family is Family.TEXT:
            return argument.expr.cast(pl.String)
        return argument.expr

    # -- type requirements -------------------------------------------------

    def _require(self, typed: Typed, family: Family, requirement: str) -> None:
        """Refuse an operand outside the family an operation needs: which operand, what it holds, what was needed."""
        if typed.family in WILDCARD_FAMILIES or typed.family is family:
            return
        raise error(self._text, f"{self._describe(typed)}, but {requirement}")

    def _require_whole(self, typed: Typed, requirement: str) -> None:
        """Refuse a count of months that cannot be shown to be whole.

        Half a month is not a distance; a 1.5 usually means a forgotten division. Refused: a decimal column or
        literal, a decimal from arithmetic, abs(), round() or coalesce(), any division, and a count of unknown
        type. A null gives a null date. Nothing is refused without a schema.
        """
        if typed.family in WILDCARD_FAMILIES or self._schema is None:
            return
        if typed.dtype is None:
            raise error(
                self._text,
                f"{self._describe(typed)}, and nothing here can work out whether that is whole, but {requirement}",
            )
        if typed.dtype.is_integer() or typed.dtype == pl.Null:
            return
        raise error(self._text, f"{self._describe(typed)}, but {requirement}")

    def _require_arithmetic(self, typed: Typed, symbol: str) -> None:
        """Arithmetic needs numbers. `+` on text is refused: polars would join '100' and '20' into '10020'."""
        if typed.family in WILDCARD_FAMILIES or typed.family is Family.NUMBER:
            return
        hint = (
            ", and to join two pieces of text use concat() rather than an arithmetic operator"
            if typed.family is Family.TEXT
            else ""
        )
        raise error(
            self._text,
            f"{self._describe(typed)}, but arithmetic with '{symbol}' needs numbers on both sides{hint}",
        )

    def _one_family(self, parts: Sequence[Typed], requirement: str) -> Family:
        """The one family a list of operands agrees on, refusing the first that disagrees.

        polars would turn a number into text to sit beside text, without a word.
        """
        settled: Typed | None = None
        for part in parts:
            if part.family in WILDCARD_FAMILIES:
                continue
            if settled is None:
                settled = part
            elif part.family is not settled.family:
                raise error(
                    self._text,
                    f"{requirement}, but {self._describe(settled)} and {self._describe(part)}",
                )
        if settled is not None:
            return settled.family
        return Family.NULL if all(part.family is Family.NULL for part in parts) else Family.UNKNOWN

    def _describe(self, typed: Typed) -> str:
        """One operand named the way its author wrote it, with what it holds."""
        return f"{self._spelling.render(typed.node)} {typed.holds}"

    # -- exact decimals ----------------------------------------------------

    def _exact_operands(self, operands: Sequence[Typed]) -> list[Typed] | None:
        """The operands as exact arithmetic meets them, or None when none of them is exact.

        Only with a schema. A whole number and a null meet an exact value as they are; a typed number
        becomes an exact literal with the places it was written with.
        """
        if self._schema is None or not any(isinstance(operand.dtype, pl.Decimal) for operand in operands):
            return None
        exact_column = next(operand for operand in operands if isinstance(operand.dtype, pl.Decimal))
        met: list[Typed] = []
        for operand in operands:
            dtype = operand.dtype
            if isinstance(dtype, pl.Decimal) or (dtype is not None and (dtype.is_integer() or dtype == pl.Null)):
                met.append(operand)
            elif operand.constant is not None:
                met.append(self._exact_literal(operand, exact_column))
            elif dtype is not None and dtype.is_float():
                rendered = self._spelling.render(operand.node)
                described = self._describe(operand) if operand.holds.startswith("holds") else f"{rendered} gives {dtype}"
                raise error(
                    self._text,
                    f"{self._describe(exact_column)}, an exact decimal, and {described}, a float: "
                    f"an exact value meeting a float would give a float without a word, and the figure would no "
                    f"longer be exact. Convert one side first with the cast_columns tool, {rendered} to Decimal "
                    f"or {self._spelling.render(exact_column.node)} to Float64",
                )
            else:
                return None
        return met

    def _exact_literal(self, operand: Typed, beside: Typed | None) -> Typed:
        """A typed number beside an exact value, as an exact literal; refused if an exact decimal cannot hold it."""
        value = operand.constant
        assert value is not None
        if not exact.holds(value):
            where = "" if beside is None else f" beside {self._spelling.render(beside.node)}, an exact decimal"
            raise error(
                self._text,
                f"{self._spelling.render(operand.node)} is a number{where}, and an exact decimal holds "
                f"{EXACT_DIGITS} digits in all, counting its places, so it cannot hold that number as written; "
                f"round it to fewer places, or convert the column to Float64 with the cast_columns tool",
            )
        literal = exact.literal(value)
        return operand._replace(expr=literal, dtype=exact_dtype(exact.places_of(dtype_of_value(value))))

    def _refuse_too_many_places(self, first: Typed, second: Typed) -> None:
        """Refuse a product whose places pass 38: no row of it could be held, so it is refused before any is read."""
        places = exact.places_of(first.dtype) + exact.places_of(second.dtype)  # type: ignore[arg-type]
        if places > EXACT_DIGITS:
            raise error(
                self._text,
                f"{self._describe(first)} and {self._describe(second)}, and their product would have {places} "
                f"places, more than the {EXACT_DIGITS} digits an exact decimal holds; round one side first, such "
                f"as round({self._spelling.render(first.node)}, 2), so the product needs fewer places",
            )

    def _exact_quotient(self, node: ast.BinOp, operands: Sequence[Typed]) -> Typed:
        """An exact division, with the checks that stop the step on a side too wide for the places it gives."""
        dividend, divisor = operands
        quotient = exact.divide((dividend.expr, dividend.dtype), (divisor.expr, divisor.dtype))
        places = quotient.answer.places
        for side, too_wide in ((dividend, quotient.dividend_too_wide), (divisor, quotient.divisor_too_wide)):
            problem = (
                f"divides exactly in {{0}}, which gives {places} places after the point, so each side may have "
                f"at most {EXACT_DIGITS - places} whole digits: {{1}} holds {{found}}"
            )
            written = (self._spelling.render(node), self._spelling.render(side.node))
            remedy = (
                f"A division gives {exact.DIVISION_PLACES} places, or more if either side has more, and an exact "
                f"decimal holds {EXACT_DIGITS} digits in all. Convert the columns to Float64 with the cast_columns "
                f"tool for figures that large"
            )
            self.row_checks.append(RowCheck(too_wide, side.expr, problem, remedy, written))
        return self._exact_answer(quotient.answer, node, operands)

    def _exact_answer(self, answer: exact.Exact, node: ast.expr, operands: Sequence[Typed]) -> Typed:
        """An exact answer as a compiled part, with the check that stops the step where it is too large to hold."""
        shown = next((operand for operand in operands if operand.constant is None), operands[0])
        problem = (
            f"works out {{0}} as an exact decimal with {answer.places} places, and on some rows the answer needs "
            f"more than {EXACT_DIGITS} digits: {{1}} holds {{found}} there"
        )
        written = (self._spelling.render(node), self._spelling.render(shown.node))
        self.row_checks.append(RowCheck(answer.too_large, shown.expr, problem, exact.TOO_LARGE_REMEDY, written))
        dtype = answer.dtype if answer.dtype is not None else exact_dtype(answer.places)
        return Typed(answer.expr, Family.NUMBER, node, "gives a number", dtype)

    # -- helpers -----------------------------------------------------------

    def _record_division(self, node: ast.expr, divisor: Typed, operation: str = "'/'") -> None:
        """Note a divisor for the tool to check row by row, or refuse one written as zero."""
        written = self._spelling.literal(node)
        if isinstance(written, (int, float)) and not isinstance(written, bool) and written == 0:
            raise error(
                self._text, f"{operation} divides by {self._spelling.render(node)}, which is zero, so it has no answer"
            )
        self.divisions.append(Division(self._spelling.render(node), divisor.expr))

    def _record_row_check(
        self, function: Function, node: ast.Call, given: list[Any], dtype: pl.DataType | None
    ) -> None:
        """Note the rows a function call has no answer for, with its arguments spelled as written."""
        rule = function.no_answer
        assert rule is not None
        if rule.written is not None:
            self._refuse_written_out_of_range(function.name, node.args[rule.shows], rule.shows, rule.written)
        written = tuple(self._spelling.render(argument) for argument in node.args)
        when = rule.when(*given, dtype=dtype) if function.typed else rule.when(*given)
        shown = given[rule.shows] if rule.shown is None else rule.shown(*given)
        self.row_checks.append(RowCheck(when, shown, rule.problem, rule.remedy, written))

    def _refuse_written_out_of_range(self, name: str, node: ast.expr, position: int, bounds: tuple[int, int]) -> None:
        """Refuse a number written in the file that no row could have an answer for."""
        value = self._spelling.literal(node)
        low, high = bounds
        if isinstance(value, int) and not isinstance(value, bool) and not low <= value <= high:
            raise error(
                self._text,
                f"{name}() was given {value} as its {POSITIONS[position]} argument, further than the engine can "
                f"move any date from the year 1 to 9999; write a number from {low:,} to {high:,}",
            )

    def _check_whole_number(self, value: int | float) -> None:
        """Refuse a whole number no column could hold, measured on the value as written."""
        if isinstance(value, int) and not _WHOLE_NUMBER_MIN <= value <= _WHOLE_NUMBER_MAX:
            raise error(
                self._text,
                f"the whole number {value} is outside the range this language holds, which is {_WHOLE_NUMBER_MIN} to "
                f"{_WHOLE_NUMBER_MAX}",
            )


def _widened(typed: Typed) -> Typed:
    """An operand as arithmetic meets it: unsigned widened as by :func:`_signed`, a typeless null as Int64."""
    if typed.dtype == pl.Null:
        return typed._replace(expr=typed.expr.cast(pl.Int64), dtype=pl.Int64())
    return _signed(typed)


def _signed(typed: Typed) -> Typed:
    """An unsigned whole number cast to a signed 64-bit one before arithmetic, so it cannot wrap.

    len() and some columns hold unsigned numbers, and 3 - 5 on those wraps to 4,294,967,294 instead
    of -2. Any other value is handed back as it is.
    """
    if typed.dtype is None or not typed.dtype.is_unsigned_integer():
        return typed
    return typed._replace(expr=typed.expr.cast(pl.Int64), dtype=pl.Int64())
