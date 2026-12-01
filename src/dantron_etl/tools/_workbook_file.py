"""write_excel: open the one workbook, and make room for each tab in it.

The refusals that need the workbook open are here: a template tab named without `overwrite`, and a
table name the workbook already uses.
"""

import io
import re
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

from ..authoring import ConfigError
from ._workbook_checks import table_name


@contextmanager
def opened_once(path: str, template: str | None) -> Iterator[Any]:
    """Open the workbook every tab is written into: the template, or a new one. Always closed.

    The file already at `path` is never read. openpyxl is imported here, and named if missing, so
    importing the package does not load it.
    """
    try:
        import openpyxl
    except ImportError as error:
        raise ConfigError(
            "write_excel needs openpyxl, which this environment does not have installed; "
            "install 'openpyxl' to write a workbook"
        ) from error

    if template is not None:
        book = openpyxl.load_workbook(template)
    else:
        book = openpyxl.Workbook()
        # A new workbook arrives with one empty tab nobody asked for.
        book.remove(book.active)

    try:
        yield book
    finally:
        book.close()


# Every part of the saved file carries this time, the earliest a zip file can record.
_FIXED_TIME: Final[tuple[int, int, int, int, int, int]] = (1980, 1, 1, 0, 0, 0)
_CORE_PROPERTIES: Final[str] = "docProps/core.xml"
_MODIFIED: Final[re.Pattern[bytes]] = re.compile(rb"<dcterms:modified\b[^>]*>[^<]*</dcterms:modified>")
_CREATED: Final[re.Pattern[bytes]] = re.compile(rb"<dcterms:created\b[^>]*>[^<]*</dcterms:created>")


def save_stable(book: Any, path: str, *, template: str | None) -> None:
    """Save `book` to `path` so the same rows and settings always give the same bytes.

    openpyxl stamps the save time into the workbook and onto every part of the zip file. Both are
    taken out, so a rerun writes an identical file and a changed file always means changed content.
    The moment the workbook was made is the template's own, or none for a new workbook.

    Why: docs/design/tools.md#write_excel
    """
    created = _created_in(template)
    buffer = io.BytesIO()
    book.save(buffer)
    stable = io.BytesIO()
    with zipfile.ZipFile(buffer) as saved, zipfile.ZipFile(stable, "w", zipfile.ZIP_DEFLATED) as out:
        for item in saved.infolist():
            data = saved.read(item.filename)
            if item.filename == _CORE_PROPERTIES:
                data = _CREATED.sub(lambda _: created, _MODIFIED.sub(b"", data))
            part = zipfile.ZipInfo(item.filename, date_time=_FIXED_TIME)
            part.compress_type = zipfile.ZIP_DEFLATED
            part.external_attr = 0o600 << 16
            out.writestr(part, data)
    Path(path).write_bytes(stable.getvalue())


def _created_in(template: str | None) -> bytes:
    """The template's own record of when it was made, as written in it; nothing for no template."""
    if template is None:
        return b""
    with zipfile.ZipFile(template) as source:
        if _CORE_PROPERTIES not in source.namelist():
            return b""
        found = _CREATED.search(source.read(_CORE_PROPERTIES))
    return found.group(0) if found else b""


def empty_tab(book: Any, sheet: str, *, replace: bool) -> Any:
    """An empty tab named `sheet`, ready to write; or a refusal if it exists and `replace` is false.

    A replaced tab is remade in the same position, so it does not move to the end of the workbook.
    """
    if sheet not in book.sheetnames:
        return book.create_sheet(sheet)

    if not replace:
        raise ConfigError(
            f"write_excel refuses to overwrite the tab {sheet!r}, which is already in the "
            f"template; set overwrite: true to overwrite it deliberately, or write to a tab of "
            f"another name"
        )

    where = book.sheetnames.index(sheet)
    book.remove(book[sheet])
    return book.create_sheet(sheet, where)


def refuse_names_in_use(book: Any, entries: Sequence[Mapping[str, Any]]) -> None:
    """Refuse a table name already used on a tab this step leaves alone, or as a defined name.

    A tab this step writes is remade, so its old table names are free again.
    """
    written = {entry["sheet"] for entry in entries}
    in_use: dict[str, str] = {}
    for worksheet in book.worksheets:
        if worksheet.title in written:
            continue
        for existing in worksheet.tables:
            in_use[existing.lower()] = f"the table {existing!r} on tab {worksheet.title!r}"
    for defined in book.defined_names:
        in_use.setdefault(defined.lower(), f"the workbook's defined name {defined!r}")

    for entry in entries:
        if entry.get("table") is None:
            continue
        name = table_name(entry)
        clash = in_use.get(name.lower())
        if clash is not None:
            raise ConfigError(
                f"write_excel cannot name the table on tab {entry['sheet']!r} {name!r}: the "
                f"workbook already has {clash}, and a spreadsheet compares these names ignoring "
                f"case. Give the table another 'name'."
            )
