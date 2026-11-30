"""join with 'how: cross': every left row paired with every right row, with no key.

The rules pinned here, each with its mirror:

- n left rows and m right rows give n x m rows, in left order, each left row's copies in right order.
- No key is read, so a null anywhere pairs like any other value. A key setting is refused.
- 'max_right_rows' is required. The right side may hold exactly that many rows; one more stops the
  run. The left side has no limit.
- An empty side stops the run, naming it, unless 'allow_empty: true'. Then `joined` is empty with
  both sides' columns, and the other side's rows go to its unpaired port. Otherwise both unpaired
  ports are empty, with their side's columns.
- A right column whose name is on the left gets 'suffix'; a suffixed name that is also taken is
  refused from the columns alone, on empty frames too.
- 'max_right_rows' and 'allow_empty: true' are refused with a keyed join.
"""

from datetime import date
from typing import Any

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from dantron_etl import load_pipeline
from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.join import Join

CROSS: dict[str, Any] = {"how": "cross", "max_right_rows": 10}


def run(left: pl.DataFrame, right: pl.DataFrame, **config: Any) -> Ports:
    return run_tool(Join(), Ports({"left": left, "right": right}), {**CROSS, **config})


def refused(error: type[Exception], left: pl.DataFrame, right: pl.DataFrame, **config: Any) -> str:
    with pytest.raises(error) as caught:
        run(left, right, **config)
    return str(caught.value)


def customers(n: int = 3) -> pl.DataFrame:
    return pl.DataFrame(
        {"customer_id": [f"C{i}" for i in range(1, n + 1)], "amount": [float(i) * 10 for i in range(1, n + 1)]}
    )


def months(n: int = 2) -> pl.DataFrame:
    return pl.DataFrame({"month": [f"2026-{i:02d}" for i in range(1, n + 1)]})


class TestEveryPair:
    @pytest.mark.parametrize(("n", "m"), [(1, 1), (3, 2), (2, 3), (5, 1), (1, 4)])
    def test_n_left_rows_and_m_right_rows_give_every_pair_in_left_then_right_order(self, n: int, m: int) -> None:
        left, right = customers(n), months(m)
        joined = run(left, right)["joined"]
        expected = pl.DataFrame(
            {
                "customer_id": [c for c in left["customer_id"] for _ in range(m)],
                "amount": [a for a in left["amount"] for _ in range(m)],
                "month": list(right["month"]) * n,
            }
        )
        assert_frame_equal(joined, expected)

    def test_the_unpaired_ports_are_empty_with_their_sides_columns(self) -> None:
        result = run(customers(), months())
        assert_frame_equal(result["left_only"], customers().head(0))
        assert_frame_equal(result["right_only"], months().head(0))

    def test_nulls_pair_like_any_other_value_since_no_key_is_read(self) -> None:
        left = pl.DataFrame({"customer_id": ["C1", None]})
        right = pl.DataFrame({"month": [None, "2026-01"]})
        assert run(left, right)["joined"].rows() == [("C1", None), ("C1", "2026-01"), (None, None), (None, "2026-01")]

    def test_types_are_kept_on_both_sides(self) -> None:
        left = pl.DataFrame({"d": [date(2026, 1, 1)], "n": [1]}, schema={"d": pl.Date, "n": pl.Int32})
        right = pl.DataFrame({"x": [1.5]}, schema={"x": pl.Float32})
        assert run(left, right)["joined"].schema == pl.Schema({"d": pl.Date, "n": pl.Int32, "x": pl.Float32})


class TestNames:
    def test_a_right_column_named_like_a_left_one_gets_the_suffix(self) -> None:
        left = pl.DataFrame({"id": [1], "rate": [0.1]})
        right = pl.DataFrame({"rate": [0.2], "as_of": ["2026-11-30"]})
        assert run(left, right)["joined"].columns == ["id", "rate", "rate_right", "as_of"]
        assert run(left, right, suffix="_run")["joined"].columns == ["id", "rate", "rate_run", "as_of"]

    @pytest.mark.parametrize("rows", [1, 0])
    def test_a_suffixed_name_already_taken_is_refused_whatever_the_rows(self, rows: int) -> None:
        left = pl.DataFrame({"rate": [0.1], "rate_right": [0.3]}).head(rows)
        right = pl.DataFrame({"rate": [0.2]}).head(rows)
        assert "'suffix'" in refused(ConfigError, left, right, allow_empty=True)


class TestTheRightSideLimit:
    def test_exactly_max_right_rows_is_allowed(self) -> None:
        assert run(customers(2), months(3), max_right_rows=3)["joined"].height == 6

    def test_one_more_than_max_right_rows_stops_the_run_and_says_how_many(self) -> None:
        message = refused(DataError, customers(2), months(4), max_right_rows=3)
        assert "'max_right_rows'" in message and "at most 3" in message and "holds 4" in message

    def test_the_left_side_has_no_limit(self) -> None:
        assert run(customers(25), months(1), max_right_rows=1)["joined"].height == 25

    def test_the_limit_is_checked_before_an_empty_left_side(self) -> None:
        assert "holds 4" in refused(DataError, customers(0), months(4), max_right_rows=3)


class TestEmptySides:
    @pytest.mark.parametrize(("left_rows", "right_rows", "side"), [(0, 2, "left"), (3, 0, "right"), (0, 0, "left")])
    def test_an_empty_side_stops_the_run_naming_it(self, left_rows: int, right_rows: int, side: str) -> None:
        message = refused(DataError, customers(left_rows), months(right_rows))
        assert f"no {side} rows" in message and "'allow_empty: true'" in message

    def test_allowed_an_empty_right_side_sends_every_left_row_to_left_only(self) -> None:
        result = run(customers(3), months(0), allow_empty=True)
        assert result["joined"].height == 0
        assert result["joined"].columns == ["customer_id", "amount", "month"]
        assert_frame_equal(result["left_only"], customers(3))
        assert_frame_equal(result["right_only"], months(0))

    def test_allowed_an_empty_left_side_sends_every_right_row_to_right_only(self) -> None:
        result = run(customers(0), months(2), allow_empty=True)
        assert result["joined"].height == 0
        assert_frame_equal(result["left_only"], customers(0))
        assert_frame_equal(result["right_only"], months(2))

    def test_allow_empty_changes_nothing_when_neither_side_is_empty(self) -> None:
        assert_frame_equal(run(customers(), months(), allow_empty=True)["joined"], run(customers(), months())["joined"])


class TestSettingsRefused:
    @pytest.mark.parametrize(
        "key",
        [{"keys": ["customer_id"]}, {"left_keys": ["customer_id"], "right_keys": ["month"]}, {"left_keys": ["a"]}],
    )
    def test_a_key_with_cross_is_refused(self, key: dict[str, Any]) -> None:
        assert "'how: cross'" in refused(ConfigError, customers(), months(), **key)

    def test_cross_without_max_right_rows_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="'max_right_rows'"):
            run_tool(Join(), Ports({"left": customers(), "right": months()}), {"how": "cross"})

    @pytest.mark.parametrize("limit", [0, -1])
    def test_max_right_rows_below_one_is_refused(self, limit: int) -> None:
        assert "'max_right_rows'" in refused(ConfigError, customers(), months(), max_right_rows=limit)

    @pytest.mark.parametrize("how", ["inner", "left"])
    def test_max_right_rows_with_a_keyed_join_is_refused(self, how: str) -> None:
        config = {"how": how, "keys": ["k"], "max_right_rows": 1}
        with pytest.raises(ConfigError, match="'max_right_rows' is for 'how: cross' only"):
            run_tool(Join(), Ports({"left": pl.DataFrame({"k": [1]}), "right": pl.DataFrame({"k": [1]})}), config)

    @pytest.mark.parametrize("how", ["inner", "left"])
    def test_allow_empty_with_a_keyed_join_is_refused_and_its_default_is_not(self, how: str) -> None:
        frames = Ports({"left": pl.DataFrame({"k": [1]}), "right": pl.DataFrame({"k": [1]})})
        with pytest.raises(ConfigError, match="'allow_empty' is for 'how: cross' only"):
            run_tool(Join(), frames, {"how": how, "keys": ["k"], "allow_empty": True})
        assert run_tool(Join(), frames, {"how": how, "keys": ["k"], "allow_empty": False})["joined"].height == 1

    def test_a_cross_join_is_checked_when_the_pipeline_loads(self) -> None:
        document = {
            "name": "x",
            "steps": [
                {"id": "a", "tool": "list_to_rows", "config": {"text": "A", "column": "a"}},
                {"id": "b", "tool": "list_to_rows", "config": {"text": "B", "column": "b"}},
                {"id": "every", "tool": "join", "config": {"how": "cross"}, "inputs": {"left": "a.rows", "right": "b.rows"}},
                {"id": "save", "tool": "write_csv", "config": {"path": "x.csv"}, "inputs": {"rows": "every.joined"}},
            ],
        }
        with pytest.raises(ConfigError, match="step 'every'.*'max_right_rows'"):
            load_pipeline(document)
