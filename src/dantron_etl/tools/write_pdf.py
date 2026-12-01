"""WritePdf: draw documents such as invoices and statements as PDF files, one per value if asked.

A document is a letterhead (a logo, or a name in its place, and a few fields such as the date and
the invoice number), then blocks in order: tables of rows and paragraphs of text. Every figure
comes from a port; the PDF only draws. Numbers are written as a 'formats' rule states, never
guessed. Everything is drawn and checked before any file is written.

Why: docs/design/tools.md#write_pdf
"""

import io
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import (
    REGISTRY,
    SCRATCH_TOKEN,
    ConfigError,
    ConfigField,
    DataError,
    Ports,
    ToolHelp,
    WorkedExample,
    compile_for,
    require_columns,
)
from ._files import refuse_to_overwrite, require_output_folder
from ._per_value import CLEAR_MATCHING_FILES, FILE_NAME_FROM, check_folder, check_path, clear, name_key, split, target
from ._receipts import WRITTEN, WRITTEN_PORT, receipt

_PAGE_SIZES: Final[tuple[str, ...]] = ("letter", "a4")
_ORIENTATIONS: Final[tuple[str, ...]] = ("portrait", "landscape")
_TEXT_STYLES: Final[tuple[str, ...]] = ("h1", "h2", "body", "note", "warn")
_KINDS: Final[tuple[str, ...]] = ("table", "text")
_SMALLEST_FONT: Final[float] = 6
_DEFAULT_FONT: Final[float] = 9
_COLOUR_LENGTH: Final[int] = 7


class WritePdf:
    """Draw one PDF, or one per value of a column, from a letterhead and blocks of tables and text."""

    name = "write_pdf"
    description = "Draw documents such as invoices and statements as PDF files, one per value if asked."
    category = "output"
    input_ports = ()
    output_ports = (WRITTEN_PORT,)

    def input_ports_for(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        """The letterhead's port, if any, then each block's, in the order written. Malformed ones skipped."""
        ports: list[str] = []
        heading = config.get("letterhead")
        if isinstance(heading, dict) and isinstance(heading.get("port"), str) and heading["port"]:
            ports.append(heading["port"])
        for block in config.get("blocks") or ():
            if isinstance(block, dict) and isinstance(block.get("port"), str) and block["port"]:
                ports.append(block["port"])
        return tuple(ports)

    def config_template(self) -> Mapping[str, ConfigField]:
        style = {
            "bold": ConfigField(type="boolean", description="Bold text."),
            "fill": ConfigField(type="string", description="A background colour, as '#RRGGBB'."),
            "font_colour": ConfigField(type="string", description="The text colour, as '#RRGGBB'."),
            "box": ConfigField(type="boolean", description="A line around the row."),
        }
        return {
            "path": ConfigField(
                type="string",
                description="The PDF to write, ending in .pdf. With 'file_name_from', a '*' in the name stands for each value.",
                required=True,
                non_empty=True,
                file_path=True,
            ),
            FILE_NAME_FROM: ConfigField(
                type="string",
                description="Write one PDF per value of this column. Every port must carry it. Left out, one PDF.",
            ),
            CLEAR_MATCHING_FILES: ConfigField(
                type="boolean",
                description="With 'file_name_from': remove every file matching 'path' before writing.",
                default=False,
            ),
            "overwrite": ConfigField(type="boolean", description="Set true to replace a file already there.", default=False),
            "page_size": ConfigField(type="string", description="'letter' or 'a4'.", default="letter", enum=_PAGE_SIZES),
            "orientation": ConfigField(type="string", description="'portrait' or 'landscape'.", default="portrait", enum=_ORIENTATIONS),
            "margin": ConfigField(type="number", description="The margin on every side, in inches.", default=0.5),
            "logo": ConfigField(
                type="string",
                description="A PNG or JPEG drawn at the top left of every page's first page.",
                file_path=True,
            ),
            "logo_text": ConfigField(
                type="string",
                description="A name drawn instead of the logo, or in its place when the logo file is missing.",
            ),
            "letterhead": ConfigField(
                type="object",
                description="Fields at the top right, such as the date and the invoice number, from a port with "
                "one row per document.",
                fields={
                    "port": ConfigField(type="string", description="The port with one row per document.", required=True, non_empty=True),
                    "fields": ConfigField(
                        type="array",
                        description="Each field: its label and its column.",
                        required=True,
                        non_empty=True,
                        items=ConfigField(
                            type="object",
                            description="One field.",
                            fields={
                                "label": ConfigField(type="string", description="Such as 'Invoice'.", required=True),
                                "column": ConfigField(type="string", description="The column holding its value.", required=True, non_empty=True),
                            },
                        ),
                    ),
                },
            ),
            "blocks": ConfigField(
                type="array",
                description="What the document holds, in order: tables of rows ('table') and paragraphs ('text').",
                required=True,
                non_empty=True,
                items=ConfigField(
                    type="object",
                    description="One block.",
                    fields={
                        "kind": ConfigField(type="string", description="'table' or 'text'.", required=True, enum=_KINDS),
                        "port": ConfigField(type="string", description="The port whose rows it draws.", required=True, non_empty=True),
                        "title": ConfigField(type="string", description="A heading drawn above the block."),
                        "headings": ConfigField(type="boolean", description="With 'table': draw the column names. Left out, true."),
                        "font_size": ConfigField(type="number", description="With 'table': the size of its text. Left out, 9."),
                        "allow_empty": ConfigField(type="boolean", description="Draw the block when its port has no rows."),
                        "formats": ConfigField(
                            type="array",
                            description="With 'table': how each number column is written. A decimal column needs one.",
                            items=ConfigField(
                                type="object",
                                description="One column's numbers.",
                                fields={
                                    "column": ConfigField(type="string", description="The column.", required=True, non_empty=True),
                                    "decimals": ConfigField(type="integer", description="Decimal places.", required=True),
                                    "thousands": ConfigField(type="boolean", description="Group digits in threes with ','. Left out, true."),
                                    "prefix": ConfigField(type="string", description="Text before the number, such as '$'."),
                                    "suffix": ConfigField(type="string", description="Text after the number, such as ' USD'."),
                                },
                            ),
                        ),
                        "row_styles": ConfigField(
                            type="array",
                            description="With 'table': styles for rows where a true/false column is true. The column is not drawn.",
                            items=ConfigField(
                                type="object",
                                description="One rule.",
                                fields={"when": ConfigField(type="string", description="The true/false column.", required=True, non_empty=True), **style},
                            ),
                        ),
                    },
                ),
            ),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use write_pdf to draw finished documents, such as an invoice or a statement, one PDF per "
                "partner with 'file_name_from'. At the top is a logo, or 'logo_text' in its place, and the "
                "letterhead fields; then each block in order: a 'table' of a port's rows, or the "
                "paragraphs of a 'text' port. The PDF only draws: every figure, rate and total comes "
                "from a port."
            ),
            examples=(_invoice_example(),),
            notes=(
                "A number column is written as its 'formats' rule says: decimal places, digits grouped "
                "in threes, and text before or after, such as '$'. A decimal column with no rule is "
                "refused rather than drawn as 1260.0; a whole number column with none is written as it is.",
                "A minus sign goes before the prefix: -$40.00.",
                "Dates are written YYYY-MM-DD. A true/false column is refused unless it only picks rows "
                "for 'row_styles', where it is not drawn.",
                "To lay out a grid of lines by period, make it with cross_tab first and draw the wide "
                "table: the PDF draws rows, it does not reshape them.",
                "A 'text' block's port has a 'text' column and may have a 'style' column: h1, h2, body, "
                "note or warn, as write_excel's notes tab.",
                "A table wider than the page is drawn smaller, down to 6 points; one still too wide is "
                "refused, naming it, rather than cut off.",
                "The letterhead port must have exactly one row per document. A missing logo file is "
                "refused unless 'logo_text' is given to draw in its place.",
                "Every document is drawn and checked before any file is written, and the same rows "
                "always give the same file, byte for byte.",
                "With 'file_name_from' the rules of write_csv and write_excel apply: each value must be "
                "a safe file name, and a matching file this run does not write stops the run unless "
                "clear_matching_files is true.",
            ),
            field_help={
                "path": "For example 'out/invoices/*.pdf' with file_name_from: invoice_file.",
                "logo": "For example 'config/assets/logo.png'.",
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse a path that is not a PDF, a logo that is missing with nothing to draw instead, and a
        block whose settings do not fit its kind."""
        path, column = config["path"], config.get(FILE_NAME_FROM)
        if not path.lower().endswith(".pdf"):
            raise ConfigError(f"write_pdf writes .pdf files; got path '{path}'")
        check_path("write_pdf", path, column)
        require_output_folder("write_pdf", path)
        if column is None:
            if config[CLEAR_MATCHING_FILES]:
                raise ConfigError(f"config field '{CLEAR_MATCHING_FILES}' is only used with '{FILE_NAME_FROM}'")
            refuse_to_overwrite("write_pdf", path, "overwrite", config["overwrite"])
        if not 0 <= config["margin"] <= 3:
            raise ConfigError(f"write_pdf was given 'margin' {config['margin']}; give 0 to 3 inches.")
        logo = config.get("logo")
        if logo is not None:
            if Path(logo).suffix.lower() not in (".png", ".jpg", ".jpeg"):
                raise ConfigError(f"write_pdf draws a PNG or JPEG logo; got '{logo}'")
            if not Path(logo).is_file() and not config.get("logo_text"):
                raise ConfigError(
                    f"write_pdf cannot find the logo '{logo}', and has no 'logo_text' to draw in its place. Check the "
                    f"path, or give 'logo_text'"
                )
        ports = list(self.input_ports_for(config))
        if len(set(ports)) != len(ports):
            raise ConfigError(f"write_pdf was told to read a port twice: {', '.join(ports)}. Give each block its own port.")
        for index, block in enumerate(config["blocks"]):
            where = f"block {index + 1} (port {block['port']!r})"
            if block["kind"] == "text":
                stray = [name for name in ("headings", "font_size", "formats", "row_styles") if block.get(name) is not None]
                if stray:
                    raise ConfigError(f"write_pdf was given {', '.join(map(repr, stray))} on {where}, a text block; those are for a table.")
            size = block.get("font_size")
            if size is not None and not _SMALLEST_FONT <= size <= 40:
                raise ConfigError(f"write_pdf was given 'font_size' {size} on {where}; give {_SMALLEST_FONT:g} to 40.")
            for rule in block.get("formats") or ():
                if not 0 <= rule["decimals"] <= 10:
                    raise ConfigError(f"write_pdf was given 'decimals' {rule['decimals']} on {where}; give 0 to 10.")
            for rule in block.get("row_styles") or ():
                for name in ("fill", "font_colour"):
                    colour = rule.get(name)
                    if colour is not None and (len(colour) != _COLOUR_LENGTH or not colour.startswith("#")):
                        raise ConfigError(f"write_pdf was given {name!r} {colour!r} on {where}; write a colour as '#RRGGBB'.")

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Draw every document in memory, checking every column, row and width; nothing is written."""
        documents = _documents(inputs, config)
        if config.get(FILE_NAME_FROM) is not None:
            check_folder("write_pdf", config["path"], [Path(path) for path, _ in documents], config["overwrite"], config[CLEAR_MATCHING_FILES])

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        documents = _documents(inputs, config)
        if config.get(FILE_NAME_FROM) is not None and config[CLEAR_MATCHING_FILES]:
            clear(config["path"])
        for path, data in documents:
            Path(path).write_bytes(data)
        return Ports({WRITTEN_PORT: receipt([(path, WRITTEN) for path, _ in documents])})


# ---------------------------------------------------------------------------
# Splitting the ports into documents
# ---------------------------------------------------------------------------


def _documents(inputs: Ports, config: Mapping[str, Any]) -> list[tuple[str, bytes]]:
    """Each document's path and its drawn bytes, in the order the values first appear."""
    ports = WritePdf().input_ports_for(config)
    column = config.get(FILE_NAME_FROM)
    if column is None:
        books = [(config["path"], {port: inputs[port] for port in ports})]
    else:
        parts = {port: split("write_pdf", inputs[port], column, config["path"], port) for port in ports}
        values: list[str] = []
        seen: dict[str, str] = {}
        for found in parts.values():
            for value, _, _ in found:
                if name_key(value) in seen and seen[name_key(value)] != value:
                    raise DataError(
                        f"write_pdf refuses column {column!r} as file names: {seen[name_key(value)]!r} and {value!r} differ only "
                        f"in capitals, and on Windows and macOS they name one file",
                        offending=None,
                        total=0,
                    )
                if name_key(value) not in seen:
                    seen[name_key(value)] = value
                    values.append(value)
        if not values:
            raise DataError(
                f"write_pdf was given no rows, so there is no value of {column!r} to name a document after; an empty "
                f"run looks like a quiet month even when something upstream failed",
                offending=None,
                total=0,
            )
        books = []
        for value in values:
            rows = {port: next((frame for v, _, frame in parts[port] if v == value), inputs[port].drop(column).head(0)) for port in ports}
            books.append((str(target(config["path"], value)), rows))
    return [(path, _draw(rows, config, Path(path).name)) for path, rows in books]


# ---------------------------------------------------------------------------
# Drawing one document
# ---------------------------------------------------------------------------


def _draw(rows: Mapping[str, pl.DataFrame], config: Mapping[str, Any], name: str) -> bytes:
    """One document's bytes: the letterhead, then each block. Refuses what cannot be drawn faithfully."""
    try:
        from reportlab.lib.pagesizes import A4, LETTER, landscape, portrait
        from reportlab.lib.units import inch
        from reportlab.platypus import SimpleDocTemplate
    except ImportError as error:
        raise ConfigError("write_pdf needs reportlab, which this environment does not have; install 'reportlab'") from error

    size = {"letter": LETTER, "a4": A4}[config["page_size"]]
    size = landscape(size) if config["orientation"] == "landscape" else portrait(size)
    margin = config["margin"] * inch
    width = size[0] - 2 * margin
    flowables = _letterhead(rows, config, name, width)
    for index, block in enumerate(config["blocks"]):
        frame = rows[block["port"]]
        if frame.height == 0 and not block.get("allow_empty"):
            raise DataError(
                f"write_pdf refuses port {block['port']!r} for '{name}': it has no rows, and an empty block looks like a "
                f"quiet month even when something upstream failed; set allow_empty: true on that block if it may be",
                offending=None,
                total=0,
            )
        flowables.extend(_block(block, frame, width, f"block {index + 1} (port {block['port']!r}) of '{name}'"))
    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer, pagesize=size, leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=margin,
        invariant=True, title=Path(name).stem, author="", creator="", producer="", subject="",
    )
    document.build(flowables)
    return buffer.getvalue()


def _styles() -> dict[str, Any]:
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle

    base = ParagraphStyle("body", fontName="Helvetica", fontSize=10, leading=13)
    return {
        "h1": ParagraphStyle("h1", parent=base, fontName="Helvetica-Bold", fontSize=16, leading=20, spaceAfter=6),
        "h2": ParagraphStyle("h2", parent=base, fontName="Helvetica-Bold", fontSize=12, leading=15, spaceBefore=8, spaceAfter=4),
        "body": base,
        "note": ParagraphStyle("note", parent=base, fontName="Helvetica-Oblique", textColor=colors.HexColor("#595959")),
        "warn": ParagraphStyle("warn", parent=base, fontName="Helvetica-Bold", textColor=colors.HexColor("#9C0006")),
    }


def _paragraph(text: str, style: str) -> Any:
    from reportlab.platypus import Paragraph
    from xml.sax.saxutils import escape

    return Paragraph(escape(text), _styles()[style])


def _letterhead(rows: Mapping[str, pl.DataFrame], config: Mapping[str, Any], name: str, width: float) -> list[Any]:
    """The logo, or the name in its place, at the left; the letterhead fields at the right."""
    from reportlab.lib.units import inch
    from reportlab.platypus import Image, Spacer, Table, TableStyle

    left: Any = ""
    logo = config.get("logo")
    if logo is not None and Path(logo).is_file():
        image = Image(logo)
        scale = (0.75 * inch) / image.imageHeight
        left = Image(logo, width=image.imageWidth * scale, height=0.75 * inch)
    elif config.get("logo_text"):
        left = _paragraph(config["logo_text"], "h1")
    right: Any = ""
    heading = config.get("letterhead")
    if heading is not None:
        frame = rows[heading["port"]]
        columns = [field["column"] for field in heading["fields"]]
        require_columns(frame, columns, "letterhead", heading["port"])
        if frame.height != 1:
            raise DataError(
                f"write_pdf needs one row of port {heading['port']!r} for the letterhead of '{name}', and has {frame.height}",
                offending=frame,
                total=frame.height,
            )
        values = [_as_text(frame[column], None, f"letterhead column {column!r}")[0][0] for column in columns]
        fields = Table([[field["label"], value] for field, value in zip(heading["fields"], values, strict=True)], hAlign="RIGHT")
        fields.setStyle(TableStyle([("FONT", (0, 0), (0, -1), "Helvetica-Bold", 9), ("FONT", (1, 0), (1, -1), "Helvetica", 9)]))
        right = fields
    if left == "" and right == "":
        return []
    top = Table([[left, right]], colWidths=[width / 2, width / 2])
    top.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (1, 0), "RIGHT")]))
    return [top, Spacer(1, 0.25 * inch)]


def _block(block: Mapping[str, Any], frame: pl.DataFrame, width: float, where: str) -> list[Any]:
    from reportlab.lib.units import inch
    from reportlab.platypus import Spacer

    flowables: list[Any] = []
    if block.get("title"):
        flowables.append(_paragraph(block["title"], "h2"))
    if block["kind"] == "text":
        require_columns(frame, ["text"], "blocks", block["port"])
        styles = frame["style"].to_list() if "style" in frame.columns else [None] * frame.height
        for text, style in zip(frame["text"].to_list(), styles, strict=True):
            if style is not None and style not in _TEXT_STYLES:
                raise DataError(f"write_pdf was given the style {style!r} in {where}; use {', '.join(_TEXT_STYLES)}", offending=None, total=frame.height)
            flowables.append(_paragraph(text or "", style or "body"))
    else:
        flowables.append(_table(block, frame, width, where))
    flowables.append(Spacer(1, 0.2 * inch))
    return flowables


def _table(block: Mapping[str, Any], frame: pl.DataFrame, width: float, where: str) -> Any:
    """A table of the port's rows, shrunk to fit the page down to the smallest font, or refused."""
    from reportlab.lib import colors
    from reportlab.platypus import Table, TableStyle

    when = [rule["when"] for rule in block.get("row_styles") or ()]
    require_columns(frame, when, "row_styles", block["port"])
    for column in when:
        if frame.schema[column] != pl.Boolean:
            raise ConfigError(f"write_pdf needs 'when' column {column!r} in {where} to be true/false; it holds {frame.schema[column]}")
    drawn = frame.drop(when)
    formats = {rule["column"]: rule for rule in block.get("formats") or ()}
    missing = [column for column in formats if column not in drawn.columns]
    if missing:
        raise ConfigError(f"write_pdf was given formats for {', '.join(map(repr, missing))} in {where}, which it does not draw; it draws: {', '.join(drawn.columns)}")
    cells: list[list[str]] = []
    right: list[bool] = []
    for column in drawn.columns:
        texts, is_number = _as_text(drawn[column], formats.get(column), f"column {column!r} in {where}")
        cells.append(texts)
        right.append(is_number)
    headings = block.get("headings", True) is not False
    data = ([list(drawn.columns)] if headings else []) + [list(row) for row in zip(*cells, strict=True)] if cells else []
    offset = 1 if headings else 0
    size = block.get("font_size") or _DEFAULT_FONT
    while True:
        table = Table(data or [[""]], repeatRows=1 if headings else 0, hAlign="LEFT")
        commands: list[Any] = [("FONT", (0, 0), (-1, -1), "Helvetica", size), ("VALIGN", (0, 0), (-1, -1), "TOP")]
        if headings:
            commands += [("FONT", (0, 0), (-1, 0), "Helvetica-Bold", size), ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.black)]
        commands += [("ALIGN", (index, 0), (index, -1), "RIGHT") for index, flag in enumerate(right) if flag]
        for rule in block.get("row_styles") or ():
            for index in frame[rule["when"]].fill_null(False).arg_true().to_list():
                row = index + offset
                if rule.get("bold"):
                    commands.append(("FONT", (0, row), (-1, row), "Helvetica-Bold", size))
                if rule.get("fill"):
                    commands.append(("BACKGROUND", (0, row), (-1, row), colors.HexColor(rule["fill"])))
                if rule.get("font_colour"):
                    commands.append(("TEXTCOLOR", (0, row), (-1, row), colors.HexColor(rule["font_colour"])))
                if rule.get("box"):
                    commands.append(("BOX", (0, row), (-1, row), 1, colors.black))
        table.setStyle(TableStyle(commands))
        drawn_width, _ = table.wrap(width, 10_000)
        if drawn_width <= width:
            return table
        if size <= _SMALLEST_FONT:
            raise DataError(
                f"write_pdf cannot fit {where} on the page: at {_SMALLEST_FONT:g} points it is {drawn_width / 72:.1f} inches "
                f"wide, and the page leaves {width / 72:.1f}. Draw fewer columns, or use orientation: landscape",
                offending=None,
                total=frame.height,
            )
        size = max(_SMALLEST_FONT, size - 0.5)


def _as_text(column: pl.Series, rule: Mapping[str, Any] | None, where: str) -> tuple[list[str], bool]:
    """A column written as text, and whether it is a number (drawn on the right)."""
    dtype = column.dtype
    if dtype.is_numeric():
        if rule is None:
            if dtype.is_float() or isinstance(dtype, pl.Decimal):
                raise ConfigError(
                    f"write_pdf needs a 'formats' rule for the decimal {where}, so it is not drawn as 1260.0; give its "
                    f"decimals, such as {{column: {column.name}, decimals: 2, prefix: '$'}}"
                )
            return [("" if value is None else str(value)) for value in column.to_list()], True
        frame = column.to_frame("value")
        separator = "','" if rule.get("thousands", True) is not False else "''"
        written = frame.select(compile_for(frame, f"format_number([value], {rule['decimals']}, {separator}, '.')", "formats"))[:, 0]
        prefix, suffix = rule.get("prefix") or "", rule.get("suffix") or ""
        value = pl.col("written")
        texts = pl.DataFrame({"written": written}).select(
            pl.when(value.is_null())
            .then(pl.lit(""))
            .when(value.str.starts_with("-"))
            .then(pl.concat_str(pl.lit("-" + prefix), value.str.slice(1), pl.lit(suffix)))
            .otherwise(pl.concat_str(pl.lit(prefix), value, pl.lit(suffix)))
        ).to_series()
        return texts.to_list(), True
    if rule is not None:
        raise ConfigError(f"write_pdf was given a 'formats' rule for the {where}, which holds {dtype}, not numbers")
    if dtype == pl.String:
        return column.fill_null("").to_list(), False
    if dtype == pl.Date:
        return column.dt.to_string("%Y-%m-%d").fill_null("").to_list(), False
    if isinstance(dtype, pl.Datetime):
        return column.dt.to_string("%Y-%m-%d %H:%M:%S").fill_null("").to_list(), False
    raise ConfigError(f"write_pdf cannot draw the {where}, which holds {dtype}; make it text upstream")


_INVOICE_PATH: Final[str] = f"{SCRATCH_TOKEN}/invoice_*.pdf"


def _invoice_example() -> WorkedExample:
    header = pl.DataFrame({"file": ["A-1001", "B-1002"], "invoice": ["1001", "1002"], "date": ["2026-11-30", "2026-11-30"]})
    summary = pl.DataFrame(
        {
            "file": ["A-1001"] * 3 + ["B-1002"] * 3,
            "line": ["Revenue", "Revenue share (30%)", "Net payment"] * 2,
            "amount": [4200.0, 1260.0, 1260.0, 1000.0, 300.0, 300.0],
            "is_net": [False, False, True] * 2,
        }
    )
    return WorkedExample(
        scenario="one invoice per partner: a name at the top, the invoice fields, and a summary with the net payment boxed",
        configuration={
            "path": _INVOICE_PATH,
            FILE_NAME_FROM: "file",
            "logo_text": "Example Co",
            "letterhead": {"port": "header", "fields": [{"label": "Invoice", "column": "invoice"}, {"label": "Date", "column": "date"}]},
            "blocks": [
                {
                    "kind": "table",
                    "port": "summary",
                    "headings": False,
                    "formats": [{"column": "amount", "decimals": 2, "prefix": "$"}],
                    "row_styles": [{"when": "is_net", "bold": True, "box": True, "fill": "#FFFF00"}],
                }
            ],
        },
        explanation="Two partners give two PDFs, invoice_A-1001.pdf and invoice_B-1002.pdf. Each has 'Example Co' "
        "at the top left, its invoice number and date at the top right, and its three lines, amounts as $4,200.00, "
        "the net payment bold in a yellow box. 'written' names both files.",
        inputs=Ports({"header": header, "summary": summary}),
        outputs=Ports(
            {WRITTEN_PORT: receipt([(_INVOICE_PATH.replace("*", "A-1001"), WRITTEN), (_INVOICE_PATH.replace("*", "B-1002"), WRITTEN)])}
        ),
    )


REGISTRY.register(WritePdf())
