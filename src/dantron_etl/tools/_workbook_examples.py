"""write_excel: the worked examples its help shows and the catalog check runs.

Part of ``write_excel``; the leading underscore keeps it out of the tool catalog.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from typing import Final

import polars as pl

from ..authoring import SCRATCH_TOKEN, Ports, WorkedExample, scratch_path
from ._receipts import WRITTEN, WRITTEN_PORT, receipt

_PLAIN_PATH: Final[str] = f"{SCRATCH_TOKEN}/pack.xlsx"
_LAID_OUT_PATH: Final[str] = f"{SCRATCH_TOKEN}/laid_out.xlsx"
_FROM_TEMPLATE_PATH: Final[str] = f"{SCRATCH_TOKEN}/quarter.xlsx"
_TEMPLATE_PATH: Final[str] = f"{SCRATCH_TOKEN}/template.xlsx"


@contextmanager
def _template_setup() -> Iterator[None]:
    """Put a small hand-made workbook in the example's scratch folder, for the template example."""
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    notes = book.create_sheet("Notes")
    notes["A1"] = "Written by hand; the flow never names this tab."
    book.save(scratch_path(_TEMPLATE_PATH))
    book.close()
    yield


_FILLED_PATH: Final[str] = f"{SCRATCH_TOKEN}/partner_pack.xlsx"
_FILL_TEMPLATE_PATH: Final[str] = f"{SCRATCH_TOKEN}/partner_template.xlsx"


@contextmanager
def _fill_setup() -> Iterator[None]:
    """A partner's template: a Detail tab with bold headings, last month's rows, and a rate in I2."""
    import openpyxl
    from openpyxl.styles import Font

    book = openpyxl.Workbook()
    detail = book.active
    detail.title = "Detail"
    for column, heading in enumerate(("account", "region", "amount"), start=1):
        detail.cell(row=1, column=column, value=heading).font = Font(bold=True)
    for row, line in enumerate((("4000", "North", 1234.56), ("4000", "South", 99.0), ("1000", "North", 10.0)), start=2):
        for column, value in enumerate(line, start=1):
            detail.cell(row=row, column=column, value=value)
    detail["I1"] = "Rate"
    detail["I2"] = 0.2
    book.save(scratch_path(_FILL_TEMPLATE_PATH))
    book.close()
    yield


def fill_template_example() -> WorkedExample:
    return WorkedExample(
        scenario="fill a partner's fixed template tab in place, keeping its own cells",
        configuration={
            "path": _FILLED_PATH,
            "template": _FILL_TEMPLATE_PATH,
            "sheets": [{"port": "detail", "sheet": "Detail", "template_tab": "fill", "clear": ["A2:H"]}],
        },
        explanation="The template's Detail tab holds last month's three rows and a rate in I2. 'clear' empties "
        "A2:H down to the tab's last used row, so no old row lingers under this month's two. The rows are "
        "written under the template's bold headings, and the rate in I1:I2 stays as it was. No 'overwrite' is "
        "needed: the tab is meant to be filled.",
        inputs=Ports({"detail": pl.DataFrame({"account": ["4000", "1000"], "region": ["North", "South"], "amount": [1234.56, -5.5]})}),
        outputs=Ports({WRITTEN_PORT: receipt([(_FILLED_PATH, WRITTEN)])}),
        setup=_fill_setup,
    )


def plain_write_example() -> WorkedExample:
    return WorkedExample(
        scenario="write two tables to a new workbook, one tab each",
        configuration={
            "path": _PLAIN_PATH,
            "sheets": [
                {
                    "port": "figures",
                    "sheet": "Figures",
                    "formats": [{"type": "Float64", "format": "#,##0.00"}],
                },
                {"port": "detail", "sheet": "Detail"},
            ],
        },
        explanation="This step reads the two ports named in 'sheets', 'figures' and 'detail', and "
        "writes each to its own tab in that order. The Figures tab has one format rule, so every "
        "decimal column shows as money: 'amount' reads 10.25, and the cell keeps every digit. The "
        "Detail tab has no rules, so the workbook's own formatting applies.",
        inputs=Ports(
            {
                "figures": pl.DataFrame({"key": ["r1", "r2"], "amount": [10.25, -5.5]}),
                "detail": pl.DataFrame({"key": ["r1", "r2"], "code": ["A", "B"]}),
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_PLAIN_PATH, WRITTEN)])}),
    )


def template_example() -> WorkedExample:
    return WorkedExample(
        scenario="refresh one tab of a workbook someone built by hand",
        configuration={
            "path": _FROM_TEMPLATE_PATH,
            "template": _TEMPLATE_PATH,
            "sheets": [{"port": "figures", "sheet": "Figures"}],
        },
        explanation="The template already has a Notes tab. The Figures tab is written into a copy of "
        "the template, saved to 'path', so Notes comes through unchanged and the template itself is "
        "untouched for the next run.",
        inputs=Ports({"figures": pl.DataFrame({"key": ["r1", "r2"], "amount": [10.25, -5.5]})}),
        outputs=Ports({WRITTEN_PORT: receipt([(_FROM_TEMPLATE_PATH, WRITTEN)])}),
        setup=_template_setup,
    )


def laid_out_example() -> WorkedExample:
    return WorkedExample(
        scenario="lay out one tab as a filterable table and another as a title over paragraphs",
        configuration={
            "path": _LAID_OUT_PATH,
            "sheets": [
                {
                    "port": "figures",
                    "sheet": "Figures",
                    "formats": [{"type": "Float64", "format": "#,##0.00"}],
                    "fit_widths": True,
                    "table": {"style": "TableStyleLight1"},
                    "header": {"bold": True},
                },
                {
                    "port": "notes",
                    "sheet": "Notes",
                    "widths": [{"type": "String", "width": 100}],
                    "wrap": [{"type": "String"}],
                    "header": {"bold": True, "size": 14},
                },
            ],
        },
        explanation="The Figures tab becomes a table called 'Figures', with filter dropdowns on bold "
        "headings, and each column fits its heading or its longest figure as shown. The Notes tab has "
        "one column 100 characters wide, a bold 14-point heading as its title, and wrapped paragraphs. "
        "The values and number formats are the same as without these settings.",
        inputs=Ports(
            {
                "figures": pl.DataFrame({"key": ["r1", "r2"], "amount": [1234567.0, -5.5]}),
                "notes": pl.DataFrame({"About these figures": ["The first paragraph.", "The second paragraph."]}),
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_LAID_OUT_PATH, WRITTEN)])}),
    )


_STYLED_PATH: Final[str] = f"{SCRATCH_TOKEN}/payments.xlsx"


def styled_tab_example() -> WorkedExample:
    return WorkedExample(
        scenario="a payments tab styled as a finished deliverable, with its total row in bold",
        configuration={
            "path": _STYLED_PATH,
            "sheets": [
                {
                    "port": "payments",
                    "sheet": "Payments",
                    "formats": [{"column": "amount", "format": "#,##0.00"}],
                    "font": {"name": "Arial", "size": 10},
                    "header": {"bold": True, "fill": "#DDEBF7", "border": "thin", "align": "center"},
                    "header_styles": [{"column": "period", "fill": "#FFFF00"}],
                    "body": {"border": "thin"},
                    "freeze": "A2",
                    "autofilter": True,
                    "gridlines": False,
                    "fit_widths": True,
                    "fit_max_width": 40,
                    "row_styles": [{"when": "is_total", "bold": True, "top_border": "thin"}],
                    "cell_styles": [{"column": "amount", "when": "is_negative", "font_colour": "#9C0006"}],
                }
            ],
        },
        explanation="The headings are bold on a pale blue fill with a thin border, the period heading "
        "yellow instead, stay in view while scrolling, and carry filter dropdowns. Every data cell is "
        "boxed with a thin border. The Total row is bold with a line above it, and the "
        "negative amount is red. The columns 'is_total' and 'is_negative' only pick those rows, so they "
        "are not written: the tab has three columns. The values and formats are as without the styles.",
        inputs=Ports(
            {
                "payments": pl.DataFrame(
                    {
                        "partner": ["Partner A", "Partner B", "Total"],
                        "period": ["2026-11", "2026-11", None],
                        "amount": [1250.0, -40.0, 1210.0],
                        "is_total": [False, False, True],
                        "is_negative": [False, True, False],
                    }
                )
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_STYLED_PATH, WRITTEN)])}),
    )


_PACK_PATH: Final[str] = f"{SCRATCH_TOKEN}/statement_pack.xlsx"


def pack_with_cover_example() -> WorkedExample:
    return WorkedExample(
        scenario="a statement pack: a cover tab of notes first, a titled statement, one tab per partner",
        configuration={
            "path": _PACK_PATH,
            "sheets": [
                {
                    "port": "statement",
                    "sheet": "Statement",
                    "title": [{"text": "Statement for November 2026", "style": "h1"}, {"text": "Figures from the pipeline.", "style": "note"}],
                    "header": {"bold": True},
                },
                {"port": "unmatched", "sheet": "Unmatched *", "sheet_name_from": "partner"},
                {"port": "readme", "sheet": "READ ME", "kind": "notes", "first": True},
            ],
        },
        explanation="READ ME comes first: a heading and a paragraph, one per row of 'readme'. The "
        "Statement tab has two title rows, so its headings are on row 3. 'unmatched' becomes one tab per "
        "partner, 'Unmatched Partner A' and 'Unmatched Partner B', each holding that partner's rows "
        "without the 'partner' column.",
        inputs=Ports(
            {
                "statement": pl.DataFrame({"line": ["Revenue", "Share"], "amount": [4200.0, 1260.0]}),
                "unmatched": pl.DataFrame({"partner": ["Partner A", "Partner B", "Partner A"], "amount": [10.0, 20.0, 30.0]}),
                "readme": pl.DataFrame({"text": ["About this pack", "Each tab is described below."], "style": ["h1", None]}),
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_PACK_PATH, WRITTEN)])}),
    )


_JOURNAL_PATH: Final[str] = f"{SCRATCH_TOKEN}/journal.xlsx"


def placed_tables_example() -> WorkedExample:
    return WorkedExample(
        scenario="a journal tab: a label and a rates table at the top right, the lines below, a total under them",
        configuration={
            "path": _JOURNAL_PATH,
            "sheets": [
                {
                    "port": "lines",
                    "sheet": "Journal",
                    "title": [{"text": "Monthly journal", "style": "h1"}],
                    "at": "A6",
                    "header_band": {"port": "bands"},
                    "cells": [{"at": "E2", "text": "Fee rates", "style": "h2"}],
                    "blocks": [
                        {"port": "rates", "at": "E3", "formats": [{"column": "rate", "format": "0.0%"}]},
                        {"port": "totals", "gap_after_previous": 1, "header": {"bold": True}},
                    ],
                }
            ],
        },
        explanation="The title is in A1 and the label 'Fee rates' in E2, with the rates table under it at E3 "
        "showing percentages. The lines start at A6: a band row there puts 'Debit side' over the debit "
        "and amount headings, which are on row 7. The totals table follows one blank row under the "
        "lines, in their column, with bold headings.",
        inputs=Ports(
            {
                "lines": pl.DataFrame({"account": ["4000", "4100"], "debit": ["D", "D"], "amount": [100.0, 50.25]}),
                "bands": pl.DataFrame({"column": ["debit", "amount"], "band": ["Debit side", "Debit side"]}),
                "rates": pl.DataFrame({"fee": ["Card"], "rate": [0.029]}),
                "totals": pl.DataFrame({"account": ["All"], "amount": [150.25]}),
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_JOURNAL_PATH, WRITTEN)])}),
    )


_FORMULAS_PATH: Final[str] = f"{SCRATCH_TOKEN}/fees.xlsx"


def formulas_example() -> WorkedExample:
    return WorkedExample(
        scenario="show how each fee and the total are reached, with formulas a reader can click on",
        configuration={
            "path": _FORMULAS_PATH,
            "sheets": [
                {
                    "port": "fees",
                    "sheet": "Fees",
                    "formulas": [
                        {"column": "fee", "when": "is_line", "value": "round([gross] * [rate], 2)"},
                        {"column": "fee", "when": "is_total", "total": "sum"},
                    ],
                }
            ],
        },
        explanation="Each partner's fee cell holds =ROUND(B2*C2,2) and the total =SUM(D2:D3), instead of "
        "plain numbers. The flow still works out every fee; the step checks each formula gives the same "
        "figure, and saves the figure in the cell too. 'is_line' and 'is_total' only pick rows, so they are "
        "not written.",
        inputs=Ports(
            {
                "fees": pl.DataFrame(
                    {
                        "partner": ["Partner A", "Partner B", "Total"],
                        "gross": [4200.0, 1000.0, None],
                        "rate": [0.3, 0.25, None],
                        "fee": [1260.0, 250.0, 1510.0],
                        "is_line": [True, True, False],
                        "is_total": [False, False, True],
                    }
                )
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_FORMULAS_PATH, WRITTEN)])}),
    )


_INVOICES_PATH: Final[str] = f"{SCRATCH_TOKEN}/invoices.xlsx"


def total_under_table_example() -> WorkedExample:
    return WorkedExample(
        scenario="an invoice table with a hidden check column beside it and a live total under it",
        configuration={
            "path": _INVOICES_PATH,
            "sheets": [
                {
                    "port": "invoices",
                    "sheet": "Invoices",
                    "table": {"exclude_columns": ["ref_length"]},
                    "formulas": [{"column": "ref_length", "value": "len([invoice_ref])"}],
                    "hidden_columns": ["ref_length"],
                    "blocks": [
                        {
                            "port": "total",
                            "gap_after_previous": 1,
                            "headings": False,
                            "formulas": [{"column": "amount", "sum_of": {"port": "invoices"}}],
                        }
                    ],
                }
            ],
        },
        explanation="The invoices become a table over A1:C3. 'ref_length' is written beside it in column D, "
        "outside the table, each cell =LEN(B2), checked against the flow's 18. 'hidden_columns' hides column D, "
        "so a reader sees the invoices, and can show the check again. The flow works out the total "
        "with group_by; it sits one blank row under the table with no headings, and its amount cell is "
        "=SUM('Invoices'!$C$2:$C$3), checked against the flow's 1,333.56. A month with no invoices "
        "writes =0 there.",
        inputs=Ports(
            {
                "invoices": pl.DataFrame(
                    {
                        "partner": ["Partner A", "Partner B"],
                        "invoice_ref": ["INV-2026-01-000123", "INV-2026-01-000124"],
                        "amount": [1234.56, 99.0],
                        "ref_length": [18, 18],
                    }
                ),
                "total": pl.DataFrame({"partner": ["Total"], "invoice_ref": [None], "amount": [1333.56]}, schema={"partner": pl.String, "invoice_ref": pl.String, "amount": pl.Float64}),
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_INVOICES_PATH, WRITTEN)])}),
    )


_GRID_PATH: Final[str] = f"{SCRATCH_TOKEN}/monthly.xlsx"


def keyed_grid_example() -> WorkedExample:
    return WorkedExample(
        scenario="a grid of each partner's monthly amounts, every cell a SUMIFS over the lines, and one partner's total beside a label",
        configuration={
            "path": _GRID_PATH,
            "sheets": [
                {
                    "port": "grid",
                    "sheet": "Grid",
                    "formulas": [
                        {
                            "columns": ["2026-01", "2026-02"],
                            "across": {"port": "lines", "heading_match": "month", "sum": "amount", "match": ["partner"]},
                        }
                    ],
                },
                {
                    "port": "totals",
                    "sheet": "Totals",
                    "formulas": [{"column": "amount", "sum_from": {"port": "lines", "column": "amount", "where": {"partner": "Partner A"}}}],
                },
                {"port": "lines", "sheet": "Lines"},
            ],
        },
        explanation="Each grid cell adds up the lines of its row's partner in its column's month: B2 is "
        "=SUMIFS('Lines'!$C$2:$C$4,'Lines'!$B$2:$B$4,B$1,'Lines'!$A$2:$A$4,$A2), so it can be filled "
        "across and down. Partner B has no line in 2026-02, so that cell gives 0. The total beside the "
        "label 'Partner A' has no partner column on its row, so 'where' names the partner: "
        "=SUMIFS('Lines'!$C$2:$C$4,'Lines'!$A$2:$A$4,\"Partner A\"). Each formula is checked against "
        "the flow's figure.",
        inputs=Ports(
            {
                "grid": pl.DataFrame({"partner": ["Partner A", "Partner B"], "2026-01": [1234.56, 40.0], "2026-02": [10.0, 0.0]}),
                "totals": pl.DataFrame({"label": ["Partner A"], "amount": [1244.56]}),
                "lines": pl.DataFrame(
                    {"partner": ["Partner A", "Partner B", "Partner A"], "month": ["2026-01", "2026-01", "2026-02"], "amount": [1234.56, 40.0, 10.0]}
                ),
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_GRID_PATH, WRITTEN)])}),
    )


_PER_REGION_PATH: Final[str] = f"{SCRATCH_TOKEN}/sales_*.xlsx"


def one_workbook_per_value_example() -> WorkedExample:
    return WorkedExample(
        scenario="write one workbook per region, each with the same tab",
        configuration={
            "path": _PER_REGION_PATH,
            "file_name_from": "region",
            "sheets": [{"port": "rows", "sheet": "Sales", "formats": [{"type": "Float64", "format": "#,##0.00"}]}],
        },
        explanation="Two regions give two workbooks, sales_North.xlsx and sales_South.xlsx, each "
        "with one tab named Sales holding that region's rows in the order they came. The 'region' "
        "column names the file and is not written into it.",
        inputs=Ports({"rows": pl.DataFrame({"region": ["North", "South", "North"], "amount": [120.0, 290.0, 15.5]})}),
        outputs=Ports({WRITTEN_PORT: receipt([(_PER_REGION_PATH.replace("*", "North"), WRITTEN), (_PER_REGION_PATH.replace("*", "South"), WRITTEN)])}),
    )


_GRID_PATH: Final[str] = f"{SCRATCH_TOKEN}/quarters.xlsx"


def empty_quarters_left_out_example() -> WorkedExample:
    return WorkedExample(
        scenario="one tab per partner of a quarter grid, each showing only the quarters it has figures for, under labels",
        configuration={
            "path": _GRID_PATH,
            "sheets": [
                {
                    "port": "grid",
                    "sheet": "Grid *",
                    "sheet_name_from": "partner",
                    "drop_empty_columns": [{"type": "Float64"}],
                    "heading_labels": [{"column": "line", "label": "Line"}, {"column": "2026-Q2", "label": "Apr-Jun 2026"}],
                }
            ],
        },
        explanation="Each partner gets its own tab, 'Grid Partner A' and 'Grid Partner B'. 'drop_empty_columns' reaches every decimal column, and a "
        "quarter column empty on all of a partner's rows is left out of that partner's tab only. Partner A has "
        "figures in both quarters, so its tab is headed Line, Apr-Jun 2026 and 2026-Q3. Partner B has 2026-Q3 "
        "only, so its tab is headed Line and 2026-Q3, in A and B; the label for 2026-Q2 has no column to sit "
        "over there and is not written. The columns keep their names for every other setting: a rule about "
        "'line' still reaches the column headed Line.",
        inputs=Ports(
            {
                "grid": pl.DataFrame(
                    {
                        "partner": ["Partner A", "Partner A", "Partner B"],
                        "line": ["Gross", "Fee", "Gross"],
                        "2026-Q2": [1200.0, 120.0, None],
                        "2026-Q3": [1234.56, 123.46, 800.0],
                    }
                )
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_GRID_PATH, WRITTEN)])}),
    )


_SIDE_BY_SIDE_PATH: Final[str] = f"{SCRATCH_TOKEN}/statement_*.xlsx"


def side_by_side_example() -> WorkedExample:
    return WorkedExample(
        scenario="one workbook per partner, its fee table two blank columns right of its quarter grid, however wide the grid is",
        configuration={
            "path": _SIDE_BY_SIDE_PATH,
            "file_name_from": "partner",
            "sheets": [
                {
                    "port": "grid",
                    "sheet": "Statement",
                    "at": "A2",
                    "drop_empty_columns": [{"type": "Float64"}],
                    "blocks": [
                        {"port": "fees", "columns_after_previous": 2, "title": [{"text": "Fees", "style": "h2"}]},
                        {"port": "adjustments", "gap_after_previous": 1, "omit_when_empty": True},
                    ],
                }
            ],
        },
        explanation="Partner A's grid has figures for one quarter, so it is 'line' and 2026-Q2, in A and B, and its "
        "fee table starts in E, after two blank columns, with its headings in row 2 beside the grid's and its "
        "title 'Fees' in E1. Partner B's grid has two quarters, A to C, so its fee table starts in F. Only "
        "Partner B has adjustments: in Partner A's workbook that block is left out, and in Partner B's it sits "
        "one blank row under the fee table, in its column.",
        inputs=Ports(
            {
                "grid": pl.DataFrame(
                    {
                        "partner": ["Partner A", "Partner B"],
                        "line": ["Gross", "Gross"],
                        "2026-Q2": [1200.0, 900.0],
                        "2026-Q3": [None, 800.0],
                    }
                ),
                "fees": pl.DataFrame({"partner": ["Partner A", "Partner B"], "fee": ["Card", "Card"], "rate": [0.029, 0.031]}),
                "adjustments": pl.DataFrame({"partner": ["Partner B"], "reason": ["Refund"], "amount": [-40.0]}),
            }
        ),
        outputs=Ports(
            {
                WRITTEN_PORT: receipt(
                    [(_SIDE_BY_SIDE_PATH.replace("*", "Partner A"), WRITTEN), (_SIDE_BY_SIDE_PATH.replace("*", "Partner B"), WRITTEN)]
                )
            }
        ),
    )


_TURNED_PATH: Final[str] = f"{SCRATCH_TOKEN}/payments_across.xlsx"


def turned_table_example() -> WorkedExample:
    return WorkedExample(
        scenario="payments laid across the tab, one payment per column, with a date row, a quarter row and an amount row",
        configuration={
            "path": _TURNED_PATH,
            "sheets": [
                {
                    "port": "payments",
                    "sheet": "Payments",
                    "at": "B2",
                    "orientation": "columns",
                    "header": {"bold": True},
                    "formats": [{"column": "amount", "format": "#,##0.00"}],
                    "heading_labels": [{"column": "amount", "label": "Amount paid"}],
                }
            ],
        },
        explanation="The table is turned: the column names go down column B from B2, in bold, and each payment "
        "takes the next column along, so the dates are in C2 and D2, the quarters in C3 and D3 and the amounts "
        "in C4 and D4, shown as money. The amount row's heading reads 'Amount paid'. A third payment would take E.",
        inputs=Ports(
            {
                "payments": pl.DataFrame(
                    {
                        "date": [date(2026, 1, 31), date(2026, 2, 28)],
                        "quarter": ["2026-Q1", "2026-Q1"],
                        "amount": [1234.56, 99.0],
                    }
                )
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_TURNED_PATH, WRITTEN)])}),
    )
