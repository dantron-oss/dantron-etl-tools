"""The small line icon drawn for each tool, on the canvas, beside a step's settings and in the catalog.

Each icon is a few SVG shapes on a 24-unit square, drawn with a 2-unit round stroke and no fill, so it
takes the colour of whatever it is drawn in. Every shipped tool has a picture of its own, so two tools
of one kind can be told apart on the canvas. A tool with none, such as one a project registers itself,
is drawn with the icon of its kind.
"""

from __future__ import annotations

__all__ = ["icon", "icon_shapes"]

# A calendar's frame, shared by the date tools, which add what is inside it.
_CALENDAR = '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18M8 3v4M16 3v4"/>'
# A page with its corner folded, shared by the file tools.
_PAGE = '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>'

_SHAPES = {
    # The icons of each kind of tool, for a tool with no icon of its own.
    "file": _PAGE,
    "sliders": (
        '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>'
    ),
    "shuffle": '<path d="M4 8h13M14 5l3 3-3 3M20 16H7M10 13l-3 3 3 3"/>',
    "circles": '<circle cx="9" cy="12" r="5"/><circle cx="15" cy="12" r="5"/>',
    "cursor": '<path d="M9 4c1.7 0 3 .8 3 2.5v11c0 1.7-1.3 2.5-3 2.5M15 4c-1.7 0-3 .8-3 2.5M15 20c-1.7 0-3-.8-3-2.5M9.5 12h5"/>',
    "check": '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l2.7 2.7L16 9.8"/>',
    "tray": '<path d="M12 15V4M7 9l5-5 5 5"/><path d="M5 15v4a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-4"/>',
    # Input: a page of lines, a sheet, a database, a typed list, the web.
    "file_lines": _PAGE + '<path d="M9 13h6M9 17h6"/>',
    "file_braces": _PAGE
    + '<path d="M10.5 11c-1 0-1.5.5-1.5 1.5v1c0 .6-.4 1-1 1 .6 0 1 .4 1 1v1c0 1 .5 1.5 1.5 1.5'
    + 'M13.5 11c1 0 1.5.5 1.5 1.5v1c0 .6.4 1 1 1-.6 0-1 .4-1 1v1c0 1-.5 1.5-1.5 1.5"/>',
    "sheet": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9.5h18M3 15h18M9 4v16M15 4v16"/>',
    "database": (
        '<ellipse cx="12" cy="5.5" rx="7" ry="2.5"/><path d="M5 5.5v13c0 1.4 3.1 2.5 7 2.5s7-1.1 7-2.5v-13"/>'
        '<path d="M5 12c0 1.4 3.1 2.5 7 2.5s7-1.1 7-2.5"/>'
    ),
    "list": '<path d="M10 6h10M10 12h10M10 18h10M4.5 6h.01M4.5 12h.01M4.5 18h.01"/>',
    "globe": (
        '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.6 3.8 5.6 3.8 9s-1.3 6.4-3.8 9'
        'M12 3c-2.5 2.6-3.8 5.6-3.8 9s1.3 6.4 3.8 9"/>'
    ),
    "folder_list": '<path d="M3 7a1 1 0 0 1 1-1h5l2 2h9a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z"/><path d="M7 12.5h10M7 15.5h6"/>',
    # Preparation: choosing among what is there.
    "type": '<path d="M3 6h9M7.5 6v12M15 12h6M18 9l3 3-3 3"/>',
    "funnel": '<path d="M4 5h16l-6 8v5l-4 2v-7z"/>',
    "cut_rows": '<path d="M4 5h16M4 10h16M4 19h16"/><path d="M3 14.5h18" stroke-dasharray="2 3"/>',
    "one_to_many": (
        '<circle cx="5" cy="12" r="2"/><circle cx="19" cy="5" r="2"/><circle cx="19" cy="12" r="2"/>'
        '<circle cx="19" cy="19" r="2"/><path d="M7 11l10-5M7 12h10M7 13l10 5"/>'
    ),
    "one_to_one": (
        '<circle cx="5" cy="7" r="2"/><circle cx="19" cy="7" r="2"/><circle cx="5" cy="17" r="2"/>'
        '<circle cx="19" cy="17" r="2"/><path d="M7 7h10M7 17h10"/>'
    ),
    "hash": '<path d="M5 9h14M5 15h14M10.5 4l-2 16M15.5 4l-2 16"/>',
    "copies": '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a1 1 0 0 1 1-1h9M12 14.5h5"/>',
    "pencil": '<path d="M4 20l1-4L16 5l3 3L8 19z"/><path d="M13.5 7.5l3 3"/>',
    "columns": (
        '<rect x="3" y="4" width="4.5" height="16" rx="1"/><rect x="9.75" y="4" width="4.5" height="16" rx="1"/>'
        '<rect x="16.5" y="4" width="4.5" height="16" rx="1" stroke-dasharray="2 2.5"/>'
    ),
    "sort": '<path d="M4 6h9M4 12h6M4 18h3M17 4v16M14 17l3 3 3-3"/>',
    # Transform: producing something that was not there.
    "calendar_plus": _CALENDAR + '<path d="M12 12.5v6M9 15.5h6"/>',
    "branch": '<path d="M12 21v-8L6 6M12 13l6-7M6 10V6h4M18 10V6h-4"/>',
    "pivot": '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M9 3v18M13 13l4 4M17 13v4h-4"/>',
    "calendar_span": _CALENDAR + '<path d="M7 15.5h10M9 13.5l-2 2 2 2M15 13.5l2 2-2 2"/>',
    "calendar_days": _CALENDAR + '<path d="M7.5 14h.01M12 14h.01M16.5 14h.01M7.5 17.5h.01M12 17.5h.01"/>',
    "function": '<path d="M9 20c2 0 2-2 3-8s1-8 3-8M8 11h7"/>',
    "sigma": '<path d="M17 5H7l6 7-6 7h10"/>',
    "link": (
        '<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/>'
        '<path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>'
    ),
    "row_above": '<path d="M3 5h11M3 12h11M3 19h11M17 5h1a3.5 3.5 0 0 1 0 7h-1M19 10l-2 2 2 2"/>',
    "trend": '<path d="M4 20h16M4 16l5-5 4 3 7-7M15 7h5v5"/>',
    "unpivot": '<path d="M4 4v6M8 4v6M12 4v6M5 14v1a4 4 0 0 0 4 4h11M17 16l3 3-3 3"/>',
    # A JSON list, in braces, opened into rows.
    "braces_rows": (
        '<path d="M7 4c-1.5 0-2 .7-2 2v3.5c0 1-.6 2.5-2 2.5 1.4 0 2 1.5 2 2.5V18c0 1.3.5 2 2 2"/>'
        '<path d="M11 6h10M11 12h10M11 18h10"/>'
    ),
    # Combine.
    "layers": '<path d="M12 3l9 5-9 5-9-5z"/><path d="M3 13l9 5 9-5"/>',
    # Text.
    "letters": '<path d="M3 19l4.5-13L12 19M4.6 15h5.8"/><circle cx="17.5" cy="16" r="3"/><path d="M20.5 13v6"/>',
    "pattern": '<path d="M17 3v9M13.1 5.2l7.8 4.6M20.9 5.2l-7.8 4.6"/><rect x="3" y="14" width="6" height="6" rx="1"/>',
    # Output: a file, a workbook or a table written, or many tables sent together.
    "file_down": _PAGE + '<path d="M12 11v6M9 14l3 3 3-3"/>',
    "workbook": _PAGE + '<path d="M8 11h8v7H8zM8 14.5h8M12 11v7"/>',
    "database_down": (
        '<ellipse cx="10" cy="5.5" rx="6" ry="2.5"/><path d="M4 5.5v13c0 1.4 2.7 2.5 6 2.5M16 5.5V10"/>'
        '<path d="M4 12c0 1.4 2.7 2.5 6 2.5M19 13v8M16 18l3 3 3-3"/>'
    ),
    "send": '<path d="M21 3L10 14M21 3l-7 18-4-7-7-4z"/>',
    "pdf_page": _PAGE + '<path d="M8 13h8M8 17h5"/><rect x="13.5" y="15.5" width="3" height="3" rx="0.5"/>',
    # Showing lines when a run ends: a speech bubble with two lines of text in it.
    "speech": '<path d="M4 4h16a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1h-9l-5 4v-4H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1z"/><path d="M7 9h10M7 12.5h6"/>',
    "package": '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z"/><path d="M4 7.5l8 4.5 8-4.5M12 12v9M8 5.25l8 4.5"/>',
    # Landing files: a folder with an arrow coming down into it.
    "folder_in": '<path d="M3 7a1 1 0 0 1 1-1h5l2 2h9a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z"/><path d="M12 10v6M9 13l3 3 3-3"/>',
    # Sending to the web: a globe with an arrow leaving it (a new record), or turning back on it (a replacement).
    "globe_out": (
        '<circle cx="10" cy="14" r="7"/><path d="M3 14h14M10 7c1.8 2 2.7 4.3 2.7 7s-.9 5-2.7 7'
        'M10 7c-1.8 2-2.7 4.3-2.7 7s.9 5 2.7 7M15 3h6v6M21 3l-5 5"/>'
    ),
    "globe_replace": (
        '<circle cx="10" cy="14" r="7"/><path d="M3 14h14M10 7c1.8 2 2.7 4.3 2.7 7s-.9 5-2.7 7'
        'M10 7c-1.8 2-2.7 4.3-2.7 7s.9 5 2.7 7M15 4.5a4 4 0 0 1 6 3.5M21 4v4h-4"/>'
    ),
}

# The icon for each kind of tool, used for a tool with no icon of its own.
_BY_CATEGORY = {
    "input": "file",
    "preparation": "sliders",
    "transform": "shuffle",
    "combine": "circles",
    "text": "cursor",
    "assert": "check",
    "output": "tray",
}
# Each shipped tool's own icon. A test checks every shipped tool is here and no two share one.
_BY_TOOL = {
    "get_api": "globe",
    "list_files": "folder_list",
    "list_to_rows": "list",
    "read_csv": "file_lines",
    "read_excel": "sheet",
    "read_json": "file_braces",
    "read_table": "database",
    "cast_columns": "type",
    "filter": "funnel",
    "limit_rows": "cut_rows",
    "match_one_to_many": "one_to_many",
    "match_one_to_one": "one_to_one",
    "record_id": "hash",
    "remove_duplicates": "copies",
    "rename_columns": "pencil",
    "select_columns": "columns",
    "sort": "sort",
    "assemble_date": "calendar_plus",
    "case_when": "branch",
    "cross_tab": "pivot",
    "date_diff": "calendar_span",
    "expand_date_range": "calendar_days",
    "formula": "function",
    "group_by": "sigma",
    "make_groups": "link",
    "multi_row_formula": "row_above",
    "running_total": "trend",
    "unpivot": "unpivot",
    "json_to_rows": "braces_rows",
    "join": "circles",
    "union": "layers",
    "normalize_text": "letters",
    "regex_extract_groups": "pattern",
    "assert_rows": "check",
    "publish_tables": "send",
    "land_files": "folder_in",
    "package_files": "package",
    "post_api": "globe_out",
    "put_api": "globe_replace",
    "write_pdf": "pdf_page",
    "write_csv": "file_down",
    "write_excel": "workbook",
    "write_table": "database_down",
    "show_message": "speech",
}


def icon_shapes(tool: str, category: str | None) -> str:
    """The shapes of the icon for ``tool``, on a 24-unit square, ready to be placed inside an SVG."""
    return _SHAPES[_BY_TOOL.get(tool) or _BY_CATEGORY.get(category or "", "sliders")]


def icon(tool: str, category: str | None, size: int) -> str:
    """The icon for ``tool`` as an SVG element ``size`` pixels square, for a page rather than a drawing."""
    return (
        f'<svg class="ico" viewBox="0 0 24 24" width="{size}" height="{size}" aria-hidden="true">'
        f"{icon_shapes(tool, category)}</svg>"
    )
