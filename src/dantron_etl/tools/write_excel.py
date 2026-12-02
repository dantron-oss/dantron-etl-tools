"""WriteExcel: write each named frame to its own tab of one XLSX workbook.

The workbook starts from a template, if one is named, or from nothing. It is opened once and saved
once, however many tabs there are. The parts live in sibling modules: `_workbook_checks` (refusals
before the workbook opens), `_workbook_rules` (which columns a rule applies to), `_workbook_file`
(opening it), `_workbook_cells` (values and number formats), `_workbook_layout` (headings, widths,
wrapping, tables) and `_workbook_examples`. What a cell can hold is in `_spreadsheet.py`.

Why: docs/design/tools.md#write_excel
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import (
    REGISTRY,
    ConfigError,
    ConfigField,
    DataError,
    Ports,
    ToolHelp,
)
from ..column_types import DECLARED_TYPES
from ._archives import check_archive_settings
from ._spreadsheet import (
    MAX_CELL_TEXT,
    MAX_CELL_DIGITS,
    MAX_DATA_ROWS,
    MAX_EXACT_INTEGER,
    MAX_SHEET_ROWS,
    require_xlsx_path,
    past_cell_digits,
    unsupported_dtype_reason,
)
from ._file_access import OWNER_ONLY_NOTE, PERMISSIONS, permissions_field, refuse_owner_only_on_windows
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
    fits,
)
from ._storage import (
    STORAGE_WRITE_NOTES,
    check_addresses,
    is_remote,
    local_copy,
    refuse_to_overwrite_object,
    remove_if_there,
    stored_size,
    storage_field_help,
    storage_settings,
)
from ._workbook_checks import (
    names_the_same_file,
    table_name,
    validate_format_rules,
    validate_formatted_columns,
    validate_layout,
    validate_layout_columns,
    validate_tab_name,
    validate_table_names,
)
from ._workbook_examples import (
    empty_quarters_left_out_example,
    laid_out_example,
    side_by_side_example,
    turned_table_example,
    one_workbook_per_value_example,
    formulas_example,
    pack_with_cover_example,
    placed_tables_example,
    plain_write_example,
    styled_tab_example,
    template_example,
    keyed_grid_example,
    total_under_table_example,
    fill_template_example,
)
from ._workbook_file import (
    BLANK,
    EMPTY_TEXT,
    KEEP,
    REFUSE,
    SavedError,
    empty_tab,
    kept_tabs,
    load_template,
    opened_once,
    refuse_names_in_use,
    refuse_replacing,
    save_stable,
    stored_results,
    template_tabs,
)
from ._workbook_fill import (
    Area,
    TemplateView,
    ACCEPT_TEMPLATE_LOSSES,
    LOSS_NAMES,
    accept_losses_field,
    check_fill_tab,
    clear_values,
    dropped_losses,
    cleared_areas,
    fill_fields,
    is_fill,
    refuse_pivot_elsewhere,
    template_cell_figures,
    template_cell_refs,
    template_view,
    validate_accepted_losses,
    validate_fill_entries,
    validate_template_cells,
    written_areas,
)
from ._receipts import REMOVED, SKIPPED, WRITTEN, WRITTEN_PORT, receipt
from ._workbook_pivots import check_pivots, pivot_sources, pivots_field, point_pivots
from ._workbook_formulas import (
    Formula,
    Placement,
    formula_cells,
    formula_fields,
    validate_formula_columns,
    validate_formula_rules,
    validate_matched_columns,
)
from ._workbook_formulas import _per_column as per_column_rules
from ._workbook_place import MAX_COLUMNS, block_spec, place_tables, refuse_overlaps, validate_band, validate_placement, with_placement
from ._workbook_date_headings import (
    DATE_HEADINGS,
    DATE_HEADINGS_NOTES,
    date_headings_field,
    refuse_date_headings_under_pivots,
    validate_date_heading_columns,
    validate_date_headings,
)
from ._workbook_columns import (
    column_fields,
    is_turned,
    refuse_formulas_on_left_out,
    refuse_formulas_on_turned,
    refuse_hiding_other_tables,
    validate_column_columns,
    validate_columns,
    without_dropped,
)
from ._workbook_plan import SHEET_NAME_FROM, SHEET_NAME_FROM_PORT, Book, Tab, plan
from ._workbook_stream import (
    OVERFLOW,
    STREAMING,
    STREAMING_NOTES,
    check_streamed,
    is_streamed,
    overflow_field,
    overflows,
    save_streamed,
    stream_tab,
    streamed_example,
    streaming_field,
    tab_streamed_example,
    tab_streaming_field,
    validate_streaming,
    write_streamed,
)
from ._workbook_tabs import (
    TEXT_STYLES,
    text_styles,
    validate_fields_columns,
    validate_fields_entry,
    validate_notes_columns,
    validate_notes_entry,
    write_planned_tab,
)
from ._workbook_style import (
    STYLE_PROPERTIES,
    style_fields,
    tab_look_fields,
    validate_row_height,
    validate_style,
    validate_tab_look,
    validate_tab_look_columns,
    written_columns,
)


class WriteExcel:
    """Write each named frame to its own tab of one XLSX workbook. Produces nothing."""

    name = "write_excel"
    description = "Write tables to the tabs of one Excel workbook, optionally into a template."
    category = "output"
    # Empty: the ports come from 'sheets', through input_ports_for.
    input_ports = ()
    output_ports = (WRITTEN_PORT,)

    def input_ports_for(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        """Every port the sheet entries name, in the order written: each entry's, its band's, and its blocks' and their bands'.

        This sees the configuration before it is checked, so it skips anything malformed. The config check
        that follows refuses it by name.
        """
        entries = config.get("sheets")
        if not isinstance(entries, list):
            return ()
        ports = [port for entry in entries if isinstance(entry, dict) for port in _ports_named(entry)]
        # A port of tab names may serve several tabs, and may also be a table's own port.
        for entry in entries:
            source = entry.get(SHEET_NAME_FROM_PORT) if isinstance(entry, dict) else None
            port = source.get("port") if isinstance(source, dict) else None
            if isinstance(port, str) and port and port not in ports:
                ports.append(port)
        # The port of one row that names the file may be a table's port, or one read only for the name.
        naming = config.get(FILE_NAME_PORT)
        if isinstance(naming, str) and naming and naming not in ports:
            ports.append(naming)
        return tuple(ports)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "path": ConfigField(
                type="string",
                description="The workbook file to write. It must end in .xlsx.",
                required=True,
                non_empty=True,
                file_path=True,
            ),
            "sheets": ConfigField(
                type="array",
                description="One entry per tab: the input port to read, the tab to write it to, "
                "and how the tab looks.",
                required=True,
                non_empty=True,
                items=ConfigField(
                    type="object",
                    description="One tab: the port its rows come from, the tab name, and its layout.",
                    fields=with_placement({
                        "port": ConfigField(
                            type="string",
                            description="The input port whose rows go on this tab, such as 'summary'.",
                            required=True,
                            non_empty=True,
                        ),
                        "sheet": ConfigField(
                            type="string",
                            description="The tab name, such as 'Summary'. At most 31 characters, "
                            "and none of '[' ']' ':' '*' '?' '/' '\\'.",
                            required=True,
                            non_empty=True,
                        ),
                        "kind": ConfigField(
                            type="string",
                            description="'table' (left out) writes the rows under their headings. 'notes' "
                            "writes a cover tab: one paragraph per row, from columns 'text' and 'style'. 'fields' "
                            "writes a list of labels and values, each value its own type: columns 'label', and "
                            "'text', 'number' or 'date', with an optional 'format'.",
                            enum=("table", "notes", "fields"),
                        ),
                        "label_style": ConfigField(
                            type="string",
                            description="With 'kind: fields': the style of the labels, such as label. Left out, body.",
                            enum=tuple(TEXT_STYLES),
                        ),
                        "title": ConfigField(
                            type="array",
                            description="Rows of text above the table, such as a title and a note. The "
                            "headings start on the row after the last one.",
                            items=ConfigField(
                                type="object",
                                description="One title row: its text and its style.",
                                fields={
                                    "text": ConfigField(type="string", description="The text. Empty for a blank row.", required=True),
                                    "style": ConfigField(
                                        type="string",
                                        description="h1, h2, body, note, warn or label. Left out, body.",
                                        enum=tuple(TEXT_STYLES),
                                    ),
                                    "column": ConfigField(
                                        type="string",
                                        description="The column the text goes in, such as 'C'. Left out, the "
                                        "first column of the table or block.",
                                        non_empty=True,
                                    ),
                                },
                            ),
                        ),
                        "label_width": ConfigField(
                            type="number",
                            description="With 'kind: fields': the width of the label column, in characters.",
                        ),
                        "value_width": ConfigField(
                            type="number",
                            description="With 'kind: fields': the width of the value column, in characters.",
                        ),
                        "first": ConfigField(
                            type="boolean",
                            description="Set true to put this tab first in the workbook, before any template tab.",
                        ),
                        SHEET_NAME_FROM: ConfigField(
                            type="string",
                            description="Write one tab per value of this column: each value takes the place "
                            "of the '*' in 'sheet'. The column is not written.",
                            non_empty=True,
                        ),
                        SHEET_NAME_FROM_PORT: ConfigField(
                            type="object",
                            description="Take the tab's name from another port, so the tab is named even in a "
                            "run where its own port has no rows: one value takes the place of the '*' in 'sheet'.",
                            fields={
                                "port": ConfigField(type="string", description="The port holding the name.", required=True, non_empty=True),
                                "column": ConfigField(type="string", description="Its text column holding the name.", required=True, non_empty=True),
                            },
                        ),
                        "allow_empty": ConfigField(
                            type="boolean",
                            description="Set true to write a port with no rows as a tab of headings "
                            "only. Left out, an empty port stops the run.",
                        ),
                        "formats": ConfigField(
                            type="array",
                            description="Number formats for this tab, one rule per entry, each for "
                            "a type or one column. Left out, only dates are formatted.",
                            required=False,
                            items=ConfigField(
                                type="object",
                                description="One rule: a type or a column, and its format code.",
                                fields={
                                    "type": ConfigField(
                                        type="string",
                                        description="Apply the format to every column of this type, "
                                        "such as Float64.",
                                        enum=DECLARED_TYPES,
                                    ),
                                    "column": ConfigField(
                                        type="string",
                                        description="Apply the format to this one column. It beats a "
                                        "rule about the column's type.",
                                        non_empty=True,
                                    ),
                                    "format": ConfigField(
                                        type="string",
                                        description="The spreadsheet's format code, such as '#,##0.00' "
                                        "for money or '0.0%' for a percentage.",
                                        required=True,
                                        non_empty=True,
                                    ),
                                    "when": ConfigField(
                                        type="string",
                                        description="A true/false column: the format holds only on rows where it "
                                        "is true, and beats a rule without 'when' there. The column is not written.",
                                        non_empty=True,
                                    ),
                                },
                            ),
                        ),
                        "widths": ConfigField(
                            type="array",
                            description="Column widths, one rule per entry, each for a type or one "
                            "column. Left out, no width is set.",
                            required=False,
                            items=ConfigField(
                                type="object",
                                description="One rule: what it applies to, and the width it sets.",
                                fields={
                                    "type": ConfigField(
                                        type="string",
                                        description="Set this width on every column of this type.",
                                        enum=DECLARED_TYPES,
                                    ),
                                    "column": ConfigField(
                                        type="string",
                                        description="Set this width on this one column; it beats "
                                        "any rule about the column's type.",
                                        non_empty=True,
                                    ),
                                    "width": ConfigField(
                                        type="number",
                                        description="The width, in characters: more than 0, at most 255.",
                                        required=True,
                                    ),
                                },
                            ),
                        ),
                        "fit_widths": ConfigField(
                            type="boolean",
                            description="Set true to size each column to fit its heading and values, "
                            "up to 60 characters wide, or 'fit_max_width'.",
                            required=False,
                        ),
                        "fit_max_width": ConfigField(
                            type="number",
                            description="With 'fit_widths': the widest a fitted column gets, in "
                            "characters. Left out, 60.",
                        ),
                        "fit_min_width": ConfigField(
                            type="number",
                            description="With 'fit_widths': the least width a fitted column gets, in characters.",
                        ),
                        "wrap": ConfigField(
                            type="array",
                            description="Columns whose text wraps onto several lines, one rule per "
                            "entry, each for a type or one column.",
                            required=False,
                            items=ConfigField(
                                type="object",
                                description="One rule: the type or the column to wrap.",
                                fields={
                                    "type": ConfigField(
                                        type="string",
                                        description="Wrap every column of this type.",
                                        enum=DECLARED_TYPES,
                                    ),
                                    "column": ConfigField(
                                        type="string",
                                        description="Wrap this one column.",
                                        non_empty=True,
                                    ),
                                },
                            ),
                        ),
                        "table": ConfigField(
                            type="object",
                            description="Turn the rows into a spreadsheet table with filter "
                            "dropdowns. Write {} to name it after the tab.",
                            required=False,
                            fields={
                                "name": ConfigField(
                                    type="string",
                                    description="The table's name, such as 'Sales'. Left out, it is made from the tab name.",
                                    non_empty=True,
                                ),
                                "style": ConfigField(
                                    type="string",
                                    description="A built-in table style, such as 'TableStyleLight1'. "
                                    "Left out, the table is plain.",
                                    non_empty=True,
                                ),
                                "exclude_columns": ConfigField(
                                    type="array",
                                    description="Columns written beside the table, outside it, such as a check "
                                    "column. They must be the right-most columns written.",
                                    non_empty=True,
                                    items=ConfigField(type="string", description="One column.", non_empty=True),
                                ),
                            },
                        ),
                        "headings": ConfigField(
                            type="boolean",
                            description="Set false to write the rows with no heading row, such as lines that "
                            "continue the table above with 'gap_after_previous: 0'.",
                        ),
                        "header": ConfigField(
                            type="object",
                            description="How the headings look: bold, a size, a colour, a fill, a "
                            "border, the alignment, wrapping, and the heading row's height.",
                            required=False,
                            fields={
                                **style_fields(),
                                "height": ConfigField(
                                    type="number",
                                    description="The heading row's height in points, such as 30 for two lines of heading.",
                                ),
                            },
                        ),
                        **tab_look_fields(),
                        **column_fields(),
                        **formula_fields(),
                        "wrap_paragraphs": ConfigField(
                            type="boolean",
                            description="On a notes tab: set false to leave each paragraph on one line rather than "
                            "wrapped and sat at the top of its row.",
                        ),
                        "notes_width": ConfigField(
                            type="number",
                            description="On a notes tab: how wide its column of paragraphs is, in characters. Left out, 100.",
                        ),
                        "paragraph_heights": ConfigField(
                            type="string",
                            description="On a notes tab: 'estimate' (left out) stores a height for each wrapped paragraph, "
                            "counted by characters; 'auto' stores none, so the spreadsheet fits each row to its text.",
                            enum=("estimate", "auto"),
                        ),
                        OVERFLOW: overflow_field(),
                        STREAMING: tab_streaming_field(),
                        "blank_headings": ConfigField(
                            type="array",
                            description="Columns whose heading cell is left empty, such as a column of rates under a "
                            "label that already says what they are.",
                            non_empty=True,
                            items=ConfigField(type="string", description="One column.", non_empty=True),
                        ),
                        "blank_headings_styled": ConfigField(
                            type="boolean",
                            description="Set true to give each blank heading cell the heading row's look (bold, border, "
                            "fill, alignment), so a boxed heading row has no gap. Left out, a blank heading is a bare cell.",
                        ),
                        DATE_HEADINGS: date_headings_field(),
                        **fill_fields(),
                    }, tuple(TEXT_STYLES)),
                ),
            ),
            "keep_template_tabs": ConfigField(
                type="array",
                description="With 'template': the template tabs to keep. Every other template tab this step "
                "does not write is left out. Left out, every template tab stays.",
                non_empty=True,
                items=ConfigField(type="string", description="One template tab's name.", non_empty=True),
            ),
            "pivots": pivots_field(),
            STREAMING: streaming_field(),
            "template_values_only": ConfigField(
                type="boolean",
                description="With 'template': set true to write each formula on a template tab that stays as "
                "the result the template last saved, a plain value.",
                default=False,
            ),
            "template_formula_errors": ConfigField(
                type="string",
                description="With 'template_values_only': what to do with a formula whose saved result is an error, "
                "such as #N/A. 'refuse' (left out) stops the run, naming the cell; 'keep' writes the error as the "
                "cell's value; 'blank' leaves the cell empty.",
                enum=(REFUSE, KEEP, BLANK),
                default=REFUSE,
            ),
            ACCEPT_TEMPLATE_LOSSES: accept_losses_field(),
            "template": ConfigField(
                type="string",
                description="A workbook to start from. It is only read. Left out, the workbook starts empty.",
                required=False,
                file_path=True,
            ),
            "overwrite": ConfigField(
                type="boolean",
                description="Set true to allow replacing a file already at 'path', or a template "
                "tab that a sheet entry names.",
                default=False,
            ),
            PERMISSIONS: permissions_field("each workbook"),
            FILE_NAME_FROM: ConfigField(
                type="string",
                description="Write one workbook per value of this column: each value takes the place of "
                "the '*' in 'path'. Every sheet entry's port must carry it, unless 'file_name_port' names the one "
                "port to read it from. Left out, one workbook.",
                required=False,
                default=None,
            ),
            FILE_NAME_PORT: file_name_port_field(),
            MAKE_FOLDERS: make_folders_field(),
            "text_styles": ConfigField(
                type="object",
                description="Changes to the named text styles of title rows, notes and labels, for this workbook: "
                "such as {note: {font_colour: '#404040'}, h2: {size: 11}}.",
                fields={
                    name: ConfigField(
                        type="object",
                        description=f"Changes to {name}.",
                        fields={
                            **style_fields(),
                            "font_name": ConfigField(
                                type="string",
                                description="The font's name for text in this style, such as 'Arial'. It beats the tab's 'font'.",
                                non_empty=True,
                            ),
                            "row_height": ConfigField(
                                type="number",
                                description="The least height, in points, of every row written in this style: title "
                                "rows, fixed cells, paragraphs and labels.",
                            ),
                        },
                    )
                    for name in TEXT_STYLES
                },
            ),
            "skip_file_when_empty": ConfigField(
                type="string",
                description="A port of this step: when it has no rows for a workbook, that workbook is not "
                "written, and the receipt says it was skipped. Without file_name_from, a workbook left at 'path' "
                "by last run is removed (it needs 'overwrite') and the receipt says 'removed'. Left out, every "
                "workbook is written.",
                non_empty=True,
            ),
            CLEAR_MATCHING_FILES: ConfigField(
                type="boolean",
                description="With 'file_name_from': remove every file matching 'path' before writing. Left "
                "out, a matching file this run does not write stops the run.",
                default=False,
            ),
            EXCEPT_MATCHING: except_matching_field(),
            **storage_settings(writes=True),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use write_excel to deliver results as a spreadsheet. Each entry in 'sheets' names an "
                "input port and the tab its rows go to, so one step can write many tabs. Name a "
                "'template' to write the tabs into a workbook you have already laid out, with its "
                "charts, notes and formatting; the other tabs come through as they were. The "
                "workbook is saved to 'path'. This step has no output ports: a flow ends here."
            ),
            examples=(
                plain_write_example(),
                template_example(),
                fill_template_example(),
                laid_out_example(),
                styled_tab_example(),
                pack_with_cover_example(),
                placed_tables_example(),
                formulas_example(),
                total_under_table_example(),
                keyed_grid_example(),
                one_workbook_per_value_example(),
                empty_quarters_left_out_example(),
                side_by_side_example(),
                turned_table_example(),
                streamed_example(),
                tab_streamed_example(),
            ),
            notes=(
                OWNER_ONLY_NOTE,
                "The template is only read. A 'path' naming the same file as the template is refused.",
                "'keep_template_tabs' lists the template tabs to keep; any other template tab the step does "
                "not write is left out, so a template can hold tabs a month does not need.",
                "A pivot table in the template that reads a tab this step writes is refused unless "
                "pivots: {refresh_on_open: true}, since it would go on showing the template's figures. With "
                "it, the pivot reads the rows written, its old figures are cleared, and a spreadsheet works it "
                "out again when it opens the file. Every column the pivot uses must be written. "
                "'clear_filters: true' also shows every item, clearing the template's filters, and writes '(All)' "
                "beside each page filter's label. Filters laid out in several columns are refused with it.",
                "A program that reads the file before a spreadsheet has opened it sees the pivot's cells empty.",
                "Fields a pivot derives itself, such as 'Quarters (Date)' grouped from a date or a calculated field, are "
                "not columns: they are rebuilt on refresh. The field a grouping is built from must be written. Field "
                "names are matched exactly as the template stores them.",
                "'template_values_only: true' writes each formula on a template tab that stays as the "
                "result the template last saved, a plain value that every program reads alike. A formula "
                "with no saved result, from a template never saved in a spreadsheet, or with an error "
                "such as #N/A, is refused, naming the cell. A formula that saved empty text, such as "
                "=IF(A1>0,\"\",1), has a result: it is written as an empty cell.",
                "The file already at 'path' is never read. Each run builds the workbook again from "
                "the template, or from nothing, so a tab the flow stops writing does not linger.",
                "A file already at 'path', or a template tab that a sheet entry names, is refused "
                "unless 'overwrite' is true.",
                "'template_tab: fill' fills a template tab in place instead of replacing it: the tab must be in the "
                "template, 'clear' empties the values of its ranges and keeps their styles, and the rows are written at "
                "'at'. Every other cell, style, merged range, picture, chart, comment, conditional format, data "
                "validation, filter and pivot on the tab stays. It needs no 'overwrite'.",
                "A 'clear' range such as 'A2:H' runs to the tab's last used row; 'A2:H10' stops at row 10. Without "
                "'clear', a row of last month's below this month's rows stays on the tab.",
                "On a filled tab a written cell keeps the template's style and number format unless a rule sets one. A "
                "date written into a cell whose format is General gets the date format. A null empties the cell.",
                "A filled tab is refused, naming the cell, where a written cell would land on a template formula outside "
                "'clear', a merged range, a template table or a pivot. A 'table' over a template filter is refused too.",
                "The workbook is read and written again, which loses some things a tab can hold: text boxes and shapes, "
                "form controls, sparklines and other newer features kept in an extension, pictures in the header or "
                "footer, a background picture, switched-off error warnings, a sort saved on the tab (saved_sort), and "
                "formulas that spill. A tab to fill holding one is refused, naming it. A sort saved inside the tab's "
                "filter dropdowns is kept. The printer's own settings are not kept; the page setup is.",
                "'accept_template_losses' lists, by name, the kinds of content a filled tab may lose, such as "
                "[threaded_comments]. Each refusal gives the name to list. A kind listed is dropped instead of refused, "
                "and the run's note says what was dropped from which tab. A kind not listed is still refused. A formula "
                "that spills cannot be accepted: written again it would stop spilling, and its figures could change.",
                "On a filled tab, formulas stay formulas even with 'template_values_only': their saved results came "
                "from last run's rows, and they may read the rows this step writes there.",
                "A 'refs' entry may name a template cell instead of a table: {name: prior, template_cell: \"'Ledger'!L2\"} "
                "makes [prior] read ='Ledger'!$L$2, and the formula is checked against the figure the template last "
                "saved there. The cell must be on a tab the step keeps or fills, outside what a fill writes or clears, "
                "and hold a plain figure; a formula there is refused unless 'template_values_only' writes it as its figure.",
                "'template_formula_errors' says what 'template_values_only' does with a formula whose saved result is an "
                "error: 'refuse' (left out) stops the run, 'keep' writes the error, such as #N/A, as the cell's value, "
                "and 'blank' leaves the cell empty. The run's note says how many, on which tabs.",
                "A template tab that is replaced keeps its place among the other tabs.",
                "The whole template is read into memory and written out again, not copied byte for "
                "byte. Pivot tables, charts, named ranges and the values behind a pivot's filter "
                "dropdowns come through.",
                "The rows a pivot table keeps from its last refresh are the exception: they are never "
                "read, and are copied into the written workbook byte for byte.",
                "One thing is known to be lost: a pivot cache's extension block, where a slicer link "
                "and newer formatting options live. A slicer can come back disconnected.",
                "Write one workbook and open it before using a template you could not rebuild.",
                "Formulas on a template tab come through, but their stored results are cleared. A "
                "spreadsheet recalculates when it opens the file, so a person sees the right figures.",
                "A program that reads the file before a spreadsheet has opened it, read_excel "
                "included, sees blanks where the formulas are.",
                "A port with no rows stops the run, because an empty tab caused by a failure upstream "
                "looks like a quiet month. Set allow_empty: true on its sheet entry to allow it.",
                "An allowed empty port gets its tab with the headings and nothing under them, never "
                "a missing tab and never a phrase such as '(no rows)'.",
                "A whole number beyond 2**53 - 1, either way, is refused, because a cell cannot hold "
                "it exactly. Cast it to text upstream if that is what you want.",
                "A Time, Duration, list or nested record column is refused, not turned into text.",
                "A Decimal column is written as numbers when every value has at most 15 significant "
                "digits, the most a cell keeps, so the tab shows the figures as held. A value with "
                "more refuses the column, naming the rows: round it upstream, or cast it to String.",
                "A rule for type Decimal reaches every Decimal column, whatever its places. A rule for "
                "Float64 does not reach a Decimal column.",
                "Text longer than 32,767 characters, the most a cell holds, is refused, naming the "
                "column. It is never cut short.",
                "Not-a-number or infinity in a decimal column is refused, naming the tab, the column "
                "and the rows, because a cell would show it as a blank. A null is written as an "
                "empty cell.",
                "A frame with more than 1,048,575 rows, more than a tab holds, is refused, never cut short, "
                "unless 'overflow' carries the rest on to new tabs.",
                "Every frame is checked before the workbook is opened, so a refusal leaves no "
                "half-written file and never touches the template.",
                "A date column always gets a date format, so the spreadsheet shows a date, not a "
                "count of days. Nothing else is formatted unless 'formats' says so.",
                "A rule in 'formats' names either a type or one column, never both and never neither.",
                "A type rule applies to every column of that type, including columns whose names "
                "come from the data, such as one per month after a cross_tab.",
                "A column rule beats a type rule for that column, whichever is written first.",
                "A rule about Int64 also applies to the other whole-number types, such as Int32.",
                "Nothing is decided from a column's name.",
                "A format code goes to the spreadsheet exactly as written. It is not checked here.",
                "A format rule about Time is accepted but does nothing, because a Time column is "
                "refused anyway.",
                "Formats, widths and wrapping apply to the data cells only, not to the whole column, "
                "so a figure typed in below the data is not formatted.",
                "The layout settings 'widths', 'fit_widths', 'wrap', 'table' and 'header' change how "
                "a tab looks, never what it holds. A tab that uses none of them is written plain.",
                "A width or wrap rule names a type or one column, and a column rule beats a type rule. "
                "A rule naming a column the frame does not have is refused.",
                "'fit_widths' sizes each column to its heading and its longest value as shown, so "
                "money is measured as '1,234,567.00'. A fitted column is at most 60 characters wide.",
                "A width in 'widths' beats the fit, and is how a column gets wider than 60.",
                "'wrap' wraps the data cells of the columns it names and aligns them to the top of "
                "the row, empty cells included. The heading is not wrapped.",
                "'table' turns the tab's rows into a spreadsheet table with filter dropdowns. Its name "
                "is the one given, or the tab name with unusable characters turned into underscores.",
                "A table has no colour style unless a built-in style is named.",
                "A table on a port with no rows covers the headings and one empty row, the smallest "
                "table a spreadsheet accepts.",
                "Two tables with the same name, ignoring case, are refused. So is a table name the "
                "template already uses on a tab this step does not replace. A replaced tab loses its "
                "old table.",
                "'header' styles the heading row: bold, italic, size, font_colour, fill, border, "
                "top_border, bottom_border, align and wrap. Anything it does not set stays as it was. "
                "Colours are written '#RRGGBB', such as '#DDEBF7'.",
                "'font' sets the font name and size of every text the step writes on the tab: headings, "
                "values, title rows, fixed cells, a band, and each block's title rows. A size in 'header' beats "
                "it for the headings and the band. A text style that sets its own 'size' or 'font_name' keeps it, "
                "so an h1 title stays 14 points, in the tab's font. Without 'font', the spreadsheet's own font.",
                "'row_styles' styles whole rows where a true/false column is true, such as a total "
                "row: {when: is_total, bold: true, top_border: thin}. Make the column in the flow, "
                "such as with formula. Nothing is decided from a value or a column's name.",
                "'cell_styles' styles one column, or every column of a type, on every row or only "
                "where a true/false 'when' column is true.",
                "A column named in 'when' only picks rows. It is not written to the tab.",
                "'body' styles every data cell on the tab, such as {border: thin} to box a grid. A row "
                "or cell style beats it for a property both set.",
                "'header_styles' styles the heading of one column, or of every column of a type, such "
                "as a yellow heading over added columns. It beats 'header' for those headings.",
                "A null in a 'when' column is not true, so that row is not styled, as with filter.",
                "A cell style beats a row style for a property both set, a column rule beats a type "
                "rule, and a rule with 'when' beats one without: black by default, red where negative.",
                "Two rules on the same cells may set one property two ways when different columns "
                "pick them, such as a verdict green where 'is_pass' and red where 'is_fail'. A row "
                "where both are true stops the run, naming the rows, since it could take either. Two "
                "such rules picked by the same column are refused outright.",
                "'freeze' keeps the rows above and the columns left of a cell in view: 'A2' keeps the "
                "heading row, 'B2' the heading row and the first column.",
                "'autofilter' puts filter dropdowns on the headings without making a table. It cannot "
                "be used with 'table', which has its own.",
                "'gridlines: false' hides the grey lines between cells on the tab.",
                "'tab_colour' colours the tab's name, as '#1F4E79'. 'row_height' sets every written row on "
                "the tab to that many points.",
                "On a notes tab, a paragraph that wraps onto several lines gets a row tall enough for them, "
                "so it does not open one line tall. The lines are counted by characters, so a spreadsheet "
                "may break one a little sooner or later. 'row_height' is then the least a row is given.",
                "'headings: false' writes a table's rows with no heading row: they start at 'at', or on the "
                "row a heading would take. A block with 'gap_after_previous: 0' and 'headings: false' "
                "continues the table above on its next row. A spreadsheet table, a filter, heading styles, "
                "a band, 'blank_headings' and 'across' formulas need the heading row, so each is refused "
                "with it.",
                "'fit_max_width' changes the widest a fitted column gets, 60 when left out.",
                "No style changes a value or a number format.",
                "'omit_when_empty: true' leaves the tab out of the workbook when its port has no rows, "
                "and removes a template tab of that name so last run's figures do not linger. Left "
                "out, an empty port stops the run, or writes headings only with 'allow_empty'.",
                "A workbook needs a tab, so 'omit_when_empty' is refused on the only tab of a workbook "
                "with no template, and a run where every tab would be left out is stopped.",
                "The same rows and settings always give the same file, byte for byte: the moment of "
                "saving is not recorded in it. A changed file always means changed content.",
                "To add this month to last month's workbook, read last month's tab with read_excel, "
                "add this month's rows in the flow with union, and write the whole tab again. Never "
                "use last month's output as the template: whatever this run does not write would "
                "linger in it.",
                "'title' puts rows of text above the table, each in a style: h1, h2, body, note or "
                "warn. The headings start on the row after the last one, and tables, filters and row "
                "styles move down with them. An empty text is a blank row.",
                "'kind: notes' makes a cover tab, such as READ ME: one paragraph per row of the port's "
                "'text' column, in the style named in its 'style' column (h1, h2, body, note or warn; "
                "empty is body). It takes no table setting.",
                "'first: true' puts a tab before every other, template tabs included.",
                "'sheet_name_from' writes one tab per value of a text column, the value taking the "
                "place of the '*' in 'sheet': 'Unmatched *' and 'Partner A' give 'Unmatched Partner "
                "A'. Tabs come in the order the values first appear. The column is not written.",
                "A value that cannot name a tab is refused before anything is written: a blank, a "
                "character a tab name cannot hold, a name over 31 characters, or two names that "
                "differ only in capitals, which a workbook takes as one.",
                "'sheet_name_from_port' names one tab from another port: {port: labels, column: month} with "
                "sheet 'Billed in *' gives 'Billed in Nov'. The tab is named even in a run where its own port has "
                "no rows, so with allow_empty it is written with headings only, never left out. The port must "
                "give exactly one name; with file_name_from, a port carrying that column gives each workbook "
                "its own. One port may name several tabs.",
                "'formulas' puts a spreadsheet formula in a column's cells instead of a plain value, so a "
                "reader sees where a figure comes from. The flow still works out every figure.",
                "A formula rule is of one kind. The commonest: 'value' is a formula over the same row in the "
                "expression language: round([gross] * [rate], 2) is written =ROUND(B5*C5,2). 'total' "
                "sums ('sum') or weights ('weighted_average', with 'weight') the rows above, back to "
                "the previous row its 'when' picks: =SUM(D2:D9). 'sum_from' adds up a column of "
                "another table in the workbook over its rows whose 'match' columns equal this row's: "
                "=SUMIFS(...).",
                "Each formula is worked out on the rows written, as a spreadsheet would, and the step "
                "is refused, naming the row, when it gives another figure than the flow's, by more "
                "than 'formula_tolerance' (0.000001 when left out). So a workbook shows the flow's "
                "figure even after a spreadsheet recalculates it.",
                "The flow's figure is also saved in each formula cell, so a program that reads the "
                "file before a spreadsheet opens it, read_excel included, sees the figure.",
                "A 'value' formula may use numbers, columns, + - * /, a minus sign, round, abs, least "
                "and greatest: what a spreadsheet works out the same way. A formula reading an empty "
                "cell is refused, since a spreadsheet counts it as 0 and the flow as missing.",
                "A 'value' may also use len, left, right and concat on text columns: len([invoice_ref]) "
                "is written =LEN(B2), and concat with &. left and right give text, so they go in a text "
                "column; len gives a number. Text goes only inside these four. A negative count is "
                "refused, since a spreadsheet's LEFT refuses it. So is text a spreadsheet reads or counts "
                "differently: _x0041_ it reads as one character, and under len, left or right a "
                "character past U+FFFF, such as an emoji, it counts as two.",
                "'sum_from' matches text ignoring capitals, as a spreadsheet does. A key with * ? or ~, "
                "or one starting with < > =, still matches only itself: the formula escapes it, as "
                "\"=\"&SUBSTITUTE(...). An empty key is refused. A key with no match gives 0.",
                "Formulas come only from the pipeline file. Text in the rows starting with '=' stays "
                "text.",
                "A rule fills one 'column', several 'columns', or every column of a 'column_type', such as "
                "the quarter columns a cross_tab made.",
                "'refs' lets a 'value' name one cell of any table in the workbook: {name: rate, port: "
                "parameters, where: {name: fee_rate}, column: value} makes [rate] read "
                "='Parameters'!$B$3. 'where' must pick exactly one row; it may use a true/false column, "
                "such as {is_total: true}. With 'same_column: true' the cell is in this table, in the "
                "formula's own column, on the row 'where' picks.",
                "A ref keeps the type of the column it points at, so a Decimal amount times a ref to a "
                "Decimal rate is worked out exactly and checked against the flow's figure exactly. A "
                "'template_cell' ref has no column type, so it is read as a float.",
                "'row_total' adds up other columns of the same row: =SUM(B9:E9) when they sit side by "
                "side, each listed otherwise.",
                "'terms' builds a journal line from a port of terms, one row per term, tied to the line by "
                "'match': each term adds up a column ('sum') of the one table on a tab ('tab') over the "
                "rows its 'criteria' columns pick, times its 'coef', and times a rate cell when 'rate' "
                "names one in 'rates'. The line is the sum: =ROUND(SUMIFS(...)-SUMIFS(...)*'Journal'!$H$4,2). "
                "'negate_when' negates the whole sum on rows where it is true. The terms port is not "
                "split by file_name_from.",
                "'across' fills a table whose columns are periods: each cell adds up a column of another "
                "table over its rows whose 'heading_match' equals the cell's column heading, ignoring "
                "capitals; with 'weight' it is the weighted average. 'sum' names the column to add up; "
                "'sum_from' names, row by row, a column of this table holding it, and a row where that "
                "is empty keeps its plain value.",
                "'across' with 'match' also matches the row: {port: lines, heading_match: month, sum: "
                "amount, match: [partner]} makes each cell =SUMIFS('Data'!$C$2:$C$99,'Data'!$B$2:$B$99,D$4,"
                "'Data'!$A$2:$A$99,$A5), the partner from its row and the month from its heading. It takes "
                "'match_this' and 'match_other', and matches and escapes keys, as 'sum_from' does. With "
                "'weight' both halves of the weighted average take the keys.",
                "'where' on 'sum_from', 'average_from' or 'count_from' adds fixed criteria: {port: lines, "
                "column: amount, where: {partner: Partner A}} is =SUMIFS('Data'!$M$2:$M$99,'Data'!$A$2:$A$99,"
                "\"Partner A\"). Give it with 'match', or alone for one figure such as a total beside a "
                "label. A value is text, a whole number or true/false, matched against a column of that "
                "type; text matches ignoring capitals, and * ? ~ or a leading < > = match only themselves.",
                "A weighted 'across' cell whose weights add up to 0 is refused, since it would divide by "
                "zero. With 'zero_weight: blank' it is written =IF(<sum of weights>=0,\"\",<weighted "
                "average>) and shows blank, and the flow's figure there must be empty: a figure there is "
                "refused. A cell whose weights add up to more than 0 is written as without it.",
                "A 'formats' rule with 'when' holds only on the rows that column picks and beats a rule "
                "without one: whole numbers on a count row, percentages on a rate row.",
                "A column that only steers a formula ('negate_when', 'sum_from') is not written.",
                "'sum_from' matches columns of different names with 'match_this' and 'match_other', "
                "paired in order: this table's 'account' against the lines' 'Debit'.",
                "'blank_headings' leaves the heading cell of the columns it lists empty, as over a column "
                "a label already describes. A spreadsheet table needs every heading, so the two are refused "
                "together. Left out, a blank heading is a bare cell; 'blank_headings_styled: true' gives it the "
                "heading row's look, so a boxed heading row has no gap.",
                "A notes tab takes blocks too: a block 'gap_after_previous' rows down sits under the "
                "paragraphs, and moves down when there are more of them.",
                "A block 'gap_after_previous' rows down starts in the column of the table before it, or in "
                "its own 'column'. Its 'title' rows sit above it, so a label follows the table above it "
                "however long that table grows.",
                "A width is the characters a column shows. The width stored carries the spreadsheet's few "
                "pixels of padding, as xlsxwriter and pandas store it: 14 is stored as 14.71.",
                "'text_styles' changes the named styles for the whole workbook, such as {note: {font_colour: "
                "'#404040'}, h2: {size: 11}}; what it does not set stays as the default. 'label' is a bold "
                "preset for labels in cells and fields lists. A style may name a font, such as {h1: {font_name: "
                "Georgia}}; it beats the tab's 'font' for text in that style.",
                "'kind: fields' writes a list of labels and values, each value its own type: the port's "
                "'label' column, and on each row exactly one of 'text', 'number' or 'date', shown in that "
                "row's 'format' if one is given. 'label_style' styles the labels. A ref may name one of its "
                "values: {port: parameters, where: {label: Share rate}, column: number}.",
                "'wrap_paragraphs: false' leaves a notes tab's paragraphs each on one line.",
                "A title row may set its own 'column', such as a block's label one column right of the block. "
                "A blank heading has neither text nor the heading's look. A fields list takes 'label_width' "
                "and 'value_width'.",
                "'row_total' with 'port' and 'where' adds up one row of another table, such as a cycle "
                "total under a summary: =SUM('Summary'!$B$10:$G$10).",
                "'lookup' takes a value from the one row of another table whose 'match' column equals "
                "this row's, ignoring capitals: =IFNA(INDEX(...,MATCH(A2,...,0)),default). It returns "
                "text or numbers. A key the other table holds twice is refused; a key it lacks gives "
                "'default_number' or 'default_text', and without one is refused.",
                "'average_from' is 'sum_from' averaged: =AVERAGEIFS(...). A row nothing matches is "
                "refused, since a spreadsheet shows #DIV/0! there.",
                "'count_from' counts the rows of another table whose 'match' columns equal this row's: "
                "{port: invoices, match: [partner]} is =COUNTIFS('Invoices'!$B$2:$B$40,B5). It matches "
                "and escapes keys as 'sum_from' does, and takes 'match_this' and 'match_other' the same "
                "way. A row nothing matches gives 0, and so does every row when the other table has no "
                "rows: the cell is then the figure 0.",
                "'count' is the number of rows of another table: =ROWS('Accounts'!$A$2:$A$9), or 0 when "
                "it has none.",
                "'sum_of' adds up a whole column of another table in the workbook: {port: lines, column: "
                "amount} is =SUM('Lines'!$C$2:$C$40), or 0 when the table has no rows. 'column' left out "
                "is the formula's own column. For a total row under a table: the flow works out the total "
                "(group_by), a block writes it 'gap_after_previous: 1' with 'headings: false', and "
                "'sum_of' makes its cell a live sum.",
                "'table: {exclude_columns: [...]}' writes those columns beside the spreadsheet table, "
                "outside it, such as a check column. They must be the right-most columns written; the "
                "table covers the rest.",
                "'total: subtotal' sums like 'sum' but is written =SUBTOTAL(9,...), which a filtered view "
                "takes over the shown rows only.",
                "'at' puts a table's headings at a cell, such as 'A11'. Left out, they go in A1, or "
                "under the title rows.",
                "'blocks' puts more tables on the tab, each from its own port, at a cell ('at') or "
                "'gap_after_previous' blank rows under the table before it, in that table's column. "
                "Each block takes its own table settings (formats, header, styles, table and so on); "
                "the tab's 'font' reaches every table.",
                "'cells' writes fixed text at a cell, such as a label over a block, in a style: h1, "
                "h2, body, note or warn.",
                "'header_band' names a port whose 'column' and 'band' columns put a band over some "
                "headings, such as a year over its months: each band is written once, merged over "
                "its run of neighbouring columns, in a row above the headings, which move down one. "
                "The band port is not split by file_name_from.",
                "Two things that would take the same cell (title rows, fixed cells, tables and their "
                "bands) are refused before anything is written, naming both. A tab's title row takes only "
                "the cell it is written in, so a block and its title may sit beside it. Where two tables share "
                "a column, the column takes the wider width.",
                "file_name_from writes one workbook per value of a text column, such as one per "
                "region, the value taking the place of the '*' in 'path': 'out/*.xlsx' and the value "
                "'Acme_2026-06' give 'out/Acme_2026-06.xlsx'. Every sheet entry's port must carry the "
                "column, and each workbook gets every tab with that value's rows. The column names "
                "the file and is not written.",
                "A port with no rows for a value gives that workbook's tab no rows, which needs "
                "allow_empty, or omit_when_empty to leave the tab out of that workbook.",
                "Every workbook is checked before any is written: each value as a file name, each "
                "workbook's rows against the 1,048,575 a tab holds, and the files already in the folder.",
                "A value that cannot name a file safely is refused: a blank, '/', '\\', '..', a "
                "character Windows refuses, a space at either end or a full stop at the end, a device "
                "name such as CON, or more than 200 characters. So are two values that differ only in "
                "capitals, which Windows and macOS treat as one file.",
                "A file in the folder matching 'path' that this run does not write stops the run, since "
                "it would look like part of this run. clear_matching_files: true removes every matching "
                "file first. A workbook this run writes again needs overwrite: true. A spreadsheet's "
                "lock file in the folder ('~$name.xlsx') always stops the run: someone has it open.",
                EXCEPT_MATCHING_NOTE,
                "With file_name_from, a port with no rows writes no workbook, and needs allow_empty on "
                "its sheet entry.",
                FILE_NAME_PORT_NOTE,
                "With file_name_port, every tab is written whole into the one workbook. The naming port may be a "
                "sheet entry's port too, written without the naming column, or a port read only for the name.",
                "The folder of 'path' must already exist, unless make_folders is true: then it is made after "
                "every check has passed, just before the workbook is saved.",
                "'drop_empty_columns' leaves a listed column out of a workbook, or out of one tab with "
                "sheet_name_from, where it holds nothing on any of that table's rows: null, or blank text. The "
                "columns to its right move left. A rule names a type, such as {type: Float64} for every quarter "
                "column, or one column. On a table with no rows every listed column holds nothing.",
                "Where a column is left out, the width, format, style, wrap and label rules about it do nothing in "
                "that file, and a formula rule filling it is skipped there. A formula or ref that reads it is "
                "refused before any file is written, naming the file, the tab and the column. A table left with no "
                "column is refused.",
                "'hidden_columns' lists written columns to hide, such as [account_key], on a sheet entry or a block. "
                "Each hidden column is still written, keeps its width, and a reader can show it again. A name the "
                "table does not write is refused, rows or none. A column 'drop_empty_columns' leaves out of a file is "
                "not there to hide. A hidden column is hidden down the whole tab, so another table writing into that "
                "column without hiding it there is refused, naming both. Refused on a turned table.",
                "'omit_when_empty: true' on a block leaves it out, with its title rows, in a workbook where its "
                "port has no rows. A block placed after it with 'gap_after_previous' or 'columns_after_previous' "
                "is placed from the last table written. A formula or ref naming a table that is left out is "
                "refused, naming the file, unless its 'when' is false or empty on every row of its table in that "
                "workbook: it fills no cell there, so it is skipped there.",
                "Two sheet entries may name one tab when both set 'omit_when_empty: true', such as 'Lines' from "
                "port a in some workbooks and from port b in others. Each workbook gets the tab from the entry "
                "with rows there, with that entry's settings, in the first entry's place among the tabs. A "
                "workbook where both have rows is refused, naming both ports; one where neither has any gets no "
                "such tab. The entries must agree on 'first', and a shared tab takes no 'sheet_name_from', "
                "'sheet_name_from_port' or 'template_tab'.",
                "'heading_labels' puts other text in a heading cell, such as {column: gross, label: 'Gross (EUR)'}. "
                "The column keeps its name for every rule, formula and ref; only the cell changes. "
                "'heading_labels_from' names a port of labels instead, with text columns 'column' and 'label'; "
                "with file_name_from it is split per workbook when it carries that column, else shared.",
                "A label for a column that is not written, or two labels for one column, are refused. Two "
                "columns may show the same label, but not with 'table', which needs headings that differ. A "
                "column an 'across' formula fills is matched by its heading cell, so it cannot be relabelled.",
                *DATE_HEADINGS_NOTES,
                "'columns_after_previous' puts a block's headings in the same row as the table before it, that "
                "many blank columns right of its last column, so a grid that is wider in one workbook pushes the "
                "block further right there. A block takes exactly one of 'at', 'gap_after_previous' and "
                "'columns_after_previous'. Its title rows and band go above its headings, and must fit above that row.",
                "'orientation: columns' writes a table turned: its column names down the first column, as "
                "headings, and each row of the port in the next column along. Formats by column or type still "
                "apply to that field's cells; 'header' and 'header_styles' style the heading column, 'body' and "
                "'cell_styles' the values, and 'heading_labels' change the headings.",
                "A turned table refuses what assumes rows under a heading row: 'table', 'autofilter', 'formulas', "
                "'header_band', 'blank_headings', 'row_styles', 'wrap', 'widths', 'fit_widths', "
                "'drop_empty_columns', 'hidden_columns', 'headings: false', a header 'height', and a format or cell style with "
                "'when'. A formula elsewhere naming a turned table is refused too.",
                "On a notes tab, 'paragraph_heights: auto' stores no height for the paragraph rows, so the spreadsheet "
                "fits each wrapped row to its text when it opens the file; left out ('estimate'), each wrapped row "
                "stores a height counted by characters, for programs that do not fit rows. A style's 'row_height' and "
                "the tab's 'row_height' still apply either way.",
                "'fit_min_width' is the least width 'fit_widths' gives a column. 'notes_width' sets a notes tab's "
                "column width, 100 when left out, and the paragraph heights follow it.",
                "A named text style may set 'row_height' in 'text_styles': every row written in that style (title "
                "rows, fixed cells, paragraphs and labels) is at least that many points high. 'header: {height: "
                "30}' makes the heading row at least 30 points high.",
                "'header_band' may take a 'style' of its own for the band row, in place of the headings' look. "
                "With 'fill_unbanded: true' the band-row cells over columns with no band take that style too, so "
                "the band row reads as one bar.",
                *STREAMING_NOTES,
                *STORAGE_WRITE_NOTES,
                "'template' may be an 's3://' address too. It is fetched for each run and only read, never "
                "written, so 'path' may not name the same address.",
            ),
            field_help={
                "path": "For example 'output/monthly_report.xlsx'. The folder must already exist, unless make_folders is true.",
                EXCEPT_MATCHING: EXCEPT_MATCHING_HELP,
                FILE_NAME_PORT: FILE_NAME_PORT_HELP,
                MAKE_FOLDERS: MAKE_FOLDERS_HELP,
                "sheets": "For example {port: summary, sheet: Summary}. Each port named here becomes "
                "an input of this step.",
                "overwrite": "Set it to true for a flow that runs again and again: without it, the "
                "second run is refused because the file is already there.",
                "template": "For example 'templates/report.xlsx' or 's3://example-bucket/templates/report.xlsx'. "
                "It is never written to, so the same template works again next run.",
                ACCEPT_TEMPLATE_LOSSES: "For example [threaded_comments, ignored_errors]. The names: "
                + ", ".join(LOSS_NAMES)
                + ".",
                **storage_field_help(writes=True),
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse what the configuration and the disk can show is wrong, before any workbook opens.

        That is: a path that is not .xlsx, a bad tab name, a tab or port named twice, a bad format or layout
        rule, a missing template or one equal to `path`, a file already at `path` without `overwrite`, and
        owner-only permissions on Windows.
        A port named twice is also refused by the loader; it is checked here too for a tool run on its own.
        """
        refuse_owner_only_on_windows("write_excel", config)
        check_addresses("write_excel", config, ("path", "template"), written=("path",))
        check_archive_settings("write_excel", config, writes=("path",), other=("template",))
        path = config["path"]
        require_xlsx_path("write_excel", path)
        validate_streaming(config)
        _refuse_formulas_naming_overflow(config)

        tabs: dict[str, str] = {}
        ports: set[str] = set()
        for entry in config["sheets"]:
            port, sheet = entry["port"], entry["sheet"]
            if entry.get(SHEET_NAME_FROM) is not None and entry.get(SHEET_NAME_FROM_PORT) is not None:
                raise ConfigError(
                    f"write_excel was given both '{SHEET_NAME_FROM}' and '{SHEET_NAME_FROM_PORT}' on tab {sheet!r}; a tab "
                    f"takes its name from one of them. Keep one."
                )
            if entry.get(SHEET_NAME_FROM_PORT) is not None:
                if sheet.count("*") != 1:
                    raise ConfigError(
                        f"write_excel was given '{SHEET_NAME_FROM_PORT}' on tab {sheet!r}; its 'sheet' must hold one '*', "
                        f"which the name from port {entry[SHEET_NAME_FROM_PORT]['port']!r} takes the place of, such as 'Billed in *'"
                    )
                validate_tab_name(sheet.replace("*", ""))
            elif entry.get(SHEET_NAME_FROM) is not None:
                if sheet.count("*") != 1:
                    raise ConfigError(
                        f"write_excel was given '{SHEET_NAME_FROM}' on tab {sheet!r}; its 'sheet' must hold one '*', "
                        f"which each value of column {entry[SHEET_NAME_FROM]!r} takes the place of, such as 'Partner *'"
                    )
                validate_tab_name(sheet.replace("*", ""))
            else:
                validate_tab_name(sheet)
            if sheet.casefold() in tabs:
                _refuse_sharing_a_tab(config, sheet, tabs[sheet.casefold()], port)
            if port in ports:
                raise ConfigError(
                    f"write_excel was told to read the port {port!r} twice; a port carries one "
                    f"frame, so the same rows would be written to both tabs. Name a different port "
                    f"for one of the two tabs."
                )
            tabs[sheet.casefold()] = port
            for named in _ports_named(entry):
                if named in ports:
                    raise ConfigError(
                        f"write_excel was told to read the port {named!r} twice; a port carries one frame, so the "
                        f"same rows would be written twice. Name a different port for one of them."
                    )
                ports.add(named)

        # Entries sharing a tab put one tab first.
        first = list({entry["sheet"].casefold(): entry["sheet"] for entry in config["sheets"] if entry.get("first")}.values())
        if len(first) > 1:
            raise ConfigError(
                f"write_excel was told to put {len(first)} tabs first ({', '.join(map(repr, first))}); only one can "
                f"be first. Order the others with the order of 'sheets'."
            )
        only_tab = len(config["sheets"]) == 1 and config["template"] is None
        for entry in config["sheets"]:
            if entry.get("kind") == "notes":
                validate_notes_entry(entry)
            elif entry.get("kind") == "fields":
                validate_fields_entry(entry)
            else:
                validate_format_rules(entry)
                validate_layout(entry)
            validate_tab_look(entry, only_tab=only_tab)
            validate_placement(entry)
            validate_formula_rules(entry, _table_ports(config))
            if entry.get("kind") not in ("notes", "fields"):
                validate_columns(entry)
            for block in entry.get("blocks") or ():
                spec = block_spec(entry, block)
                validate_format_rules(spec)
                validate_layout(spec)
                validate_tab_look(spec, only_tab=False)
                validate_formula_rules(spec, _table_ports(config))
                validate_columns(spec)
            if entry.get(SHEET_NAME_FROM) is not None and (entry.get("table") or {}).get("name") is not None:
                raise ConfigError(
                    f"write_excel was given a table 'name' on tab {entry['sheet']!r}, which is one tab per value of "
                    f"{entry[SHEET_NAME_FROM]!r}; each tab needs a table of its own name. Leave 'name' out, and each "
                    f"table is named after its tab."
                )
        validate_table_names([entry for entry in config["sheets"] if entry.get(SHEET_NAME_FROM) is None])
        refuse_formulas_on_turned(_table_specs(config))
        for name, change in (config.get("text_styles") or {}).items():
            if change is not None:
                # A text style may change only the height of its rows, or only its font's name.
                own = change.get("row_height") is not None or change.get("font_name") is not None
                if not own or any(change.get(key) is not None for key in STYLE_PROPERTIES):
                    validate_style("(the whole workbook)", f"the text style {name!r}", change)
                validate_row_height(f"the text style {name!r}", change.get("row_height"))
        for spec in _table_specs(config):
            validate_date_headings(spec)
            blank = spec.get("blank_headings") or ()
            if spec.get("blank_headings_styled") and not blank:
                raise ConfigError(
                    f"write_excel was given 'blank_headings_styled' on tab {spec['sheet']!r} without 'blank_headings'; "
                    f"it styles the blank heading cells, and there are none. Take it out, or list the blank headings."
                )
            if blank and spec.get("table") is not None:
                raise ConfigError(
                    f"write_excel was given 'blank_headings' with 'table' on tab {spec['sheet']!r}; a spreadsheet table "
                    f"needs a heading on every column."
                )
            across = {
                rule.get("column") or name
                for rule in spec.get("formulas") or () if rule.get("across") is not None
                for name in (rule.get("columns") or [rule.get("column")])
            }
            clash = sorted(set(blank) & across)
            if clash:
                raise ConfigError(
                    f"write_excel was given 'blank_headings' {clash} on tab {spec['sheet']!r}, which 'across' formulas match "
                    f"by their heading; a blank heading would match nothing."
                )
        skip = config.get("skip_file_when_empty")
        if skip is not None and skip not in _table_ports(config):
            raise ConfigError(
                f"write_excel was given 'skip_file_when_empty' {skip!r}, which is not a port whose rows make a table "
                f"in this step; the ports are: {', '.join(_table_ports(config))}"
            )

        column = config.get(FILE_NAME_FROM)
        check_file_name_port("write_excel", config)
        check_path("write_excel", path, column)
        check_except_matching("write_excel", path, config)
        require_output_folder("write_excel", path, make=bool(config.get(MAKE_FOLDERS)))
        template = config["template"]
        _refuse_template_settings(config)
        # Read only when a setting asks about the template's tabs: a plain run opens the template once.
        asks = _filled_entries(config) or template_cell_refs(_table_specs(config))
        names = template_tabs(template) if asks and template is not None and Path(template).exists() else None
        validate_fill_entries(config, names)
        validate_accepted_losses(config)
        validate_template_cells(config, _table_specs(config), names)
        if config.get("template_formula_errors", REFUSE) != REFUSE and not config.get("template_values_only"):
            raise ConfigError(
                f"write_excel was given 'template_formula_errors: {config['template_formula_errors']}' without "
                f"'template_values_only'; it says what to do with an error a formula saved, when formulas are written as their results."
            )
        if column is not None:
            if template is not None and fits(path, template, config.get(EXCEPT_MATCHING)):
                raise ConfigError(
                    f"write_excel refuses a template that fits its own path: '{template}' matches '{path}', so "
                    f"it would be taken for one of this run's workbooks, and removed or overwritten"
                )
            if template is not None and not is_remote(template) and not Path(template).exists():
                raise ConfigError(f"write_excel cannot find the template '{template}'; check the path")
            return
        if config.get(CLEAR_MATCHING_FILES):
            raise ConfigError(f"config field '{CLEAR_MATCHING_FILES}' is only used with '{FILE_NAME_FROM}'")
        if template is None:
            refuse_to_overwrite("write_excel", path, "overwrite", config["overwrite"])
            return
        if template == path if is_remote(template) or is_remote(path) else names_the_same_file(template, path):
            raise ConfigError(
                f"write_excel refuses to write to its own template; 'template' is '{template}' "
                f"and 'path' is '{path}', and the two name the same file on disk. The template is "
                f"read every run, and overwriting it would leave the next run with nothing to start "
                f"from. Change 'path' to name the pack to be delivered, somewhere other than the "
                f"template."
            )
        if not is_remote(template) and not Path(template).exists():
            raise ConfigError(
                f"write_excel cannot find the template '{template}'; a template that is not "
                f"there is not a template. Check the path, or leave 'template' out to start from "
                f"nothing."
            )
        refuse_to_overwrite("write_excel", path, "overwrite", config["overwrite"])

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse any frame a tab cannot hold, and any workbook or tab that cannot be named, before one opens.

        Every frame is checked first, so a refusal about the last tab leaves no file and an untouched
        template. A rule naming a missing column is refused here, the first point the columns are known.
        A template in storage is fetched first, and checked here as one on disk is checked when the
        settings are read; a file already at an address in storage is asked about here.
        """
        with _local_template(config) as local:
            if is_remote(config["template"]):
                _check_template(local)
            _validate_inputs(inputs, local)
        if config.get(FILE_NAME_FROM) is None and is_remote(config["path"]):
            refuse_to_overwrite_object("write_excel", config["path"], "overwrite", config["overwrite"], config)

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        """Open each workbook once, write every tab, and save it once.

        One refusal happens here: a template tab named by a sheet entry without `overwrite`. Only the open
        workbook can answer it, and it comes before the save, so a refused run leaves nothing behind.
        With file_name_from it is asked of the template before any file is removed or written.
        """
        with _local_template(config) as local:
            return _execute(inputs, local)


@contextmanager
def _local_template(config: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """The settings with a template in storage fetched to a temporary file of the same name; else as given."""
    template = config["template"]
    if not is_remote(template):
        yield config
        return
    if stored_size("write_excel", "template", template, config) is None:
        raise ConfigError(
            f"write_excel cannot find the template '{template}'; a template that is not there is not a template. "
            f"Check the address, or leave 'template' out to start from nothing."
        )
    with local_copy("write_excel", "template", template, config) as copy:
        yield {**config, "template": copy}


def _check_template(config: Mapping[str, Any]) -> None:
    """The checks validate_config makes of a template on disk, made of one fetched from storage."""
    _refuse_template_settings(config)
    asks = _filled_entries(config) or template_cell_refs(_table_specs(config))
    names = template_tabs(config["template"]) if asks else None
    validate_fill_entries(config, names)
    validate_template_cells(config, _table_specs(config), names)


def _validate_inputs(inputs: Ports, config: Mapping[str, Any]) -> None:
    """WriteExcel.validate_inputs, with any template already on this computer."""
    _refuse_terms_naming_overflow(config, inputs)
    books = _checked_plan(config, inputs)
    not_allowed = [entry for entry in config["sheets"] if not (entry.get("allow_empty") or entry.get("omit_when_empty"))]
    if config.get(FILE_NAME_FROM) is not None and not books and not_allowed:
        raise DataError(
            f"write_excel refuses port {not_allowed[0]['port']!r}: no port bound for '{config['path']}' has a row, so "
            f"there is no value of {config[FILE_NAME_FROM]!r} to name a workbook after, and no workbook at all looks "
            f"like a quiet month even when something upstream failed; set allow_empty: true on the sheet entries "
            f"if that is normal",
            offending=None,
            total=0,
        )
    for spec in _table_specs(config):
        frame = _as_written(config, spec, inputs[spec["port"]])
        _refuse_what_no_cell_holds(spec, frame)

    checked: set[frozenset[str]] = set()
    sources = pivot_sources(config["template"]) if config["template"] is not None else []
    with _template_view(config) as view:
        for book in books:
            if not _skipped(config, book):
                _validate_book(config, book, inputs, view, sources, checked)

    if config.get(FILE_NAME_FROM) is not None:
        written = [Path(book.path) for book in books if not _skipped(config, book)]
        check_folder("write_excel", config["path"], written, config["overwrite"], config[CLEAR_MATCHING_FILES], config)


def _execute(inputs: Ports, config: Mapping[str, Any]) -> Ports:
    """WriteExcel.execute, with any template already on this computer."""
    books = plan(config, {port: inputs[port] for port in _ports(config)})
    opened = None
    if config.get(FILE_NAME_FROM) is not None:
        if config["template"] is not None:
            # Asked of the template before any file is removed or written. The template opened to ask
            # is the one the first workbook is then written into, so it is not read a second time.
            first = next((planned for planned in books if not _skipped(config, planned)), None)
            opened = load_template(config["template"], rich_text=first is not None and bool(_filled(first.tabs)))
            every_tab = [tab for planned in books for tab in planned.tabs]
            refuse_names_in_use(opened, _named_tabs(every_tab), _filled(every_tab))
            for sheet in dict.fromkeys(tab.sheet for tab in every_tab if not is_fill(tab.entry)):
                refuse_replacing(opened, sheet, replace=config["overwrite"])
        if config[CLEAR_MATCHING_FILES]:
            clear(config["path"], config, "write_excel")
    files: list[tuple[str, str]] = []
    notes: dict[str, None] = {}
    with _shared_view(config) as shared:
        for planned in books:
            if _skipped(config, planned):
                # Not written this run, so last run's file must not stand in for it.
                if config.get(FILE_NAME_FROM) is None and is_remote(planned.path):
                    if stored_size("write_excel", "path", planned.path, config) is not None:
                        remove_if_there("write_excel", planned.path, config)
                        files.append((planned.path, REMOVED))
                        continue
                elif config.get(FILE_NAME_FROM) is None and Path(planned.path).is_file():
                    Path(planned.path).unlink()
                    files.append((planned.path, REMOVED))
                    continue
                files.append((planned.path, SKIPPED))
                continue
            errors, dropped = _write_workbook(config, planned, inputs, shared, opened)
            opened = None
            if errors:
                notes[_errors_note(config["template_formula_errors"], errors)] = None
            notes.update(dict.fromkeys(dropped))
            files.append((planned.path, WRITTEN))
    return Ports({WRITTEN_PORT: receipt(files)}, notes=list(notes))


def _shared_view(config: Mapping[str, Any]) -> AbstractContextManager[TemplateView | None]:
    """The template, for the values a spreadsheet last saved in it: read once, when first asked, for every workbook a step writes."""
    if config["template"] is None:
        return nullcontext(None)
    return template_view(config["template"])


def _dropped_notes(config: Mapping[str, Any], book: Book, view: TemplateView | None) -> list[str]:
    """One note for each filled tab of a workbook that loses what 'accept_template_losses' allows: what it loses."""
    accepted = config.get(ACCEPT_TEMPLATE_LOSSES)
    filled = [tab.sheet for tab in book.tabs if is_fill(tab.entry) and not _left_out(tab)]
    if not accepted or not filled or view is None:
        return []
    notes = []
    for sheet in filled:
        dropped = dropped_losses(view, sheet, accepted)
        if dropped:
            notes.append(f"write_excel dropped from template tab {sheet!r}, as {ACCEPT_TEMPLATE_LOSSES!r} allows: {'; '.join(dropped)}")
    return notes


def _validate_book(
    config: Mapping[str, Any], book: Book, inputs: Ports, view: TemplateView | None, sources: Sequence[Any], checked: set[frozenset[str]]
) -> None:
    """Refuse what one workbook cannot hold: its pivots, its template's formulas, its tabs, rows and formulas."""
    check_pivots(config, sources, {tab.sheet: _pivot_columns(tab) for tab in book.tabs})
    refuse_date_headings_under_pivots([source.sheet for source in sources if source.sheet is not None], {tab.sheet: tab.entry for tab in book.tabs})
    figures = _checked_template(config, book, view, sources) if view is not None and _asks_of_template(config) else {}
    written = frozenset(tab.sheet for tab in book.tabs)
    if config["template_values_only"] and view is not None and written not in checked:
        # Refused here, before any workbook is written, not part way through the run.
        kept = kept_tabs(view.book.sheetnames, config.get("keep_template_tabs"), set(written))
        stored_results(view.book, view.values, kept, config["template_formula_errors"])
        checked.add(written)
    _refuse_empty_tabs(config, book)
    for tab in book.tabs:
        tables = _placed(tab)
        refuse_overlaps(book.path, tab.sheet, tab.entry, tables, _width)
        refuse_hiding_other_tables(book.path, tab.sheet, tables)
        for table in tables:
            if table.turned:
                if table.left + table.frame.height > MAX_COLUMNS:
                    raise DataError(
                        f"write_excel refuses the {table.frame.height:,} row(s) from port {table.spec['port']!r}, written "
                        f"turned on tab {tab.sheet!r} of '{Path(book.path).name}': one column each from column "
                        f"{table.left + 1:,} needs more than the {MAX_COLUMNS:,} columns a tab has. No workbook was written",
                        offending=table.frame.head(0),
                        total=table.frame.height,
                    )
                continue
            # The headings take a data row's place, and so does each row above them.
            limit = MAX_DATA_ROWS - (table.top - 1)
            if table.frame.height > limit and not overflows(table.spec):
                raise DataError(
                    f"write_excel refuses the {table.frame.height:,} row(s) from port {table.spec['port']!r}, "
                    f"bound for tab {tab.sheet!r} of '{Path(book.path).name}'; under its headings at row "
                    f"{table.top} a tab holds {limit:,} row(s) (a worksheet holds at most "
                    f"{MAX_SHEET_ROWS:,} rows in total). No workbook was written",
                    offending=table.frame.head(0),
                    total=table.frame.height,
                )
    _refuse_tables_of_one_name(book)
    written_tables = [(tab.sheet, table.spec, table.frame) for tab in book.tabs if not _left_out(tab) for table in _placed(tab)]
    dropped = {port: gone for tab in book.tabs for port, gone in tab.dropped.items()}
    refuse_formulas_on_left_out(book.path, written_tables, _table_ports(config), dropped, inputs)
    # A streamed tab's formulas are checked a slice of rows at a time, so the check never holds them all at once.
    check_streamed(book, [tab for tab in book.tabs if not _left_out(tab) and is_streamed(config, tab.entry)], MAX_DATA_ROWS)
    if not config.get(STREAMING):
        _formulas_of(book, inputs, figures, streamed=lambda tab: is_streamed(config, tab.entry))


def _checked_plan(config: Mapping[str, Any], inputs: Ports) -> list[Book]:
    """Check each table's columns against its settings, and each band against its table, then plan the workbooks."""
    # Each table's columns as written, for a formula that matches this table's rows against another's.
    others: dict[str, pl.DataFrame] = {}
    for spec in _table_specs(config):
        if spec.get("kind") != "notes":
            frame = _as_written(config, spec, inputs[spec["port"]], keep_when=True)
            others.setdefault(spec["port"], frame if spec.get("kind") == "fields" else written_columns(spec, frame))
    # A port written one tab per value is not one table to match against; that is refused later, in its own words.
    for spec in _table_specs(config):
        if spec.get("sheet_name_from") is not None:
            others.pop(spec["port"], None)
    for spec in _table_specs(config):
        frame = _as_written(config, spec, inputs[spec["port"]], keep_when=True)
        if spec.get("kind") == "notes":
            validate_notes_columns(spec, frame)
            continue
        if spec.get("kind") == "fields":
            validate_fields_columns(spec, frame)
            continue
        validate_tab_look_columns(spec, frame)
        labels = spec.get("heading_labels_from")
        validate_column_columns(spec, frame, inputs[labels] if labels is not None else None)
        written = written_columns(spec, frame)
        validate_formatted_columns(spec, written)
        validate_layout_columns(spec, written)
        validate_formula_columns(spec, written)
        validate_matched_columns(spec, written, others)
        stray =[name for name in spec.get("blank_headings") or () if name not in written.columns]
        if stray:
            raise ConfigError(
                f"write_excel was given 'blank_headings' {stray} on tab {spec['sheet']!r}, which port {spec['port']!r} does not "
                f"write; it writes: {', '.join(written.columns)}"
            )
        across = [rule["column"] for rule in per_column_rules(spec, written) if rule.get("across") is not None]
        validate_date_heading_columns(spec, written, across)
        if spec.get("header_band") is not None:
            validate_band(spec, written, inputs[spec["header_band"]["port"]])
    return plan(config, {port: inputs[port] for port in _ports(config)})


def _refuse_sharing_a_tab(config: Mapping[str, Any], sheet: str, port: str, other: str) -> None:
    """Refuse two sheet entries naming one tab, unless each workbook can take the tab from one of them.

    That needs 'omit_when_empty: true' on every entry naming the tab, so an entry with no rows in a
    workbook leaves the tab to the other. A tab named from the rows, or filled into a template, is not
    shared. The entries must agree on 'first'.
    Why: docs/design/tools.md#one-tab-from-different-ports-in-different-workbooks
    """
    sharing = [entry for entry in config["sheets"] if entry["sheet"].casefold() == sheet.casefold()]
    if not all(entry.get("omit_when_empty") for entry in sharing):
        raise ConfigError(
            f"write_excel was told to write the tab {sheet!r} twice, from ports {port!r} and {other!r}; a workbook "
            f"compares tab names ignoring capitals, so one of the two frames would be delivered and the other lost. Give "
            f"each port its own tab, or join the two frames upstream. Two ports may share a tab only when each workbook "
            f"has rows from one of them: set 'omit_when_empty: true' on both entries."
        )
    for entry in sharing:
        for setting in (SHEET_NAME_FROM, SHEET_NAME_FROM_PORT, "template_tab"):
            if entry.get(setting) is not None:
                raise ConfigError(
                    f"write_excel was given {setting!r} on tab {sheet!r}, which ports {port!r} and {other!r} share; a "
                    f"shared tab has one fixed name and is written new. Give each port its own tab, or take {setting!r} out."
                )
    if len({bool(entry.get("first")) for entry in sharing}) > 1:
        raise ConfigError(
            f"write_excel was given 'first' on only some of the entries sharing tab {sheet!r} (ports {port!r} and "
            f"{other!r}); the tab is first in every workbook or in none. Set it on all of them, or on none."
        )


#: The formula kinds that name another table by its port.
_KINDS_NAMING_A_PORT: Final[tuple[str, ...]] = ("sum_from", "average_from", "lookup", "count", "across", "row_total", "sum_of", "count_from")


def _refuse_formulas_naming_overflow(config: Mapping[str, Any]) -> None:
    """Refuse a formula or ref naming a table whose tab has 'overflow': its rows may run on to other tabs, so no one range holds them."""
    overflowing = {entry["port"]: entry["sheet"] for entry in config["sheets"] if entry.get(OVERFLOW) is not None}
    if not overflowing:
        return
    for spec in _table_specs(config):
        for rule in spec.get("formulas") or ():
            named = [("refs", ref.get("port")) for ref in rule.get("refs") or () if not ref.get("same_column")]
            named += [(kind, (rule.get(kind) or {}).get("port")) for kind in _KINDS_NAMING_A_PORT]
            terms = rule.get("terms") or {}
            named += [("terms", (terms.get("rates") or {}).get("port"))]
            for kind, port in named:
                if port in overflowing:
                    raise ConfigError(
                        f"write_excel was given {kind!r} on tab {spec['sheet']!r} naming port {port!r}, whose tab "
                        f"{overflowing[port]!r} has 'overflow'; its rows may run on to new tabs, so no one range holds "
                        f"them. Work the figure out in the flow, or take 'overflow' out."
                    )


def _refuse_terms_naming_overflow(config: Mapping[str, Any], inputs: Ports) -> None:
    """Refuse a 'terms' row naming a tab with 'overflow': its rows may run on to other tabs, so no one range holds them.

    The tab a term adds up is a value in the terms port, so this is asked of its rows, before any file is written.
    """
    # A workbook compares tab names ignoring capitals.
    overflowing = {entry["sheet"].lower(): entry["sheet"] for entry in config["sheets"] if entry.get(OVERFLOW) is not None}
    if not overflowing:
        return
    for spec in _table_specs(config):
        for rule in spec.get("formulas") or ():
            terms = rule.get("terms")
            rows = inputs[terms["port"]] if terms is not None else None
            if rows is None or terms["tab"] not in rows.columns:
                continue  # a missing column is refused, naming it, where the formulas are worked out
            named = rows.filter(pl.col(terms["tab"]).cast(pl.String).str.to_lowercase().is_in(list(overflowing)))
            if named.height:
                sheet = overflowing[str(named[terms["tab"]][0]).lower()]
                raise DataError(
                    f"write_excel was given 'terms' in the formula for {_filled_by(rule)} on tab {spec['sheet']!r}, whose "
                    f"port {terms['port']!r} names tab {sheet!r} in column {terms['tab']!r}; that tab has 'overflow', so its "
                    f"rows may run on to new tabs and no one range holds them. Work the figure out in the flow, or take "
                    f"'overflow' out",
                    offending=named,
                    total=rows.height,
                )


def _filled_by(rule: Mapping[str, Any]) -> str:
    """The cells a formula rule fills, as a refusal names them: its column, its columns, or its column type."""
    if rule.get("column") is not None:
        return f"column {rule['column']!r}"
    if rule.get("columns") is not None:
        return f"columns {', '.join(map(repr, rule['columns']))}"
    return f"columns of type {rule.get('column_type')!r}"


def _ports_named(entry: Mapping[str, Any]) -> list[str]:
    """The ports one sheet entry reads: its own, its band's and its heading labels', and each block's. Malformed ones skipped."""
    named = []
    for part in (entry, *(block for block in entry.get("blocks") or () if isinstance(block, dict))):
        band = (part.get("header_band") or {}).get("port") if isinstance(part.get("header_band"), dict) else None
        terms = [
            rule["terms"].get("port")
            for rule in part.get("formulas") or ()
            if isinstance(rule, dict) and isinstance(rule.get("terms"), dict)
        ]
        for port in (part.get("port"), band, part.get("heading_labels_from")):
            if isinstance(port, str) and port:
                named.append(port)
        # Two rules may read one terms port; a table port read twice is refused by the config check.
        named.extend(port for port in terms if isinstance(port, str) and port and port not in named)
    return named


def _ports(config: Mapping[str, Any]) -> list[str]:
    """Every port the step reads, tab-name ports included."""
    return list(WriteExcel().input_ports_for(config))


def _table_specs(config: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The settings of every table the step writes: each sheet entry, then each of its blocks."""
    return [spec for entry in config["sheets"] for spec in (entry, *(block_spec(entry, block) for block in entry.get("blocks") or ()))]


def _table_ports(config: Mapping[str, Any]) -> list[str]:
    """The ports whose rows make a table, which a formula's 'sum_from' may name."""
    return [spec["port"] for spec in _table_specs(config) if spec.get("kind") != "notes"]


def _formulas_of(
    book: Book,
    frames: Mapping[str, pl.DataFrame],
    template_cells: Mapping[str, tuple[str, float]],
    streamed: Callable[[Tab], bool] = lambda tab: False,
) -> dict[str, list[Formula]]:
    """Every formula cell in a workbook, by tab, each checked against the flow's figure.

    A table is found for 'sum_from' or 'sum_of' by its port; a port written to several tabs, one per
    value, names no one table, and is refused there. `template_cells` gives each template cell a ref
    names, with the figure the template saved in it. A tab `streamed` picks makes its own formula
    cells a slice at a time; its table is here only for the other tabs' formulas to read.
    """
    placements: list[tuple[Mapping[str, Any], Placement]] = []
    own_cells: set[int] = set()
    for tab in book.tabs:
        if _left_out(tab):
            continue
        for table in _placed(tab):
            if table.notes or table.turned:
                # A turned table holds no formula, and a formula naming one is refused before this.
                continue
            if table.fields:
                from openpyxl.utils import get_column_letter

                # A fields list holds no formula, but a ref may name one of its values, in its second column.
                letters = {name: get_column_letter(table.left + (name != "label")) for name in table.frame.columns}
                placements.append((table.spec, Placement(tab.sheet, table.top, table.left, table.frame, table.frame, letters)))
                continue
            written = written_columns(table.spec, table.frame)
            # A rule filling only columns 'drop_empty_columns' left out of this workbook is skipped here.
            spec = without_dropped(table.spec, tab.dropped.get(table.spec["port"], ()))
            if not streamed(tab):
                own_cells.add(len(placements))
            placements.append((spec, Placement(tab.sheet, table.top, table.left, written, table.frame)))
    counts: dict[str, int] = {}
    for spec, _ in placements:
        counts[spec["port"]] = counts.get(spec["port"], 0) + 1
    tables = {spec["port"]: placement for spec, placement in placements if counts[spec["port"]] == 1}
    cells: dict[str, list[Formula]] = {}
    for index, (spec, placement) in enumerate(placements):
        if index not in own_cells:
            continue
        for rule in spec.get("formulas") or ():
            for kind in ("sum_from", "sum_of", "count_from"):
                source = (rule.get(kind) or {}).get("port")
                if source is not None and counts.get(source, 0) > 1:
                    raise ConfigError(
                        f"write_excel was given {kind!r} port {source!r} on tab {placement.sheet!r}, which is written to "
                        f"{counts[source]} tabs of '{Path(book.path).name}', one per value; name a table written once."
                    )
        cells.setdefault(placement.sheet, []).extend(formula_cells(placement, spec, tables, frames, template_cells))
    return cells


def _width(spec: Mapping[str, Any], frame: pl.DataFrame) -> int:
    """How many columns a table writes: its port's, less the ones that only pick styled rows."""
    return written_columns(spec, frame).width


def _placed(tab: Tab) -> list[Any]:
    """Every table on a tab, with the cell its headings start at."""
    return place_tables(tab.entry, tab.frame, tab.blocks, _width, tab.labels)


def _as_written(config: Mapping[str, Any], entry: Mapping[str, Any], frame: pl.DataFrame, keep_when: bool = False) -> pl.DataFrame:
    """A port's rows less the columns that name a file or a tab, and, unless kept, the ones that pick styled rows.

    With 'file_name_port', only that port loses the column that names the file; every other port is written whole.
    """
    file_column = config.get(FILE_NAME_FROM) if config.get(FILE_NAME_PORT) in (None, entry["port"]) else None
    naming = [name for name in (file_column, entry.get(SHEET_NAME_FROM)) if name is not None]
    frame = frame.drop([name for name in naming if name in frame.columns])
    return frame if keep_when else written_columns(entry, frame)


def _refuse_empty_tabs(config: Mapping[str, Any], book: Book) -> None:
    """Refuse an empty tab not allowed to be empty, and a workbook that would end up with no tab."""
    name = Path(book.path).name
    for entry in config["sheets"]:
        tabs = [tab for tab in book.tabs if tab.entry is entry]
        allowed = entry.get("allow_empty") or entry.get("omit_when_empty")
        if allowed:
            continue
        if not tabs:
            raise DataError(
                f"write_excel refuses port {entry['port']!r}, bound for '{name}': it has no rows, so there is no "
                f"value of {entry[SHEET_NAME_FROM]!r} to name a tab after, and an empty workbook looks like a quiet "
                f"month even when something upstream failed; set allow_empty: true on that sheet entry if it may be",
                offending=None,
                total=0,
            )
        for tab in tabs:
            if tab.frame.height == 0:
                raise DataError(
                    f"write_excel refuses port {entry['port']!r}, bound for tab {tab.sheet!r} of '{name}': it has "
                    f"no rows, and an empty tab looks like a quiet month even when something upstream failed; set "
                    f"allow_empty: true on that sheet entry if the tab may be empty",
                    offending=tab.frame,
                    total=0,
                )
    for tab in book.tabs:
        if _left_out(tab):
            continue
        for block, frame in zip(tab.entry.get("blocks") or (), tab.blocks, strict=True):
            if frame.height == 0 and not (block.get("allow_empty") or block.get("omit_when_empty")):
                raise DataError(
                    f"write_excel refuses port {block['port']!r}, a block on tab {tab.sheet!r} of '{name}': it has no "
                    f"rows, and an empty table looks like a quiet month even when something upstream failed; set "
                    f"allow_empty: true on that block if it may be empty",
                    offending=frame,
                    total=0,
                )
    if config["template"] is None and all(_left_out(tab) for tab in book.tabs):
        raise DataError(
            f"write_excel would write '{name}' with no tabs, because every port bound for it is empty and its tabs "
            f"are left out; a workbook needs at least one tab. Check why the ports are empty, or write one tab "
            f"with 'allow_empty' instead",
            offending=None,
            total=0,
        )


def _refuse_tables_of_one_name(book: Book) -> None:
    """Refuse two tables of one name in one workbook. A spreadsheet compares them ignoring case."""
    seen: dict[str, str] = {}
    for sheet, name in _named_tabs(book.tabs):
        if name is None:
            continue
        if name.lower() in seen:
            raise DataError(
                f"write_excel would make two tables named {name!r} in '{Path(book.path).name}', on tabs "
                f"{seen[name.lower()]!r} and {sheet!r}; a spreadsheet compares table names ignoring case. Give "
                f"one of them its own table 'name'",
                offending=None,
                total=len(book.tabs),
            )
        seen[name.lower()] = sheet


def _named_tabs(tabs: Sequence[Tab]) -> list[tuple[str, str | None]]:
    """Each tab's name with the name of each of its tables; a tab with no table appears once, with None."""
    named: list[tuple[str, str | None]] = []
    for tab in tabs:
        names = [name for name in _table_names(tab).values() if name is not None]
        named.extend((tab.sheet, name) for name in names) if names else named.append((tab.sheet, None))
    return named


def _table_names(tab: Tab) -> dict[str, str | None]:
    """Each table's name on a tab, by its port, or None where the table is not a spreadsheet table.

    The first table is named after the tab; a block after the tab and its port, unless a name is given.
    """
    names = {tab.entry["port"]: table_name(tab.entry, tab.sheet) if tab.entry.get("table") is not None else None}
    for block, frame in zip(tab.entry.get("blocks") or (), tab.blocks, strict=True):
        if frame.height == 0 and block.get("omit_when_empty"):
            # Left out of this workbook, so its table is not made.
            continue
        spec = block_spec(tab.entry, block)
        names[block["port"]] = table_name(spec, f"{tab.sheet} {block['port']}") if block.get("table") is not None else None
    return names


def _refuse_what_no_cell_holds(entry: Mapping[str, Any], frame: pl.DataFrame) -> None:
    """Refuse a column of a type no cell holds, and a value no cell holds exactly, naming the rows."""
    port, sheet = entry["port"], entry["sheet"]
    for name, dtype in frame.schema.items():
        reason = unsupported_dtype_reason(dtype)
        if reason is not None:
            raise ConfigError(
                f"write_excel cannot write column {name!r} of dtype {dtype} on port "
                f"{port!r}: {reason}; format it into something a cell can hold, one step "
                f"upstream"
            )

    for name, dtype in frame.schema.items():
        if dtype != pl.String:
            continue
        too_long = frame.filter(pl.col(name).str.len_chars() > MAX_CELL_TEXT)
        if too_long.height:
            raise DataError(
                f"write_excel refuses column {name!r} on port {port!r}, bound for tab "
                f"{sheet!r}: a cell holds at most {MAX_CELL_TEXT:,} characters, and a longer "
                f"text would be cut short without a word. Shorten or split the text upstream "
                f"(each text below shows its first 40 characters and its length)",
                offending=too_long.with_columns(
                    pl.col(name).str.slice(0, 40),
                    pl.col(name).str.len_chars().alias(f"{name} length"),
                ),
                total=frame.height,
            )

    for name, dtype in frame.schema.items():
        if not dtype.is_float():
            continue
        not_a_figure = frame.filter(pl.col(name).is_not_null() & ~pl.col(name).is_finite())
        if not_a_figure.height:
            raise DataError(
                f"write_excel refuses column {name!r} on port {port!r}, bound for tab "
                f"{sheet!r}: it holds not-a-number or infinity, which a cell would show as a "
                f"blank, as if no figure were there. A figure went wrong upstream; fix it "
                f"there, or turn those rows into null with case_when if a blank is what the "
                f"tab should show",
                offending=not_a_figure,
                total=frame.height,
            )

    for name, dtype in frame.schema.items():
        if not isinstance(dtype, pl.Decimal):
            continue
        too_long = frame.filter(past_cell_digits(frame[name]))
        if too_long.height:
            shown = ", ".join(str(value) for value in too_long[name].head(3).to_list())
            raise DataError(
                f"write_excel refuses column {name!r} on port {port!r}, bound for tab {sheet!r}: "
                f"a cell holds a double, which keeps {MAX_CELL_DIGITS} significant digits, and "
                f"values such as {shown} have more, so the tab would show a different figure. "
                f"{_how_to_fit_a_cell(name, too_long[name])}",
                offending=too_long,
                total=frame.height,
            )

    for name, dtype in frame.schema.items():
        if not dtype.is_integer():
            continue
        offending = frame.filter(pl.col(name).abs() > MAX_EXACT_INTEGER)
        if offending.height:
            raise DataError(
                f"write_excel refuses column {name!r} on port {port!r}: a spreadsheet "
                f"cell holds a double, and cannot keep a whole number larger than "
                f"{MAX_EXACT_INTEGER} in magnitude exactly",
                offending=offending,
                total=frame.height,
            )


def _how_to_fit_a_cell(name: str, too_long: pl.Series) -> str:
    """What to do about an exact column with more significant digits than a cell keeps.

    The places offered are the most that keep the largest value to the digits a cell keeps; every
    smaller value then fits too. Where even its whole number has too many digits, rounding cannot help.
    """
    largest = too_long.abs().max()
    as_text = "or cast it to String to show every digit as text"
    if not isinstance(largest, Decimal):
        return f"Round the column upstream, {as_text}"
    places = MAX_CELL_DIGITS - 1 - largest.adjusted()
    if places < 0:
        return (
            f"Values such as {largest} have more whole digits than a cell keeps, so rounding cannot help: cast "
            f"the column to String to show every digit as text"
        )
    return f"Round it with round([{name}], {places}) in a formula step before this one, {as_text}"


def _write_workbook(
    config: Mapping[str, Any], book: Book, inputs: Ports, shared: TemplateView | None = None, opened: Any = None
) -> tuple[dict[str, int], list[str]]:
    """Build one workbook from the template, or from nothing, write every tab, and save it to its path.

    `shared` gives the template's saved values, read once for every workbook of the step. `opened` is
    the template already opened for this workbook and not yet changed, or None to open it here.
    Returns, by template tab, how many formula errors 'template_formula_errors' kept or blanked, and a
    note for each filled tab that loses what 'accept_template_losses' allows."""
    if config.get(STREAMING):
        tabs = [tab for tab in book.tabs if not _left_out(tab)]
        write_streamed(config, book, [tab for tab in tabs if tab.entry.get("first")] + [tab for tab in tabs if not tab.entry.get("first")], MAX_DATA_ROWS)
        return {}, []
    saved_values: dict[str, dict[str, Any]] = {}
    errors: dict[str, int] = {}
    filled = _filled(book.tabs)
    with opened_once(book.path, config["template"], rich_text=bool(filled), opened=opened) as workbook:
        template_names = list(workbook.sheetnames) if config["template"] is not None else []
        written = {tab.sheet for tab in book.tabs}
        kept = kept_tabs(template_names, config.get("keep_template_tabs"), written)
        # Checked on the template just opened, before a cell of it changes, so it is read from the file once.
        # Why: docs/design/tools.md#filling-a-template-tab
        with _template_view(config, workbook, shared) as view:
            figures = _checked_template(config, book, view, ()) if view is not None and _asks_of_template(config) else {}
            dropped = _dropped_notes(config, book, view)
            results = stored_results(view.book, view.values, kept, config["template_formula_errors"]) if view is not None and config["template_values_only"] else {}
        formulas = _formulas_of(book, inputs, figures, streamed=lambda tab: is_streamed(config, tab.entry))
        refuse_names_in_use(workbook, _named_tabs(book.tabs), filled)
        firsts = []
        # Why: docs/design/tools.md#one-long-tab-streamed-beside-tabs-built-in-memory
        streamed: dict[str, Any] = {}
        for tab in book.tabs:
            fill = is_fill(tab.entry)
            worksheet = workbook[tab.sheet] if fill else empty_tab(workbook, tab.sheet, replace=config["overwrite"])
            if _left_out(tab):
                # Left out entirely, so a template tab of that name does not linger with old figures.
                workbook.remove(worksheet)
                continue
            if is_streamed(config, tab.entry):
                # Written a slice at a time in place of the empty tab, which kept its position.
                sheets, found = stream_tab(workbook, worksheet, tab, MAX_DATA_ROWS, text_styles(config))
                streamed.update(found)
                if tab.entry.get("first"):
                    firsts.extend(sheets)
                continue
            if fill:
                clear_values(worksheet, cleared_areas(worksheet, tab.entry))
            write_planned_tab(worksheet, tab.entry, _placed(tab), _table_names(tab), inputs, text_styles(config), fill=fill)
            for formula in formulas.get(tab.sheet, ()):
                cell = worksheet.cell(row=formula.row, column=formula.column)
                cell.value = f"={formula.text}"
                saved_values.setdefault(tab.sheet, {})[cell.coordinate] = formula.figure
            if tab.entry.get("first"):
                firsts.append(worksheet)
        for name in template_names:
            if name not in written and name not in kept:
                workbook.remove(workbook[name])
        if config["template_values_only"]:
            for name, found in results.items():
                for coordinate, value in found.items():
                    cell = workbook[name][coordinate]
                    # A formula that gave empty text is written as an empty cell. It is not an error.
                    cell.value = None if value == EMPTY_TEXT else value
                    if isinstance(value, SavedError):
                        cell.data_type = "e"
                    if value is None or isinstance(value, SavedError):
                        errors[name] = errors.get(name, 0) + 1
        if config.get("pivots"):
            point_pivots(workbook, config, {tab.sheet: _pivot_range(tab) for tab in book.tabs if _pivot_columns(tab) is not None})
        for position, worksheet in enumerate(firsts):
            # By its name: openpyxl finds a write-only sheet by name, not by the sheet itself.
            workbook.move_sheet(worksheet.title, offset=position - workbook.index(worksheet))
        if streamed:
            save_streamed(workbook, book.path, streamed, config, template=config["template"], saved_values=saved_values)
        else:
            save_stable(workbook, book.path, template=config["template"], saved_values=saved_values, access=config)
    return errors, dropped


def _errors_note(handling: str, errors: Mapping[str, int]) -> str:
    """The note a run carries when 'template_formula_errors' kept or blanked an error: how many, and on which tabs."""
    total = sum(errors.values())
    where = ", ".join(f"{count} on tab {name!r}" for name, count in errors.items())
    if handling == KEEP:
        return f"write_excel kept {total} formula result(s) the template saved as an error, such as #N/A, as error values: {where}"
    return f"write_excel left {total} formula cell(s) empty where the template saved an error, such as #N/A: {where}"


def _filled(tabs: Sequence[Tab]) -> frozenset[str]:
    """The tabs filled in place, not replaced: each one whose sheet entry says 'template_tab: fill'."""
    return frozenset(tab.sheet for tab in tabs if is_fill(tab.entry))


def _template_view(config: Mapping[str, Any], book: Any = None, shared: TemplateView | None = None) -> AbstractContextManager[TemplateView | None]:
    """The template, read for the checks and for 'template_values_only', when a setting asks about it; else None.

    `book` is the template already open and not yet changed, read instead of opening the file again.
    `shared` lends the template's saved values, read once for every workbook of a step."""
    template = config["template"]
    if template is None or not (_asks_of_template(config) or config["template_values_only"]):
        return nullcontext(None)
    return template_view(template, book, shared)


def _asks_of_template(config: Mapping[str, Any]) -> bool:
    """Whether a check reads the template's cells: a tab fills it in place, or a ref names one of its cells."""
    return bool(_filled_entries(config) or template_cell_refs(_table_specs(config)))


def _filled_entries(config: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [entry for entry in config["sheets"] if is_fill(entry)]


def _checked_template(config: Mapping[str, Any], book: Book, view: TemplateView, sources: Sequence[Any]) -> dict[str, tuple[str, float]]:
    """Check each tab this workbook fills against its template tab, and find each template cell a ref names.

    Returns each template cell, as a formula writes it, with the figure the template saved in it."""
    filled: dict[str, list[Area]] = {}
    for tab in book.tabs:
        if not is_fill(tab.entry) or _left_out(tab):
            continue
        tables = _placed(tab)
        written = written_areas(tab.entry, tables, _width)
        cleared = cleared_areas(view.book[tab.sheet], tab.entry)
        check_fill_tab(view, tab.sheet, tab.entry, written, cleared, config.get(ACCEPT_TEMPLATE_LOSSES) or ())
        if _pivot_columns(tab) is not None:
            refuse_pivot_elsewhere(sources, tab.sheet, tables[0].top, tables[0].left)
        filled[tab.sheet] = [*written, *cleared]
    kept = kept_tabs(view.book.sheetnames, config.get("keep_template_tabs"), {tab.sheet for tab in book.tabs})
    return template_cell_figures(
        view, template_cell_refs(_table_specs(config)), set(kept), filled, values_only=config["template_values_only"], workbook=Path(book.path).name
    )


def _pivot_columns(tab: Tab) -> list[str] | None:
    """The headings of a tab's table, labels shown where given, which a pivot reads; None for a tab with no headed table."""
    if tab.entry.get("kind") in ("notes", "fields") or tab.entry.get("headings") is False or is_turned(tab.entry):
        return None
    labels = tab.labels.get(tab.entry["port"], {})
    return [labels.get(name, name) for name in written_columns(tab.entry, tab.frame).columns]


def _pivot_range(tab: Tab) -> str:
    """The cells of a tab's table, headings to last row, as a pivot reads them; one empty row if it has none."""
    from openpyxl.utils import get_column_letter

    table = _placed(tab)[0]
    width = len(_pivot_columns(tab) or ())
    return f"{get_column_letter(table.left)}{table.top}:{get_column_letter(table.left + width - 1)}{table.top + max(table.frame.height, 1)}"


def _refuse_template_settings(config: Mapping[str, Any]) -> None:
    """Refuse template settings with no template, and a tab to keep that the template does not have."""
    template, keep = config["template"], config.get("keep_template_tabs")
    if template is None:
        for name in ("keep_template_tabs", "template_values_only", "pivots"):
            if config.get(name):
                raise ConfigError(f"write_excel was given {name!r} with no 'template'; it is about the template's tabs, so name one or remove it")
        return
    if keep is None or not Path(template).exists():
        return
    names = template_tabs(template)
    missing = [name for name in keep if name not in names]
    if missing:
        raise ConfigError(
            f"write_excel was given 'keep_template_tabs' {missing[0]!r}, which the template '{Path(template).name}' does not "
            f"have; its tabs are: {', '.join(names)}"
        )


def _skipped(config: Mapping[str, Any], book: Book) -> bool:
    """Whether this workbook is not written: 'skip_file_when_empty' names a port with no rows in it."""
    port = config.get("skip_file_when_empty")
    if port is None:
        return False
    rows = 0
    for tab in book.tabs:
        if tab.entry["port"] == port:
            rows += tab.frame.height
        for block, frame in zip(tab.entry.get("blocks") or (), tab.blocks, strict=True):
            if block["port"] == port:
                rows += frame.height
    return rows == 0


def _left_out(tab: Tab) -> bool:
    """Whether this tab is left out of the workbook: its rows are empty and it says 'omit_when_empty'."""
    return tab.frame.height == 0 and bool(tab.entry.get("omit_when_empty"))


REGISTRY.register(WriteExcel())
