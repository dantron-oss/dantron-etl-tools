"""write_excel: open the one workbook, and make room for each tab in it.

The refusals that need the workbook open are here: a template tab named without `overwrite`, and a
table name the workbook already uses.

A template is opened without reading the rows its pivot caches keep, and those rows are written back
exactly as the template holds them.
Why: docs/design/tools.md#a-templates-pivot-rows-are-never-read
"""

import functools
import io
import posixpath
import re
import shutil
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

from ..authoring import ConfigError, DataError
from ._file_access import write_file


@contextmanager
def opened_once(path: str, template: str | None, *, rich_text: bool = False, opened: Any = None) -> Iterator[Any]:
    """Open the workbook every tab is written into: the template, or a new one. Always closed.

    The file already at `path` is never read. openpyxl is imported here, and named if missing, so
    importing the package does not load it. With `rich_text`, text in several fonts in one cell keeps
    its fonts, as a tab filled in place needs. `opened` is the template already opened the same way
    and not yet changed, used instead of reading the file again.
    """
    if opened is not None:
        book = opened
    elif template is not None:
        book = load_template(template, rich_text=rich_text)
    else:
        book = _openpyxl().Workbook()
        # A new workbook arrives with one empty tab nobody asked for.
        book.remove(book.active)

    try:
        yield book
    finally:
        book.close()


def _openpyxl() -> Any:
    """openpyxl, imported only when a workbook is opened; named if it is missing."""
    try:
        import openpyxl
    except ImportError as error:
        raise ConfigError(
            "write_excel needs openpyxl, which this environment does not have installed; "
            "install 'openpyxl' to write a workbook"
        ) from error
    return openpyxl


# ---------------------------------------------------------------------------
# A template's pivot rows: never read, written back byte for byte
# ---------------------------------------------------------------------------

_RECORDS_TYPE: Final[str] = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/pivotCacheRecords"
#: What a pivot cache's rows are replaced with in the copy openpyxl reads: no rows at all.
_NO_RECORDS: Final[bytes] = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    b'<pivotCacheRecords xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="0"/>'
)
_COPY_CHUNK: Final[int] = 1 << 20


def load_template(template: str, **options: Any) -> Any:
    """Open the template with openpyxl, as openpyxl.load_workbook(template, **options) does, but
    without reading the rows its pivot caches keep.

    A pivot cache keeps a copy of every row it last read, and openpyxl turns each one into objects the
    step never uses: in a large template that is most of the time a run takes. So openpyxl reads a copy
    of the template in which each cache holds no rows. Each cache is given its rows back as they are in
    the template, unread, and when the workbook is saved they are written byte for byte, under the name
    the saved cache links to. A template with no pivot rows is opened from its own file.
    """
    openpyxl = _openpyxl()
    copy = _without_pivot_rows(template)
    book = openpyxl.load_workbook(template if copy is None else copy, **options)
    _one_cache_per_id(book)
    if copy is not None:
        _give_back_pivot_rows(book, template, copy.left_out)
    return book


def _one_cache_per_id(book: Any) -> None:
    """Make every pivot table that reads one cache hold that one cache.

    openpyxl reads the caches again for each tab, so two tabs' pivots on one cache hold two equal
    copies. When saving, it writes the first copy and links the second pivot to whichever cache it
    saved first, which is another cache unless that one happens to be first.
    """
    caches: dict[int, Any] = {}
    for worksheet in book.worksheets:
        for pivot in getattr(worksheet, "_pivots", ()):
            pivot.cache = caches.setdefault(pivot.cacheId, pivot.cache)


class _TemplateCopy(io.BytesIO):
    """The template, in memory, with each pivot cache's rows left out. `name` is the template's, for openpyxl's messages."""

    def __init__(self, data: bytes, name: str, left_out: frozenset[str]) -> None:
        super().__init__(data)
        self.name = name
        self.left_out = left_out


def _without_pivot_rows(template: str) -> _TemplateCopy | None:
    """A copy of the template with every pivot cache's rows replaced by none; None when it has no such rows.

    The rows are the parts a cache definition links to as its records. Their links and content types
    stay, so openpyxl reads each cache as it would, with no rows. A file openpyxl would not open as a
    workbook is left to openpyxl, so its refusal is the same as before.
    """
    from openpyxl.reader.excel import SUPPORTED_FORMATS

    if Path(template).suffix.lower() not in SUPPORTED_FORMATS:
        return None
    try:
        source = zipfile.ZipFile(template)
    except (OSError, zipfile.BadZipFile):
        return None
    with source:
        names = set(source.namelist())
        left_out = frozenset(part for part in _pivot_row_parts(source, names) if part in names)
        if not left_out:
            return None
        made = io.BytesIO()
        # Quick to write: openpyxl reads this copy once, and it is never saved.
        with zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as copy:
            for item in source.infolist():
                copy.writestr(item.filename, _NO_RECORDS if item.filename in left_out else source.read(item))
    return _TemplateCopy(made.getvalue(), template, left_out)


def _pivot_row_parts(source: zipfile.ZipFile, names: set[str]) -> list[str]:
    """Every part a pivot cache definition links to as its rows, by its full name in the zip."""
    from xml.etree import ElementTree

    found = []
    for rels in sorted(name for name in names if name.startswith("xl/pivotCache/_rels/") and name.endswith(".rels")):
        folder = posixpath.dirname(posixpath.dirname(rels))
        for relation in ElementTree.fromstring(source.read(rels)):
            if relation.get("Type") != _RECORDS_TYPE or relation.get("TargetMode") == "External":
                continue
            target = relation.get("Target", "")
            found.append(target[1:] if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target)))
    return found


def _give_back_pivot_rows(book: Any, template: str, left_out: frozenset[str]) -> None:
    """Give each pivot cache read from the copy its rows from the template, unread.

    Each cache finds its rows by the link openpyxl itself followed to read them, so the rows go back
    to the cache they came from whatever order the saved file numbers the caches in.
    """
    from openpyxl.pivot.record import RecordList

    kept = _kept_rows_class()
    for worksheet in book.worksheets:
        for pivot in getattr(worksheet, "_pivots", ()):
            cache = pivot.cache
            if cache.records is None or isinstance(cache.records, kept):
                continue
            relation = cache.deps.get(cache.id) if cache.id is not None else next(cache.deps.find(RecordList.rel_type), None)
            part = getattr(relation, "target", None)
            if part in left_out:
                cache.records = kept(template, part, cache)


@functools.cache
def _kept_rows_class() -> type:
    """The rows of one template pivot cache, unread, which openpyxl writes as they are in the template.

    Made on first use, so openpyxl is imported only when a workbook is written."""
    from openpyxl.pivot.record import RecordList

    class KeptPivotRows(RecordList):  # type: ignore[misc]
        def __init__(self, template: str, part: str, cache: Any) -> None:
            super().__init__()
            self.template = template
            self.part = part
            self.cache = cache

        @property
        def path(self) -> str:
            """Named after the cache that holds them, as saved. openpyxl links a cache to its rows before it
            numbers them, so without this every cache but the first would link to the first one's rows."""
            return str(self._path.format(self.cache._id))

        def _write(self, archive: Any, manifest: Any) -> None:
            """Copy the rows from the template, a piece at a time, under the name the saved cache links to."""
            with zipfile.ZipFile(self.template) as source:
                size = source.getinfo(self.part).file_size
                with source.open(self.part) as rows, archive.open(self.path[1:], "w", force_zip64=size > 1 << 30) as target:
                    shutil.copyfileobj(rows, target, _COPY_CHUNK)
            manifest.append(self)

    return KeptPivotRows


def template_tabs(template: str) -> list[str]:
    """The template's tab names, in order, read without loading its cells."""
    import openpyxl

    book = openpyxl.load_workbook(template, read_only=True)
    try:
        return list(book.sheetnames)
    finally:
        book.close()


def kept_tabs(template_names: Sequence[str], keep: Sequence[str] | None, written: set[str]) -> list[str]:
    """The template tabs that stay as they are: not written by the step, and listed in `keep` if it is given."""
    return [name for name in template_names if name not in written and (keep is None or name in keep)]


class SavedError(str):
    """An error a spreadsheet saved as a formula's result, such as #N/A, to be written as an error value."""


#: What 'template_formula_errors' does with a formula whose saved result is an error.
REFUSE, KEEP, BLANK = "refuse", "keep", "blank"
#: The saved result of a formula that gave empty text, such as =IF(A1>0,"",1). It is written as an empty cell.
EMPTY_TEXT: Final[str] = ""
#: The cell types a sheet marks a formula's text result with, in the cell's 't'. With no value, the text is empty.
_TEXT_TYPES: Final[frozenset[str]] = frozenset({"str", "s", "inlineStr"})


def stored_results(formulas: Any, results: Any, tabs: Sequence[str], errors: str = REFUSE) -> dict[str, dict[str, Any]]:
    """Each formula cell on `tabs` of the template, with the result a spreadsheet last saved in it.

    `formulas` is the template opened as it is, before a cell of it changes; `results` is the
    template opened for the values a spreadsheet last saved. Neither is closed here.

    A formula with no saved result (the template was never opened and saved in a spreadsheet) is
    refused, naming the tab and cell: writing it as a value would freeze a blank into the file. A
    formula that saved empty text, such as =IF(A1>0,"",1), does have a result: the sheet marks its
    cell as text, with an empty value. It is given as EMPTY_TEXT. A result that is an error, such as
    #N/A, is refused too, unless `errors` is 'keep', which gives it as a SavedError, or 'blank',
    which gives None.
    """
    found: dict[str, dict[str, Any]] = {}
    for tab in tabs:
        for row in formulas[tab].iter_rows():
            for cell in row:
                if cell.data_type != "f":
                    continue
                saved = results[tab][cell.coordinate]
                if saved.data_type in _TEXT_TYPES and saved.value in (None, ""):
                    # Read from the cell's 't' in the sheet: text, saved empty. Not a formula never worked out.
                    found.setdefault(tab, {})[cell.coordinate] = EMPTY_TEXT
                    continue
                if saved.value is not None and saved.data_type == "e" and errors != REFUSE:
                    found.setdefault(tab, {})[cell.coordinate] = SavedError(saved.value) if errors == KEEP else None
                    continue
                if saved.value is None or saved.data_type == "e":
                    what = "no saved result" if saved.value is None else f"the error {saved.value}"
                    raise DataError(
                        f"write_excel was given 'template_values_only', but cell {cell.coordinate} on template tab "
                        f"{tab!r} holds a formula with {what}; open the template in a spreadsheet, check that cell, "
                        f"and save it, so each formula keeps its result"
                        + ("" if saved.value is None else "; or set 'template_formula_errors' to keep or blank it"),
                        offending=None,
                        total=0,
                    )
                found.setdefault(tab, {})[cell.coordinate] = saved.value
    return found


# Every part of the saved file carries this time, the earliest a zip file can record.
_FIXED_TIME: Final[tuple[int, int, int, int, int, int]] = (1980, 1, 1, 0, 0, 0)
_CORE_PROPERTIES: Final[str] = "docProps/core.xml"
_MODIFIED: Final[re.Pattern[bytes]] = re.compile(rb"<dcterms:modified\b[^>]*>[^<]*</dcterms:modified>")
_CREATED: Final[re.Pattern[bytes]] = re.compile(rb"(<dcterms:created\b[^>]*>)([^<]*)(</dcterms:created>)")


def save_stable(
    book: Any, path: str, *, template: str | None, saved_values: Mapping[str, Mapping[str, Any]] | None = None, access: Mapping[str, Any] | None = None
) -> None:
    """Save `book` to `path` so the same rows and settings always give the same bytes.

    openpyxl stamps the save time into the workbook and onto every part of the zip file. Both are
    taken out, so a rerun writes an identical file and a changed file always means changed content.
    The moment the workbook was made is the template's own, or none for a new workbook.
    `saved_values` gives, by tab and cell, the figure a formula cell is saved with, so a program that
    reads the file before a spreadsheet recalculates it sees the figure, not a blank.

    Why: docs/design/tools.md#write_excel
    """
    created = _created_in(template)
    buffer = io.BytesIO()
    book.save(buffer)
    stable = io.BytesIO()
    with zipfile.ZipFile(buffer) as saved, zipfile.ZipFile(stable, "w", zipfile.ZIP_DEFLATED) as out:
        parts = sheet_parts(saved) if saved_values else {}
        for item in saved.infolist():
            data = saved.read(item.filename)
            for sheet, values in (saved_values or {}).items():
                if item.filename == parts.get(sheet):
                    data = _with_saved_values(data, values)
            if item.filename == _CORE_PROPERTIES:
                data = _CREATED.sub(lambda found: b"" if created is None else found.group(1) + created + found.group(3), _MODIFIED.sub(b"", data))
            part = zipfile.ZipInfo(item.filename, date_time=_FIXED_TIME)
            part.compress_type = zipfile.ZIP_DEFLATED
            part.external_attr = 0o600 << 16
            out.writestr(part, data)
    write_file(path, stable.getvalue(), access or {}, "write_excel")


def sheet_parts(saved: zipfile.ZipFile) -> dict[str, str]:
    """Each tab's name, and the part of the zip file that holds it."""
    from xml.etree import ElementTree

    main = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    relation = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    targets = {
        node.get("Id"): node.get("Target", "").lstrip("/")
        for node in ElementTree.fromstring(saved.read("xl/_rels/workbook.xml.rels"))
    }
    parts = {}
    for node in ElementTree.fromstring(saved.read("xl/workbook.xml")).iter(f"{main}sheet"):
        target = targets.get(node.get(relation), "")
        parts[node.get("name", "")] = target if target.startswith("xl/") else f"xl/{target}"
    return parts


def _with_saved_values(data: bytes, values: Mapping[str, Any]) -> bytes:
    """A sheet's XML with each listed formula cell's empty saved value filled in: a figure as a
    number, text marked as the text a formula gave.

    openpyxl writes an empty value as <v/> or <v></v>, depending on whether lxml is installed. A
    listed cell left unfilled stops the save, so a figure is never quietly missing from the file."""
    from xml.sax.saxutils import escape

    placed: set[str] = set()

    def filled(found: re.Match[bytes]) -> bytes:
        reference = found.group(1).decode()
        if reference not in values:
            return found.group(0)
        placed.add(reference)
        value = values[reference]
        cell = found.group(0)[: -len(found.group(3))]
        if isinstance(value, str):
            return cell.replace(b"<c ", b'<c t="str" ', 1) + b"<v>" + escape(value).encode() + b"</v>"
        return cell + b"<v>" + repr(float(value)).encode() + b"</v>"

    data = _FORMULA_CELL.sub(filled, data)
    missing = sorted(set(values) - placed)
    if missing:
        raise RuntimeError(f"write_excel could not save the figure of the formula cells {missing[:5]}; the file was not written")
    return data


_FORMULA_CELL: Final[re.Pattern[bytes]] = re.compile(rb'<c r="([A-Z]+[0-9]+)"([^>]*)><f>[^<]*</f>(<v\s*/>|<v>\s*</v>)')


def _created_in(template: str | None) -> bytes | None:
    """When the template says it was made, as written in it; None for no template or no date.

    Only the date is taken, not the template's element: openpyxl declares the element's prefixes
    in different places with and without lxml, so a copied element can leave the file unreadable."""
    if template is None:
        return None
    with zipfile.ZipFile(template) as source:
        if _CORE_PROPERTIES not in source.namelist():
            return None
        found = _CREATED.search(source.read(_CORE_PROPERTIES))
    return found.group(2) if found else None


def empty_tab(book: Any, sheet: str, *, replace: bool) -> Any:
    """An empty tab named `sheet`, ready to write; or a refusal if it exists and `replace` is false.

    A replaced tab is remade in the same position, so it does not move to the end of the workbook.
    """
    if sheet not in book.sheetnames:
        return book.create_sheet(sheet)

    refuse_replacing(book, sheet, replace=replace)
    where = book.sheetnames.index(sheet)
    book.remove(book[sheet])
    return book.create_sheet(sheet, where)


def refuse_replacing(book: Any, sheet: str, *, replace: bool) -> None:
    """Refuse to replace the tab `sheet` of the template when `replace` is false. The workbook is not changed."""
    if sheet in book.sheetnames and not replace:
        raise ConfigError(
            f"write_excel refuses to overwrite the tab {sheet!r}, which is already in the "
            f"template; set overwrite: true to overwrite it deliberately, or write to a tab of "
            f"another name"
        )


def refuse_names_in_use(book: Any, tabs: Sequence[tuple[str, str | None]], filled: frozenset[str] = frozenset()) -> None:
    """Refuse a table name already used on a tab this step leaves alone, or as a defined name.

    `tabs` holds each tab this step writes and its table's name, or None. A tab this step writes is
    remade, so its old table names are free again; a tab in `filled` is filled in place, so its
    tables stay, and their names stay in use.
    """
    written = {sheet for sheet, _ in tabs} - filled
    in_use: dict[str, str] = {}
    for worksheet in book.worksheets:
        if worksheet.title in written:
            continue
        for existing in worksheet.tables:
            in_use[existing.lower()] = f"the table {existing!r} on tab {worksheet.title!r}"
    for defined in book.defined_names:
        in_use.setdefault(defined.lower(), f"the workbook's defined name {defined!r}")

    for sheet, name in tabs:
        if name is None:
            continue
        clash = in_use.get(name.lower())
        if clash is not None:
            raise ConfigError(
                f"write_excel cannot name the table on tab {sheet!r} {name!r}: the "
                f"workbook already has {clash}, and a spreadsheet compares these names ignoring "
                f"case. Give the table another 'name'."
            )
