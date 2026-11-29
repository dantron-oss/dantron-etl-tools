"""The small line icon drawn for each kind of tool, on the canvas, beside a step's settings and in the catalog.

Each icon is a few SVG shapes on a 24-unit square, drawn with a 2-unit round stroke and no fill, so it
takes the colour of whatever it is drawn in. The kind of tool decides the icon, so a new tool gets one
without a change here; a few tools that readers look for by shape get their own.
"""

from __future__ import annotations

__all__ = ["icon", "icon_shapes"]

_SHAPES = {
    "file": '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>',
    "database": (
        '<ellipse cx="12" cy="5.5" rx="7" ry="2.5"/><path d="M5 5.5v13c0 1.4 3.1 2.5 7 2.5s7-1.1 7-2.5v-13"/>'
        '<path d="M5 12c0 1.4 3.1 2.5 7 2.5s7-1.1 7-2.5"/>'
    ),
    "funnel": '<path d="M4 5h16l-6 8v5l-4 2v-7z"/>',
    "sliders": (
        '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>'
    ),
    "sigma": '<path d="M17 5H7l6 7-6 7h10"/>',
    "function": '<path d="M9 20c2 0 2-2 3-8s1-8 3-8M8 11h7"/>',
    "shuffle": '<path d="M4 8h13M14 5l3 3-3 3M20 16H7M10 13l-3 3 3 3"/>',
    "circles": '<circle cx="9" cy="12" r="5"/><circle cx="15" cy="12" r="5"/>',
    "cursor": '<path d="M9 4c1.7 0 3 .8 3 2.5v11c0 1.7-1.3 2.5-3 2.5M15 4c-1.7 0-3 .8-3 2.5M15 20c-1.7 0-3-.8-3-2.5M9.5 12h5"/>',
    "check": '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l2.7 2.7L16 9.8"/>',
    "tray": '<path d="M12 15V4M7 9l5-5 5 5"/><path d="M5 15v4a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-4"/>',
}

# The icon for each kind of tool, and the few tools drawn with an icon of their own.
_BY_CATEGORY = {
    "input": "file",
    "preparation": "sliders",
    "transform": "shuffle",
    "combine": "circles",
    "text": "cursor",
    "assert": "check",
    "output": "tray",
}
_BY_TOOL = {
    "read_table": "database",
    "filter": "funnel",
    "group_by": "sigma",
    "running_total": "sigma",
    "cross_tab": "sigma",
    "formula": "function",
    "case_when": "function",
    "multi_row_formula": "function",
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
