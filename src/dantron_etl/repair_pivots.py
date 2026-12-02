"""Find and repair workbooks whose pivot caches link to another cache's rows.

A pivot cache keeps the rows it last read in a part of its own. openpyxl's save, in a workbook of
several caches, links every cache to the first cache's rows, while each cache's own rows are still
in the file. Excel then shows a repair prompt, or a pivot built on another cache's rows until it is
refreshed. This module finds those files and, on request, points each cache back at its own rows.

It never guesses. A cache's own rows are the part numbered like it, when that part holds as many
rows as the cache says and each row has one value per field. Failing that, the one part that fits
in the same way. When nothing fits, or two parts could, the file is refused and left as it was.
A part of rows with a byte-for-byte copy elsewhere in the file says nothing about which cache it
belongs to: only the lowest-numbered copy may be matched, and only to the cache numbered like it.

A repair changes only the links (and a content type, when one is missing). Every other part of the
file is copied unchanged, in the same order, and the result is checked before it replaces anything.

Asked to (`rebuild_on_open=True`), a cache whose own rows are no longer in the file at all is set to
be rebuilt from its tab when the file is opened: it keeps no rows, and its link to rows is removed.
That is done only when every such cache reads a tab of the same workbook, and never in a file where
a cache's rows could be in two places.

Why: docs/design/tools.md#repairing-pivot-caches-saved-by-openpyxl
"""

import hashlib
import os
import posixpath
import re
import shutil
import tempfile
import zipfile
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from xml.etree import ElementTree

__all__ = ["CacheLink", "Diagnosis", "PivotRepairError", "diagnose", "repair", "workbooks"]

_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_OFFICE_DOCUMENT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
_DEFINITION_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/pivotCacheDefinition"
_RECORDS_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/pivotCacheRecords"
_RECORDS_CONTENT = "application/vnd.openxmlformats-officedocument.spreadsheetml.pivotCacheRecords+xml"
_RELATIONSHIPS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_RELATION_ID = f"{{{_RELATIONSHIPS}}}id"
_SUFFIXES = (".xlsx", ".xlsm")
_ZIP64_FROM = (1 << 31) - 1
_COPY_CHUNK = 1 << 20


class PivotRepairError(Exception):
    """A file that cannot be read as a workbook."""


@dataclass(frozen=True)
class CacheLink:
    """One pivot cache: the part it links to as its rows, and the part that is its own.

    `own` is None when the cache keeps no rows (saveData="0", or no link to rows), or when its own
    rows could not be told apart; `linked_by` counts the caches that link to `linked`.
    `rebuild_from` names the range a cache whose own rows are gone is set to rebuild from.
    """

    definition: str
    linked: str | None
    own: str | None
    linked_by: int = 1
    keeps_rows: bool = True
    rebuild_from: str | None = None

    @property
    def wrong(self) -> bool:
        """Whether this cache's link must change: it points at rows that are not its own."""
        return self.keeps_rows and self.own is not None and self.linked != self.own

    def describe(self) -> str:
        if not self.keeps_rows:
            return f"{self.definition} keeps no rows in the file; fine as it is"
        shared = f" ({self.linked_by} caches link to it)" if self.linked_by > 1 else ""
        linked = self.linked if self.linked is not None else "nothing"
        if self.rebuild_from is not None:
            return (
                f"{self.definition} links to {linked}{shared}; its own rows are no longer in the file, "
                f"so it is set to rebuild from {self.rebuild_from} when the file is opened"
            )
        if self.own is None:
            return f"{self.definition} links to {linked}{shared}; its own rows could not be found"
        if self.linked == self.own:
            return f"{self.definition} links to {linked}, its own{shared}"
        return f"{self.definition} links to {linked}{shared}; its own is {self.own}"

    def done(self) -> str | None:
        """What a repair does to this cache, in a few words; None when it is left as it is."""
        if self.rebuild_from is not None:
            return f"{self.definition}: set to rebuild from {self.rebuild_from} when the file is opened"
        if self.wrong:
            return f"{self.definition}: relinked to {self.own}"
        return None


@dataclass(frozen=True)
class Diagnosis:
    """What a workbook's pivot caches link to, and what a repair would change.

    `refusal` says why the file cannot be repaired without guessing; None when it can, or when it
    needs nothing. `edits` maps each part a repair rewrites to its new bytes, or to None for a part
    the repaired copy leaves out. `needs_rebuild_on_open` is True for a file refused only because
    its parts of rows are copies of one another, which `rebuild_on_open=True` would mend.
    """

    path: Path
    caches: tuple[CacheLink, ...]
    refusal: str | None
    edits: dict[str, bytes | None]
    needs_rebuild_on_open: bool = False

    @property
    def affected(self) -> bool:
        """Whether a cache links to rows not its own, two caches share one part of rows, or a cache's rows are gone."""
        return self.refusal is not None or self.rebuilds or any(cache.wrong or cache.linked_by > 1 for cache in self.caches if cache.keeps_rows)

    @property
    def rebuilds(self) -> bool:
        """Whether a repair sets a cache to rebuild from its tab when the file is opened."""
        return any(cache.rebuild_from is not None for cache in self.caches)


# ---------------------------------------------------------------------------
# Finding the files
# ---------------------------------------------------------------------------


def workbooks(paths: Iterable[str | Path]) -> list[tuple[Path, Path]]:
    """Each workbook to look at, with the name its repaired copy is given, in order.

    A file named is given its own name. Every .xlsx and .xlsm file under a folder named is given its
    name below that folder, so two files of one name in two folders stay apart. A file Excel keeps
    open as a lock (its name starts with "~$") is not a workbook and is left out.
    """
    found: list[tuple[Path, Path]] = []
    for name in paths:
        path = Path(name)
        if path.is_dir():
            inside = sorted(
                item
                for item in path.rglob("*")
                if item.suffix.lower() in _SUFFIXES and item.is_file() and not item.name.startswith("~$")
            )
            found.extend((item, item.relative_to(path)) for item in inside)
        else:
            found.append((path, Path(path.name)))
    return found


# ---------------------------------------------------------------------------
# Reading what each cache links to
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Definition:
    part: str
    rels: str
    keeps_rows: bool
    record_count: int | None
    fields: int
    relation_id: str | None
    linked: str | None
    refresh_on_load: bool = False
    names_rows: bool = False  # the definition's own r:id attribute, naming its link to rows
    source_type: str | None = None
    source_connection: str | None = None
    worksheet_source: tuple[tuple[str, str], ...] | None = None


def diagnose(path: str | Path, *, rebuild_on_open: bool = False) -> Diagnosis:
    """Read the workbook at `path` and say what each pivot cache links to and what is its own.

    With `rebuild_on_open`, a cache whose own rows are no longer in the file is set to rebuild from
    its tab when the file is opened, instead of the file being refused. Reads the file only. Raises
    PivotRepairError when it is not a workbook that can be read.
    """
    path = Path(path)
    if path.suffix.lower() not in _SUFFIXES:
        raise PivotRepairError(f"{path}: not a .xlsx or .xlsm file")
    return _read(path, rebuild_on_open)


def _read(path: Path, rebuild_on_open: bool = False) -> Diagnosis:
    try:
        with zipfile.ZipFile(path) as book:
            return _diagnose(path, book, rebuild_on_open)
    except FileNotFoundError as error:
        raise PivotRepairError(f"{path}: no such file") from error
    except (OSError, zipfile.BadZipFile, EOFError) as error:
        raise PivotRepairError(f"{path}: cannot be read as a workbook ({error})") from error
    except ElementTree.ParseError as error:
        raise PivotRepairError(f"{path}: a part of it is not readable XML ({error})") from error


def _diagnose(path: Path, book: zipfile.ZipFile, rebuild_on_open: bool = False) -> Diagnosis:
    names = set(book.namelist())
    definitions = [_read_definition(book, names, part) for part in _definition_parts(book, names, path)]
    holding = [definition for definition in definitions if definition.keeps_rows and definition.linked is not None]
    linked_by = Counter(definition.linked for definition in holding)
    shapes = _Shapes(book, names, (definition.linked for definition in holding))

    own: dict[str, str] = {}
    refusals: list[_Refused] = []
    for definition in holding:
        found = _own_rows(definition, linked_by[definition.linked] > 1, shapes)
        if isinstance(found, _Refused):
            refusals.append(found)
        else:
            own[definition.part] = found

    claimed = Counter(own.values())
    for part, count in sorted(claimed.items()):
        if count > 1:
            sharing = ", ".join(definition for definition, rows in own.items() if rows == part)
            refusals.append(_Refused(f"{sharing} would all use {part}; each cache needs rows of its own"))

    # Only when every refusal is a cache with no rows left; any other refusal still refuses the file.
    # Why: docs/design/tools.md#rebuilding-a-cache-whose-rows-are-gone
    rebuild: dict[str, str] = {}
    mendable = False
    only_orphans = bool(refusals) and all(refusal.orphan is not None for refusal in refusals)
    if only_orphans and (rebuild_on_open or any(refusal.copied for refusal in refusals)):
        workbook = _Workbook.read(book, _workbook_part(book, names, path))
        unsourced: list[_Refused] = []
        for refusal in refusals:
            assert refusal.orphan is not None
            source = _rebuild_source(refusal.orphan, workbook)
            if isinstance(source, _Refused):
                unsourced.append(source)
            else:
                rebuild[refusal.orphan.part] = source
        if rebuild_on_open:
            refusals = unsourced
        elif not unsourced:
            # Without the flag a file of copies is refused, saying the flag would mend it.
            mendable = True
            caches_named = " and ".join(rebuild)
            refusals = [*refusals, _Refused(f"--rebuild-on-open can rebuild {caches_named} from {'its tab' if len(rebuild) == 1 else 'their tabs'}")]
            rebuild = {}

    caches = tuple(
        CacheLink(
            definition=definition.part,
            linked=definition.linked,
            own=own.get(definition.part),
            linked_by=linked_by[definition.linked] if definition.linked is not None else 0,
            keeps_rows=definition.keeps_rows and definition.linked is not None,
            rebuild_from=None if refusals else rebuild.get(definition.part),
        )
        for definition in definitions
    )
    if refusals:
        return Diagnosis(path, caches, "; ".join(refusal.reason for refusal in refusals), {}, mendable)
    by_part = {definition.part: definition for definition in definitions}
    try:
        edits = _edits(
            book,
            names,
            [(by_part[cache.definition], cache.own) for cache in caches if cache.wrong],
            [by_part[cache.definition] for cache in caches if cache.rebuild_from is not None],
        )
    except PivotRepairError as error:
        return Diagnosis(path, tuple(replace(cache, rebuild_from=None) for cache in caches), str(error), {})
    return Diagnosis(path, caches, None, edits)


def _workbook_part(book: zipfile.ZipFile, names: set[str], path: Path) -> str:
    """The workbook part the package's own links name, by its full name in the zip."""
    workbook = None
    if "_rels/.rels" in names:
        for relation in _relations(book.read("_rels/.rels")):
            if relation.get("Type") == _OFFICE_DOCUMENT:
                workbook = _resolve("", relation.get("Target", ""))
    if workbook is None or workbook not in names:
        raise PivotRepairError(f"{path}: it holds no workbook part")
    return workbook


def _definition_parts(book: zipfile.ZipFile, names: set[str], path: Path) -> list[str]:
    """Every pivot cache definition the workbook part links to, by its full name, in number order."""
    workbook = _workbook_part(book, names, path)
    rels = _rels_of(workbook)
    if rels not in names:
        return []
    folder = posixpath.dirname(workbook)
    found = {
        _resolve(folder, relation.get("Target", ""))
        for relation in _relations(book.read(rels))
        if relation.get("Type") == _DEFINITION_TYPE and relation.get("TargetMode") != "External"
    }
    return sorted((part for part in found if part in names), key=_number_order)


def _read_definition(book: zipfile.ZipFile, names: set[str], part: str) -> _Definition:
    root = ElementTree.fromstring(book.read(part))
    count = root.get("recordCount")
    fields = root.find(f"{_MAIN}cacheFields")
    # A field the spreadsheet derives (databaseField="0": a date grouping or a calculated field) has
    # no value in a row of the cache; only the other fields do.
    held = 0 if fields is None else sum(1 for field in fields.findall(f"{_MAIN}cacheField") if field.get("databaseField", "1") not in ("0", "false"))
    rels = _rels_of(part)
    relation_id = linked = None
    if rels in names:
        for relation in _relations(book.read(rels)):
            if relation.get("Type") == _RECORDS_TYPE and relation.get("TargetMode") != "External":
                relation_id = relation.get("Id")
                linked = _resolve(posixpath.dirname(part), relation.get("Target", ""))
                break
    source = root.find(f"{_MAIN}cacheSource")
    worksheet = source.find(f"{_MAIN}worksheetSource") if source is not None else None
    return _Definition(
        part=part,
        rels=rels,
        keeps_rows=root.get("saveData", "1") not in ("0", "false"),
        record_count=int(count) if count is not None and count.isdigit() else None,
        fields=held,
        relation_id=relation_id,
        linked=linked,
        refresh_on_load=root.get("refreshOnLoad", "0") in ("1", "true"),
        names_rows=_RELATION_ID in root.attrib,
        source_type=source.get("type") if source is not None else None,
        source_connection=source.get("connectionId") if source is not None else None,
        worksheet_source=None if worksheet is None else tuple(sorted(("r:id" if key == _RELATION_ID else key, value) for key, value in worksheet.attrib.items())),
    )


class _Shapes:
    """How many rows each part of rows holds, and how many values each row has. Read once, on demand."""

    def __init__(self, book: zipfile.ZipFile, names: set[str], linked: Iterable[str | None] = ()) -> None:
        self.book = book
        self.names = names
        self.read: dict[str, tuple[int, frozenset[int]]] = {}
        self.parts = sorted((name for name in names if _is_records_part(name)), key=_number_order)
        self.copies = _copies(book, {*self.parts, *(part for part in linked if part in names)})

    def matches(self, part: str | None, definition: _Definition) -> bool:
        """Whether `part` fits the cache and can be told to be its own.

        A part with a byte-for-byte copy elsewhere in the file says nothing about which cache it
        belongs to. Only the lowest-numbered of the copies may be matched, and only to the cache
        numbered like it.
        """
        if part is not None and part in self.copies and not (part == self.copies[part] == _numbered_rows(definition.part)):
            return False
        return self.fits(part, definition)

    def copies_of(self, part: str) -> list[str]:
        """Every part with the same bytes as `part`, itself included, in number order."""
        return sorted((other for other, first in self.copies.items() if first == self.copies[part]), key=_copy_order)

    def of(self, part: str) -> tuple[int, frozenset[int]] | None:
        if part not in self.names:
            return None
        if part not in self.read:
            self.read[part] = _count_rows(self.book, part)
        return self.read[part]

    def fits(self, part: str | None, definition: _Definition) -> bool:
        """Whether `part` holds as many rows as the cache says, each with one value per field it holds."""
        if part is None or definition.record_count is None:
            return False
        shape = self.of(part)
        if shape is None:
            return False
        rows, widths = shape
        return rows == definition.record_count and widths <= {definition.fields}

    def described(self, part: str | None) -> str:
        shape = self.of(part) if part is not None else None
        if shape is None:
            return f"{part} is not in the file"
        rows, widths = shape
        if not widths:
            return f"{part} holds {rows} rows"
        return f"{part} holds {rows} rows of {_widths(widths)} values"


@dataclass(frozen=True)
class _Refused:
    reason: str
    orphan: _Definition | None = None  # the cache, when no part of rows fits it at all
    copied: bool = False  # parts fit it, but each is a copy of another part, so none is known to be its own


def _own_rows(definition: _Definition, shared: bool, shapes: _Shapes) -> "str | _Refused":
    """The part that holds this cache's own rows, or why it cannot be told without guessing."""
    linked = definition.linked
    numbered = _numbered_rows(definition.part)
    numbered = numbered if numbered in shapes.names else None
    if definition.record_count is None:
        return _Refused(f"{definition.part} does not say how many rows it holds, so its rows cannot be checked")
    wanted = f"{definition.record_count} rows of {definition.fields} values"
    if not shared and shapes.matches(linked, definition):
        assert linked is not None
        if numbered is not None and numbered != linked and shapes.matches(numbered, definition):
            return _Refused(
                f"{definition.part} links to {linked}, but {numbered} also holds {wanted}; cannot tell which is its own"
            )
        return linked
    if numbered is not None and shapes.matches(numbered, definition):
        return numbered
    fitting = [part for part in shapes.parts if shapes.matches(part, definition)]
    if len(fitting) == 1:
        return fitting[0]
    if fitting:
        return _Refused(f"{definition.part} needs {wanted}, and {' and '.join(fitting)} each hold that; cannot tell which is its own")
    # Why: docs/design/tools.md#parts-of-rows-that-are-copies-of-one-another
    candidates = [part for part in dict.fromkeys([linked, numbered, *shapes.parts]) if part is not None]
    copied = [part for part in candidates if part in shapes.copies and shapes.fits(part, definition)]
    if copied:
        groups = list(dict.fromkeys(" and ".join(shapes.copies_of(part)) for part in copied))
        return _Refused(
            f"{definition.part} needs {wanted}, and the parts that hold that are byte-for-byte copies of one another "
            f"({'; '.join(groups)}), so none of them can be told to be its own",
            definition,
            copied=True,
        )
    looked = "; ".join(shapes.described(part) for part in candidates)
    return _Refused(f"{definition.part} needs {wanted}, and no part of rows holds that ({looked or 'the file has none'})", definition)


def _copies(book: zipfile.ZipFile, parts: Iterable[str]) -> dict[str, str]:
    """Each of `parts` that has a byte-for-byte copy among them, with the lowest-numbered of its copies.

    The zip's checksum and size pick out the parts that could be copies; only those are read, a
    piece at a time.
    """
    entries = {item.filename: item for item in book.infolist()}
    alike: dict[tuple[int, int], list[str]] = {}
    for part in sorted(parts, key=_copy_order):
        alike.setdefault((entries[part].CRC, entries[part].file_size), []).append(part)
    copies: dict[str, str] = {}
    for same in alike.values():
        if len(same) < 2:
            continue
        by_content: dict[bytes, list[str]] = {}
        for part in same:
            digest = hashlib.sha256()
            with book.open(part) as stream:
                for piece in iter(lambda: stream.read(_COPY_CHUNK), b""):
                    digest.update(piece)
            by_content.setdefault(digest.digest(), []).append(part)
        for group in by_content.values():
            if len(group) > 1:
                copies.update(dict.fromkeys(group, group[0]))
    return copies


def _count_rows(book: zipfile.ZipFile, part: str) -> tuple[int, frozenset[int]]:
    """The number of rows in a part of pivot rows, and every count of values a row has. Read a piece at a time."""
    rows = 0
    widths: set[int] = set()
    depth = 0
    root = None
    with book.open(part) as stream:
        for event, element in ElementTree.iterparse(stream, events=("start", "end")):
            if event == "start":
                depth += 1
                if root is None:
                    root = element
                continue
            depth -= 1
            if depth == 1 and element.tag == f"{_MAIN}r":
                rows += 1
                widths.add(sum(1 for value in element if value.tag != f"{_MAIN}extLst"))
                assert root is not None
                root.clear()  # keep memory flat on a part of a million rows
    return rows, frozenset(widths)


def _widths(widths: frozenset[int]) -> str:
    return " or ".join(str(width) for width in sorted(widths))


# ---------------------------------------------------------------------------
# Where a cache whose rows are gone is rebuilt from
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Workbook:
    """The tabs and the defined names of a workbook: what a rebuilt cache may read."""

    sheets: frozenset[str]
    names: tuple[tuple[str, str], ...]

    @classmethod
    def read(cls, book: zipfile.ZipFile, part: str) -> "_Workbook":
        root = ElementTree.fromstring(book.read(part))
        sheets = root.find(f"{_MAIN}sheets")
        defined = root.find(f"{_MAIN}definedNames")
        return cls(
            frozenset(sheet.get("name", "") for sheet in (sheets if sheets is not None else ()) if sheet.tag == f"{_MAIN}sheet"),
            tuple((name.get("name", ""), name.text or "") for name in (defined if defined is not None else ()) if name.tag == f"{_MAIN}definedName"),
        )


def _rebuild_source(definition: _Definition, workbook: _Workbook) -> "str | _Refused":
    """The range a cache is rebuilt from, as a spreadsheet writes it, or why it cannot be rebuilt from this file."""
    gone = f"{definition.part} has no rows left in the file"
    if definition.source_type is None:
        return _Refused(f"{gone}, and it does not say where its rows come from")
    if definition.source_type != "worksheet":
        connection = f", connection {definition.source_connection}" if definition.source_connection else ""
        return _Refused(f'{gone}, and it reads from outside the workbook (cacheSource type="{definition.source_type}"{connection}), so it cannot be rebuilt from the file')
    source = dict(definition.worksheet_source or ())
    sheet, ref, name = source.get("sheet"), source.get("ref"), source.get("name")
    if "r:id" in source:
        place = f"the name '{name}'" if name is not None else f"'{sheet}'!{ref}"
        return _Refused(f"{gone}, and it reads {place} in another workbook (link {source['r:id']}), so it cannot be rebuilt from the file")
    if name is not None:
        values = [value for defined, value in workbook.names if defined == name]
        if not values:
            return _Refused(f"{gone}, and it reads the name '{name}', which is not defined in the workbook")
        for value in values:
            if re.search(r"\[\d+\]|#REF!", value):
                return _Refused(f"{gone}, and it reads the name '{name}', which refers to {value}, not to a range of this workbook")
        return f"the name '{name}'"
    if sheet is None or ref is None:
        return _Refused(f"{gone}, and it does not say which tab and range it reads")
    if sheet not in workbook.sheets:
        return _Refused(f"{gone}, and it reads the tab '{sheet}', which is not in the workbook")
    return "'" + sheet.replace("'", "''") + f"'!{ref}"


# ---------------------------------------------------------------------------
# What a repair changes: one link per cache, and a content type if one is missing.
# A cache rebuilt on open: its opening tag, its link to rows, and the part of rows it alone read.
# ---------------------------------------------------------------------------


def _edits(
    book: zipfile.ZipFile, names: set[str], wrong: Sequence[tuple[_Definition, str | None]], rebuilt: Sequence[_Definition] = ()
) -> dict[str, bytes | None]:
    edits: dict[str, bytes | None] = {}
    for definition, own in wrong:
        assert own is not None and definition.relation_id is not None
        edits[definition.rels] = _relinked(book.read(definition.rels), definition, own)
    for definition in rebuilt:
        edits[definition.part] = _without_rows(book.read(definition.part), definition)
        edits[definition.rels] = _unlinked(book.read(definition.rels), definition)
    # A part of rows only a rebuilt cache read is left out. One with links of its own is kept as it is.
    reached = _reached(book, names, edits) if rebuilt else set()
    dropped = sorted(
        {
            definition.linked
            for definition in rebuilt
            if definition.linked is not None
            and definition.linked in names
            and definition.linked not in reached
            and _rels_of(definition.linked) not in names
        },
        key=_number_order,
    )
    edits.update(dict.fromkeys(dropped))
    if edits:
        types = book.read("[Content_Types].xml") if "[Content_Types].xml" in names else None
        if types is None:
            raise PivotRepairError("the file has no [Content_Types].xml")
        added = _with_content_types(types, sorted({own for _, own in wrong if own is not None}))
        added = _without_content_types(added, dropped)
        if added != types:
            edits["[Content_Types].xml"] = added
    return edits


def _reached(book: zipfile.ZipFile, names: set[str], edits: dict[str, bytes | None]) -> set[str]:
    """Every part some link in the file reaches, once `edits` are made."""
    reached: set[str] = set()
    for name in names:
        if posixpath.basename(posixpath.dirname(name)) != "_rels" or not name.endswith(".rels"):
            continue
        rels = edits[name] if name in edits else book.read(name)
        if rels is None:
            continue
        folder = posixpath.dirname(posixpath.dirname(name))
        reached.update(_resolve(folder, relation.get("Target", "")) for relation in _relations(rels) if relation.get("TargetMode") != "External")
    return reached


def _without_rows(xml: bytes, definition: _Definition) -> bytes:
    """The definition set to keep no rows and to rebuild when the file is opened. Only its opening tag changes.

    saveData="0" and refreshOnLoad="1" are set, and r:id, its link to rows, is taken out. recordCount
    stays: a spreadsheet ignores it when no rows are kept, and writes it there itself.
    """
    match = re.search(rb"<(?:[\w.-]+:)?pivotCacheDefinition\b[^>]*>", xml)
    if match is None:
        raise PivotRepairError(f"{definition.part}: its opening tag could not be found")
    tag = match.group(0)
    for prefix in re.findall(rb"\sxmlns:([\w.-]+)\s*=\s*[\"']" + re.escape(_RELATIONSHIPS.encode()) + rb"[\"']", tag):
        tag = re.sub(rb"\s" + re.escape(prefix) + rb":id\s*=\s*([\"'])[^\"']*\1", b"", tag)
    tag = _with_attribute(_with_attribute(tag, b"saveData", b"0"), b"refreshOnLoad", b"1")
    result = xml[: match.start()] + tag + xml[match.end() :]
    before, after = ElementTree.fromstring(xml), ElementTree.fromstring(result)
    touched = {"saveData", "refreshOnLoad", _RELATION_ID}
    if (after.get("saveData"), after.get("refreshOnLoad"), _RELATION_ID in after.attrib) != ("0", "1", False) or {
        key: value for key, value in before.attrib.items() if key not in touched
    } != {key: value for key, value in after.attrib.items() if key not in touched}:
        raise PivotRepairError(f"{definition.part}: could not be set to rebuild when the file is opened")
    return result


def _with_attribute(tag: bytes, name: bytes, value: bytes) -> bytes:
    """`tag` with attribute `name` set to `value`: changed where it is, or added at the end."""
    pattern = rb"(\s" + name + rb"\s*=\s*)([\"'])[^\"']*\2"
    if re.search(pattern, tag):
        return re.sub(pattern, lambda found: found.group(1) + found.group(2) + value + found.group(2), tag, count=1)
    end = len(tag) - (2 if tag.endswith(b"/>") else 1)
    return tag[:end] + b" " + name + b'="' + value + b'"' + tag[end:]


def _unlinked(rels: bytes, definition: _Definition) -> bytes | None:
    """The definition's links without its link to rows, character for character otherwise. None when no link is left."""
    assert definition.relation_id is not None
    for match in re.finditer(rb"<(?:[\w.-]+:)?Relationship\b[^>]*>", rels):
        tag = match.group(0)
        if _attribute(tag, b"Id") != definition.relation_id.encode() or _attribute(tag, b"Type") != _RECORDS_TYPE.encode():
            continue
        end = _element_end(rels, tag, match.end(), b"Relationship")
        if end is None:
            break
        result = rels[: match.start()] + rels[end:]
        left = _relations(result)
        kept = [relation.attrib for relation in _relations(rels) if relation.get("Id") != definition.relation_id]
        if [relation.attrib for relation in left] != kept or any(relation.get("Type") == _RECORDS_TYPE for relation in left):
            break
        return result if left else None
    raise PivotRepairError(f"{definition.rels}: its link to the cache's rows could not be removed")


def _without_content_types(types: bytes, parts: Sequence[str]) -> bytes:
    """`types` without the Override of each part of rows in `parts`, character for character otherwise."""
    result = types
    for part in parts:
        for match in re.finditer(rb"<(?:[\w.-]+:)?Override\b[^>]*>", result):
            tag = match.group(0)
            if (_attribute(tag, b"PartName") or b"").decode().lstrip("/").lower() != part.lower():
                continue
            if _attribute(tag, b"ContentType") != _RECORDS_CONTENT.encode():
                raise PivotRepairError(f"[Content_Types].xml says {part} is not a part of pivot rows")
            end = _element_end(result, tag, match.end(), b"Override")
            if end is None:
                raise PivotRepairError(f"[Content_Types].xml: the content type of {part} could not be removed")
            result = result[: match.start()] + result[end:]
            break

    def overrides(xml: bytes) -> list[tuple[str, str | None]]:
        return [(element.get("PartName", "").lstrip("/").lower(), element.get("ContentType")) for element in ElementTree.fromstring(xml) if element.tag == f"{{{_CONTENT_TYPES}}}Override"]

    gone = {part.lower() for part in parts}
    if overrides(result) != [override for override in overrides(types) if override[0] not in gone]:
        raise PivotRepairError("[Content_Types].xml: the content types of the parts of rows left out could not be removed")
    return result


def _element_end(xml: bytes, tag: bytes, after: int, name: bytes) -> int | None:
    """Where the element whose opening `tag` ends at `after` ends: there, when it closes itself, or after its closing tag."""
    if tag.endswith(b"/>"):
        return after
    closing = re.compile(rb"</(?:[\w.-]+:)?" + name + rb"\s*>").search(xml, after)
    return closing.end() if closing else None


def _relinked(rels: bytes, definition: _Definition, own: str) -> bytes:
    """The definition's links with only the Target of its rows link changed, character for character."""
    assert definition.relation_id is not None
    for match in re.finditer(rb"<(?:[\w.-]+:)?Relationship\b[^>]*>", rels):
        tag = match.group(0)
        if _attribute(tag, b"Id") != definition.relation_id.encode() or _attribute(tag, b"Type") != _RECORDS_TYPE.encode():
            continue
        old = _attribute(tag, b"Target") or b""
        folder = posixpath.dirname(definition.part)
        new = ("/" + own) if old.startswith(b"/") else posixpath.relpath(own, folder)
        changed = re.sub(rb"(\bTarget\s*=\s*)([\"'])[^\"']*\2", lambda found: found.group(1) + found.group(2) + _escaped(new) + found.group(2), tag, count=1)
        result = rels[: match.start()] + changed + rels[match.end() :]
        relinked = [relation for relation in _relations(result) if relation.get("Id") == definition.relation_id]
        if len(relinked) != 1 or _resolve(folder, relinked[0].get("Target", "")) != own:
            break
        return result
    raise PivotRepairError(f"{definition.rels}: its link to the cache's rows could not be rewritten")


def _with_content_types(types: bytes, parts: Sequence[str]) -> bytes:
    """`types` with an Override for each part of rows that has none. Unchanged when every one has one."""
    root = ElementTree.fromstring(types)
    declared = {element.get("PartName", "").lstrip("/").lower(): element.get("ContentType") for element in root if element.tag == f"{{{_CONTENT_TYPES}}}Override"}
    missing = []
    for part in parts:
        content = declared.get(part.lower())
        if content is None:
            missing.append(part)
        elif content != _RECORDS_CONTENT:
            raise PivotRepairError(f"[Content_Types].xml says {part} is {content!r}, not a part of pivot rows")
    if not missing:
        return types
    added = "".join(f'<Override PartName="/{_escaped(part).decode()}" ContentType="{_RECORDS_CONTENT}"/>' for part in missing).encode()
    end = types.rfind(b"</")
    if end < 0:
        raise PivotRepairError("[Content_Types].xml could not be added to")
    return types[:end] + added + types[end:]


def _attribute(tag: bytes, name: bytes) -> bytes | None:
    found = re.search(rb"\s" + name + rb"\s*=\s*([\"'])([^\"']*)\1", tag)
    return found.group(2) if found else None


def _escaped(text: str) -> bytes:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;").encode()


# ---------------------------------------------------------------------------
# Writing the repaired file
# ---------------------------------------------------------------------------


def repair(diagnosis: Diagnosis, target: str | Path) -> Path:
    """Write the workbook of `diagnosis`, repaired, to `target`, and return `target`.

    It is written to a temporary file beside `target`, checked, and only then renamed into place,
    so a failure part way leaves whatever was at `target` as it was. `target` may be the file itself.
    """
    if diagnosis.refusal is not None:
        raise PivotRepairError(f"{diagnosis.path}: not repaired, {diagnosis.refusal}")
    if not diagnosis.edits:
        raise PivotRepairError(f"{diagnosis.path}: has nothing to repair")
    target = Path(target)
    handle, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".repairing", dir=target.parent)
    os.close(handle)
    try:
        _write_copy(diagnosis.path, Path(temporary), diagnosis.edits)
        _check_copy(diagnosis, Path(temporary))
        shutil.copymode(diagnosis.path, temporary)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target


def _write_copy(source_path: Path, target_path: Path, edits: dict[str, bytes | None]) -> None:
    """Copy every entry of the zip in order, with its name, date, attributes and compression, swapping in `edits`.

    An entry whose edit is None is left out.
    """
    with zipfile.ZipFile(source_path) as source, zipfile.ZipFile(target_path, "w") as target:
        target.comment = source.comment
        for item in source.infolist():
            copied = zipfile.ZipInfo(item.filename, item.date_time)
            copied.compress_type = item.compress_type
            copied.external_attr = item.external_attr
            copied.create_system = item.create_system
            copied.comment = item.comment
            if item.filename in edits:
                edited = edits[item.filename]
                if edited is not None:
                    target.writestr(copied, edited)
                continue
            with source.open(item) as data, target.open(copied, "w", force_zip64=item.file_size >= _ZIP64_FROM) as out:
                shutil.copyfileobj(data, out, _COPY_CHUNK)


def _check_copy(diagnosis: Diagnosis, written: Path) -> None:
    """Refuse a copy whose entries differ from the original's other than by the edits, or whose caches still disagree."""
    with zipfile.ZipFile(diagnosis.path) as source, zipfile.ZipFile(written) as copy:
        before = [item for item in source.infolist() if not (item.filename in diagnosis.edits and diagnosis.edits[item.filename] is None)]
        after = copy.infolist()
        if [item.filename for item in before] != [item.filename for item in after]:
            raise PivotRepairError(f"{diagnosis.path}: the repaired copy does not hold the same parts in the same order")
        for old, new in zip(before, after, strict=True):
            if old.filename in diagnosis.edits:
                if copy.read(new) != diagnosis.edits[old.filename]:
                    raise PivotRepairError(f"{diagnosis.path}: {old.filename} was not written as repaired")
            elif (old.CRC, old.file_size) != (new.CRC, new.file_size):
                raise PivotRepairError(f"{diagnosis.path}: {old.filename} changed in the repaired copy")
        if diagnosis.rebuilds:
            _check_rebuilt(diagnosis, copy)
    again = _read(written)
    if again.refusal is not None or again.edits or again.affected:
        raise PivotRepairError(f"{diagnosis.path}: the repaired copy still has caches linking to rows not their own")


def _check_rebuilt(diagnosis: Diagnosis, copy: zipfile.ZipFile) -> None:
    """Refuse a copy where a cache set to rebuild keeps rows, is not refreshed on open, links to rows, or reads a tab not there."""
    names = set(copy.namelist())
    workbook = _Workbook.read(copy, _workbook_part(copy, names, diagnosis.path))
    for cache in diagnosis.caches:
        if cache.rebuild_from is None:
            continue
        definition = _read_definition(copy, names, cache.definition)
        if definition.keeps_rows or not definition.refresh_on_load or definition.names_rows or definition.linked is not None:
            raise PivotRepairError(f"{diagnosis.path}: {cache.definition} is not set to rebuild when the file is opened in the repaired copy")
        if _rebuild_source(definition, workbook) != cache.rebuild_from:
            raise PivotRepairError(f"{diagnosis.path}: {cache.definition} does not read {cache.rebuild_from} in the repaired copy")
    left_out = {part for part, edited in diagnosis.edits.items() if edited is None}
    still = left_out & _reached(copy, names, {})
    if still:
        raise PivotRepairError(f"{diagnosis.path}: the repaired copy still links to {', '.join(sorted(still))}, which it leaves out")


# ---------------------------------------------------------------------------
# Part names
# ---------------------------------------------------------------------------


def _relations(rels: bytes) -> list[ElementTree.Element]:
    return [element for element in ElementTree.fromstring(rels) if element.tag == f"{{{_RELS}}}Relationship"]


def _resolve(folder: str, target: str) -> str:
    """A relationship's Target as a full name in the zip."""
    if target.startswith("/"):
        return target[1:]
    return posixpath.normpath(posixpath.join(folder, target))


def _rels_of(part: str) -> str:
    folder, name = posixpath.split(part)
    return posixpath.join(folder, "_rels", f"{name}.rels")


def _is_records_part(name: str) -> bool:
    return re.fullmatch(r"pivotCacheRecords\d*\.xml", posixpath.basename(name)) is not None


def _numbered_rows(definition: str) -> str | None:
    """The part of rows numbered like the definition: pivotCacheDefinition3.xml and pivotCacheRecords3.xml."""
    folder, name = posixpath.split(definition)
    found = re.fullmatch(r"pivotCacheDefinition(\d+)\.xml", name)
    return posixpath.join(folder, f"pivotCacheRecords{found.group(1)}.xml") if found else None


def _number_order(name: str) -> tuple[str, int, str]:
    found = re.search(r"(\d+)\.xml$", name)
    return (posixpath.dirname(name), int(found.group(1)) if found else -1, name)


def _copy_order(name: str) -> tuple[bool, tuple[str, int, str]]:
    """Parts named like parts of rows first, in number order: the first of a set of copies is the lowest-numbered."""
    return (not _is_records_part(name), _number_order(name))
