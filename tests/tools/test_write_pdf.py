"""write_pdf: invoices and statements drawn from ports, one PDF per value if asked.

The rules pinned here, each with its mirror:

- The text drawn is exactly the ports' figures, written as each 'formats' rule says; a decimal
  column with no rule is refused, a whole number with none is drawn as it is.
- A minus sign goes before the prefix. Nulls are drawn empty. Dates are YYYY-MM-DD.
- 'file_name_from' gives one PDF per value, each with that value's rows only; a port with no rows
  for a value follows 'allow_empty'. The receipt names every file.
- A logo file that is missing is refused unless 'logo_text' is given, which is drawn instead.
- The letterhead port needs exactly one row per document.
- A table too wide for the page is drawn smaller, then refused; landscape fits more.
- The same rows give the same bytes. Nothing is written when anything is refused.
"""

import re
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from pypdf import PdfReader

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_pdf import WritePdf


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> pl.DataFrame:
    return run_tool(WritePdf(), Ports(frames), config)["written"]


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def text(path: Path) -> str:
    return "\n".join(page.extract_text() for page in PdfReader(path).pages)


LINES = pl.DataFrame(
    {
        "line": ["Revenue", "Share", "Adjustment", "Net"],
        "amount": [4200.0, 1260.0, -40.5, None],
        "count": [3, 1, 0, 4],
        "is_net": [False, False, False, True],
    }
)


def statement(path: Path, **block: Any) -> dict[str, Any]:
    rules = {"formats": [{"column": "amount", "decimals": 2, "prefix": "$"}], "row_styles": [{"when": "is_net", "bold": True}]}
    return {"path": str(path), "blocks": [{"kind": "table", "port": "lines", **rules, **block}]}


class TestWhatIsDrawn:
    def test_the_figures_are_drawn_as_the_rule_says_and_whole_numbers_as_they_are(self, tmp_path: Path) -> None:
        write({"lines": LINES}, statement(tmp_path / "s.pdf"))
        drawn = text(tmp_path / "s.pdf")
        assert "line amount count" in drawn
        assert "Revenue $4,200.00 3" in drawn and "Share $1,260.00 1" in drawn
        assert "Adjustment -$40.50 0" in drawn, "a minus sign goes before the prefix"
        assert re.search(r"Net\s+4", drawn), "a null is drawn empty"
        assert "is_net" not in drawn

    def test_thousands_off_and_a_suffix(self, tmp_path: Path) -> None:
        write({"lines": LINES}, statement(tmp_path / "s.pdf", formats=[{"column": "amount", "decimals": 1, "thousands": False, "suffix": " USD"}]))
        assert "Revenue 4200.0 USD 3" in text(tmp_path / "s.pdf")

    def test_a_decimal_column_with_no_rule_is_refused_and_nothing_is_written(self, tmp_path: Path) -> None:
        assert "'formats' rule" in refusal(ConfigError, {"lines": LINES}, statement(tmp_path / "s.pdf", formats=[]))
        assert not (tmp_path / "s.pdf").exists()

    def test_a_rule_for_a_text_column_is_refused(self, tmp_path: Path) -> None:
        assert "not numbers" in refusal(ConfigError, {"lines": LINES}, statement(tmp_path / "s.pdf", formats=[{"column": "line", "decimals": 0}, {"column": "amount", "decimals": 2}]))

    def test_headings_off_draws_rows_only(self, tmp_path: Path) -> None:
        write({"lines": LINES}, statement(tmp_path / "s.pdf", headings=False))
        assert "line amount" not in text(tmp_path / "s.pdf") and "Revenue $4,200.00" in text(tmp_path / "s.pdf")

    def test_a_text_block_and_a_title(self, tmp_path: Path) -> None:
        notes = pl.DataFrame({"text": ["Thank you.", "Pay within 30 days."], "style": ["h2", None]})
        config = {"path": str(tmp_path / "s.pdf"), "blocks": [{"kind": "text", "port": "notes", "title": "Notes"}]}
        write({"notes": notes}, config)
        assert "Notes\nThank you.\nPay within 30 days." in text(tmp_path / "s.pdf")

    def test_a_dates_column_is_drawn_year_first(self, tmp_path: Path) -> None:
        dates = pl.DataFrame({"due": ["2026-12-31"]}).with_columns(pl.col("due").str.to_date())
        write({"lines": dates}, {"path": str(tmp_path / "s.pdf"), "blocks": [{"kind": "table", "port": "lines"}]})
        assert "2026-12-31" in text(tmp_path / "s.pdf")

    def test_a_true_false_column_that_picks_no_rows_is_refused(self, tmp_path: Path) -> None:
        frame = LINES.drop("is_net").with_columns(pl.lit(True).alias("flag"))
        assert "Boolean" in refusal(ConfigError, {"lines": frame}, statement(tmp_path / "s.pdf", row_styles=[]))


HEADER = pl.DataFrame({"file": ["A", "B"], "invoice": ["1001", "1002"]})
SUMMARY = pl.DataFrame({"file": ["A", "A", "B"], "line": ["Revenue", "Net", "Revenue"], "amount": [10.0, 3.0, 20.0]})


def invoices(path: Path, **extra: Any) -> dict[str, Any]:
    return {
        "path": str(path / "inv_*.pdf"),
        "file_name_from": "file",
        "logo_text": "Example Co",
        "letterhead": {"port": "header", "fields": [{"label": "Invoice", "column": "invoice"}]},
        "blocks": [{"kind": "table", "port": "summary", "formats": [{"column": "amount", "decimals": 2}]}],
        **extra,
    }


class TestOnePdfPerValue:
    def test_each_pdf_has_its_own_rows_only_and_the_receipt_names_them(self, tmp_path: Path) -> None:
        receipt = write({"header": HEADER, "summary": SUMMARY}, invoices(tmp_path))
        assert receipt["path"].to_list() == [str(tmp_path / "inv_A.pdf"), str(tmp_path / "inv_B.pdf")]
        a, b = text(tmp_path / "inv_A.pdf"), text(tmp_path / "inv_B.pdf")
        assert "Example Co" in a and "Invoice 1001" in a and "Net 3.00" in a and "20.00" not in a
        assert "Invoice 1002" in b and "Revenue 20.00" in b and "Net" not in b

    def test_a_value_with_no_rows_in_one_port_follows_allow_empty(self, tmp_path: Path) -> None:
        header = pl.DataFrame({"file": ["A", "B", "C"], "invoice": ["1", "2", "3"]})
        assert "'summary'" in refusal(DataError, {"header": header, "summary": SUMMARY}, invoices(tmp_path))
        assert list(tmp_path.glob("*.pdf")) == []
        config = invoices(tmp_path)
        config["blocks"][0]["allow_empty"] = True
        write({"header": header, "summary": SUMMARY}, config)
        assert sorted(path.name for path in tmp_path.glob("*.pdf")) == ["inv_A.pdf", "inv_B.pdf", "inv_C.pdf"]

    def test_the_letterhead_needs_exactly_one_row_per_document(self, tmp_path: Path) -> None:
        header = pl.DataFrame({"file": ["A", "A", "B"], "invoice": ["1001", "1001b", "1002"]})
        assert "one row of port 'header'" in refusal(DataError, {"header": header, "summary": SUMMARY}, invoices(tmp_path))

    def test_no_rows_at_all_is_refused(self, tmp_path: Path) -> None:
        refusal(DataError, {"header": HEADER.head(0), "summary": SUMMARY.head(0)}, invoices(tmp_path))

    def test_a_matching_file_this_run_does_not_write_follows_clear_matching_files(self, tmp_path: Path) -> None:
        (tmp_path / "inv_Z.pdf").write_bytes(b"%PDF-old")
        refusal(ConfigError, {"header": HEADER, "summary": SUMMARY}, invoices(tmp_path))
        write({"header": HEADER, "summary": SUMMARY}, invoices(tmp_path, clear_matching_files=True))
        assert not (tmp_path / "inv_Z.pdf").exists()

    def test_the_same_rows_give_the_same_bytes(self, tmp_path: Path) -> None:
        write({"header": HEADER, "summary": SUMMARY}, invoices(tmp_path))
        first = (tmp_path / "inv_A.pdf").read_bytes()
        write({"header": HEADER, "summary": SUMMARY}, invoices(tmp_path, overwrite=True))
        assert (tmp_path / "inv_A.pdf").read_bytes() == first


class TestTheLogo:
    def test_a_missing_logo_with_no_text_is_refused_and_with_text_the_text_is_drawn(self, tmp_path: Path) -> None:
        config = {**statement(tmp_path / "s.pdf"), "logo": str(tmp_path / "logo.png")}
        assert "cannot find the logo" in refusal(ConfigError, {"lines": LINES}, config)
        write({"lines": LINES}, {**config, "logo_text": "Example Co"})
        assert "Example Co" in text(tmp_path / "s.pdf")

    def test_a_logo_that_is_not_a_picture_is_refused(self, tmp_path: Path) -> None:
        assert "PNG or JPEG" in refusal(ConfigError, {"lines": LINES}, {**statement(tmp_path / "s.pdf"), "logo": "logo.svg"})


class TestTheWidth:
    def wide(self, columns: int) -> pl.DataFrame:
        return pl.DataFrame({f"a long column heading {index}": ["some text in a cell"] for index in range(columns)})

    def test_a_table_too_wide_is_refused_and_landscape_fits_more(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "w.pdf"), "blocks": [{"kind": "table", "port": "lines"}]}
        assert "cannot fit" in refusal(DataError, {"lines": self.wide(12)}, config)
        write({"lines": self.wide(5)}, config)
        refusal(DataError, {"lines": self.wide(7)}, {**config, "overwrite": True})
        write({"lines": self.wide(7)}, {**config, "overwrite": True, "orientation": "landscape"})


class TestSettingsRefused:
    @pytest.mark.parametrize(
        ("config", "says"),
        [
            pytest.param({"path": "s.xlsx"}, ".pdf", id="not_a_pdf"),
            pytest.param({"margin": 5}, "0 to 3 inches", id="a_margin_too_big"),
            pytest.param({"blocks": [{"kind": "text", "port": "lines", "headings": False}]}, "for a table", id="a_table_setting_on_text"),
            pytest.param({"blocks": [{"kind": "table", "port": "lines", "row_styles": [{"when": "is_net", "fill": "yellow"}]}]}, "#RRGGBB", id="a_bad_colour"),
            pytest.param({"blocks": [{"kind": "table", "port": "lines"}, {"kind": "text", "port": "lines"}]}, "twice", id="a_port_read_twice"),
        ],
    )
    def test_refused_before_anything_is_written(self, tmp_path: Path, config: dict[str, Any], says: str) -> None:
        settings = {**statement(tmp_path / "s.pdf"), **config}
        if settings["path"] == "s.xlsx":
            settings["path"] = str(tmp_path / "s.xlsx")
        assert says in refusal(ConfigError, {"lines": LINES}, settings)


class TestRowStyles:
    def test_the_picked_row_is_drawn_bold_and_the_others_are_not(self, tmp_path: Path) -> None:
        write({"lines": LINES}, statement(tmp_path / "s.pdf", row_styles=[{"when": "is_net", "bold": True, "box": True, "fill": "#FFFF00"}]))
        page = PdfReader(tmp_path / "s.pdf").pages[0]
        fonts: dict[str, str] = {}

        def visit(text: str, cm: Any, tm: Any, font: Any, size: Any) -> None:
            if text.strip() and font is not None:
                fonts[text.strip()] = font.get("/BaseFont", "")

        page.extract_text(visitor_text=visit)
        assert fonts["Net"].endswith("Helvetica-Bold") and not fonts["Revenue"].endswith("Bold")
