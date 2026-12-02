"""write_pdf: per-document columns, headings, an empty run, fitted widths, the logo's size and titles.

The rules pinned here, each with its mirror:

- 'drop_empty_columns' leaves a column out of one document's table when it is empty (null, or blank
  text) on every one of that document's rows; another document keeps it, a column with one value is
  kept, and a column the rules do not reach is kept however empty. A 'type' rule reaches only its
  type. Rules for a dropped column are skipped and the columns to its right take its styles' places.
  A 'column' rule for a column the block does not draw is refused, with rows or without.
- 'heading_labels' and 'heading_labels_from' draw a label in place of a name; a column with none keeps
  its name, two columns may share one. A labels port with the 'file_name_from' column is split per
  document; one without gives every document all its rows. A label for a column not drawn, two
  labels for one column in one document, and a label with 'blank_headings' are refused; one label
  per document for the same column is not.
- 'blank_headings' empties only the headings listed.
- 'heading_style' changes only what it states: left out, the heading row is bold, at the table's
  size, with a line under it. A stated size shrinks with a table drawn smaller.
- 'allow_empty' with no rows writes nothing, still clears, and hands on one 'skipped' row; without
  it the run stops. Every column is still checked. It needs 'file_name_from'.
- 'widths_fit: shrink' narrows the stated widths by one factor to fit; widths that fit are left as
  they are, and 'refuse' still refuses.
- 'logo_width' or 'logo_height' alone keeps the logo's shape; both set both; left out, 0.75 inches tall.
- 'title_style' changes the title's size and bold; left out, 12 points bold.
- The same rows give the same bytes with every new setting.
"""

import re
import struct
import zlib
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from pypdf import PdfReader

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_pdf import WritePdf

GRID = pl.DataFrame(
    {
        "partner": ["Partner A", "Partner A", "Partner B", "Partner B"],
        "line": ["Sales", "Fee", "Sales", "Fee"],
        "2026-Q1": [1234.56, 123.46, None, None],
        "2026-Q2": [1000.0, 100.0, None, None],
        "2026-Q3": [800.0, 80.0, 500.0, 50.0],
    }
)
FORMATS = [{"type": "Float64", "decimals": 2}]


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> pl.DataFrame:
    return run_tool(WritePdf(), Ports(frames), config)["written"]


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def lines(path: Path) -> list[str]:
    return "\n".join(page.extract_text() for page in PdfReader(path).pages).splitlines()


def runs(path: Path) -> list[tuple[str, str, float, float]]:
    """Each piece of text drawn on the first page: the text, its font, its size and its left edge."""
    found: list[tuple[str, str, float, float]] = []

    def visit(text: str, cm: Any, tm: Any, font: Any, size: Any) -> None:
        if text.strip() and font is not None:
            found.append((text.strip(), str(font.get("/BaseFont", "")), float(size), float(cm[4]) + float(tm[4])))

    PdfReader(path).pages[0].extract_text(visitor_text=visit)
    return found


def content(path: Path) -> str:
    return PdfReader(path).pages[0].get_contents().get_data().decode("latin-1")


def per_partner(path: Path, **block: Any) -> dict[str, Any]:
    return {
        "path": str(path / "s_*.pdf"),
        "file_name_from": "partner",
        "blocks": [{"kind": "table", "port": "grid", "formats": FORMATS, **block}],
    }


def one(path: Path, **block: Any) -> dict[str, Any]:
    return {"path": str(path / "s.pdf"), "blocks": [{"kind": "table", "port": "grid", "formats": FORMATS, **block}]}


A_ONLY = GRID.filter(pl.col("partner") == "Partner A").drop("partner")
B_ONLY = GRID.filter(pl.col("partner") == "Partner B").drop("partner")


class TestDropEmptyColumns:
    def test_each_document_leaves_out_its_own_empty_columns(self, tmp_path: Path) -> None:
        write({"grid": GRID}, per_partner(tmp_path, drop_empty_columns=[{"type": "Float64"}]))
        a, b = lines(tmp_path / "s_Partner A.pdf"), lines(tmp_path / "s_Partner B.pdf")
        assert "line 2026-Q1 2026-Q2 2026-Q3" in a and "Sales 1,234.56 1,000.00 800.00" in a
        assert "line 2026-Q3" in b and "Sales 500.00" in b

    def test_without_the_rule_the_empty_columns_are_drawn(self, tmp_path: Path) -> None:
        write({"grid": GRID}, per_partner(tmp_path))
        assert "line 2026-Q1 2026-Q2 2026-Q3" in lines(tmp_path / "s_Partner B.pdf")

    def test_a_column_rule_reaches_only_its_column(self, tmp_path: Path) -> None:
        write({"grid": GRID}, per_partner(tmp_path, drop_empty_columns=[{"column": "2026-Q1"}]))
        assert "line 2026-Q2 2026-Q3" in lines(tmp_path / "s_Partner B.pdf")

    def test_a_type_rule_reaches_only_its_type(self, tmp_path: Path) -> None:
        frame = B_ONLY.with_columns(pl.lit(None, dtype=pl.String).alias("note"))
        write({"grid": frame}, one(tmp_path, drop_empty_columns=[{"type": "Float64"}]))
        assert "line 2026-Q3 note" in lines(tmp_path / "s.pdf")

    def test_blank_text_is_empty_and_one_value_keeps_the_column(self, tmp_path: Path) -> None:
        blank = B_ONLY.with_columns(pl.Series("note", ["  ", None]))
        write({"grid": blank}, one(tmp_path, drop_empty_columns=[{"column": "note"}]))
        assert "line 2026-Q1 2026-Q2 2026-Q3" in lines(tmp_path / "s.pdf")
        some = B_ONLY.with_columns(pl.Series("note", ["  ", "late"]))
        write({"grid": some}, one(tmp_path, drop_empty_columns=[{"column": "note"}]) | {"overwrite": True})
        assert "line 2026-Q1 2026-Q2 2026-Q3 note" in lines(tmp_path / "s.pdf")

    def test_rules_for_a_dropped_column_are_skipped_and_the_next_column_keeps_its_own(self, tmp_path: Path) -> None:
        config = one(
            tmp_path,
            drop_empty_columns=[{"type": "Float64"}],
            widths=[{"column": "2026-Q1", "inches": 3}],
            cell_styles=[{"column": "2026-Q1", "font_colour": "#FF0000"}, {"column": "2026-Q3", "bold": True}],
        )
        write({"grid": B_ONLY}, config)
        fonts = {text: font for text, font, _, _ in runs(tmp_path / "s.pdf")}
        assert fonts["500.00"].endswith("Helvetica-Bold"), "the bold lands on 2026-Q3, now the second column"
        assert not fonts["Sales"].endswith("Bold"), "and not on the column that moved into 2026-Q1's place"
        assert "1 0 0 rg" not in content(tmp_path / "s.pdf"), "the dropped column's colour is not drawn"

    def test_a_column_rule_for_a_column_not_drawn_is_refused_with_rows_or_without(self, tmp_path: Path) -> None:
        for frame in (B_ONLY, B_ONLY.head(0)):
            config = one(tmp_path, drop_empty_columns=[{"column": "2026-Q4"}], allow_empty=True)
            assert "'drop_empty_columns' for '2026-Q4'" in refusal(ConfigError, {"grid": frame}, config)
        assert not (tmp_path / "s.pdf").exists()

    def test_dropping_every_column_is_refused(self, tmp_path: Path) -> None:
        frame = B_ONLY.select("2026-Q1", "2026-Q2")
        assert "no columns" in refusal(DataError, {"grid": frame}, one(tmp_path, drop_empty_columns=[{"type": "Float64"}]))

    def test_a_dropped_decimal_column_still_needs_a_format(self, tmp_path: Path) -> None:
        config = one(tmp_path, drop_empty_columns=[{"type": "Float64"}], formats=[{"column": "2026-Q3", "decimals": 2}])
        assert "'formats' rule" in refusal(ConfigError, {"grid": B_ONLY}, config)

    @pytest.mark.parametrize(
        ("rule", "says"),
        [
            pytest.param({}, "neither", id="aimed_at_nothing"),
            pytest.param({"column": "line", "type": "String"}, "both", id="aimed_at_both"),
        ],
    )
    def test_a_rule_aimed_at_nothing_or_both_is_refused(self, tmp_path: Path, rule: dict[str, Any], says: str) -> None:
        assert says in refusal(ConfigError, {"grid": B_ONLY}, one(tmp_path, drop_empty_columns=[rule]))


LABELS = pl.DataFrame({"column": ["2026-Q1", "2026-Q2", "2026-Q3"], "label": ["Jan-Mar", "Apr-Jun", "Jul-Sep"]})


class TestHeadingLabels:
    def test_a_label_replaces_the_name_and_a_column_with_none_keeps_its_name(self, tmp_path: Path) -> None:
        write({"grid": A_ONLY}, one(tmp_path, heading_labels=[{"column": "line", "label": "Item"}]))
        assert "Item 2026-Q1 2026-Q2 2026-Q3" in lines(tmp_path / "s.pdf")

    def test_two_columns_may_share_a_label(self, tmp_path: Path) -> None:
        labels = [{"column": "2026-Q1", "label": "Quarter"}, {"column": "2026-Q2", "label": "Quarter"}]
        write({"grid": A_ONLY}, one(tmp_path, heading_labels=labels))
        assert "line Quarter Quarter 2026-Q3" in lines(tmp_path / "s.pdf")

    def test_a_labels_port_without_the_file_column_labels_every_document(self, tmp_path: Path) -> None:
        config = per_partner(tmp_path, heading_labels_from="labels", drop_empty_columns=[{"type": "Float64"}])
        write({"grid": GRID, "labels": LABELS}, config)
        assert "line Jan-Mar Apr-Jun Jul-Sep" in lines(tmp_path / "s_Partner A.pdf")
        assert "line Jul-Sep" in lines(tmp_path / "s_Partner B.pdf")

    def test_a_labels_port_with_the_file_column_is_split_per_document(self, tmp_path: Path) -> None:
        labels = pl.DataFrame({"partner": ["Partner A", "Partner B"], "column": ["2026-Q3", "2026-Q3"], "label": ["Q3 for A", "Q3 for B"]})
        write({"grid": GRID, "labels": labels}, per_partner(tmp_path, heading_labels_from="labels"))
        assert "line 2026-Q1 2026-Q2 Q3 for A" in lines(tmp_path / "s_Partner A.pdf")
        assert "line 2026-Q1 2026-Q2 Q3 for B" in lines(tmp_path / "s_Partner B.pdf")

    def test_two_labels_for_one_column_in_one_document_are_refused(self, tmp_path: Path) -> None:
        labels = pl.DataFrame({"partner": ["Partner A", "Partner A"], "column": ["2026-Q3", "2026-Q3"], "label": ["x", "y"]})
        assert "two labels for one column" in refusal(DataError, {"grid": GRID, "labels": labels}, per_partner(tmp_path, heading_labels_from="labels"))
        assert list(tmp_path.glob("*.pdf")) == []

    def test_a_port_label_and_a_written_label_for_one_column_are_refused(self, tmp_path: Path) -> None:
        config = one(tmp_path, heading_labels_from="labels", heading_labels=[{"column": "2026-Q1", "label": "Q1"}])
        assert "two labels for one column" in refusal(DataError, {"grid": A_ONLY, "labels": LABELS}, config)

    def test_two_written_labels_for_one_column_are_refused(self, tmp_path: Path) -> None:
        labels = [{"column": "line", "label": "Item"}, {"column": "line", "label": "Line"}]
        assert "two 'heading_labels'" in refusal(ConfigError, {"grid": A_ONLY}, one(tmp_path, heading_labels=labels))

    def test_a_label_for_a_column_not_drawn_is_refused(self, tmp_path: Path) -> None:
        written = one(tmp_path, heading_labels=[{"column": "2026-Q4", "label": "Oct-Dec"}], allow_empty=True)
        for frame in (A_ONLY, A_ONLY.head(0)):
            assert "'heading_labels' for '2026-Q4'" in refusal(ConfigError, {"grid": frame}, written)
        extra = pl.concat([LABELS, pl.DataFrame({"column": ["2026-Q4"], "label": ["Oct-Dec"]})])
        assert "'2026-Q4'" in refusal(DataError, {"grid": A_ONLY, "labels": extra}, one(tmp_path, heading_labels_from="labels"))

    @pytest.mark.parametrize(
        ("labels", "says"),
        [
            pytest.param(pl.DataFrame({"column": ["line"]}), "column(s) label", id="no_label_column"),
            pytest.param(pl.DataFrame({"column": ["line"], "label": [1]}), "to hold text", id="a_label_not_text"),
            pytest.param(pl.DataFrame({"column": ["line"], "label": [None]}, schema={"column": pl.String, "label": pl.String}), "no 'label'", id="an_empty_label"),
        ],
    )
    def test_a_labels_port_of_the_wrong_shape_is_refused(self, tmp_path: Path, labels: pl.DataFrame, says: str) -> None:
        assert says in refusal((ConfigError, DataError), {"grid": A_ONLY, "labels": labels}, one(tmp_path, heading_labels_from="labels"))  # type: ignore[arg-type]

    def test_a_label_and_a_blank_heading_for_one_column_are_refused(self, tmp_path: Path) -> None:
        both = one(tmp_path, heading_labels=[{"column": "line", "label": "Item"}], blank_headings=["line"])
        assert "labelled and left empty" in refusal(ConfigError, {"grid": A_ONLY}, both)
        from_port = one(tmp_path, heading_labels_from="labels", blank_headings=["2026-Q1"])
        assert "'blank_headings' leaves empty" in refusal(DataError, {"grid": A_ONLY, "labels": LABELS}, from_port)

    def test_the_data_keeps_its_names(self, tmp_path: Path) -> None:
        frame = A_ONLY.clone()
        write({"grid": frame}, one(tmp_path, heading_labels=[{"column": "line", "label": "Item"}]))
        assert frame.columns == A_ONLY.columns


class TestBlankHeadingsAndHeadingStyle:
    def test_only_the_listed_headings_are_empty(self, tmp_path: Path) -> None:
        write({"grid": A_ONLY}, one(tmp_path, blank_headings=["line", "2026-Q2"]))
        drawn = lines(tmp_path / "s.pdf")
        assert "2026-Q1 2026-Q3" in drawn and not any("line" in text or "2026-Q2" in text for text in drawn)

    def test_a_blank_heading_for_a_column_not_drawn_is_refused(self, tmp_path: Path) -> None:
        assert "'blank_headings' for 'note'" in refusal(ConfigError, {"grid": A_ONLY}, one(tmp_path, blank_headings=["note"]))

    def test_left_out_the_heading_row_is_bold_at_the_tables_size_with_a_line_under_it(self, tmp_path: Path) -> None:
        write({"grid": A_ONLY}, one(tmp_path))
        heading = {text: (font, size) for text, font, size, _ in runs(tmp_path / "s.pdf")}
        assert heading["line"] == ("/Helvetica-Bold", 9.0)
        assert content(tmp_path / "s.pdf").count(" l S") == 1, "one line, under the headings"

    def test_each_heading_setting_changes_only_its_own_part(self, tmp_path: Path) -> None:
        write({"grid": A_ONLY}, one(tmp_path, heading_style={"bold": False, "size": 11, "line_below": False}))
        heading = {text: (font, size) for text, font, size, _ in runs(tmp_path / "s.pdf")}
        assert heading["line"] == ("/Helvetica", 11.0) and heading["Sales"] == ("/Helvetica", 9.0)
        assert " l S" not in content(tmp_path / "s.pdf")
        write({"grid": A_ONLY}, one(tmp_path, heading_style={"size": 11}) | {"overwrite": True})
        heading = {text: (font, size) for text, font, size, _ in runs(tmp_path / "s.pdf")}
        assert heading["line"] == ("/Helvetica-Bold", 11.0) and content(tmp_path / "s.pdf").count(" l S") == 1

    @pytest.mark.parametrize(
        "setting",
        [
            pytest.param({"heading_style": {"bold": False}}, id="heading_style"),
            pytest.param({"blank_headings": ["line"]}, id="blank_headings"),
            pytest.param({"heading_labels": [{"column": "line", "label": "Item"}]}, id="heading_labels"),
        ],
    )
    def test_a_heading_setting_with_headings_off_is_refused(self, tmp_path: Path, setting: dict[str, Any]) -> None:
        assert "'headings: false'" in refusal(ConfigError, {"grid": A_ONLY}, one(tmp_path, headings=False, **setting))

    @pytest.mark.parametrize(
        "setting",
        [
            pytest.param({"drop_empty_columns": [{"column": "text"}]}, id="drop_empty_columns"),
            pytest.param({"heading_labels_from": "labels"}, id="heading_labels_from"),
            pytest.param({"widths_fit": "shrink"}, id="widths_fit"),
        ],
    )
    def test_a_table_setting_on_a_text_block_is_refused(self, tmp_path: Path, setting: dict[str, Any]) -> None:
        frames = {"notes": pl.DataFrame({"text": ["Thank you."]})} | ({"labels": LABELS} if "heading_labels_from" in setting else {})
        config = {"path": str(tmp_path / "s.pdf"), "blocks": [{"kind": "text", "port": "notes", **setting}]}
        assert "for a table" in refusal(ConfigError, frames, config)

    def test_a_stated_heading_size_shrinks_with_a_table_drawn_smaller(self, tmp_path: Path) -> None:
        wide = pl.DataFrame({f"a long column heading {index}": ["some text in a cell"] for index in range(5)})
        config = {"path": str(tmp_path / "w.pdf"), "blocks": [{"kind": "table", "port": "grid", "heading_style": {"size": 9}}]}
        write({"grid": wide}, config)
        sizes = {size for _, _, size, _ in runs(tmp_path / "w.pdf")}
        assert len(sizes) == 1 and sizes.pop() < 9, "the heading, stated at the table's size, stays at the table's size"

    def test_a_heading_size_out_of_range_is_refused(self, tmp_path: Path) -> None:
        assert "6 to 40" in refusal(ConfigError, {"grid": A_ONLY}, one(tmp_path, heading_style={"size": 80}))


class TestAllowEmpty:
    def empty(self) -> dict[str, pl.DataFrame]:
        return {"grid": GRID.head(0)}

    def test_no_rows_writes_nothing_and_hands_on_one_skipped_row(self, tmp_path: Path) -> None:
        receipt = write(self.empty(), per_partner(tmp_path) | {"allow_empty": True})
        assert receipt.rows() == [(str(tmp_path / "s_*.pdf"), "skipped")]
        assert list(tmp_path.iterdir()) == []

    def test_without_it_no_rows_stops_the_run(self, tmp_path: Path) -> None:
        assert "allow_empty: true" in refusal(DataError, self.empty(), per_partner(tmp_path))

    def test_it_still_clears_matching_files_and_otherwise_refuses_to_leave_them(self, tmp_path: Path) -> None:
        (tmp_path / "s_Partner Z.pdf").write_bytes(b"%PDF-old")
        assert "refuses to write beside" in refusal(ConfigError, self.empty(), per_partner(tmp_path) | {"allow_empty": True})
        assert (tmp_path / "s_Partner Z.pdf").exists()
        write(self.empty(), per_partner(tmp_path) | {"allow_empty": True, "clear_matching_files": True})
        assert not (tmp_path / "s_Partner Z.pdf").exists()

    def test_with_rows_it_writes_as_usual(self, tmp_path: Path) -> None:
        receipt = write({"grid": GRID}, per_partner(tmp_path) | {"allow_empty": True})
        assert receipt["status"].to_list() == ["written", "written"]

    def test_the_columns_are_still_checked(self, tmp_path: Path) -> None:
        config = per_partner(tmp_path, formats=[{"column": "2026-Q4", "decimals": 2}]) | {"allow_empty": True}
        assert "'formats' for '2026-Q4'" in refusal(ConfigError, self.empty(), config)
        letterhead = {"letterhead": {"port": "header", "fields": [{"label": "Invoice", "column": "invoice"}]}}
        header = pl.DataFrame({"partner": []}, schema={"partner": pl.String})
        assert "column(s) invoice" in refusal(ConfigError, {**self.empty(), "header": header}, per_partner(tmp_path) | {"allow_empty": True} | letterhead)

    def test_without_file_name_from_it_writes_a_document_that_has_rows_and_clear_matching_files_still_needs_it(self, tmp_path: Path) -> None:
        # One file with rows is written as usual; the empty case is pinned in test_receipts_removed_and_midnight.py.
        assert write({"grid": A_ONLY}, one(tmp_path) | {"allow_empty": True})["status"].to_list() == ["written"]
        assert "only used with 'file_name_from'" in refusal(ConfigError, {"grid": A_ONLY}, one(tmp_path) | {"clear_matching_files": True, "overwrite": True})


WIDE = [{"column": "line", "inches": 2}, {"type": "Float64", "inches": 2}]


class TestWidthsFit:
    def test_shrink_narrows_every_stated_width_by_one_factor(self, tmp_path: Path) -> None:
        assert "cannot fit" in refusal(DataError, {"grid": A_ONLY}, one(tmp_path, widths=WIDE))
        assert "cannot fit" in refusal(DataError, {"grid": A_ONLY}, one(tmp_path, widths=WIDE, widths_fit="refuse"))
        write({"grid": A_ONLY}, one(tmp_path, widths=WIDE, widths_fit="shrink"))
        from reportlab.pdfbase.pdfmetrics import stringWidth

        left = {text: x for text, _, _, x in runs(tmp_path / "s.pdf")}
        right = {text: x + stringWidth(text, "Helvetica-Bold", 9) for text, x in left.items()}
        # Four 2-inch columns on 7.5 inches: each is 1.875 inches, 135 points. 'line' starts 6 points into
        # the first; a number heading ends 6 points before its column's right edge.
        assert right["2026-Q1"] - left["line"] == pytest.approx(2 * 135 - 12, abs=0.01)
        assert right["2026-Q3"] - left["line"] == pytest.approx(4 * 135 - 12, abs=0.01), "so the four fill the page's 540 points"

    def test_widths_that_fit_are_left_as_stated(self, tmp_path: Path) -> None:
        narrow = [{"column": "line", "inches": 1}, {"type": "Float64", "inches": 1}]
        write({"grid": A_ONLY}, one(tmp_path, widths=narrow))
        first = (tmp_path / "s.pdf").read_bytes()
        write({"grid": A_ONLY}, one(tmp_path, widths=narrow, widths_fit="shrink") | {"overwrite": True})
        assert (tmp_path / "s.pdf").read_bytes() == first

    def test_shrink_cannot_help_when_the_columns_without_a_width_are_too_wide(self, tmp_path: Path) -> None:
        wide = pl.DataFrame({f"a long column heading {index}": ["some text in a cell"] for index in range(12)}).with_columns(pl.lit("x").alias("short"))
        config = {"path": str(tmp_path / "w.pdf"), "blocks": [{"kind": "table", "port": "grid", "widths": [{"column": "short", "inches": 1}], "widths_fit": "shrink"}]}
        assert "cannot fit" in refusal(DataError, {"grid": wide}, config)


def png(path: Path, width: int, height: int) -> Path:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\x20\x40\x80" * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return path


class TestLogoSize:
    def drawn(self, tmp_path: Path, **size: Any) -> tuple[float, float]:
        logo = png(tmp_path / "logo.png", 40, 20)
        path = tmp_path / f"s{len(list(tmp_path.glob('*.pdf')))}.pdf"
        write({"grid": A_ONLY}, {**one(tmp_path), "path": str(path), "logo": str(logo), **size})
        found = re.search(r"([\d.]+) 0 0 ([\d.]+) 0 0 cm\s*/\S+ Do", content(path))
        assert found is not None
        return float(found.group(1)), float(found.group(2))

    def test_left_out_it_is_three_quarters_of_an_inch_tall(self, tmp_path: Path) -> None:
        assert self.drawn(tmp_path) == pytest.approx((108, 54))

    def test_one_size_keeps_the_shape_and_both_set_both(self, tmp_path: Path) -> None:
        assert self.drawn(tmp_path, logo_width=1) == pytest.approx((72, 36))
        assert self.drawn(tmp_path, logo_height=1) == pytest.approx((144, 72))
        assert self.drawn(tmp_path, logo_width=1, logo_height=1) == pytest.approx((72, 72))

    def test_a_size_with_no_logo_or_out_of_range_is_refused(self, tmp_path: Path) -> None:
        assert "no 'logo'" in refusal(ConfigError, {"grid": A_ONLY}, one(tmp_path) | {"logo_width": 1})
        logo = str(png(tmp_path / "logo.png", 40, 20))
        assert "at most 10" in refusal(ConfigError, {"grid": A_ONLY}, one(tmp_path) | {"logo": logo, "logo_height": 0})


class TestTitleStyle:
    def title(self, tmp_path: Path, **block: Any) -> tuple[str, float]:
        path = tmp_path / f"t{len(list(tmp_path.glob('*.pdf')))}.pdf"
        write({"grid": A_ONLY}, {**one(tmp_path, title="Fees by quarter", **block), "path": str(path)})
        return next((font, size) for text, font, size, _ in runs(path) if text == "Fees by quarter")

    def test_left_out_a_title_is_12_points_bold(self, tmp_path: Path) -> None:
        assert self.title(tmp_path) == ("/Helvetica-Bold", 12.0)

    def test_each_setting_changes_only_its_own_part(self, tmp_path: Path) -> None:
        assert self.title(tmp_path, title_style={"size": 16}) == ("/Helvetica-Bold", 16.0)
        assert self.title(tmp_path, title_style={"bold": False}) == ("/Helvetica", 12.0)

    def test_a_title_style_with_no_title_is_refused(self, tmp_path: Path) -> None:
        assert "no 'title'" in refusal(ConfigError, {"grid": A_ONLY}, one(tmp_path, title_style={"size": 14}))


def test_the_same_rows_give_the_same_bytes_with_every_new_setting(tmp_path: Path) -> None:
    logo = str(png(tmp_path / "logo.png", 40, 20))
    config = per_partner(
        tmp_path,
        title="Fees",
        title_style={"size": 14},
        drop_empty_columns=[{"type": "Float64"}],
        heading_labels=[{"column": "line", "label": "Item"}],
        heading_labels_from="labels",
        heading_style={"size": 10, "line_below": False},
        widths=WIDE,
        widths_fit="shrink",
    ) | {"logo": logo, "logo_width": 1.5}
    write({"grid": GRID, "labels": LABELS}, config)
    first = (tmp_path / "s_Partner A.pdf").read_bytes()
    write({"grid": GRID, "labels": LABELS}, config | {"overwrite": True})
    assert (tmp_path / "s_Partner A.pdf").read_bytes() == first
