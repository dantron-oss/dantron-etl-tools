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

from ..column_types import DECLARED_TYPES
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
from ._archives import check_archive_settings
from ._file_access import OWNER_ONLY_NOTE, PERMISSIONS, permissions_field, refuse_owner_only_on_windows, write_file
from ._files import MAKE_FOLDERS, MAKE_FOLDERS_HELP, make_folders_field, refuse_to_overwrite, require_output_folder
from ._per_value import (
    CLEAR_MATCHING_FILES,
    EXCEPT_MATCHING,
    EXCEPT_MATCHING_HELP,
    EXCEPT_MATCHING_NOTE,
    FILE_NAME_FROM,
    FILE_NAME_PORT,
    FILE_NAME_PORT_HELP,
    FILE_NAME_PORT_NOTE,
    check_except_matching,
    check_file_name_port,
    check_folder,
    check_path,
    clear,
    except_matching_field,
    file_name_port_field,
    name_from_port,
    name_key,
    named,
    split,
)
from ._receipts import REMOVED, SKIPPED, WRITTEN, WRITTEN_PORT, receipt
from ._storage import (
    STORAGE_WRITE_NOTES,
    check_addresses,
    is_remote,
    refuse_to_overwrite_object,
    storage_field_help,
    storage_settings,
    remove_if_there,
    stored_size,
)

_PAGE_SIZES: Final[tuple[str, ...]] = ("letter", "a4")
_ORIENTATIONS: Final[tuple[str, ...]] = ("portrait", "landscape")
_TEXT_STYLES: Final[tuple[str, ...]] = ("h1", "h2", "body", "note", "warn")
_KINDS: Final[tuple[str, ...]] = ("table", "text")
_WIDTHS_FIT: Final[tuple[str, ...]] = ("refuse", "shrink")
#: The settings that change the heading row, so 'headings: false' refuses them.
_HEADING_SETTINGS: Final[tuple[str, ...]] = ("heading_labels", "heading_labels_from", "blank_headings", "heading_style")
#: The settings only a table block reads.
_TABLE_SETTINGS: Final[tuple[str, ...]] = (
    "headings", "font_size", "formats", "row_styles", "cell_styles", "widths", "widths_fit", "drop_empty_columns",
    "align", "position", "title_from", *_HEADING_SETTINGS,
)
_ALIGNS: Final[tuple[str, ...]] = ("left", "center", "right")
_LOGO_HEIGHT: Final[float] = 0.75
_LARGEST_LOGO: Final[float] = 10
_SMALLEST_FONT: Final[float] = 6
_DEFAULT_FONT: Final[float] = 9
_COLOUR_LENGTH: Final[int] = 7


def _document_ports(config: Mapping[str, Any]) -> tuple[str, ...]:
    """The letterhead's port, if any, then each block's, each followed by its heading labels' port,
    in the order written. Malformed ones skipped."""
    ports: list[str] = []
    heading = config.get("letterhead")
    if isinstance(heading, dict) and isinstance(heading.get("port"), str) and heading["port"]:
        ports.append(heading["port"])
    for block in config.get("blocks") or ():
        if not isinstance(block, dict):
            continue
        for name in ("port", "heading_labels_from"):
            if isinstance(block.get(name), str) and block[name]:
                ports.append(block[name])
    return tuple(ports)


class WritePdf:
    """Draw one PDF, or one per value of a column, from a letterhead and blocks of tables and text."""

    name = "write_pdf"
    description = "Draw documents such as invoices and statements as PDF files, one per value if asked."
    category = "output"
    input_ports = ()
    output_ports = (WRITTEN_PORT,)

    def input_ports_for(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        """The document's ports, then the port 'file_name_port' names, if any and not already one of them."""
        ports = list(_document_ports(config))
        port = config.get(FILE_NAME_PORT)
        if isinstance(port, str) and port and port not in ports:
            ports.append(port)
        return tuple(ports)

    def config_template(self) -> Mapping[str, ConfigField]:
        style = {
            "bold": ConfigField(type="boolean", description="Bold text."),
            "fill": ConfigField(type="string", description="A background colour, as '#RRGGBB'."),
            "font_colour": ConfigField(type="string", description="The text colour, as '#RRGGBB'."),
            "box": ConfigField(type="boolean", description="A line around the row or cell."),
            "line_above": ConfigField(type="boolean", description="A line above the row or cell."),
            "line_below": ConfigField(type="boolean", description="A line below the row or cell."),
            "line_weight": ConfigField(
                type="number",
                description="How thick this rule's lines and box are, in points. Left out, 0.75 for a line and 1 for a box.",
            ),
        }
        aim = {
            "column": ConfigField(type="string", description="One column.", non_empty=True),
            "type": ConfigField(type="string", description="Every column of this type, such as Float64.", enum=DECLARED_TYPES),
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
                description="Write one PDF per value of this column. Every port must carry it, unless "
                "'file_name_port' names the one port to read it from. Left out, one PDF.",
            ),
            FILE_NAME_PORT: file_name_port_field(),
            CLEAR_MATCHING_FILES: ConfigField(
                type="boolean",
                description="With 'file_name_from': remove every file matching 'path' before writing.",
                default=False,
            ),
            EXCEPT_MATCHING: except_matching_field(),
            "allow_empty": ConfigField(
                type="boolean",
                description="With 'file_name_from': when there are no rows, so no documents, write no PDF and "
                "hand on one 'skipped' row instead of stopping the run.",
                default=False,
            ),
            "overwrite": ConfigField(type="boolean", description="Set true to replace a file already there.", default=False),
            MAKE_FOLDERS: make_folders_field(),
            PERMISSIONS: permissions_field("each PDF"),
            "page_size": ConfigField(type="string", description="'letter' or 'a4'.", default="letter", enum=_PAGE_SIZES),
            "orientation": ConfigField(type="string", description="'portrait' or 'landscape'.", default="portrait", enum=_ORIENTATIONS),
            "margin": ConfigField(type="number", description="The margin on every side, in inches.", default=0.5),
            "logo": ConfigField(
                type="string",
                description="A PNG or JPEG drawn at the top left of every page's first page.",
                file_path=True,
            ),
            "logo_width": ConfigField(
                type="number",
                description="With 'logo': its width in inches. Given alone, the height keeps the picture's shape.",
            ),
            "logo_height": ConfigField(
                type="number",
                description="With 'logo': its height in inches. Given alone, the width keeps the picture's shape. "
                "Left out with 'logo_width' too, 0.75.",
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
                    "label_style": ConfigField(
                        type="object",
                        description="How the field labels look. Left out, bold and lined up left.",
                        fields={
                            "bold": ConfigField(type="boolean", description="Set false for plain labels."),
                            "align": ConfigField(type="string", description="left or right: right sets each label against its value.", enum=("left", "right")),
                        },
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
                        "title_from": ConfigField(
                            type="string",
                            description="With 'table', instead of 'title': a text column holding each document's title. "
                            "Every row of a document holds one value there; empty means no title. The column is not drawn.",
                            non_empty=True,
                        ),
                        "title_style": ConfigField(
                            type="object",
                            description="With 'title' or 'title_from': how the title looks. Left out, 12 points and bold.",
                            fields={
                                "size": ConfigField(type="number", description="Its size in points. Left out, 12."),
                                "bold": ConfigField(type="boolean", description="Bold. Left out, true."),
                            },
                        ),
                        "headings": ConfigField(type="boolean", description="With 'table': draw the column names. Left out, true."),
                        "heading_labels": ConfigField(
                            type="array",
                            description="With 'table': a heading to draw in place of a column's name. The data keeps "
                            "its names.",
                            non_empty=True,
                            items=ConfigField(
                                type="object",
                                description="One column's heading.",
                                fields={
                                    "column": ConfigField(type="string", description="The column.", required=True, non_empty=True),
                                    "label": ConfigField(type="string", description="The heading drawn over it.", required=True),
                                },
                            ),
                        ),
                        "heading_labels_from": ConfigField(
                            type="string",
                            description="With 'table': a port whose rows give headings, in text columns 'column' and "
                            "'label'. A column with no row keeps its name.",
                            non_empty=True,
                        ),
                        "blank_headings": ConfigField(
                            type="array",
                            description="With 'table': columns whose heading cell is left empty.",
                            non_empty=True,
                            items=ConfigField(type="string", description="One column.", non_empty=True),
                        ),
                        "heading_style": ConfigField(
                            type="object",
                            description="With 'table': how the heading row looks. Left out, bold, the table's size, "
                            "with a line under it.",
                            fields={
                                "bold": ConfigField(type="boolean", description="Bold. Left out, true."),
                                "size": ConfigField(type="number", description="Its size in points. Left out, the table's."),
                                "line_below": ConfigField(type="boolean", description="A line under the heading row. Left out, true."),
                            },
                        ),
                        "drop_empty_columns": ConfigField(
                            type="array",
                            description="With 'table': columns left out of a document's table when they are empty on "
                            "every one of its rows. Each rule names one 'column' or a 'type'.",
                            non_empty=True,
                            items=ConfigField(type="object", description="One rule.", fields=aim),
                        ),
                        "font_size": ConfigField(type="number", description="With 'table': the size of its text. Left out, 9."),
                        "allow_empty": ConfigField(type="boolean", description="Draw the block when its port has no rows."),
                        "formats": ConfigField(
                            type="array",
                            description="With 'table': how each number column is written. A decimal column needs one.",
                            items=ConfigField(
                                type="object",
                                description="One column's numbers.",
                                fields={
                                    **aim,
                                    "when": ConfigField(
                                        type="string",
                                        description="A true/false column: the rule holds only on rows where it is true, "
                                        "and beats a rule without one there. The column is not drawn.",
                                        non_empty=True,
                                    ),
                                    "decimals": ConfigField(type="integer", description="Decimal places.", required=True),
                                    "percent": ConfigField(type="boolean", description="Show 0.3 as 30% (times 100, with '%')."),
                                    "zero_text": ConfigField(type="string", description="What a zero shows as, such as '-'."),
                                    "empty_text": ConfigField(type="string", description="What an empty value shows as, such as '-'."),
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
                        "cell_styles": ConfigField(
                            type="array",
                            description="With 'table': styles for one column, or every column of a type, on every row or "
                            "where a true/false column is true. A cell style beats a row style.",
                            items=ConfigField(
                                type="object",
                                description="One rule.",
                                fields={**aim, "when": ConfigField(type="string", description="The true/false column.", non_empty=True), **style},
                            ),
                        ),
                        "widths": ConfigField(
                            type="array",
                            description="With 'table': column widths in inches. Left out, a column is as wide as its text.",
                            items=ConfigField(
                                type="object",
                                description="One rule.",
                                fields={**aim, "inches": ConfigField(type="number", description="The width, in inches.", required=True)},
                            ),
                        ),
                        "align": ConfigField(
                            type="array",
                            description="With 'table': how a column's cells line up, its heading too: left, center or right. "
                            "Left out, text lines up left and numbers right.",
                            items=ConfigField(
                                type="object",
                                description="One rule.",
                                fields={**aim, "align": ConfigField(type="string", description="left, center or right.", required=True, enum=_ALIGNS)},
                            ),
                        ),
                        "position": ConfigField(
                            type="string",
                            description="With 'table': where a table narrower than the page sits across it: left, center "
                            "or right. Left out, left.",
                            enum=_ALIGNS,
                        ),
                        "widths_fit": ConfigField(
                            type="string",
                            description="With 'table': what to do when the stated widths do not fit the page. 'refuse' "
                            "stops the run; 'shrink' narrows every stated width by one factor until the table fits. "
                            "Left out, 'refuse'.",
                            enum=_WIDTHS_FIT,
                        ),
                    },
                ),
            ),
            **storage_settings(writes=True),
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
            examples=(_invoice_example(), _quarters_example(), _titles_example()),
            notes=(
                OWNER_ONLY_NOTE,
                "A number column is written as its 'formats' rule says: decimal places, digits grouped "
                "in threes, and text before or after, such as '$'. A decimal column with no rule is "
                "refused rather than drawn as 1260.0; a whole number column with none is written as it is.",
                "A minus sign goes before the prefix: -$40.00.",
                "A 'formats' rule names one 'column', or a 'type' to reach every column of it, such as the "
                "period columns a cross_tab made. A rule with 'when' holds on the rows that column picks and "
                "beats one without: whole numbers on a count row, percentages on a rate row. A column rule "
                "beats a type rule.",
                "'percent: true' shows 0.3 as 30.0%. 'zero_text' and 'empty_text' show a zero or an empty "
                "value as other text, such as '-'.",
                "'line_above' and 'line_below' draw one rule over a row ('row_styles') or a single cell "
                "('cell_styles'); 'line_weight' sets its thickness in points. A cell style beats a row style.",
                "'widths' fixes a column's width in inches; columns without one fit their text. Fixed widths "
                "too wide for the page are refused rather than cut, unless 'widths_fit: shrink', which narrows "
                "every stated width by one factor until the table fits. A column narrowed below its text is not "
                "wrapped, so look at the PDF.",
                "'align' lines a column's cells and its heading up left, center or right, by 'column' or 'type': "
                "{column: figure, align: right} puts figures written as text, such as '30.0%' or '-', flush right "
                "like numbers. Left out, text lines up left and numbers right. A column rule beats a type rule.",
                "'position' places a table narrower than the page across it: left (left out), center or right.",
                "The letterhead's 'label_style: {bold: false, align: right}' draws plain labels set against their "
                "values, as in 'Date: 2026-11-30'. Left out, labels are bold and line up left.",
                "'drop_empty_columns' leaves a column out of one document's table when it is empty on every one "
                "of that document's rows: null, or blank text. Columns to its right move left, and its width, "
                "format and cell-style rules are skipped there. A rule names one 'column' or a 'type', such as "
                "Float64; a column the block does not draw is refused. Every column is still checked, so a "
                "decimal column with no format rule is refused even where it is empty.",
                "'heading_labels' and 'heading_labels_from' draw other text in place of a column's name; the "
                "data keeps its names. 'heading_labels_from' names a port with text columns 'column' and "
                "'label'. With 'file_name_from', a labels port that has that column is split per document like "
                "the others; one without it gives every document all its rows. A column with no label keeps "
                "its name; two labels for one column, or a label for a column the block does not draw, are "
                "refused. Two columns may share a label.",
                "'blank_headings' leaves a column's heading cell empty. 'heading_style' sets the heading row's "
                "'bold', 'size' and 'line_below'; each left out keeps the usual look: bold, with a line under it. "
                "'title_style' sets a title's 'size' and 'bold'; left out, 12 points and bold.",
                "'title_from' on a table block takes the title from a text column of its port, so each document "
                "can have its own, such as 'Partner A Calculation'. Every row of one document must hold the same "
                "value there, or the run stops, naming the document and the values. An empty value, null or blank, "
                "draws no title on that document. The column is not drawn in the table. 'title_style' applies to "
                "it; 'title' and 'title_from' together are refused.",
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
                "The logo is drawn 0.75 inches tall. 'logo_width' or 'logo_height' alone sizes it keeping its "
                "shape; both set both.",
                "Every document is drawn and checked before any file is written, and the same rows "
                "always give the same file, byte for byte.",
                "With 'file_name_from' the rules of write_csv and write_excel apply: each value must be "
                "a safe file name, and a matching file this run does not write stops the run unless "
                "clear_matching_files is true.",
                EXCEPT_MATCHING_NOTE,
                FILE_NAME_PORT_NOTE,
                "With 'file_name_port' every port is drawn whole into the one document, the naming port "
                "excepted: it gives the name only, and is a port of its own.",
                "The folder of 'path' must already exist, unless 'make_folders' is true: then it is made "
                "after every check has passed, just before the PDF is written.",
                "With 'file_name_from' and no rows at all there is no document to write, and the run stops, "
                "unless 'allow_empty' is true. Then no PDF is written, 'clear_matching_files' still clears, and "
                "'written' has one row: the configured path, with status 'skipped'.",
                "Without 'file_name_from', 'allow_empty: true' writes no PDF when every port has no rows. A PDF "
                "left at 'path' by last run is removed (it needs 'overwrite'), so it cannot stand in for this "
                "run's, and 'written' says 'removed'; with none there, 'skipped'.",
                *STORAGE_WRITE_NOTES,
                "The logo is read from this computer only; a 'logo' in storage, such as an 's3://' address, is "
                "refused. Keep the logo in the project.",
            ),
            field_help={
                "path": "For example 'out/invoices/*.pdf' with file_name_from: invoice_file.",
                "logo": "For example 'config/assets/logo.png'.",
                EXCEPT_MATCHING: EXCEPT_MATCHING_HELP,
                FILE_NAME_PORT: FILE_NAME_PORT_HELP,
                MAKE_FOLDERS: MAKE_FOLDERS_HELP,
                "logo_width": "For example 1.5, with 'logo_height' left out to keep the picture's shape.",
                "allow_empty": "Set it when a month may have no documents, such as no partner owed a statement.",
                **storage_field_help(writes=True),
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse a path that is not a PDF, a logo that is missing with nothing to draw instead, and a
        block whose settings do not fit its kind, and owner-only permissions on Windows."""
        refuse_owner_only_on_windows("write_pdf", config)
        check_archive_settings("write_pdf", config, writes=("path",), other=("logo",))
        if is_remote(config.get("logo")):
            raise ConfigError(
                f"write_pdf reads 'logo' from this computer only, but it is '{config['logo']}', an address in "
                f"storage. Keep the logo in the project and name it there, such as 'config/assets/logo.png'"
            )
        check_addresses("write_pdf", config, ("path",), written=("path",))
        path, column = config["path"], config.get(FILE_NAME_FROM)
        if not path.lower().endswith(".pdf"):
            raise ConfigError(f"write_pdf writes .pdf files; got path '{path}'")
        check_file_name_port("write_pdf", config, _document_ports(config))
        check_path("write_pdf", path, column)
        check_except_matching("write_pdf", path, config)
        require_output_folder("write_pdf", path, make=bool(config.get(MAKE_FOLDERS)))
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
        for name in ("logo_width", "logo_height"):
            inches = config.get(name)
            if inches is None:
                continue
            if logo is None:
                raise ConfigError(f"write_pdf was given {name!r} {inches} but no 'logo' to size; give 'logo', or leave {name!r} out.")
            if not 0 < inches <= _LARGEST_LOGO:
                raise ConfigError(f"write_pdf was given {name!r} {inches}; give more than 0 and at most {_LARGEST_LOGO:g} inches.")
        ports = list(self.input_ports_for(config))
        if len(set(ports)) != len(ports):
            raise ConfigError(f"write_pdf was told to read a port twice: {', '.join(ports)}. Give each block its own port.")
        for index, block in enumerate(config["blocks"]):
            where = f"block {index + 1} (port {block['port']!r})"
            if block["kind"] == "text":
                stray = [name for name in _TABLE_SETTINGS if block.get(name) is not None]
                if stray:
                    raise ConfigError(f"write_pdf was given {', '.join(map(repr, stray))} on {where}, a text block; those are for a table.")
            if block.get("headings") is False:
                stray = [name for name in _HEADING_SETTINGS if block.get(name) is not None]
                if stray:
                    raise ConfigError(
                        f"write_pdf was given {', '.join(map(repr, stray))} on {where}, which has 'headings: false'; they change "
                        f"the heading row, which that leaves out."
                    )
            if block.get("title") is not None and block.get("title_from") is not None:
                raise ConfigError(f"write_pdf was given both 'title' and 'title_from' on {where}; a block has one title. Keep one.")
            if block.get("title_from") is not None and block["title_from"] == column and config.get(FILE_NAME_PORT) is None:
                raise ConfigError(
                    f"write_pdf was given 'title_from' {column!r} on {where}, which is 'file_name_from' and so not in a "
                    f"document's rows; copy it to another column with a formula step, and name that."
                )
            if block.get("title_style") is not None and not block.get("title") and block.get("title_from") is None:
                raise ConfigError(
                    f"write_pdf was given 'title_style' on {where}, which has no 'title' or 'title_from' to style; give one, "
                    f"or leave 'title_style' out."
                )
            for name, size in (
                ("font_size", block.get("font_size")),
                ("heading_style: size", (block.get("heading_style") or {}).get("size")),
                ("title_style: size", (block.get("title_style") or {}).get("size")),
            ):
                if size is not None and not _SMALLEST_FONT <= size <= 40:
                    raise ConfigError(f"write_pdf was given {name!r} {size} on {where}; give {_SMALLEST_FONT:g} to 40.")
            _check_heading_settings(block, where)
            for field in ("formats", "cell_styles", "widths", "drop_empty_columns", "align"):
                seen: set[tuple[Any, Any, Any]] = set()
                for rule in block.get(field) or ():
                    aimed = [name for name in ("column", "type") if rule.get(name) is not None]
                    if len(aimed) != 1:
                        raise ConfigError(
                            f"write_pdf was given a {field!r} rule on {where} with {'both' if aimed else 'neither'} of 'column' "
                            f"and 'type'; give one."
                        )
                    key = (rule.get("column"), rule.get("type"), rule.get("when"))
                    if field != "cell_styles" and key in seen:
                        raise ConfigError(f"write_pdf was given two {field!r} rules for the same {aimed[0]} on {where}; keep one.")
                    seen.add(key)
            for rule in block.get("formats") or ():
                if not 0 <= rule["decimals"] <= 10:
                    raise ConfigError(f"write_pdf was given 'decimals' {rule['decimals']} on {where}; give 0 to 10.")
            for rule in block.get("widths") or ():
                if not 0 < rule["inches"] <= 20:
                    raise ConfigError(f"write_pdf was given a width of {rule['inches']} inches on {where}; give more than 0 and at most 20.")
            for rule in [*(block.get("row_styles") or ()), *(block.get("cell_styles") or ())]:
                weight = rule.get("line_weight")
                if weight is not None and not 0 < weight <= 5:
                    raise ConfigError(f"write_pdf was given 'line_weight' {weight} on {where}; give more than 0 and at most 5 points.")
                for name in ("fill", "font_colour"):
                    colour = rule.get(name)
                    if colour is not None and (len(colour) != _COLOUR_LENGTH or not colour.startswith("#")):
                        raise ConfigError(f"write_pdf was given {name!r} {colour!r} on {where}; write a colour as '#RRGGBB'.")

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Draw every document in memory, checking every column, row and width; nothing is written."""
        documents = _documents(inputs, config)
        if config.get(FILE_NAME_FROM) is not None:
            written = [Path(path) for path, _ in documents]
            check_folder("write_pdf", config["path"], written, config["overwrite"], config[CLEAR_MATCHING_FILES], config)
        elif is_remote(config["path"]):
            refuse_to_overwrite_object("write_pdf", config["path"], "overwrite", config["overwrite"], config)

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        documents = _documents(inputs, config)
        if config.get(FILE_NAME_FROM) is not None and config[CLEAR_MATCHING_FILES]:
            clear(config["path"], config, "write_pdf")
        for path, data in documents:
            write_file(path, data, config, "write_pdf")
        if not documents:
            path = config["path"]
            if config.get(FILE_NAME_FROM) is None and is_remote(path) and stored_size("write_pdf", "path", path, config) is not None:
                # Not written this run, so last run's document must not stand in for it.
                remove_if_there("write_pdf", path, config)
                return Ports({WRITTEN_PORT: receipt([(path, REMOVED)])})
            if config.get(FILE_NAME_FROM) is None and not is_remote(path) and Path(path).is_file():
                Path(path).unlink()
                return Ports({WRITTEN_PORT: receipt([(path, REMOVED)])})
            value = name_from_port("write_pdf", inputs, config)
            return Ports({WRITTEN_PORT: receipt([(config["path"] if value is None else named(config["path"], value), SKIPPED)])})
        return Ports({WRITTEN_PORT: receipt([(path, WRITTEN) for path, _ in documents])})


def _check_heading_settings(block: Mapping[str, Any], where: str) -> None:
    """Refuse two labels for one column, a column listed twice in 'blank_headings', and a column given
    both a label and a blank heading."""
    labelled: set[str] = set()
    for rule in block.get("heading_labels") or ():
        if rule["column"] in labelled:
            raise ConfigError(f"write_pdf was given two 'heading_labels' for column {rule['column']!r} on {where}; keep one.")
        labelled.add(rule["column"])
    blank = list(block.get("blank_headings") or ())
    twice = sorted({name for name in blank if blank.count(name) > 1})
    if twice:
        raise ConfigError(f"write_pdf was given 'blank_headings' {', '.join(map(repr, twice))} twice on {where}; list each column once.")
    both = sorted(labelled & set(blank))
    if both:
        raise ConfigError(
            f"write_pdf was given both a 'heading_labels' label and 'blank_headings' for {', '.join(map(repr, both))} on "
            f"{where}; a heading cannot be labelled and left empty. Keep one."
        )


# ---------------------------------------------------------------------------
# Splitting the ports into documents
# ---------------------------------------------------------------------------


def _documents(inputs: Ports, config: Mapping[str, Any]) -> list[tuple[str, bytes]]:
    """Each document's path and its drawn bytes, in the order the values first appear.

    With 'file_name_from', a heading labels port without that column gives all its rows to every
    document. With 'file_name_port', one document of every port's rows, named by that port's one value.
    With no rows at all, 'allow_empty' gives no documents, once every column is checked.
    """
    ports = _document_ports(config)
    column = config.get(FILE_NAME_FROM)
    value = name_from_port("write_pdf", inputs, config)
    if column is None or value is not None:
        if config["allow_empty"] and all(inputs[port].height == 0 for port in ports):
            # Nothing to draw this run: no document, once every column is checked.
            _check_columns({port: inputs[port] for port in ports}, config)
            return []
        books = [(config["path"] if value is None else named(config["path"], value), {port: inputs[port] for port in ports})]
    else:
        labels = {block["heading_labels_from"] for block in config["blocks"] if block.get("heading_labels_from")}
        whole = {port for port in labels if column not in inputs[port].columns}
        parts = {port: split("write_pdf", inputs[port], column, config["path"], port) for port in ports if port not in whole}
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
        if not values and config["allow_empty"]:
            _check_columns({port: inputs[port] if port in whole else inputs[port].drop(column) for port in ports}, config)
            return []
        if not values:
            raise DataError(
                f"write_pdf was given no rows, so there is no value of {column!r} to name a document after; an empty "
                f"run looks like a quiet month even when something upstream failed; set allow_empty: true if it may be",
                offending=None,
                total=0,
            )
        books = []
        for value in values:
            rows = {
                port: inputs[port] if port in whole else next((frame for v, _, frame in parts[port] if v == value), inputs[port].drop(column).head(0))
                for port in ports
            }
            books.append((named(config["path"], value), rows))
    return [(path, _draw(rows, config, Path(path).name)) for path, rows in books]


def _check_columns(frames: Mapping[str, pl.DataFrame], config: Mapping[str, Any]) -> None:
    """Every check on the ports' columns that drawing makes, for a run with no documents to draw."""
    heading = config.get("letterhead")
    if heading is not None:
        require_columns(frames[heading["port"]], [field["column"] for field in heading["fields"]], "letterhead", heading["port"])
    for index, block in enumerate(config["blocks"]):
        frame = frames[block["port"]]
        if block["kind"] == "text":
            require_columns(frame, ["text"], "blocks", block["port"])
        else:
            labels = frames[block["heading_labels_from"]] if block.get("heading_labels_from") else None
            _cells(block, frame.head(0), labels, f"block {index + 1} (port {block['port']!r})")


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
        labels = rows[block["heading_labels_from"]] if block.get("heading_labels_from") else None
        flowables.extend(_block(block, frame, labels, width, f"block {index + 1} (port {block['port']!r}) of '{name}'"))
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
        across, down = config.get("logo_width"), config.get("logo_height")
        if across is None and down is None:
            down = _LOGO_HEIGHT
        if across is None:
            across = down * image.imageWidth / image.imageHeight
        if down is None:
            down = across * image.imageHeight / image.imageWidth
        left = Image(logo, width=across * inch, height=down * inch)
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
        look = heading.get("label_style") or {}
        label_font = "Helvetica" if look.get("bold") is False else "Helvetica-Bold"
        commands = [("FONT", (0, 0), (0, -1), label_font, 9), ("FONT", (1, 0), (1, -1), "Helvetica", 9)]
        if look.get("align") == "right":
            commands.append(("ALIGN", (0, 0), (0, -1), "RIGHT"))
        fields.setStyle(TableStyle(commands))
        right = fields
    if left == "" and right == "":
        return []
    top = Table([[left, right]], colWidths=[width / 2, width / 2])
    top.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (1, 0), "RIGHT")]))
    return [top, Spacer(1, 0.25 * inch)]


def _block(block: Mapping[str, Any], frame: pl.DataFrame, labels: pl.DataFrame | None, width: float, where: str) -> list[Any]:
    from reportlab.lib.units import inch
    from reportlab.platypus import Spacer

    flowables: list[Any] = []
    title = _title_text(block, frame, where) if block.get("title_from") is not None else block.get("title")
    if title:
        flowables.append(_title(title, block.get("title_style")))
    if block["kind"] == "text":
        require_columns(frame, ["text"], "blocks", block["port"])
        styles = frame["style"].to_list() if "style" in frame.columns else [None] * frame.height
        for text, style in zip(frame["text"].to_list(), styles, strict=True):
            if style is not None and style not in _TEXT_STYLES:
                raise DataError(f"write_pdf was given the style {style!r} in {where}; use {', '.join(_TEXT_STYLES)}", offending=None, total=frame.height)
            flowables.append(_paragraph(text or "", style or "body"))
    else:
        flowables.append(_table(block, frame, labels, width, where))
    flowables.append(Spacer(1, 0.2 * inch))
    return flowables


def _title_text(block: Mapping[str, Any], frame: pl.DataFrame, where: str) -> str | None:
    """This document's title from its 'title_from' column: the one value its rows hold, or None when
    that value is null or blank. Rows holding more than one value are refused, naming the values."""
    column = _title_column(block, frame, where)
    values = frame[column].unique(maintain_order=True).to_list()
    if len(values) > 1:
        raise DataError(
            f"write_pdf was given 'title_from' {column!r} in {where}, whose rows hold {len(values)} titles: "
            f"{', '.join(map(repr, values))}. A document has one title; give every row of it the same value",
            offending=frame,
            total=frame.height,
        )
    if not values or values[0] is None or not values[0].strip():
        return None
    return str(values[0])


def _title_column(block: Mapping[str, Any], frame: pl.DataFrame, where: str) -> str:
    """The 'title_from' column, refused unless the port has it, as text."""
    column = str(block["title_from"])
    require_columns(frame, [column], "title_from", block["port"])
    if frame.schema[column] != pl.String:
        raise ConfigError(f"write_pdf needs 'title_from' column {column!r} in {where} to hold text; it holds {frame.schema[column]}")
    return column


def _title(text: str, look: Mapping[str, Any] | None) -> Any:
    """A block's title: 12 points and bold, unless 'title_style' says otherwise."""
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph
    from xml.sax.saxutils import escape

    if not look:
        return _paragraph(text, "h2")
    plain = _styles()["h2"]
    size = look.get("size") or plain.fontSize
    style = ParagraphStyle(
        "title", parent=plain, fontName="Helvetica" if look.get("bold") is False else "Helvetica-Bold", fontSize=size, leading=size * 1.25
    )
    return Paragraph(escape(text), style)


def _cells(
    block: Mapping[str, Any], frame: pl.DataFrame, labels: pl.DataFrame | None, where: str
) -> tuple[pl.DataFrame, dict[str, tuple[list[str], bool]], dict[str, str]]:
    """Check a table block's columns against its port, and write every cell as text.

    Gives back the columns drawn (the port less its 'when' columns), each column's text and whether it
    is a number, and the heading over each column. Every drawn column is written, even one
    'drop_empty_columns' will leave out, so a column that cannot be drawn is refused whether or not it
    happens to be empty.
    """
    when = list(dict.fromkeys(rule["when"] for field in ("row_styles", "cell_styles", "formats") for rule in block.get(field) or () if rule.get("when")))
    require_columns(frame, when, "when", block["port"])
    for column in when:
        if frame.schema[column] != pl.Boolean:
            raise ConfigError(f"write_pdf needs 'when' column {column!r} in {where} to be true/false; it holds {frame.schema[column]}")
    title = [_title_column(block, frame, where)] if block.get("title_from") is not None else []
    # The title column is not drawn; a 'when' column of the same name is refused above as not text.
    drawn = frame.drop([*when, *title])
    named = {
        field: [rule["column"] for rule in block.get(field) or () if rule.get("column") is not None]
        for field in ("formats", "cell_styles", "widths", "drop_empty_columns", "heading_labels", "align")
    }
    named["blank_headings"] = list(block.get("blank_headings") or ())
    for field, names in named.items():
        missing = [name for name in names if name not in drawn.columns]
        if missing:
            raise ConfigError(f"write_pdf was given {field!r} for {', '.join(map(repr, missing))} in {where}, which it does not draw; it draws: {', '.join(drawn.columns)}")
    headings = _headings(block, labels, drawn, where)
    texts = {column: _column_text(drawn[column], frame, block.get("formats") or (), f"column {column!r} in {where}") for column in drawn.columns}
    return drawn, texts, headings


def _kept(block: Mapping[str, Any], drawn: pl.DataFrame, where: str) -> list[str]:
    """The drawn columns this document keeps: all but those 'drop_empty_columns' reaches that are empty."""
    droppable = _reached(drawn, block.get("drop_empty_columns") or ())
    kept = [name for name in drawn.columns if not (name in droppable and _empty(drawn[name]))]
    if drawn.columns and not kept:
        raise DataError(
            f"write_pdf was given 'drop_empty_columns' in {where}, and every column it draws is empty, so its table would "
            f"have no columns. Leave at least one column out of 'drop_empty_columns'",
            offending=None,
            total=drawn.height,
        )
    return kept


def _empty(column: pl.Series) -> bool:
    """Whether a column holds nothing on any row: every value null, or text that is blank."""
    if column.dtype == pl.String:
        return bool(column.str.strip_chars().fill_null("").eq("").all())
    return column.null_count() == column.len()


def _headings(block: Mapping[str, Any], labels: pl.DataFrame | None, drawn: pl.DataFrame, where: str) -> dict[str, str]:
    """The heading over each drawn column: its label, empty for 'blank_headings', or else its name."""
    found = {rule["column"]: rule["label"] for rule in block.get("heading_labels") or ()}
    blank = set(block.get("blank_headings") or ())
    if labels is not None:
        port = block["heading_labels_from"]
        require_columns(labels, ["column", "label"], "heading_labels_from", port)
        for name in ("column", "label"):
            if labels.schema[name] != pl.String:
                raise ConfigError(f"write_pdf needs column {name!r} of port {port!r}, the heading labels of {where}, to hold text; it holds {labels.schema[name]}")
        refusals = [
            (pl.col("column").is_null() | pl.col("label").is_null(), "rows with no 'column' or no 'label'; give both on every row, or '' for an empty heading"),
            (~pl.col("column").is_in(drawn.columns), f"labels for columns it does not draw; it draws: {', '.join(drawn.columns)}"),
            (pl.col("column").is_duplicated() | pl.col("column").is_in(list(found)), "two labels for one column; give each column one label"),
            (pl.col("column").is_in(sorted(blank)), "labels for columns 'blank_headings' leaves empty; keep one or the other"),
        ]
        for test, reason in refusals:
            offending = labels.filter(test.fill_null(False))
            if offending.height:
                shown = ", ".join(repr(value) for value in dict.fromkeys(offending["column"].to_list()))
                raise DataError(f"write_pdf was given heading labels in port {port!r} for {where} with {reason}. Columns: {shown}", offending=offending, total=labels.height)
        found |= dict(zip(labels["column"].to_list(), labels["label"].to_list(), strict=True))
    return {name: "" if name in blank else found.get(name, name) for name in drawn.columns}


def _table(block: Mapping[str, Any], frame: pl.DataFrame, labels: pl.DataFrame | None, width: float, where: str) -> Any:
    """A table of the port's rows, shrunk to fit the page down to the smallest font, or refused.

    With 'widths_fit: shrink', stated widths too wide for the page are narrowed by one factor first.
    """
    from reportlab.lib import colors
    from reportlab.platypus import Table, TableStyle

    drawn, texts, headings = _cells(block, frame, labels, where)
    kept = _kept(block, drawn, where)
    shown = drawn.select(kept)
    cells = [texts[name][0] for name in kept]
    right = [texts[name][1] for name in kept]
    show_headings = block.get("headings", True) is not False
    data = ([[headings[name] for name in kept]] if show_headings else []) + [list(row) for row in zip(*cells, strict=True)] if cells else []
    offset = 1 if show_headings else 0
    inches = _reached(shown, [rule for rule in block.get("widths") or () if rule.get("type")]) | _reached(shown, [rule for rule in block.get("widths") or () if rule.get("column")])
    stated = [inches[name]["inches"] * 72 if name in inches else None for name in kept]
    look = block.get("heading_style") or {}
    start = size = block.get("font_size") or _DEFAULT_FONT

    def build(widths: list[float | None], size: float) -> tuple[Any, float]:
        position = (block.get("position") or "left").upper()
        table = Table(data or [[""]], repeatRows=1 if show_headings else 0, hAlign=position, colWidths=widths if any(widths) else None)
        commands: list[Any] = [("FONT", (0, 0), (-1, -1), "Helvetica", size), ("VALIGN", (0, 0), (-1, -1), "TOP")]
        if show_headings:
            # A stated heading size shrinks with the table, keeping its size beside the rows.
            heading_size = size if look.get("size") is None else max(_SMALLEST_FONT, look["size"] * size / start)
            commands.append(("FONT", (0, 0), (-1, 0), "Helvetica" if look.get("bold") is False else "Helvetica-Bold", heading_size))
            if look.get("line_below") is not False:
                commands.append(("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.black))
        commands += [("ALIGN", (index, 0), (index, -1), "RIGHT") for index, flag in enumerate(right) if flag]
        # A stated alignment, the heading's too; a column rule beats a type rule.
        aligned = _reached(shown, [rule for rule in block.get("align") or () if rule.get("type")]) | _reached(
            shown, [rule for rule in block.get("align") or () if rule.get("column")]
        )
        commands += [("ALIGN", (kept.index(name), 0), (kept.index(name), -1), rule["align"].upper()) for name, rule in aligned.items()]
        for rule in block.get("row_styles") or ():
            for index in frame[rule["when"]].fill_null(False).arg_true().to_list():
                commands += _style_commands(rule, (0, index + offset), (-1, index + offset), size)
        cell_rules = block.get("cell_styles") or ()
        # A type rule first, then a column rule, so the column rule wins whatever the order written.
        for rule in [r for r in cell_rules if r.get("type")] + [r for r in cell_rules if r.get("column")]:
            rows = frame[rule["when"]].fill_null(False).arg_true().to_list() if rule.get("when") else range(frame.height)
            for name in _reached(shown, [rule]):
                column = kept.index(name)
                for index in rows:
                    commands += _style_commands(rule, (column, index + offset), (column, index + offset), size)
        table.setStyle(TableStyle(commands))
        return table, table.wrap(width, 10_000)[0]

    while True:
        table, drawn_width = build(stated, size)
        if drawn_width <= width:
            return table
        fixed = sum(inches for inches in stated if inches is not None)
        free = drawn_width - fixed
        if block.get("widths_fit") == "shrink" and fixed and free < width:
            # Every stated width narrowed by one factor, so the table fills the page and no more.
            factor = (width - free) / fixed * (1 - 1e-9)
            table, drawn_width = build([None if inches is None else inches * factor for inches in stated], size)
            if drawn_width <= width:
                return table
        if size <= _SMALLEST_FONT or all(stated):
            raise DataError(
                f"write_pdf cannot fit {where} on the page: it is {drawn_width / 72:.1f} inches wide, and the page leaves "
                f"{width / 72:.1f}. Draw fewer or narrower columns, or use orientation: landscape",
                offending=None,
                total=frame.height,
            )
        size = max(_SMALLEST_FONT, size - 0.5)


def _style_commands(rule: Mapping[str, Any], start: tuple[int, int], end: tuple[int, int], size: float) -> list[Any]:
    """The table commands for one style over the cells from `start` to `end`."""
    from reportlab.lib import colors

    commands: list[Any] = []
    if rule.get("bold"):
        commands.append(("FONT", start, end, "Helvetica-Bold", size))
    if rule.get("fill"):
        commands.append(("BACKGROUND", start, end, colors.HexColor(rule["fill"])))
    if rule.get("font_colour"):
        commands.append(("TEXTCOLOR", start, end, colors.HexColor(rule["font_colour"])))
    weight = rule.get("line_weight")
    if rule.get("box"):
        commands.append(("BOX", start, end, weight or 1, colors.black))
    if rule.get("line_above"):
        commands.append(("LINEABOVE", start, end, weight or 0.75, colors.black))
    if rule.get("line_below"):
        commands.append(("LINEBELOW", start, end, weight or 0.75, colors.black))
    return commands


def _reached(drawn: pl.DataFrame, rules: Any) -> dict[str, Mapping[str, Any]]:
    """The columns each rule reaches, by its 'column', or by its 'type' as write_excel's rules do."""
    from ._workbook_rules import resolve_rules

    reached: dict[str, Mapping[str, Any]] = {}
    for rule in rules:
        for name in resolve_rules(drawn.schema, [{"type": rule.get("type"), "column": rule.get("column")}]):
            reached[name] = rule
    return reached


def _column_text(column: pl.Series, frame: pl.DataFrame, rules: Any, where: str) -> tuple[list[str], bool]:
    """A column written as text: by its rule without 'when' (a column rule beats a type rule), then on
    the rows each 'when' picks by that rule. A decimal cell no rule reaches is refused."""
    name = column.name
    single = column.to_frame()
    plain = [rule for rule in rules if not rule.get("when")]
    base = (_reached(single, [r for r in plain if r.get("type")]) | _reached(single, [r for r in plain if r.get("column")])).get(name)
    picked = [rule for rule in rules if rule.get("when")]
    overrides = [r for r in picked if r.get("type")] + [r for r in picked if r.get("column")]
    overrides = [rule for rule in overrides if name in _reached(single, [rule])]
    covered = pl.Series([base is not None] * frame.height, dtype=pl.Boolean)
    for rule in overrides:
        covered = covered | frame[rule["when"]].fill_null(False)
    if column.dtype.is_numeric() and (column.dtype.is_float() or isinstance(column.dtype, pl.Decimal)) and not covered.all():
        raise ConfigError(
            f"write_pdf needs a 'formats' rule for the decimal {where} on every row, so it is not drawn as 1260.0; give its "
            f"decimals, such as {{column: {name}, decimals: 2, prefix: '$'}}"
        )
    texts, is_number = _as_text(column, base, where) if base is not None or not overrides else ([""] * frame.height, True)
    for rule in overrides:
        alternative, _ = _as_text(column, rule, where)
        for index in frame[rule["when"]].fill_null(False).arg_true().to_list():
            texts[index] = alternative[index]
    return texts, is_number


def _as_text(column: pl.Series, rule: Mapping[str, Any] | None, where: str) -> tuple[list[str], bool]:
    """A column written as text, and whether it is a number (drawn on the right)."""
    dtype = column.dtype
    if dtype.is_numeric():
        if rule is None:
            return [("" if value is None else str(value)) for value in column.to_list()], True
        frame = column.to_frame("value")
        if rule.get("percent"):
            frame = frame.with_columns(pl.col("value").cast(pl.Float64) * 100)
        separator = "','" if rule.get("thousands", True) is not False else "''"
        written = frame.select(compile_for(frame, f"format_number([value], {rule['decimals']}, {separator}, '.')", "formats"))[:, 0]
        prefix = rule.get("prefix") or ""
        suffix = (rule.get("suffix") or "") if not rule.get("percent") else "%" + (rule.get("suffix") or "")
        value = pl.col("written")
        shown = pl.when(value.is_null()).then(pl.lit(rule.get("empty_text") or ""))
        if rule.get("zero_text") is not None:
            shown = shown.when(pl.col("number") == 0).then(pl.lit(rule["zero_text"]))
        texts = pl.DataFrame({"written": written, "number": column}).select(
            shown.when(value.str.starts_with("-"))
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


_QUARTERS_PATH: Final[str] = f"{SCRATCH_TOKEN}/statement_*.pdf"


def _quarters_example() -> WorkedExample:
    grid = pl.DataFrame(
        {
            "partner": ["Partner A", "Partner A", "Partner B", "Partner B"],
            "line": ["Sales", "Fee", "Sales", "Fee"],
            "2026-Q1": [1234.56, 123.46, None, None],
            "2026-Q2": [1000.0, 100.0, None, None],
            "2026-Q3": [800.0, 80.0, 500.0, 50.0],
        }
    )
    labels = pl.DataFrame({"column": ["2026-Q1", "2026-Q2", "2026-Q3"], "label": ["Jan-Mar 2026", "Apr-Jun 2026", "Jul-Sep 2026"]})
    return WorkedExample(
        scenario="a grid of quarters per partner, leaving out the quarters a partner has no figures for, under headings "
        "from a port",
        configuration={
            "path": _QUARTERS_PATH,
            FILE_NAME_FROM: "partner",
            "blocks": [
                {
                    "kind": "table",
                    "port": "grid",
                    "title": "Fees by quarter",
                    "formats": [{"type": "Float64", "decimals": 2}],
                    "drop_empty_columns": [{"type": "Float64"}],
                    "heading_labels": [{"column": "line", "label": "Item"}],
                    "heading_labels_from": "labels",
                }
            ],
        },
        explanation="Partner A's PDF has columns Item, Jan-Mar 2026, Apr-Jun 2026 and Jul-Sep 2026. Partner B has "
        "figures for the third quarter only, so its table has Item and Jul-Sep 2026. The labels port has no 'partner' "
        "column, so both documents use all its rows. The data's column names do not change.",
        inputs=Ports({"grid": grid, "labels": labels}),
        outputs=Ports(
            {
                WRITTEN_PORT: receipt(
                    [(_QUARTERS_PATH.replace("*", "Partner A"), WRITTEN), (_QUARTERS_PATH.replace("*", "Partner B"), WRITTEN)]
                )
            }
        ),
    )


_TITLES_PATH: Final[str] = f"{SCRATCH_TOKEN}/calculation_*.pdf"


def _titles_example() -> WorkedExample:
    lines = pl.DataFrame(
        {
            "document": ["A-1", "A-1", "B-2"],
            "heading": ["Partner A Calculation", "Partner A Calculation", "Calculation"],
            "line": ["Revenue", "Share", "Revenue"],
            "amount": [1234.56, 370.37, 1000.0],
        }
    )
    return WorkedExample(
        scenario="a table whose title changes from one document to the next",
        configuration={
            "path": _TITLES_PATH,
            FILE_NAME_FROM: "document",
            "blocks": [{"kind": "table", "port": "lines", "title_from": "heading", "formats": [{"column": "amount", "decimals": 2}]}],
        },
        explanation="calculation_A-1.pdf has the title 'Partner A Calculation' over its two lines, and calculation_B-2.pdf "
        "has 'Calculation' over its one. The 'heading' column is not drawn in the table.",
        inputs=Ports({"lines": lines}),
        outputs=Ports({WRITTEN_PORT: receipt([(_TITLES_PATH.replace("*", "A-1"), WRITTEN), (_TITLES_PATH.replace("*", "B-2"), WRITTEN)])}),
    )


REGISTRY.register(WritePdf())
