"""write_pdf: a column's alignment, a table's position across the page, and letterhead label style.

Each test measures where text lands on the drawn page: its left edge, and its right edge worked out
from the font's own letter widths.

The rules pinned here, each with its mirror:

- 'align: [{column, align}]' lines a column's cells and its heading up left, center or right;
  without it text lines up left and numbers right, as before. A column rule beats a type rule.
- 'position: center | right' places a table narrower than the page across it; left out, left.
- The letterhead's 'label_style' makes labels plain and sets them against their values; left out,
  labels are bold and lined up left.
- An align rule with both or neither of column and type, a column the block does not draw, and
  'align' or 'position' on a text block, are refused.
"""

from pathlib import Path
from typing import Any

import polars as pl
import pytest
from pypdf import PdfReader

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.write_pdf import WritePdf

FIGURES = pl.DataFrame({"line": ["Sales", "Rate", "Note"], "figure": ["1,171,095.00", "30.0%", "-"], "amount": [1.5, 22.25, 333.0]})
WIDTHS = [{"column": "line", "inches": 2.5}, {"column": "figure", "inches": 1.2}, {"column": "amount", "inches": 1.0}]
FORMATS = [{"column": "amount", "decimals": 2}]


def draw(tmp_path: Path, frames: dict[str, pl.DataFrame] | None = None, **settings: Any) -> Path:
    block = {"kind": "table", "port": "rows", "widths": WIDTHS, "formats": FORMATS, **settings.pop("block", {})}
    path = tmp_path / "a.pdf"
    run_tool(WritePdf(), Ports(frames or {"rows": FIGURES}), {"path": str(path), "overwrite": True, "blocks": [block], **settings})
    return path


def edges(path: Path) -> dict[str, tuple[float, float, str]]:
    """Each piece of text on the first page: its left edge, its right edge, and its font."""
    from reportlab.pdfbase.pdfmetrics import stringWidth

    found: dict[str, tuple[float, float, str]] = {}

    def visit(text: str, cm: Any, tm: Any, font: Any, size: Any) -> None:
        if text.strip() and font is not None:
            name = str(font.get("/BaseFont", "")).lstrip("/")
            left = float(cm[4]) + float(tm[4])
            found[text.strip()] = (round(left, 2), round(left + stringWidth(text.strip(), name, float(size)), 2), name)

    PdfReader(path).pages[0].extract_text(visitor_text=visit)
    return found


class TestColumnAlignment:
    def test_right_puts_every_cell_and_the_heading_flush_right_and_left_out_text_lines_up_left(self, tmp_path: Path) -> None:
        cells = ("1,171,095.00", "30.0%", "-", "figure")
        plain = edges(draw(tmp_path))
        assert len({plain[text][0] for text in cells}) == 1, "text lines up left by default"
        right = edges(draw(tmp_path, block={"align": [{"column": "figure", "align": "right"}]}))
        assert len({right[text][1] for text in cells}) == 1, "every right edge, the heading's too, is the column's"
        assert len({right[text][0] for text in cells}) == 4

    def test_center_puts_each_cells_middle_in_one_place(self, tmp_path: Path) -> None:
        found = edges(draw(tmp_path, block={"align": [{"column": "figure", "align": "center"}]}))
        middles = {round((found[text][0] + found[text][1]) / 2, 1) for text in ("1,171,095.00", "30.0%", "-", "figure")}
        assert len(middles) == 1

    def test_numbers_still_line_up_right_and_a_rule_can_move_them_left(self, tmp_path: Path) -> None:
        numbers = ("1.50", "22.25", "333.00")
        assert len({edges(draw(tmp_path))[text][1] for text in numbers}) == 1
        left = edges(draw(tmp_path, block={"align": [{"type": "Float64", "align": "left"}]}))
        assert len({left[text][0] for text in numbers}) == 1

    def test_a_column_rule_beats_a_type_rule_whichever_comes_first(self, tmp_path: Path) -> None:
        rules = [{"column": "figure", "align": "right"}, {"type": "String", "align": "center"}]
        found = edges(draw(tmp_path, block={"align": rules}))
        assert len({found[text][1] for text in ("1,171,095.00", "30.0%", "-")}) == 1
        middles = {round((found[text][0] + found[text][1]) / 2, 1) for text in ("Sales", "Rate", "Note")}
        assert len(middles) == 1, "the type rule still centres 'line'"


class TestPosition:
    # The page leaves 7.5 inches inside its margins, less the frame's 6 points each side; the table is 4.7 inches.
    SPARE = 7.5 * 72 - 12 - 4.7 * 72

    @pytest.mark.parametrize(("position", "share"), [(None, 0), ("left", 0), ("center", 0.5), ("right", 1)])
    def test_a_narrow_table_sits_left_center_or_right(self, tmp_path: Path, position: str | None, share: float) -> None:
        block = {"position": position} if position else {}
        # The margin, then the frame's 6 points and the cell's 6 points before the first text.
        assert edges(draw(tmp_path, block=block))["Sales"][0] == pytest.approx(0.5 * 72 + 12 + share * self.SPARE, abs=0.05)


class TestLetterheadLabels:
    HEADER = pl.DataFrame({"invoice": ["A-1001"], "date": ["2026-11-30"]})

    def letterhead(self, tmp_path: Path, **style: Any) -> dict[str, tuple[float, float, str]]:
        fields = [{"label": "Invoice:", "column": "invoice"}, {"label": "Date:", "column": "date"}]
        heading = {"port": "header", "fields": fields, **({"label_style": style} if style else {})}
        return edges(draw(tmp_path, {"rows": FIGURES, "header": self.HEADER}, letterhead=heading))

    def test_labels_are_bold_and_line_up_left_unless_told_otherwise(self, tmp_path: Path) -> None:
        plain = self.letterhead(tmp_path)
        assert plain["Invoice:"][2] == plain["Date:"][2] == "Helvetica-Bold"
        assert plain["Invoice:"][0] == plain["Date:"][0]
        styled = self.letterhead(tmp_path, bold=False, align="right")
        assert styled["Invoice:"][2] == styled["Date:"][2] == "Helvetica"
        assert styled["Invoice:"][1] == styled["Date:"][1], "each label ends against its value"
        assert styled["Invoice:"][0] != styled["Date:"][0]


class TestRefusals:
    @pytest.mark.parametrize(
        ("block", "says"),
        [
            pytest.param({"align": [{"align": "right"}]}, "neither", id="no_aim"),
            pytest.param({"align": [{"column": "figure", "type": "String", "align": "right"}]}, "both", id="two_aims"),
            pytest.param({"align": [{"column": "missing", "align": "right"}]}, "does not draw", id="not_drawn"),
        ],
    )
    def test_an_align_rule_that_cannot_work_is_refused(self, tmp_path: Path, block: dict[str, Any], says: str) -> None:
        with pytest.raises(ConfigError, match=says):
            draw(tmp_path, block=block)

    @pytest.mark.parametrize("setting", [{"position": "center"}, {"align": [{"column": "text", "align": "right"}]}], ids=["position", "align"])
    def test_on_a_text_block_they_are_refused(self, tmp_path: Path, setting: dict[str, Any]) -> None:
        config = {"path": str(tmp_path / "t.pdf"), "blocks": [{"kind": "text", "port": "notes", **setting}]}
        with pytest.raises(ConfigError, match="text block"):
            run_tool(WritePdf(), Ports({"notes": pl.DataFrame({"text": ["Hello"]})}), config)
