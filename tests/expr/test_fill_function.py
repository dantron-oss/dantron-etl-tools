"""fill(template, name, value, ...): placeholders in text filled from the data, every one of them.

The rules this file pins, each with its mirror:

- Each ``{name}`` is replaced by the value given for that name, from a column or a literal, in a
  template written in the file and in a template read from a column. Both give the same text.
- The filling is one pass. A value that holds ``{name}`` is written as it is, whether that name is
  filled before it or after it.
- ``{{`` and ``}}`` write one brace. ``{{pct}}`` writes ``{pct}`` and is not a placeholder.
- A null template, or a null value in any pair, gives null, as concat() does. Empty text is text.
- The arguments are a template and then pairs; any other count is refused, naming fill().
- A name is quoted text of letters, digits and underscores, written in the file; anything else is
  refused, and so is a name given twice, next to itself or apart.
- A value must be text. A number, a date or a truth value is refused, pointing at format_number().
- A template written in the file is checked when the file loads: a placeholder with no pair, a pair
  with no placeholder, a brace on its own and braces round a word that is not a name are refused,
  on a frame with no rows exactly as on one with rows.
- A template read from a column is checked per row: a row whose template holds a placeholder no pair
  fills stops the step, naming the placeholder and the rows. A pair a row does not use is allowed.
- Names match exactly, case included.
"""

from datetime import date
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import DataError, Ports, run_tool
from dantron_etl.expr import ExpressionError, compile_expr
from dantron_etl.expr.functions import FUNCTIONS
from dantron_etl.registry import REGISTRY

ROWS = pl.DataFrame(
    {
        "template": ["Fee is {pct} of {base}", "{base}: {pct}", "No placeholders", "", None],
        "pct": ["15%", "7.5%", "1%", "2%", "3%"],
        "base": ["revenue", "cost", "x", "y", "z"],
        "amount": [1234.56, 1.0, 2.0, 3.0, 4.0],
        "on": [date(2026, 1, 31)] * 5,
        "flag": [True] * 5,
    }
)


def _values(text: str, frame: pl.DataFrame = ROWS) -> list[Any]:
    out = frame.select(compile_expr(text, frame.schema).alias("out"))["out"]
    assert out.dtype == pl.String
    return out.to_list()


def _refusal(text: str, frame: pl.DataFrame = ROWS) -> str:
    with pytest.raises(ExpressionError) as raised:
        compile_expr(text, frame.schema)
    return str(raised.value)


def _formula(frame: pl.DataFrame, value: str) -> pl.DataFrame:
    config = {"columns": [{"name": "out", "value": value}]}
    return run_tool(REGISTRY.get("formula"), Ports({"rows": frame}), config)["rows"]


class TestFilling:
    def test_the_example_in_the_table_reads_as_its_summary_says(self) -> None:
        frame = pl.DataFrame({"pct_text": ["15%"], "base_label": ["revenue"]})
        assert _values(FUNCTIONS["fill"].example, frame) == ["Fee is 15% of revenue"]

    def test_a_template_written_in_the_file_is_filled_on_every_row(self) -> None:
        assert _values("fill('Fee is {pct} of {base}', 'pct', [pct], 'base', [base])") == [
            "Fee is 15% of revenue",
            "Fee is 7.5% of cost",
            "Fee is 1% of x",
            "Fee is 2% of y",
            "Fee is 3% of z",
        ]

    def test_a_template_read_from_a_column_is_filled_row_by_row(self) -> None:
        assert _values("fill([template], 'pct', [pct], 'base', [base])") == [
            "Fee is 15% of revenue",
            "cost: 7.5%",
            "No placeholders",
            "",
            None,
        ]

    def test_a_column_template_and_a_written_one_give_the_same_text(self) -> None:
        written = "Fee is {pct} of {base} ({pct})"
        frame = ROWS.with_columns(template=pl.lit(written))
        assert _values("fill([template], 'pct', [pct], 'base', [base])", frame) == _values(
            f"fill('{written}', 'pct', [pct], 'base', [base])", frame
        )

    def test_a_placeholder_written_twice_is_filled_twice(self) -> None:
        assert _values("fill('{pct} and {pct}', 'pct', [pct])")[0] == "15% and 15%"

    def test_values_may_be_literals_and_other_expressions(self) -> None:
        assert _values("fill('{a}-{b}', 'a', 'X', 'b', upper([base]))")[:2] == ["X-REVENUE", "X-COST"]

    def test_one_column_may_fill_two_placeholders(self) -> None:
        assert _values("fill('{a}/{b}', 'a', [base], 'b', [base])")[0] == "revenue/revenue"

    def test_a_categorical_value_fills_as_its_text(self) -> None:
        frame = ROWS.with_columns(pl.col("base").cast(pl.Categorical))
        assert _values("fill('{b}', 'b', [base])", frame)[:2] == ["revenue", "cost"]

    def test_a_frame_in_several_chunks_is_filled_row_for_row(self) -> None:
        frame = pl.concat([ROWS, ROWS, ROWS], rechunk=False)
        assert frame.n_chunks() == 3
        assert _values("fill([template], 'pct', [pct], 'base', [base])", frame) == _values(
            "fill([template], 'pct', [pct], 'base', [base])"
        ) * 3

    def test_it_works_inside_a_filter_and_inside_a_group(self) -> None:
        kept = run_tool(
            REGISTRY.get("filter"),
            Ports({"rows": ROWS}),
            {"predicate": "fill('{b}!', 'b', [base]) = 'cost!'"},
        )["true"]
        assert kept["base"].to_list() == ["cost"]
        grouped = ROWS.group_by("pct", maintain_order=True).agg(
            compile_expr("fill('{b}', 'b', [base])", ROWS.schema).alias("out")
        )
        assert grouped["out"].to_list()[:2] == [["revenue"], ["cost"]]

    def test_the_answer_is_text_without_a_schema_too(self) -> None:
        out = ROWS.select(compile_expr("fill('{b}', 'b', [base])").alias("out"))["out"]
        assert out.dtype == pl.String and out.to_list()[0] == "revenue"


class TestOnePass:
    """A value is never read as a placeholder, whichever order the names come in."""

    @pytest.mark.parametrize(
        "text",
        [
            "fill('{a} {b}', 'a', [x], 'b', [y])",  # the value with braces is filled first
            "fill('{a} {b}', 'b', [y], 'a', [x])",  # ... and filled last
        ],
    )
    def test_a_value_holding_a_placeholder_is_written_as_it_is(self, text: str) -> None:
        frame = pl.DataFrame({"x": ["{b}", "{{"], "y": ["{a}", "}}"]})
        assert _values(text, frame) == ["{b} {a}", "{{ }}"]

    def test_a_value_holding_a_dollar_sign_is_written_as_it_is(self) -> None:
        frame = pl.DataFrame({"x": ["$1", "${0}", "\\1"]})
        assert _values("fill('[{a}]', 'a', [x])", frame) == ["[$1]", "[${0}]", "[\\1]"]


class TestBraces:
    @pytest.mark.parametrize(
        ("template", "expected"),
        [
            ("{{a}}", "{a}"),
            ("{{{a}}}", "{X}"),
            ("{{ and }}", "{ and }"),
            ("{a}{{", "X{"),
            ("}}{a}", "}X"),
        ],
    )
    def test_doubled_braces_write_one_brace(self, template: str, expected: str) -> None:
        frame = pl.DataFrame({"t": [template], "v": ["X"]})
        # Written in the file, the template needs a pair it uses; read from a column, it may not use it.
        if "{a}" in template.replace("{{", "").replace("}}", ""):
            assert _values(f"fill('{template}', 'a', [v])", frame) == [expected]
        assert _values("fill([t], 'a', [v])", frame) == [expected]


class TestNulls:
    """As concat(): a missing piece gives a missing answer, never text with a gap in it."""

    def test_a_null_template_gives_null(self) -> None:
        assert _values("fill([template], 'pct', [pct], 'base', [base])")[4] is None

    @pytest.mark.parametrize("missing", ["pct", "base"])
    def test_a_null_value_in_any_pair_gives_null_and_the_other_rows_are_filled(self, missing: str) -> None:
        frame = ROWS.with_columns(pl.when(pl.col("pct") == "7.5%").then(None).otherwise(pl.col(missing)).alias(missing))
        assert _values("fill('{pct} of {base}', 'pct', [pct], 'base', [base])", frame)[:3] == [
            "15% of revenue",
            None,
            "1% of x",
        ]

    def test_a_null_literal_value_gives_null(self) -> None:
        assert _formula(ROWS, "fill('{a}', 'a', null)")["out"].to_list() == [None] * ROWS.height

    def test_empty_text_fills_a_placeholder_with_nothing(self) -> None:
        assert _values("fill('<{a}>', 'a', '')")[0] == "<>"


class TestTheArguments:
    @pytest.mark.parametrize("count", [1, 2, 4, 6])
    def test_a_count_that_is_not_a_template_and_pairs_is_refused(self, count: int) -> None:
        arguments = ["'{a}{b}'", "'a'", "[pct]", "'b'", "[base]", "'c'"][:count]
        said = _refusal(f"fill({', '.join(arguments)})")
        assert "fill() takes 1 argument and then one or more pairs of arguments" in said
        assert f"was given {count}" in said

    @pytest.mark.parametrize("count", [3, 5])
    def test_a_template_and_pairs_is_accepted(self, count: int) -> None:
        arguments = ["'{a}{b}'" if count == 5 else "'{a}'", "'a'", "[pct]", "'b'", "[base]"][:count]
        compile_expr(f"fill({', '.join(arguments)})", ROWS.schema)

    @pytest.mark.parametrize(
        ("name", "shown"),
        [
            ("[base]", ""),
            ("'a b'", "not 'a b'"),
            ("''", "not ''"),
            ("'é'", "not 'é'"),
            ("'{a}'", "not '{a}'"),
            ("1", ""),
        ],
        ids=["a_column", "a_space", "empty", "a_letter_outside_a_to_z", "braces", "a_number"],
    )
    def test_a_name_that_is_not_letters_digits_and_underscores_in_quotes_is_refused(self, name: str, shown: str) -> None:
        said = _refusal(f"fill('{{a}}', {name}, [pct])")
        assert "fill() needs a placeholder name in quotes as its second argument" in said
        assert shown in said

    def test_a_name_in_a_later_pair_is_named_by_its_place(self) -> None:
        assert "as its fourth argument" in _refusal("fill('{a}{b}', 'a', [pct], 'b c', [base])")

    def test_an_argument_past_the_tenth_is_named_by_its_number(self) -> None:
        pairs = ", ".join(f"'n{index}', [pct]" for index in range(5))
        template = "".join(f"{{n{index}}}" for index in range(5))
        assert "as its 12th argument" in _refusal(f"fill('{template}{{x}}', {pairs}, 'x y', [pct])")

    @pytest.mark.parametrize(
        "text",
        [
            "fill('{a}', 'a', [pct], 'a', [base])",
            "fill('{a}{b}', 'a', [pct], 'b', [base], 'a', [base])",
        ],
        ids=["next_to_itself", "apart"],
    )
    def test_a_name_given_twice_is_refused(self, text: str) -> None:
        assert "fill() was given the name 'a' twice" in _refusal(text)

    def test_names_with_digits_and_underscores_are_names(self) -> None:
        assert _values("fill('{rate_2}{3}', 'rate_2', 'x', '3', 'y')")[0] == "xy"

    @pytest.mark.parametrize(
        ("value", "holds"),
        [("[amount]", "Float64"), ("[on]", "Date"), ("[flag]", "Boolean"), ("12", "whole number"), ("len([base])", "number")],
    )
    def test_a_value_that_is_not_text_is_refused_pointing_at_format_number(self, value: str, holds: str) -> None:
        said = _refusal(f"fill('{{a}}', 'a', {value})")
        assert holds in said and "fill() fills a placeholder only with text" in said and "format_number()" in said

    def test_a_number_made_text_with_format_number_fills(self) -> None:
        assert _values("fill('{a}', 'a', format_number([amount], 2, ',', '.'))")[0] == "1,234.56"

    def test_a_template_that_is_not_text_is_refused(self) -> None:
        assert "fill() fills placeholders in text" in _refusal("fill([amount], 'a', [pct])")


class TestAWrittenTemplateIsCheckedWhenTheFileLoads:
    """The same refusal on a frame with no rows as on one with rows."""

    @pytest.mark.parametrize(
        ("text", "says"),
        [
            ("fill('{a} {b}', 'a', [pct])", "holds the placeholder '{b}', but no pair names 'b'"),
            ("fill('{a}', 'a', [pct], 'b', [base])", "was given the name 'b', but its text holds no {b}"),
            ("fill('{{b}} {a}', 'a', [pct], 'b', [base])", "was given the name 'b', but its text holds no {b}"),
            ("fill('{a} {', 'a', [pct])", "holds a '{' on its own"),
            ("fill('{a} }', 'a', [pct])", "holds a '}' on its own"),
            ("fill('{a} {x y}', 'a', [pct])", "holds '{x y}', which is not a placeholder"),
            ("fill('{a} {}', 'a', [pct])", "holds '{}', which is not a placeholder"),
            ("fill('{A}', 'a', [pct])", "holds the placeholder '{A}', but no pair names 'A'"),
        ],
        ids=[
            "a_placeholder_with_no_pair",
            "a_pair_with_no_placeholder",
            "a_doubled_brace_is_not_a_placeholder",
            "an_opening_brace_on_its_own",
            "a_closing_brace_on_its_own",
            "braces_round_words",
            "empty_braces",
            "names_match_case_and_all",
        ],
    )
    @pytest.mark.parametrize("rows", [5, 0], ids=["rows", "no_rows"])
    def test_a_template_no_row_could_fill_is_refused(self, text: str, says: str, rows: int) -> None:
        said = _refusal(text, ROWS.head(rows))
        assert says in said and text in said


class TestATemplateFromAColumnIsCheckedOnEachRow:
    def test_a_row_with_a_placeholder_no_pair_fills_stops_the_step_naming_it_and_the_rows(self) -> None:
        frame = pl.DataFrame(
            {
                "template": ["{a} ok", "{a} of {b}", "fine", "{c}", "{b} again"],
                "a": ["1", "2", "3", "4", "5"],
            }
        )
        with pytest.raises(DataError) as raised:
            _formula(frame, "fill([template], 'a', [a])")
        said = str(raised.value)
        assert "fills text with fill(), and [template] holds a placeholder no pair fills" in said
        assert "'{b}', '{c}'" in said, "each placeholder found, once"
        assert "{{ or }}" in said
        assert raised.value.offending_rows == 3
        assert [row["template"] for row in raised.value.examples] == ["{a} of {b}", "{c}", "{b} again"]

    @pytest.mark.parametrize("template", ["a { b", "a } b", "{x y}"])
    def test_a_row_with_a_brace_that_is_not_a_placeholder_stops_the_step(self, template: str) -> None:
        frame = pl.DataFrame({"template": ["{a}", template], "a": ["1", "2"]})
        with pytest.raises(DataError) as raised:
            _formula(frame, "fill([template], 'a', [a])")
        assert raised.value.offending_rows == 1

    def test_rows_that_fill_every_placeholder_run_and_a_pair_a_row_does_not_use_is_allowed(self) -> None:
        frame = pl.DataFrame({"template": ["{a}", "{b}", "none", "{{c}}", None], "a": ["1"] * 5, "b": ["2"] * 5})
        out = _formula(frame, "fill([template], 'a', [a], 'b', [b])")["out"].to_list()
        assert out == ["1", "2", "none", "{c}", None]

    def test_names_match_case_and_all_on_each_row_too(self) -> None:
        frame = pl.DataFrame({"template": ["{pct}", "{PCT}"], "pct": ["1%", "2%"]})
        with pytest.raises(DataError) as raised:
            _formula(frame, "fill([template], 'pct', [pct])")
        assert "'{PCT}'" in str(raised.value) and raised.value.offending_rows == 1

    def test_a_value_that_looks_like_a_placeholder_does_not_stop_the_step(self) -> None:
        frame = pl.DataFrame({"template": ["{a}"], "a": ["{missing}"]})
        assert _formula(frame, "fill([template], 'a', [a])")["out"].to_list() == ["{missing}"]

    def test_a_frame_with_no_rows_runs(self) -> None:
        frame = pl.DataFrame({"template": [], "a": []}, schema={"template": pl.String, "a": pl.String})
        assert _formula(frame, "fill([template], 'a', [a])").height == 0

    def test_a_null_value_beside_an_unfilled_placeholder_still_stops_the_step(self) -> None:
        frame = pl.DataFrame({"template": ["{a} {b}"], "a": [None]}, schema={"template": pl.String, "a": pl.String})
        with pytest.raises(DataError):
            _formula(frame, "fill([template], 'a', [a])")
