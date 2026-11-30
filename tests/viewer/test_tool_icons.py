"""Every shipped tool is drawn with an icon of its own, so two tools of one kind can be told apart.

A tool with no icon of its own, such as one a project registers itself, is drawn with its kind's.
"""

import re

from dantron_etl import REGISTRY
from dantron_etl.viewer.icons import _BY_CATEGORY, _BY_TOOL, icon, icon_shapes


def test_every_shipped_tool_has_an_icon_of_its_own() -> None:
    shipped = {tool.name for tool in REGISTRY.tools()}
    assert shipped - set(_BY_TOOL) == set(), "give each of these an icon in viewer/icons.py"
    assert set(_BY_TOOL) - shipped == set(), "these icons are for tools that no longer ship"


def test_no_two_shipped_tools_are_drawn_alike() -> None:
    drawn: dict[str, list[str]] = {}
    for tool in REGISTRY.tools():
        drawn.setdefault(icon_shapes(tool.name, tool.category), []).append(tool.name)
    shared = [names for names in drawn.values() if len(names) > 1]
    assert shared == []


def test_a_tool_with_no_icon_of_its_own_is_drawn_with_its_kinds() -> None:
    for category, shape in _BY_CATEGORY.items():
        assert icon_shapes("a_tool_a_project_added", category) == icon_shapes("", category)
        assert icon_shapes("a_tool_a_project_added", category) != ""
    assert icon_shapes("a_tool_a_project_added", "input") != icon_shapes("a_tool_a_project_added", "output")


def test_a_tool_of_no_known_kind_still_gets_an_icon() -> None:
    assert icon_shapes("unknown", None) == icon_shapes("unknown", "not a kind")


def test_every_icon_stays_inside_its_square_and_is_drawn_in_outline() -> None:
    """Shapes take the colour they are drawn in, so none may set its own fill or colour."""
    for tool in REGISTRY.tools():
        shapes = icon_shapes(tool.name, tool.category)
        assert re.fullmatch(r"(<(path|circle|rect|ellipse)\b[^<>]*/>)+", shapes), tool.name
        assert "fill=" not in shapes and "stroke=" not in shapes and "style=" not in shapes, tool.name
        # Circles, rectangles and ellipses give their place in absolute numbers; a path's moves are relative.
        placed = [float(n) for n in re.findall(r'\b(?:cx|cy|x|y|r|rx|ry|width|height)="([-\d.]+)"', shapes)]
        assert all(0 <= n <= 24 for n in placed), tool.name


def test_the_page_icon_wraps_the_shapes_at_the_size_asked() -> None:
    drawn = icon("filter", "preparation", 15)
    assert drawn.startswith('<svg class="ico" viewBox="0 0 24 24" width="15" height="15"')
    assert icon_shapes("filter", "preparation") in drawn
