"""read_excel: cells holding an error value, such as #N/A or #DIV/0!, left by a formula.

The engine reads an error cell as empty, and says nothing. 'error_cells' says what happens instead:
'empty' (the default) keeps that, and the step's note counts them by column; 'text' reads each as
its error text, such as '#N/A'; 'refuse' stops the run.

How they are found: an .xlsx workbook marks an error cell in its sheet's XML (t="e", the error text
as its value). The sheet's XML is searched for those cells. A copy of the workbook is then made with
each one turned into a marked text, and the copy is read again exactly as the sheet was. The engine
itself then shows which row and column of the rows read each error cell lands on, so a title block,
a skipped row or a moved header cannot put a count in the wrong place. The copy is made in memory. An .xls workbook keeps its
cells in another format, which this does not read.
"""

import io
import re
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError
from ._archives import shown_name

ERROR_CELLS: Final[str] = "error_cells"
EMPTY, TEXT, REFUSE = "empty", "text", "refuse"

#: Starts each marked text in the copy. A character from the private-use area, which no error text holds.
_MARK: Final[str] = ""
#: One cell of a sheet's XML, with or without a namespace prefix such as 'x:'.
_CELL: Final[re.Pattern[bytes]] = re.compile(rb"<((?:[A-Za-z_][\w.-]*:)?c)(\s[^>]*?)?(?:/>|>(.*?)</\1>)", re.DOTALL)
_REFERENCE: Final[re.Pattern[bytes]] = re.compile(rb'\br="([A-Z]+[0-9]+)"')
_ERROR_TYPE: Final[re.Pattern[bytes]] = re.compile(rb'\bt="e"')
_VALUE: Final[re.Pattern[bytes]] = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?v>([^<]*)</(?:[A-Za-z_][\w.-]*:)?v>")
_ZIP_START: Final[bytes] = b"PK\x03\x04"


def error_cells_field() -> ConfigField:
    """The 'error_cells' setting."""
    return ConfigField(
        type="string",
        description="What to do with a cell holding an error value, such as #N/A or #DIV/0! left by a formula. "
        "'empty' (left out) reads it as empty, and the step's note says how many, in which columns; 'text' reads "
        "it as its error text, such as '#N/A'; 'refuse' stops the run, naming the sheet and the first such cell.",
        enum=(EMPTY, TEXT, REFUSE),
        default=EMPTY,
    )


def refuse_on_xls(config: Mapping[str, Any]) -> None:
    """Refuse 'error_cells: text' or 'refuse' for an .xls workbook, whose error cells cannot be found."""
    handling = config.get(ERROR_CELLS, EMPTY)
    if handling == EMPTY:
        return
    for name in ("path", "paths_matching"):
        given = config.get(name)
        if isinstance(given, str) and given.lower().endswith(".xls"):
            raise ConfigError(
                f"read_excel was given '{ERROR_CELLS}: {handling}' with {name} '{given}', an .xls workbook; error cells "
                f"are found only in an .xlsx workbook. Save it as .xlsx, or leave '{ERROR_CELLS}' out"
            )


@dataclass
class Found:
    """The error cells one step read as empty: by file and sheet, how many in each column."""

    counts: dict[tuple[str, str], dict[str, int]] = field(default_factory=dict)

    def note(self) -> str | None:
        """The step's note: how many error cells were read as empty, in which columns. None when there were none."""
        total = sum(count for columns in self.counts.values() for count in columns.values())
        if not total:
            return None
        where = "; ".join(
            f"sheet {sheet!r} of '{name}': " + ", ".join(f"{count} in column {column!r}" for column, count in columns.items())
            for (name, sheet), columns in self.counts.items()
        )
        return (
            f"read_excel read {total} error cell(s), such as #N/A or #DIV/0!, as empty: {where}. Set "
            f"'{ERROR_CELLS}: text' to read them as their error text, or 'refuse' to stop the run"
        )


def _opened(path: str | bytes) -> Any:
    """A workbook as zipfile opens it: its file's path, or its bytes in memory."""
    return io.BytesIO(path) if isinstance(path, bytes) else path


def sheet_errors(path: str | bytes, sheet: str) -> dict[str, str]:
    """Each error cell on one sheet of an .xlsx workbook, by its address, with its error text, such as '#N/A'.

    ``path`` is the workbook's file, or its bytes. Empty for a workbook that is not a zip file, such as an .xls one."""
    from xml.sax.saxutils import unescape

    from ._workbook_file import sheet_parts

    if _is_xls(path):
        return {}
    with zipfile.ZipFile(_opened(path)) as source:
        part = sheet_parts(source).get(sheet)
        if part is None or part not in source.namelist():
            return {}
        data = source.read(part)
    if not _ERROR_TYPE.search(data):
        return {}
    found = {}
    for cell in _CELL.finditer(data):
        attributes = cell.group(2) or b""
        if not _ERROR_TYPE.search(attributes):
            continue
        reference = _REFERENCE.search(attributes)
        value = _VALUE.search(cell.group(3) or b"")
        if reference is None:
            # A cell without an address cannot be placed; the engine reads it as empty, as it always has.
            continue
        found[reference.group(1).decode()] = unescape(value.group(1).decode()) if value else "#N/A"
    return found


def _marked_copy(path: str | bytes, sheet: str) -> bytes:
    """A copy of the workbook with each error cell on `sheet` turned into text: the mark, then the cell's address."""
    from ._workbook_file import sheet_parts

    def marked(cell: re.Match[bytes]) -> bytes:
        attributes = cell.group(2) or b""
        reference = _REFERENCE.search(attributes)
        if not _ERROR_TYPE.search(attributes) or reference is None:
            return cell.group(0)
        tag = cell.group(1)
        prefix = tag[: -len(b"c")]
        text = (_MARK + reference.group(1).decode()).encode()
        return (
            b"<" + tag + b' r="' + reference.group(1) + b'" t="inlineStr"><' + prefix + b"is><" + prefix + b"t>"
            + text + b"</" + prefix + b"t></" + prefix + b"is></" + tag + b">"
        )

    copy = io.BytesIO()
    with zipfile.ZipFile(_opened(path)) as source, zipfile.ZipFile(copy, "w", zipfile.ZIP_DEFLATED) as target:
        part = sheet_parts(source)[sheet]
        for item in source.infolist():
            data = source.read(item.filename)
            target.writestr(item, _CELL.sub(marked, data) if item.filename == part else data)
    return copy.getvalue()


def handle_error_cells(
    frame: pl.DataFrame,
    path: str | bytes,
    sheet: str,
    has_header: bool,
    read_options: Mapping[str, Any],
    handling: str,
    shown: str,
    found: Found,
    columns: Sequence[str] | None = None,
) -> pl.DataFrame:
    """The rows read from one sheet, with its error cells handled as 'error_cells' says.

    `frame` is the sheet as read, its rows not yet dropped; `read_options` how it was read. With
    `columns`, only error cells in those columns are handled: the others are in columns the step
    leaves out.
    """
    if not frame.width:
        return frame
    errors = sheet_errors(path, sheet)
    if not errors:
        if handling != EMPTY and _is_xls(path):
            raise ConfigError(
                f"read_excel was given '{ERROR_CELLS}: {handling}' for '{shown}', an .xls workbook; error cells are "
                f"found only in an .xlsx workbook. Save it as .xlsx, or leave '{ERROR_CELLS}' out"
            )
        return frame
    marked = pl.read_excel(
        _marked_copy(path, sheet),
        sheet_name=sheet,
        has_header=has_header,
        read_options={**read_options, "dtypes": "string"},
        drop_empty_rows=False,
        drop_empty_cols=False,
        raise_if_empty=False,
    )
    if marked.shape != frame.shape:
        raise RuntimeError(
            f"read_excel could not line up the error cells of sheet {sheet!r} in '{shown}' with its rows "
            f"({marked.shape} against {frame.shape}); nothing was read"
        )
    masks = {
        name: marked.to_series(index).cast(pl.String).str.starts_with(_MARK).fill_null(False) & frame[name].is_null()
        for index, name in enumerate(frame.columns)
        if columns is None or name in columns
    }
    hit = {name: mask for name, mask in masks.items() if mask.any()}
    if not hit:
        return frame
    addresses = [
        address
        for name, mask in hit.items()
        for address in marked.to_series(frame.columns.index(name)).filter(mask).str.slice(len(_MARK)).to_list()
    ]
    first = min(addresses, key=_cell_order)
    total = len(addresses)
    if handling == REFUSE:
        any_hit = pl.DataFrame(hit).select(pl.any_horizontal(pl.all())).to_series()
        raise DataError(
            f"read_excel refuses sheet {sheet!r} of '{shown}': it holds {total} error cell(s) in the rows read, the "
            f"first at {first} ({errors[first]}). Fix them in the workbook, or set '{ERROR_CELLS}: empty' to read them "
            f"as empty, or 'text' to read them as their error text",
            offending=frame.filter(any_hit),
            total=frame.height,
        )
    if handling == EMPTY:
        counts = found.counts.setdefault((shown_name(shown), sheet), {})
        for name, mask in hit.items():
            counts[name] = counts.get(name, 0) + int(mask.sum())
        return frame
    return _as_error_text(frame, marked, hit, errors, sheet, shown)


def _as_error_text(
    frame: pl.DataFrame, marked: pl.DataFrame, hit: Mapping[str, pl.Series], errors: Mapping[str, str], sheet: str, shown: str
) -> pl.DataFrame:
    """Each error cell as its error text. A column read as figures, dates or true/false cannot hold text, and is refused."""
    replaced = []
    for name in frame.columns:
        column = frame[name]
        if name not in hit:
            replaced.append(column)
            continue
        if column.dtype not in (pl.String, pl.Null):
            address = min(marked.to_series(frame.columns.index(name)).filter(hit[name]).str.slice(len(_MARK)).to_list(), key=_cell_order)
            raise DataError(
                f"read_excel was given '{ERROR_CELLS}: text', but column {name!r} of sheet {sheet!r} in '{shown}' reads "
                f"as {column.dtype} and holds the error {errors[address]} at {address}; a column of {column.dtype} cannot "
                f"hold text. Set as_text: true to read every cell as text, then convert the columns with cast_columns",
                offending=frame.filter(hit[name]),
                total=frame.height,
            )
        text = marked.to_series(frame.columns.index(name)).cast(pl.String).str.slice(len(_MARK)).replace_strict(errors, default=None, return_dtype=pl.String)
        replaced.append(pl.select(pl.when(hit[name]).then(text).otherwise(column.cast(pl.String))).to_series().alias(name))
    return pl.DataFrame(replaced)


def _cell_order(address: str) -> tuple[int, int]:
    """A cell address's row, then its column, so the first cell is the one nearest the top left."""
    letters, row = re.match(r"([A-Z]+)([0-9]+)", address).groups()  # type: ignore[union-attr]
    column = 0
    for letter in letters:
        column = column * 26 + ord(letter) - ord("A") + 1
    return int(row), column


def _is_xls(path: str | bytes) -> bool:
    """Whether a workbook, its file or its bytes, is not a zip file, as an .xls one is not."""
    if isinstance(path, bytes):
        return path[: len(_ZIP_START)] != _ZIP_START
    with open(path, "rb") as handle:
        return handle.read(len(_ZIP_START)) != _ZIP_START
