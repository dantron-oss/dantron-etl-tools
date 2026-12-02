"""Tests for the ShowMessage tool: one text column in, the lines to show out on `shown`.

The rules pinned here, each with its mirror case:

- **Each row is one line, in row order, as it is.** Two rows give two lines in the same order; the
  value is not reformatted.
- **Past 'max_lines', one last line says how many more there are.** Over the limit: the first
  'max_lines' lines and a "... and N more lines" line. Exactly at the limit: every line and no such
  line. Under it: every line.
- **No rows shows '(no lines)'.** Not an error. The mirror: one row shows its line, not the marker.
- **A null is refused, naming its row; an empty text is a blank line.**
- **A missing column and a column that is not text are refused on the schema**, with zero rows
  and with rows alike.
- **'max_lines' below 1 is refused**; 1 is allowed.
- **Control characters other than tab are taken out**; a tab is kept.
- **The title changes nothing in `shown`.** It is printed above the lines, not put in the frame.
"""

from typing import Any

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from dantron_etl.authoring import ConfigError, DataError, Ports, REGISTRY, check_tool, run_tool
from dantron_etl.tools.show_message import LINE_COLUMN, NO_LINES, SHOWN_PORT, ShowMessage, more_lines


def show(frame: pl.DataFrame, **config: Any) -> pl.DataFrame:
    result = run_tool(ShowMessage(), Ports({"rows": frame}), {"column": "line", **config})
    return result[SHOWN_PORT]


def lines(*values: str | None) -> pl.DataFrame:
    return pl.DataFrame({"key": list(range(len(values))), "line": list(values)}, schema={"key": pl.Int64, "line": pl.String})


def shown(*values: str) -> pl.DataFrame:
    return pl.DataFrame({LINE_COLUMN: list(values)}, schema={LINE_COLUMN: pl.String})


EMPTY = lines()


class TestTheTool:
    def test_it_conforms_and_is_registered_as_an_output_tool(self) -> None:
        tool = REGISTRY.get("show_message")
        check_tool(tool)
        assert tool.category == "output"
        assert tuple(tool.input_ports) == ("rows",)
        assert tuple(tool.output_ports) == (SHOWN_PORT,)

    def test_its_notes_say_which_operation_it_mirrors_and_name_alteryx(self) -> None:
        help_ = ShowMessage().help()
        assert any("RAISE NOTICE" in note for note in help_.notes)
        assert "Alteryx's Message tool" in help_.detailed_description


class TestLines:
    def test_each_row_is_one_line_in_row_order_as_it_is(self) -> None:
        frame = lines("Partner B: 1,234.56", "Partner A: 0.00", "  indented")
        assert_frame_equal(show(frame), shown("Partner B: 1,234.56", "Partner A: 0.00", "  indented"))

    def test_an_empty_text_is_a_blank_line(self) -> None:
        assert_frame_equal(show(lines("", "after")), shown("", "after"))

    def test_the_title_is_not_put_in_the_frame(self) -> None:
        frame = lines("one", "two")
        assert_frame_equal(show(frame, title="Invoices due"), show(frame))

    def test_the_input_is_left_as_it_was(self) -> None:
        frame = lines("a", "b")
        before = frame.clone()
        show(frame)
        assert_frame_equal(frame, before)


class TestMaxLines:
    def test_over_the_limit_the_last_line_says_how_many_more(self) -> None:
        frame = lines("a", "b", "c", "d", "e")
        assert_frame_equal(show(frame, max_lines=2), shown("a", "b", more_lines(3)))
        assert more_lines(3) == "... and 3 more lines, not shown here; this step's input has every one"

    def test_one_over_says_one_more_line(self) -> None:
        assert_frame_equal(show(lines("a", "b"), max_lines=1), shown("a", more_lines(1)))
        assert more_lines(1).startswith("... and 1 more line,")

    def test_exactly_at_the_limit_every_line_is_shown_and_no_more_line(self) -> None:
        assert_frame_equal(show(lines("a", "b", "c"), max_lines=3), shown("a", "b", "c"))

    def test_under_the_limit_every_line_is_shown(self) -> None:
        assert_frame_equal(show(lines("a", "b"), max_lines=3), shown("a", "b"))

    def test_the_default_is_fifty(self) -> None:
        many = lines(*[f"line {n}" for n in range(51)])
        out = show(many)
        assert out.height == 51
        assert out[LINE_COLUMN][-1] == more_lines(1)
        assert show(lines(*[f"line {n}" for n in range(50)])).height == 50

    @pytest.mark.parametrize("limit", [0, -1])
    @pytest.mark.parametrize("frame", [EMPTY, lines("a")], ids=["no rows", "rows"])
    def test_below_one_is_refused(self, limit: int, frame: pl.DataFrame) -> None:
        with pytest.raises(ConfigError, match=f"'max_lines' is {limit}, and it must be at least 1"):
            show(frame, max_lines=limit)


class TestNoRows:
    def test_no_rows_shows_no_lines_and_is_not_an_error(self) -> None:
        assert_frame_equal(show(EMPTY), shown(NO_LINES))
        assert NO_LINES == "(no lines)"

    def test_one_row_shows_its_line_not_the_marker(self) -> None:
        assert_frame_equal(show(lines("only")), shown("only"))


class TestRefusals:
    @pytest.mark.parametrize("frame", [EMPTY, lines("a", "b")], ids=["no rows", "rows"])
    def test_a_missing_column_is_refused_listing_the_columns(self, frame: pl.DataFrame) -> None:
        with pytest.raises(ConfigError, match=r"names column\(s\) lnie .*the columns on 'rows' are: key, line"):
            show(frame, column="lnie")

    @pytest.mark.parametrize("rows", [0, 3], ids=["no rows", "rows"])
    @pytest.mark.parametrize(
        ("dtype", "shown_as"), [(pl.Float64, "Float64"), (pl.Int64, "Int64"), (pl.Date, "Date"), (pl.Boolean, "Boolean")]
    )
    def test_a_column_that_is_not_text_is_refused_saying_how_to_build_the_line(
        self, rows: int, dtype: pl.DataType, shown_as: str
    ) -> None:
        frame = pl.DataFrame({"total": pl.Series([None] * rows, dtype=dtype)})
        with pytest.raises(ConfigError, match=f"column 'total', which holds {shown_as}, not text.*formula, concat or format_number"):
            show(frame, column="total")

    def test_a_null_is_refused_naming_its_row_counting_from_one(self) -> None:
        with pytest.raises(DataError, match=r"column 'line', which has no value at row 3 \(counting from 1\)") as caught:
            show(lines("a", "b", None, "d", None))
        assert caught.value.offending_rows == 2
        assert caught.value.total_rows == 5

    def test_a_null_in_the_first_row_names_row_one(self) -> None:
        with pytest.raises(DataError, match="at row 1 "):
            show(lines(None, "b"))

    def test_a_null_past_the_limit_is_refused_too(self) -> None:
        with pytest.raises(DataError, match="at row 4 "):
            show(lines("a", "b", "c", None), max_lines=1)


class TestControlCharacters:
    def test_an_escape_sequence_cannot_reach_the_terminal(self) -> None:
        out = show(lines("\x1b[2J\x1b[31mred\x1b[0m", "bell\x07 and\rreturn", "next\nline", "c1\x9bsplit"))
        assert out[LINE_COLUMN].to_list() == ["[2J[31mred[0m", "bell andreturn", "nextline", "c1split"]
        assert not any(ch in "".join(out[LINE_COLUMN].to_list()) for ch in "\x1b\x07\r\n\x9b")

    def test_a_tab_and_ordinary_text_are_kept(self) -> None:
        assert_frame_equal(show(lines("a\tb", "café 1,234.56 €")), shown("a\tb", "café 1,234.56 €"))
