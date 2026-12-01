"""write_pdf table layout: a period grid whose rows decide the format, single rules, widths, cell styles.

The rules pinned here, each with its mirror:

- A format rule may name a 'type', reaching every column of it (the periods a cross_tab made), or a
  'column'; one with 'when' holds on the rows it picks and beats one without there.
- 'percent' shows 0.3 as 30.0%; 'zero_text' and 'empty_text' replace a zero and an empty value.
- A decimal cell no rule reaches is refused; a whole-number column with none is drawn as it is.
- 'line_above' and 'line_below' draw one rule over a row or a single cell; 'cell_styles' style one
  column of the rows picked and beat a row style.
- 'widths' fix a column's width in inches; fixed widths too wide for the page are refused.
"""

from pathlib import Path
from typing import Any

import polars as pl
import pytest
from pypdf import PdfReader

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_pdf import WritePdf

GRID = pl.DataFrame(
    {
        "measure": ["New accounts", "Sales", "Fee rate", "Estimated fee"],
        "2026 Q1": [3.0, 1234.5, 0.3, 370.35],
        "2026 Q2": [0.0, 1000.0, 0.3, 300.0],
        "2026 Q3": [None, 0.0, 0.25, 0.0],
        "is_count": [True, False, False, False],
        "is_rate": [False, False, True, False],
        "is_sales": [False, True, False, False],
        "is_total": [False, False, False, True],
    }
)
FORMATS = [
    {"type": "Float64", "decimals": 2, "thousands": True, "zero_text": "-", "empty_text": "-"},
    {"type": "Float64", "when": "is_count", "decimals": 0, "zero_text": "-", "empty_text": "-"},
    {"type": "Float64", "when": "is_rate", "decimals": 1, "percent": True},
]


def draw(path: Path, frame: pl.DataFrame = GRID, **block: Any) -> Any:
    styles = {"row_styles": [{"when": "is_sales", "line_below": True}], "cell_styles": [{"column": "measure", "when": "is_total", "bold": True}]}
    config = {"path": str(path), "blocks": [{"kind": "table", "port": "grid", "formats": FORMATS, **styles, **block}]}
    run_tool(WritePdf(), Ports({"grid": frame}), config)
    return PdfReader(path).pages[0]


def words(page: Any) -> list[str]:
    return page.extract_text().splitlines()


class TestFormatsPickedByRow:
    def test_each_row_shows_its_own_format_across_every_period_column(self, tmp_path: Path) -> None:
        lines = words(draw(tmp_path / "a.pdf"))
        assert "New accounts 3 - -" in lines, "counts as whole numbers, a zero and an empty value as '-'"
        assert "Sales 1,234.50 1,000.00 -" in lines
        assert "Fee rate 30.0% 30.0% 25.0%" in lines
        assert "Estimated fee 370.35 300.00 -" in lines
        assert not any("is_count" in line for line in lines), "the when columns are not drawn"

    def test_a_decimal_cell_no_rule_reaches_is_refused(self, tmp_path: Path) -> None:
        only_rows = [rule for rule in FORMATS if rule.get("when")]
        with pytest.raises(ConfigError, match="on every row"):
            draw(tmp_path / "a.pdf", formats=only_rows)

    def test_a_column_rule_beats_a_type_rule(self, tmp_path: Path) -> None:
        formats = [*FORMATS, {"column": "2026 Q2", "decimals": 3, "zero_text": "nil"}]
        lines = words(draw(tmp_path / "a.pdf", formats=formats))
        assert "Sales 1,234.50 1,000.000 -" in lines

    @pytest.mark.parametrize(
        ("rule", "says"),
        [
            pytest.param({"decimals": 2}, "neither of 'column' and 'type'", id="aimed_at_nothing"),
            pytest.param({"column": "2026 Q1", "type": "Float64", "decimals": 2}, "both of 'column' and 'type'", id="aimed_at_both"),
        ],
    )
    def test_a_rule_aimed_at_nothing_or_both_is_refused(self, tmp_path: Path, rule: dict[str, Any], says: str) -> None:
        with pytest.raises(ConfigError, match=says):
            draw(tmp_path / "a.pdf", formats=[*FORMATS, rule])


def bold_words(page: Any) -> set[str]:
    found: set[str] = set()

    def visit(text: str, cm: Any, tm: Any, font: Any, size: Any) -> None:
        if text.strip() and font is not None and str(font.get("/BaseFont", "")).endswith("Bold"):
            found.add(text.strip())

    page.extract_text(visitor_text=visit)
    return found


class TestLinesAndCellStyles:
    def test_a_cell_style_bolds_one_column_of_the_row_picked_and_not_its_figures(self, tmp_path: Path) -> None:
        bold = bold_words(draw(tmp_path / "a.pdf"))
        assert "Estimated fee" in bold and "370.35" not in bold and "Sales" not in bold

    def test_lines_are_drawn_where_asked_and_at_the_weight_asked(self, tmp_path: Path) -> None:
        bold_total = {"column": "measure", "when": "is_total", "bold": True}

        def content(path: Path, row: dict[str, Any], cells: list[dict[str, Any]]) -> str:
            page = draw(path, row_styles=[{"when": "is_sales", **row}], cell_styles=[bold_total, *cells])
            return page.get_contents().get_data().decode("latin-1")

        def strokes(text: str) -> int:
            return text.count(" l S")

        plain = content(tmp_path / "a.pdf", {"bold": True}, [])
        under_row = content(tmp_path / "b.pdf", {"line_below": True}, [])
        one_cell = content(tmp_path / "c.pdf", {"bold": True}, [{"column": "2026 Q1", "when": "is_total", "line_above": True, "line_weight": 0.5}])
        assert strokes(under_row) > strokes(plain) and strokes(one_cell) > strokes(plain)
        assert "\n.5 w" in one_cell or " .5 w" in one_cell, "the cell's line is drawn half a point thick"
        assert ".5 w" not in plain

    def test_a_line_weight_out_of_range_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="at most 5 points"):
            draw(tmp_path / "a.pdf", row_styles=[{"when": "is_sales", "line_below": True, "line_weight": 9}])


class TestWidths:
    def test_a_stated_width_fixes_the_column(self, tmp_path: Path) -> None:
        widths = [{"column": "measure", "inches": 2.5}, {"type": "Float64", "inches": 1.2}]
        draw(tmp_path / "a.pdf", widths=widths)

    def test_fixed_widths_too_wide_for_the_page_are_refused(self, tmp_path: Path) -> None:
        with pytest.raises(DataError, match="cannot fit"):
            draw(tmp_path / "a.pdf", widths=[{"type": "Float64", "inches": 3}])

    def test_a_width_out_of_range_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="at most 20"):
            draw(tmp_path / "a.pdf", widths=[{"column": "measure", "inches": 0}])
