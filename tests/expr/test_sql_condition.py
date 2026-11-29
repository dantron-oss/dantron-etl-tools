"""Tests for a condition turned into SQL, for a read that keeps fewer rows at the database.

Three rules are pinned here. Every value written in the condition is a bound parameter, never SQL
text. Only the part of the language a database answers the way this library does is taken, and
everything else is refused by name with the advice to filter after the read. And each refusal holds
on both sides of a comparison: the value written on the left is the mirror case of the value
written on the right.

Whether the database then keeps the same rows as this library is measured against real engines in
tests/tools/test_read_table_condition.py.
"""

from datetime import date
from decimal import Decimal

import polars as pl
import pytest

from dantron_etl.expr import SQL_DIALECTS, ExpressionError, sql_condition


class TestTheClause:
    @pytest.mark.parametrize(
        ("text", "postgres", "sqlite"),
        [
            ("[n] >= 1", '("n" >= %s)', '("n" >= ?)'),
            ("1 <= [n]", '(%s <= "n")', '(? <= "n")'),
            ("[n] != 1", '("n" <> %s)', '("n" <> ?)'),
            ("[n] is null", '("n" is null)', '("n" is null)'),
            ("[n] is not null", '("n" is not null)', '("n" is not null)'),
            ("[n] in (1, 2)", '("n" in (%s, %s))', '("n" in (?, ?))'),
            ("[n] not in (1)", '("n" not in (%s))', '("n" not in (?))'),
            ("[n] in ()", '(case when "n" is null then null else 1 = 0 end)', '(case when "n" is null then null else 1 = 0 end)'),
            ("[n] not in ()", '(case when "n" is null then null else 1 = 1 end)', '(case when "n" is null then null else 1 = 1 end)'),
            ("[flag]", '"flag"', '"flag"'),
            ("not [flag]", '(not "flag")', '(not "flag")'),
            (
                "[n] > 1 and ([n] < 5 or [n] is null)",
                '(("n" > %s) and (("n" < %s) or ("n" is null)))',
                '(("n" > ?) and (("n" < ?) or ("n" is null)))',
            ),
        ],
    )
    def test_each_shape_becomes_its_clause_in_both_dialects(self, text: str, postgres: str, sqlite: str) -> None:
        assert sql_condition(text, "postgres").sql == postgres
        assert sql_condition(text, "sqlite").sql == sqlite

    def test_or_inside_and_keeps_its_brackets(self) -> None:
        """A clause that lost the brackets round an 'or' would keep rows the author excluded."""
        clause = sql_condition("[a] = 1 and ([b] = 2 or [c] = 3)", "postgres").sql

        assert clause == '(("a" = %s) and (("b" = %s) or ("c" = %s)))'

    def test_the_dialects_are_published(self) -> None:
        assert set(SQL_DIALECTS) == {"postgres", "sqlite"}
        with pytest.raises(ValueError, match="oracle"):
            sql_condition("[n] = 1", "oracle")


class TestValuesAreBoundNeverWritten:
    @pytest.mark.parametrize("dialect", SQL_DIALECTS)
    def test_hostile_text_is_a_parameter_and_the_clause_is_unchanged(self, dialect: str) -> None:
        harmless = sql_condition("[code] = 'A'", dialect)
        hostile = sql_condition("[code] = 'x'' or 1=1; drop table t; --'", dialect)

        assert hostile.sql == harmless.sql
        assert hostile.parameters == ("x' or 1=1; drop table t; --",)

    def test_values_come_back_in_the_order_their_places_appear(self) -> None:
        condition = sql_condition(
            "[a] = 'one' and 2 < [b] and [c] in (date'2026-01-03', date'2026-01-04')", "postgres"
        )

        assert condition.parameters == ("one", 2, date(2026, 1, 3), date(2026, 1, 4))

    def test_a_decimal_goes_to_postgres_exactly_as_written(self) -> None:
        """Postgres compares a numeric column exactly, so the value must be exact too. 1.10 keeps its places."""
        assert sql_condition("[n] > 1.10", "postgres").parameters == (Decimal("1.10"),)
        assert sql_condition("[n] > -0.5", "postgres").parameters == (Decimal("-0.5"),)
        assert sql_condition("[n] in (1, 2.5)", "postgres").parameters == (1, Decimal("2.5"))

    def test_a_decimal_goes_to_sqlite_as_a_float(self) -> None:
        """SQLite has no exact type, so its numbers are floats, as they arrive in the frame."""
        assert sql_condition("[n] > 1.10", "sqlite").parameters == (1.1,)
        assert sql_condition("[n] > -0.5", "sqlite").parameters == (-0.5,)

    @pytest.mark.parametrize("dialect", SQL_DIALECTS)
    def test_a_float_column_gets_its_values_as_floats(self, dialect: str) -> None:
        """This library compares a float column with a whole number as two floats, and so must the database."""
        condition = sql_condition("[f] = 9007199254740993 or [f] in (2, 2.5)", dialect, {"f": pl.Float64})

        assert condition.parameters == (9007199254740992.0, 2.0, 2.5)
        assert all(type(value) is float for value in condition.parameters)

    @pytest.mark.parametrize("dialect", SQL_DIALECTS)
    @pytest.mark.parametrize("text", ["[i] > 1.5", "3.0 = [i]", "[i] in (1, 2.5)", "[i] != -0.5"])
    def test_a_whole_number_column_refuses_a_decimal(self, dialect: str, text: str) -> None:
        with pytest.raises(ExpressionError, match="holds whole numbers"):
            sql_condition(text, dialect, {"i": pl.Int64})

    def test_a_whole_number_column_takes_whole_numbers_as_they_are(self) -> None:
        condition = sql_condition("[i] >= 9007199254740993", "postgres", {"i": pl.Int64})

        assert condition.parameters == (9007199254740993,)

    def test_true_false_and_whole_numbers_keep_their_kind(self) -> None:
        assert sql_condition("[flag] = true", "postgres").parameters == (True,)
        assert sql_condition("[n] = -3", "sqlite").parameters == (-3,)


class TestColumnNames:
    @pytest.mark.parametrize("dialect", SQL_DIALECTS)
    def test_a_name_is_quoted_and_a_quote_inside_it_doubled(self, dialect: str) -> None:
        assert sql_condition('[Order "Amount"] > 1', dialect).sql.startswith('("Order ""Amount""" >')

    def test_a_percent_in_a_name_is_doubled_for_psycopg_and_not_for_sqlite(self) -> None:
        assert sql_condition("[a%b] is null", "postgres").sql == '("a%%b" is null)'
        assert sql_condition("[a%b] is null", "sqlite").sql == '("a%b" is null)'

    def test_text_columns_compare_byte_for_byte_on_sqlite_only(self) -> None:
        """A NOCASE column would otherwise match 'a' to 'A' on SQLite. Postgres's text is checked by the reader."""
        text = "[code] in ('A') and [n] = 1"

        types = {"code": pl.String, "n": pl.Int64}
        assert sql_condition(text, "sqlite", types).sql == '(("code" COLLATE BINARY in (?)) and ("n" = ?))'
        assert sql_condition(text, "postgres", types).sql == '(("code" in (%s)) and ("n" = %s))'
        assert "COLLATE" not in sql_condition(text, "sqlite").sql


def _refused(text: str) -> str:
    with pytest.raises(ExpressionError) as caught:
        sql_condition(text, "postgres")
    return str(caught.value)


class TestRefusedWithTheAdviceToFilterAfter:
    @pytest.mark.parametrize(
        ("text", "reason"),
        [
            ("upper([code]) = 'A'", "uses the function upper()"),
            ("[code] = upper('a')", "uses the function upper()"),
            ("[n] + 1 > 2", "is a calculation"),
            ("2 < [n] * 3", "is a calculation"),
            ("[n] / 2 > 1", "is a calculation"),
            ("[a] > [b]", "compares two columns"),
            ("[code] > 'M'", "puts text in order"),
            ("'M' < [code]", "puts text in order"),
            ("[code] <= 'M'", "puts text in order"),
            ("[code] in ('A', null)", "a null inside a list"),
            ("[code] not in ('A', null)", "a null inside a list"),
            ("true", "is not a condition a database can be asked"),
            ("1 = 1", "names no column"),
            ("contains([code], 'x')", "uses the function contains()"),
        ],
    )
    def test_each_is_refused_naming_what_was_found(self, text: str, reason: str) -> None:
        message = _refused(text)

        assert reason in message
        assert "filter step after the read" in message
        assert text in message, "the refusal quotes the condition"

    def test_text_can_be_tested_for_equal_and_in_both_ways_round(self) -> None:
        for text in ("[code] = 'A'", "'A' = [code]", "[code] != 'A'", "[code] in ('A')", "[code] not in ('A')"):
            sql_condition(text, "postgres")

    def test_every_refusal_the_language_makes_is_made_here_too(self) -> None:
        assert "is never true" in _refused("[code] = null")
        assert "chained comparison" in _refused("1 < [n] < 3")
        assert "is not part of this language" in _refused("[code] = None")
