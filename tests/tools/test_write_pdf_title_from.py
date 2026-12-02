"""write_pdf: a table block's title taken from a column, so each document can have its own.

The rules pinned here, each with its mirror:

- 'title_from' draws the one value a document's rows hold in that column as the block's title:
  two documents, two titles. The column is not drawn in the table; without 'title_from' it is.
- Rows of one document holding two values are refused, naming the document and both values, and no
  file is written; two documents with a value each are not. Without 'file_name_from' the one
  document is every row, under the same rule.
- A null or blank value draws no title on that document; a value draws it.
- 'title_style' styles a 'title_from' title as it styles 'title'; left out, 12 points bold. With
  neither 'title' nor 'title_from' it is refused; with either it is not.
- 'title' and 'title_from' together are refused; each alone is not.
- A column the port does not have, or one not text, is refused with rows and with none. The
  'file_name_from' column is refused, since it is not in a document's rows. A text block refuses it.
- A rule naming the title column is refused as naming a column the block does not draw.
"""

from pathlib import Path
from typing import Any

import polars as pl
import pytest
from pypdf import PdfReader

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_pdf import WritePdf

LINES = pl.DataFrame(
    {
        "document": ["A-1", "A-1", "B-2"],
        "heading": ["Partner A Calculation", "Partner A Calculation", "Calculation"],
        "line": ["Revenue", "Share", "Revenue"],
        "amount": [1234.56, 370.37, 1000.0],
    }
)
FORMATS = [{"column": "amount", "decimals": 2}]


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> pl.DataFrame:
    return run_tool(WritePdf(), Ports(frames), config)["written"]


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def lines(path: Path) -> list[str]:
    return "\n".join(page.extract_text() for page in PdfReader(path).pages).splitlines()


def runs(path: Path) -> list[tuple[str, str, float]]:
    """Each piece of text drawn on the first page: the text, its font and its size."""
    found: list[tuple[str, str, float]] = []

    def visit(text: str, cm: Any, tm: Any, font: Any, size: Any) -> None:
        if text.strip() and font is not None:
            found.append((text.strip(), str(font.get("/BaseFont", "")), float(size)))

    PdfReader(path).pages[0].extract_text(visitor_text=visit)
    return found


def config(tmp_path: Path, per_document: bool = True, **block: Any) -> dict[str, Any]:
    settings: dict[str, Any] = {
        "path": str(tmp_path / ("calc_*.pdf" if per_document else "calc.pdf")),
        "blocks": [{"kind": "table", "port": "lines", "formats": FORMATS, **block}],
    }
    if per_document:
        settings["file_name_from"] = "document"
    return settings


class TestEachDocumentHasItsOwnTitle:
    def test_two_documents_get_two_titles(self, tmp_path: Path) -> None:
        write({"lines": LINES}, config(tmp_path, title_from="heading"))
        first, second = lines(tmp_path / "calc_A-1.pdf"), lines(tmp_path / "calc_B-2.pdf")
        assert first[0] == "Partner A Calculation"
        assert second[0] == "Calculation"
        assert "Partner A Calculation" not in second

    def test_the_title_column_is_not_drawn(self, tmp_path: Path) -> None:
        write({"lines": LINES}, config(tmp_path, title_from="heading"))
        drawn = lines(tmp_path / "calc_A-1.pdf")
        assert drawn[1] == "line amount"
        assert drawn.count("Partner A Calculation") == 1

    def test_without_title_from_the_column_is_drawn(self, tmp_path: Path) -> None:
        write({"lines": LINES}, config(tmp_path))
        drawn = lines(tmp_path / "calc_A-1.pdf")
        assert drawn[0] == "heading line amount"

    def test_two_values_in_one_document_are_refused_naming_both(self, tmp_path: Path) -> None:
        mixed = LINES.with_columns(pl.Series("heading", ["Partner A Calculation", "Other", "Calculation"]))
        message = refusal(DataError, {"lines": mixed}, config(tmp_path, title_from="heading"))
        assert "calc_A-1.pdf" in message
        assert "'Partner A Calculation'" in message and "'Other'" in message
        assert not list(tmp_path.glob("*.pdf"))

    def test_a_null_beside_a_value_is_two_values(self, tmp_path: Path) -> None:
        mixed = LINES.with_columns(pl.Series("heading", ["Partner A Calculation", None, "Calculation"]))
        message = refusal(DataError, {"lines": mixed}, config(tmp_path, title_from="heading"))
        assert "'Partner A Calculation'" in message and "None" in message

    def test_without_file_name_from_every_row_must_hold_one_value(self, tmp_path: Path) -> None:
        one = LINES.drop("document")
        assert "'Calculation'" in refusal(DataError, {"lines": one}, config(tmp_path, per_document=False, title_from="heading"))
        same = one.with_columns(pl.lit("All partners").alias("heading"))
        write({"lines": same}, config(tmp_path, per_document=False, title_from="heading"))
        assert lines(tmp_path / "calc.pdf")[0] == "All partners"


class TestAnEmptyValueDrawsNoTitle:
    @pytest.mark.parametrize("empty", [None, "", "   "], ids=["null", "empty", "blank"])
    def test_no_title_where_the_value_is_empty(self, tmp_path: Path, empty: str | None) -> None:
        frame = LINES.with_columns(pl.Series("heading", ["Partner A Calculation", "Partner A Calculation", empty], dtype=pl.String))
        write({"lines": frame}, config(tmp_path, title_from="heading"))
        assert lines(tmp_path / "calc_B-2.pdf")[0] == "line amount"
        assert lines(tmp_path / "calc_A-1.pdf")[0] == "Partner A Calculation"

    @pytest.mark.parametrize("empty", ["", "   "], ids=["empty", "blank"])
    def test_an_empty_value_draws_what_a_null_draws(self, tmp_path: Path, empty: str) -> None:
        # An empty title paragraph would take room on the page while showing no text.
        drawn = []
        for folder, value in (("null", None), ("other", empty)):
            (tmp_path / folder).mkdir()
            frame = LINES.with_columns(pl.Series("heading", ["Partner A Calculation", "Partner A Calculation", value], dtype=pl.String))
            write({"lines": frame}, config(tmp_path / folder, title_from="heading"))
            drawn.append((tmp_path / folder / "calc_B-2.pdf").read_bytes())
        assert drawn[0] == drawn[1]

    def test_a_block_with_no_rows_draws_no_title(self, tmp_path: Path) -> None:
        write({"lines": LINES.drop("document").head(0)}, config(tmp_path, per_document=False, title_from="heading", allow_empty=True))
        assert "Calculation" not in " ".join(lines(tmp_path / "calc.pdf"))


class TestTitleStyle:
    def title(self, tmp_path: Path, **block: Any) -> tuple[str, float]:
        write({"lines": LINES}, config(tmp_path, title_from="heading", **block))
        found = [(font, size) for text, font, size in runs(tmp_path / "calc_B-2.pdf") if text == "Calculation"]
        assert len(found) == 1
        return found[0]

    def test_left_out_it_is_12_points_bold(self, tmp_path: Path) -> None:
        assert self.title(tmp_path) == ("/Helvetica-Bold", 12.0)

    def test_it_styles_a_title_from_a_column(self, tmp_path: Path) -> None:
        assert self.title(tmp_path, title_style={"size": 16, "bold": False}) == ("/Helvetica", 16.0)

    def test_with_neither_title_nor_title_from_it_is_refused(self, tmp_path: Path) -> None:
        message = refusal(ConfigError, {"lines": LINES}, config(tmp_path, title_style={"size": 14}))
        assert "no 'title' or 'title_from'" in message


class TestRefusals:
    def test_title_and_title_from_together_are_refused(self, tmp_path: Path) -> None:
        message = refusal(ConfigError, {"lines": LINES}, config(tmp_path, title="Calculation", title_from="heading"))
        assert "both 'title' and 'title_from'" in message
        write({"lines": LINES}, config(tmp_path, title="Calculation"))
        assert lines(tmp_path / "calc_A-1.pdf")[0] == "Calculation"

    @pytest.mark.parametrize("rows", [3, 0], ids=["rows", "no_rows"])
    def test_a_column_the_port_does_not_have_is_refused(self, tmp_path: Path, rows: int) -> None:
        frame = LINES.drop("document").head(rows)
        message = refusal(ConfigError, {"lines": frame}, config(tmp_path, per_document=False, title_from="missing", allow_empty=True))
        assert "'title_from' names column(s) missing" in message

    @pytest.mark.parametrize("rows", [3, 0], ids=["rows", "no_rows"])
    def test_a_column_that_is_not_text_is_refused(self, tmp_path: Path, rows: int) -> None:
        frame = LINES.drop("document").with_columns(pl.lit(1).alias("heading")).head(rows)
        message = refusal(ConfigError, {"lines": frame}, config(tmp_path, per_document=False, title_from="heading", allow_empty=True))
        assert "'heading'" in message and "to hold text" in message

    def test_a_column_missing_from_every_document_is_refused_with_no_rows_at_all(self, tmp_path: Path) -> None:
        settings = {**config(tmp_path, title_from="missing"), "allow_empty": True}
        message = refusal(ConfigError, {"lines": LINES.head(0)}, settings)
        assert "'title_from' names column(s) missing" in message

    def test_the_file_name_from_column_is_refused(self, tmp_path: Path) -> None:
        message = refusal(ConfigError, {"lines": LINES}, config(tmp_path, title_from="document"))
        assert "'file_name_from'" in message

    def test_a_text_block_refuses_it(self, tmp_path: Path) -> None:
        text = pl.DataFrame({"text": ["A note."], "heading": ["Notes"]})
        settings = {"path": str(tmp_path / "a.pdf"), "blocks": [{"kind": "text", "port": "notes", "title_from": "heading"}]}
        assert "'title_from'" in refusal(ConfigError, {"notes": text}, settings)

    def test_a_rule_naming_the_title_column_is_refused(self, tmp_path: Path) -> None:
        message = refusal(ConfigError, {"lines": LINES}, config(tmp_path, title_from="heading", widths=[{"column": "heading", "inches": 1}]))
        assert "does not draw" in message


def test_the_same_rows_give_the_same_bytes(tmp_path: Path) -> None:
    for folder in ("one", "two"):
        (tmp_path / folder).mkdir()
        write({"lines": LINES}, config(tmp_path / folder, title_from="heading"))
    assert (tmp_path / "one" / "calc_A-1.pdf").read_bytes() == (tmp_path / "two" / "calc_A-1.pdf").read_bytes()
