"""write_excel formulas: a ref keeps the type of the column it points at, and an exact result is checked exactly.

The rules pinned here, each with its mirror:

- A ref to an exact decimal column is added to the rows as that exact decimal, so [amount] * [rate]
  over a Decimal column and a Decimal ref is worked out exactly and written; the figure checks with
  'formula_tolerance: 0'. Its mirrors: a figure one in its last place away is refused at zero
  tolerance, and a Decimal ref beside a Float64 column is refused in the same words as two such
  columns.
- A ref to a Float64 column is a float, as before, and a Float64 column times it writes; a ref to a
  whole number column stays a whole number, and meets a Decimal column exactly.
- A same-column ref of a Decimal column is exact too.
- A template cell has no column type, so a ref to one is a float, as before: beside a Decimal
  column it is refused as a float.
- An exact result is compared with an exact figure without turning either into a float, so the
  same amount held with other places is accepted at zero tolerance, where the two floats would sit
  a last place apart. A Decimal result against a Float64 figure is compared as floats, as before.
- The figure saved in a formula cell of a Decimal column is its value as held, as the nearest
  float, not one a last place away.
"""

from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

# Values whose product a float works out a last place away from the exact one:
# 429363.78 * 0.819287 is 351772.16322486 exactly, and 351772.16322486004 in floats.
AMOUNT, RATE = Decimal("429363.78"), Decimal("0.819287")
PRODUCT = AMOUNT * RATE


def decimals(values: list[Any], places: int) -> pl.Series:
    return pl.Series([Decimal(str(value)) for value in values], dtype=pl.Decimal(38, places))


def lines(fee: pl.Series, amount: pl.Series | None = None) -> pl.DataFrame:
    amount = decimals([AMOUNT, "1234.56"], 2) if amount is None else amount
    return pl.DataFrame({"amount": amount, "fee": fee})


def terms(rate: pl.Series) -> pl.DataFrame:
    return pl.DataFrame({"is_rate": [True, False], "rate": rate})


RATE_REF = [{"name": "rate", "port": "terms", "where": {"is_rate": True}, "column": "rate"}]


def config(path: Path, rule: dict[str, Any] | None = None, **lines_entry: Any) -> dict[str, Any]:
    rule = rule or {"column": "fee", "value": "[amount] * [rate]", "refs": RATE_REF}
    return {
        "path": str(path),
        "sheets": [{"port": "lines", "sheet": "Lines", "formulas": [rule], **lines_entry}, {"port": "terms", "sheet": "Terms"}],
    }


def write(frames: dict[str, pl.DataFrame], settings: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), settings)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], settings: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, settings)
    return str(caught.value)


def cell(path: Path, sheet: str, address: str, *, saved: bool = False) -> Any:
    return openpyxl.load_workbook(path, data_only=saved)[sheet][address].value


def exact_fees(places: int) -> pl.Series:
    return decimals([PRODUCT, Decimal("1234.56") * RATE], places)


class TestADecimalRef:
    def test_a_decimal_ref_times_a_decimal_column_is_written_and_checks_exactly(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        write({"lines": lines(exact_fees(8)), "terms": terms(decimals([RATE, "0.5"], 6))}, config(path, formula_tolerance=0))
        assert [cell(path, "Lines", f"B{row}") for row in (2, 3)] == ["=A2*'Terms'!$B$2", "=A3*'Terms'!$B$2"]
        assert cell(path, "Lines", "B2", saved=True) == float(PRODUCT)

    def test_a_figure_one_in_its_last_place_away_is_refused_at_zero_tolerance(self, tmp_path: Path) -> None:
        off = decimals([PRODUCT + Decimal("0.00000001"), Decimal("1234.56") * RATE], 8)
        message = refusal(DataError, {"lines": lines(off), "terms": terms(decimals([RATE, "0.5"], 6))}, config(tmp_path / "a.xlsx", formula_tolerance=0))
        assert "351772.16322486" in message and "351772.16322487" in message
        assert not (tmp_path / "a.xlsx").exists()

    def test_the_same_amount_held_with_more_places_is_accepted_at_zero_tolerance(self, tmp_path: Path) -> None:
        # Held with 12 places, the figure turns into a float a last place away from the 8-place result's.
        assert exact_fees(12).cast(pl.Float64)[0] != exact_fees(8).cast(pl.Float64)[0]
        path = tmp_path / "a.xlsx"
        write({"lines": lines(exact_fees(12)), "terms": terms(decimals([RATE, "0.5"], 6))}, config(path, formula_tolerance=0))
        assert cell(path, "Lines", "B2", saved=True) == float(PRODUCT), "saved as held, not as the float a last place away"

    def test_a_decimal_ref_beside_a_float_column_is_refused_as_two_such_columns_are(self, tmp_path: Path) -> None:
        floats = pl.Series([float(AMOUNT), 1234.56])
        by_ref = refusal(ConfigError, {"lines": lines(floats * float(RATE), floats), "terms": terms(decimals([RATE, "0.5"], 6))}, config(tmp_path / "a.xlsx"))
        two_columns = lines(floats * float(RATE), floats).with_columns(decimals([RATE, RATE], 6).alias("rate"))
        rule = {"column": "fee", "value": "[amount] * [rate]"}
        by_column = refusal(ConfigError, {"lines": two_columns, "terms": terms(decimals([RATE, "0.5"], 6))}, config(tmp_path / "a.xlsx", rule))
        assert "an exact decimal" in by_ref and "a float" in by_ref
        assert by_ref == by_column

    def test_a_same_column_ref_of_a_decimal_column_is_exact(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        frame = pl.DataFrame({"name": ["base", "share"], "is_base": [True, False], "amount": decimals([AMOUNT, PRODUCT], 8)})
        rule = {"column": "amount", "when": "is_share", "value": "[base] * 0.819287", "refs": [{"name": "base", "same_column": True, "where": {"is_base": True}}]}
        frame = frame.with_columns((pl.col("name") == "share").alias("is_share"))
        write({"lines": frame, "terms": terms(decimals([RATE, "0.5"], 6))}, config(path, rule, formula_tolerance=0))
        assert cell(path, "Lines", "C3") == "='Lines'!$C$2*0.819287"
        assert cell(path, "Lines", "C3", saved=True) == float(PRODUCT)


class TestOtherRefsKeepTheirType:
    def test_a_float_ref_times_a_float_column_is_unchanged(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        amount = pl.Series([1234.56, 99.0])
        write({"lines": lines(amount * 0.25, amount), "terms": terms(pl.Series([0.25, 0.5]))}, config(path))
        assert cell(path, "Lines", "B2") == "=A2*'Terms'!$B$2"
        assert cell(path, "Lines", "B2", saved=True) == 308.64

    def test_a_float_ref_beside_a_decimal_column_is_refused_as_before(self, tmp_path: Path) -> None:
        message = refusal(ConfigError, {"lines": lines(exact_fees(8)), "terms": terms(pl.Series([0.819287, 0.5]))}, config(tmp_path / "a.xlsx"))
        assert "an exact decimal" in message and "a float" in message

    def test_a_whole_number_ref_stays_whole_and_meets_a_decimal_column_exactly(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        fees = decimals([AMOUNT * 3, Decimal("1234.56") * 3], 2)
        write({"lines": lines(fees), "terms": terms(pl.Series([3, 4], dtype=pl.Int64))}, config(path, formula_tolerance=0))
        assert cell(path, "Lines", "B3") == "=A3*'Terms'!$B$2"
        assert cell(path, "Lines", "B3", saved=True) == 3703.68

    def test_a_whole_number_ref_times_a_whole_number_column(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        frame = pl.DataFrame({"amount": [1000, 4000], "fee": [3000, 12000]})
        write({"lines": frame, "terms": terms(pl.Series([3, 4]))}, config(path, formula_tolerance=0))
        assert cell(path, "Lines", "B3", saved=True) == 12000


class TestATemplateCellRefIsAFloat:
    def template(self, tmp_path: Path, figure: float) -> Path:
        book = openpyxl.Workbook()
        book.active.title = "Rates"
        book["Rates"]["B2"] = figure
        path = tmp_path / "template.xlsx"
        book.save(path)
        return path

    def settings(self, tmp_path: Path, figure: float) -> dict[str, Any]:
        rule = {"column": "fee", "value": "[amount] * [rate]", "refs": [{"name": "rate", "template_cell": "'Rates'!B2"}]}
        return {"path": str(tmp_path / "a.xlsx"), "template": str(self.template(tmp_path, figure)), "sheets": [{"port": "lines", "sheet": "Lines", "formulas": [rule]}]}

    def test_beside_a_float_column_it_is_written_as_before(self, tmp_path: Path) -> None:
        amount = pl.Series([1234.56, 99.0])
        write({"lines": lines(amount * 0.25, amount)}, self.settings(tmp_path, 0.25))
        assert cell(tmp_path / "a.xlsx", "Lines", "B2") == "=A2*'Rates'!$B$2"

    def test_beside_a_decimal_column_it_is_refused_as_a_float(self, tmp_path: Path) -> None:
        message = refusal(ConfigError, {"lines": lines(exact_fees(8))}, self.settings(tmp_path, float(RATE)))
        assert "an exact decimal" in message and "a float" in message


class TestAnExactResultAgainstAFloatFigure:
    def test_is_compared_as_floats_as_before(self, tmp_path: Path) -> None:
        path = tmp_path / "a.xlsx"
        frame = lines(pl.Series([float(PRODUCT), float(Decimal("1234.56") * RATE)]))
        write({"lines": frame, "terms": terms(decimals([RATE, "0.5"], 6))}, config(path))
        assert cell(path, "Lines", "B2", saved=True) == float(PRODUCT)

    def test_a_float_figure_off_by_more_than_the_tolerance_is_refused(self, tmp_path: Path) -> None:
        frame = lines(pl.Series([float(PRODUCT) + 0.01, float(Decimal("1234.56") * RATE)]))
        assert "would write =A2*'Terms'!$B$2" in refusal(DataError, {"lines": frame, "terms": terms(decimals([RATE, "0.5"], 6))}, config(tmp_path / "a.xlsx"))
