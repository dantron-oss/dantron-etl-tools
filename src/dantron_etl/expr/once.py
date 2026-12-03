"""Work out a value once, however often the column built from it reads it.

A function or an exact operation may read one of its values several times: `mod()` reads its first
value many times, an exact product about ten. When that value is itself a calculation, each read
copies the whole calculation into the engine's tree. Nest a few of them and the tree grows by that
factor at every level, until the engine takes minutes and gigabytes over a few thousand rows.

So `once` builds the column on stand-ins first and counts how often each value is read. A value
read once, or small enough that copying it costs nothing, is used where it stands. Otherwise the
values are worked out once, and the column is built on them a batch of rows at a time: the same
arithmetic on whole columns, never row by row.

Why: docs/design/expressions.md#each-value-worked-out-once
"""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Final

import polars as pl

#: A value given to a builder: its column, and its type where it is known.
Given = tuple[pl.Expr, pl.DataType | None]

#: A value with at most this many parts in the engine's tree is copied where it is read: copying it
#: costs no more than reading it once. A column is one part, a column converted to text two.
_SMALL: Final[int] = 4


def once(
    build: Callable[..., dict[str, pl.Expr]],
    values: Sequence[Given],
    *,
    schema: Mapping[str, pl.DataType] | None = None,
) -> dict[str, pl.Expr]:
    """The columns ``build`` gives for ``values``, with no large value copied into a column twice.

    ``build`` takes each value as a pair, its column and its type, and returns columns by name. It
    is first run on stand-ins, to count how often it reads each value. Where no large value is read
    twice by one column, ``build`` is run on the values themselves and its columns come back as they
    are. Otherwise the values are worked out once and ``build`` runs on them, a batch at a time; the
    columns come back with the names and types they would have had.

    A value whose type is None has its type read from ``schema``. With no schema to read it from,
    the columns are built on the values as they are.
    """
    if schema is None and all(dtype is None for _, dtype in values):
        # No type can be known, so the columns are built on the values as they are, as below. Said
        # first, so nothing walks values that may already be large.
        # Why: docs/design/expressions.md#each-value-worked-out-once
        return build(*values)
    # A value that reads no column, such as a typed number, is used where it stands.
    data = {f"_{index}": given for index, given in enumerate(values) if given[0].meta.root_names()}
    large = {name for name, (value, _) in data.items() if not _small(value)}
    if not large:
        return build(*values)
    stand_ins = [(pl.col(name), given[1]) if name in data else given for name, given in _named(values)]
    built = build(*stand_ins)
    reads = [Counter(column.meta.root_names()) for column in built.values()]
    if all(read[name] <= 1 for read in reads for name in large):
        return build(*values)
    try:
        types = _types(data, schema)
        if types is not None:
            return _in_batches(built, data, types)
    except pl.exceptions.PolarsError:
        # The engine cannot type these values. The columns are built where they stand, and the
        # step refuses them where it always did, naming the field.
        pass
    return build(*values)


def _in_batches(
    built: dict[str, pl.Expr], data: dict[str, Given], types: dict[str, pl.DataType]
) -> dict[str, pl.Expr]:
    """``built``, written on stand-ins, worked out on the values in ``data``, each worked out once."""
    # A column that reads no value, such as a fixed false, needs no rows, so it is kept as it is.
    worked = {name: column for name, column in built.items() if column.meta.root_names()}
    dtypes = dict(pl.LazyFrame(schema=types).select(**worked).collect_schema())

    def work(batch: pl.Series) -> pl.Series:
        # Lazily, so the engine finds the parts a builder repeats and works each out once.
        rows = batch.struct.unnest().lazy()
        return rows.select(column.cast(dtypes[name]).alias(name) for name, column in worked.items()).collect().to_struct()

    together = pl.struct([value.alias(name) for name, (value, _) in data.items()])
    results = together.map_batches(work, return_dtype=pl.Struct(dtypes), is_elementwise=True)
    names = {name: value.meta.output_name(raise_if_undetermined=False) for name, (value, _) in data.items()}
    columns: dict[str, pl.Expr] = {}
    for name, column in built.items():
        if name not in worked:
            columns[name] = column
            continue
        # The name the column would have had: a stand-in's is the name of the value it stands in for.
        was = column.meta.output_name(raise_if_undetermined=False)
        was = names.get(was, was) if was is not None else None
        field = results.struct.field(name)
        columns[name] = field if was is None else field.alias(was)
    return columns


def _named(values: Sequence[Given]) -> list[tuple[str, Given]]:
    return [(f"_{index}", given) for index, given in enumerate(values)]


def _types(data: dict[str, Given], schema: Mapping[str, pl.DataType] | None) -> dict[str, pl.DataType] | None:
    """The type of each value: as given, or read from ``schema``; None when one cannot be known."""
    unknown = [name for name, (_, dtype) in data.items() if dtype is None]
    if not unknown:
        return {name: dtype for name, (_, dtype) in data.items() if dtype is not None}
    if schema is None:
        return None
    read = pl.LazyFrame(schema=schema).select(data[name][0].alias(name) for name in unknown).collect_schema()
    return {name: dtype if dtype is not None else read[name] for name, (_, dtype) in data.items()}


def _small(value: pl.Expr) -> bool:
    """Whether ``value`` has at most `_SMALL` parts in the engine's tree, counted no further than that."""
    counted, waiting = 0, [value]
    while waiting:
        counted += 1
        if counted > _SMALL:
            return False
        waiting.extend(waiting.pop().meta.pop())
    return True
