"""join's 'expect': the relationship the keys must have, checked before any row is joined.

The rules pinned here, each with its mirror:

- 'many_to_one' refuses a key repeated on the right and lets the left repeat. 'one_to_many' is the
  reverse. 'one_to_one' refuses a repeat on either side, the left named first when both repeat.
- Left out, nothing is checked: a repeated right key fans out exactly as before.
- A refusal is a DataError naming 'expect', the side, the key field, the first repeated keys with
  how many rows each has, and how many more there are past five. Its offending rows are the rows
  holding a repeated key, out of that side's rows.
- Keys are counted as the join compares them. A null key is not a repeat, in a one-column key and in
  a multi-column key with a null in one column; the mirror, the same full key twice, is. Two
  multi-column keys sharing only their first column are different keys.
- An exact key too wide for the type its pair is compared in pairs nothing, so it is not counted.
- Zero rows on either side passes; an empty left does not excuse repeats on a right that must be unique.
- A key pair whose types cannot be compared is refused for its types first, whatever 'expect' holds.
- Both 'how: inner' and 'how: left' check it. 'how: cross' with 'expect' is refused, naming
  'max_right_rows'; a value outside the three is refused by name.
"""

from decimal import Decimal
from typing import Any

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.join import Join


def run(left: pl.DataFrame, right: pl.DataFrame, **config: Any) -> Ports:
    return run_tool(Join(), Ports({"left": left, "right": right}), config)


def refused(left: pl.DataFrame, right: pl.DataFrame, **config: Any) -> DataError:
    with pytest.raises(DataError) as caught:
        run(left, right, **config)
    return caught.value


def invoices(partners: list[Any]) -> pl.DataFrame:
    return pl.DataFrame(
        {"invoice": [f"INV-{i}" for i in range(1, len(partners) + 1)], "partner": partners},
        schema={"invoice": pl.String, "partner": pl.String},
    )


def rates(partners: list[Any]) -> pl.DataFrame:
    return pl.DataFrame(
        {"partner": partners, "rate": [0.01 * (i + 1) for i in range(len(partners))]},
        schema={"partner": pl.String, "rate": pl.Float64},
    )


HOWS = ["inner", "left"]


class TestWhichSideMustBeUnique:
    @pytest.mark.parametrize("how", HOWS)
    def test_many_to_one_lets_the_left_repeat_and_joins_as_without_it(self, how: str) -> None:
        left, right = invoices(["Partner A", "Partner A", "Partner B"]), rates(["Partner A", "Partner B"])
        checked = run(left, right, keys=["partner"], how=how, expect="many_to_one")
        unchecked = run(left, right, keys=["partner"], how=how)
        for port in ("joined", "left_only", "right_only"):
            assert_frame_equal(checked[port], unchecked[port])
        assert checked["joined"].height == 3

    @pytest.mark.parametrize("how", HOWS)
    def test_many_to_one_refuses_a_key_repeated_on_the_right(self, how: str) -> None:
        error = refused(invoices(["Partner A"]), rates(["Partner A", "Partner B", "Partner A"]), keys=["partner"], how=how, expect="many_to_one")
        message = str(error)
        assert "'many_to_one'" in message and "'expect'" in message
        assert "only once on the right" in message and "'Partner A' (2 rows)" in message
        assert "'Partner B'" not in message.split("offend")[0]
        assert (error.offending_rows, error.total_rows) == (2, 3)

    def test_one_to_many_lets_the_right_repeat(self) -> None:
        result = run(invoices(["Partner A"]), rates(["Partner A", "Partner A"]), keys=["partner"], expect="one_to_many")
        assert result["joined"].height == 2

    def test_one_to_many_refuses_a_key_repeated_on_the_left(self) -> None:
        error = refused(invoices(["Partner A", "Partner A"]), rates(["Partner A"]), keys=["partner"], expect="one_to_many")
        assert "only once on the left" in str(error) and "'Partner A' (2 rows)" in str(error)
        assert (error.offending_rows, error.total_rows) == (2, 2)

    @pytest.mark.parametrize(
        ("left", "right", "side"),
        [
            (["Partner A", "Partner A"], ["Partner A"], "left"),
            (["Partner A"], ["Partner A", "Partner A"], "right"),
            (["Partner A", "Partner A"], ["Partner B", "Partner B"], "left"),
        ],
        ids=["left_repeats", "right_repeats", "both_repeat_and_the_left_is_named_first"],
    )
    def test_one_to_one_refuses_a_repeat_on_either_side(self, left: list[str], right: list[str], side: str) -> None:
        assert f"only once on the {side}" in str(refused(invoices(left), rates(right), keys=["partner"], expect="one_to_one"))

    def test_one_to_one_passes_when_each_side_holds_each_key_once(self) -> None:
        result = run(invoices(["Partner A", "Partner B"]), rates(["Partner B", "Partner A"]), keys=["partner"], expect="one_to_one")
        assert result["joined"]["partner"].to_list() == ["Partner A", "Partner B"]

    def test_left_out_a_repeated_right_key_still_fans_out(self) -> None:
        assert Join().config_template()["expect"].default is None
        assert run(invoices(["Partner A"]), rates(["Partner A", "Partner A"]), keys=["partner"])["joined"].height == 2


class TestTheRefusal:
    def test_past_five_repeated_keys_it_says_how_many_more(self) -> None:
        keys = [f"Partner {letter}" for letter in "ABCDEFG"]
        error = refused(invoices(["Partner A"]), rates(keys + keys), keys=["partner"], expect="many_to_one")
        message = str(error)
        assert "7 key(s)" in message and "'Partner E' (2 rows)" in message and "and 2 more" in message
        assert "'Partner F' (2 rows)" not in message
        assert error.offending_rows == 14

    def test_a_key_repeated_three_times_counts_three_rows(self) -> None:
        assert "'Partner A' (3 rows)" in str(refused(invoices([]), rates(["Partner A"] * 3), keys=["partner"], expect="many_to_one"))

    def test_differently_named_keys_name_the_sides_own_field(self) -> None:
        left = pl.DataFrame({"invoice": ["INV-1"], "partner_code": ["P1"]})
        right = pl.DataFrame({"code": ["P1", "P1"], "rate": [0.1, 0.2]})
        message = str(refused(left, right, left_keys=["partner_code"], right_keys=["code"], expect="many_to_one"))
        assert "'right_keys'" in message and "'P1' (2 rows)" in message
        message = str(refused(right, left.vstack(left), left_keys=["code"], right_keys=["partner_code"], expect="one_to_many"))
        assert "'left_keys'" in message


class TestKeysAsTheJoinComparesThem:
    def test_two_null_keys_are_not_a_repeat(self) -> None:
        result = run(invoices(["Partner A", None]), rates(["Partner A", None, None]), keys=["partner"], how="left", expect="one_to_one")
        assert result["joined"].height == 2 and result["right_only"].height == 2

    def test_a_multi_column_key_with_a_null_in_one_column_is_not_a_repeat(self) -> None:
        right = pl.DataFrame({"region": ["North", "North"], "code": [None, None], "rate": [0.1, 0.2]}, schema_overrides={"code": pl.String})
        left = pl.DataFrame({"region": ["North"], "code": ["A"]})
        assert run(left, right, keys=["region", "code"], expect="many_to_one")["right_only"].height == 2

    def test_the_same_multi_column_key_twice_is_a_repeat_and_is_shown_whole(self) -> None:
        right = pl.DataFrame({"region": ["North", "North", "South"], "code": ["A", "A", "A"], "rate": [0.1, 0.2, 0.3]})
        left = pl.DataFrame({"region": ["North"], "code": ["A"]})
        message = str(refused(left, right, keys=["region", "code"], expect="many_to_one"))
        assert "(region='North', code='A') (2 rows)" in message and "South" not in message.split("offend")[0]

    def test_multi_column_keys_sharing_only_their_first_column_are_different_keys(self) -> None:
        right = pl.DataFrame({"region": ["North", "North"], "code": ["A", "B"], "rate": [0.1, 0.2]})
        left = pl.DataFrame({"region": ["North", "North"], "code": ["A", "B"]})
        assert run(left, right, keys=["region", "code"], expect="one_to_one")["joined"].height == 2

    def test_a_key_typed_null_holds_no_repeat(self) -> None:
        right = pl.DataFrame({"partner": [None, None], "rate": [0.1, 0.2]})
        assert run(invoices(["Partner A"]), right, keys=["partner"], how="left", expect="one_to_one")["joined"].height == 1

    def test_an_exact_key_too_wide_to_compare_pairs_nothing_and_is_not_counted(self) -> None:
        wide = Decimal(10**36)
        right = pl.DataFrame({"code": pl.Series([wide, wide], dtype=pl.Decimal(38, 0)), "rate": [0.1, 0.2]})
        left = pl.DataFrame({"code": pl.Series([Decimal("1.00000")], dtype=pl.Decimal(38, 5))})
        result = run(left, right, keys=["code"], expect="many_to_one")
        assert result["joined"].height == 0 and result["right_only"].height == 2
        # The mirror: the same repeat at a width the pair can compare is counted.
        narrow = right.with_columns(pl.Series("code", [Decimal(7), Decimal(7)], dtype=pl.Decimal(38, 0)))
        assert "only once on the right" in str(refused(left, narrow, keys=["code"], expect="many_to_one"))

    def test_keys_of_types_that_cannot_be_compared_are_refused_for_their_types_first(self) -> None:
        left = pl.DataFrame({"code": [1]})
        right = pl.DataFrame({"code": ["1", "1"], "rate": [0.1, 0.2]})
        with pytest.raises(ConfigError, match="cannot be\\s+compared"):
            run(left, right, keys=["code"], expect="many_to_one")


class TestNoRows:
    @pytest.mark.parametrize("expect", ["one_to_one", "many_to_one", "one_to_many"])
    @pytest.mark.parametrize(("left_rows", "right_rows"), [(0, 2), (2, 0), (0, 0)])
    def test_an_empty_side_passes(self, expect: str, left_rows: int, right_rows: int) -> None:
        left = invoices(["Partner A", "Partner B"][:left_rows])
        right = rates(["Partner A", "Partner B"][:right_rows])
        assert run(left, right, keys=["partner"], expect=expect)["joined"].height == 0

    def test_an_empty_left_does_not_excuse_repeats_on_the_right(self) -> None:
        assert "only once on the right" in str(refused(invoices([]), rates(["Partner A", "Partner A"]), keys=["partner"], expect="many_to_one"))


class TestSettingsRefused:
    def test_expect_with_a_cross_join_is_refused_naming_max_right_rows(self) -> None:
        with pytest.raises(ConfigError) as caught:
            run(invoices(["Partner A"]), rates(["Partner A"]), how="cross", max_right_rows=5, expect="many_to_one")
        message = str(caught.value)
        assert "'expect'" in message and "'how: cross'" in message and "'max_right_rows'" in message

    def test_a_relationship_the_tool_does_not_offer_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="'expect'"):
            run(invoices(["Partner A"]), rates(["Partner A"]), keys=["partner"], expect="many_to_many")
