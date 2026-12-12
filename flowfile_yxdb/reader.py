"""Public reading API: schema, Polars dtypes, eager and batched reads, and a lazy scan."""

from __future__ import annotations

import os
from array import array
from collections.abc import Iterator

import polars as pl

from flowfile_yxdb import _accel, e1
from flowfile_yxdb.container import MAGIC as E2_MAGIC
from flowfile_yxdb.container import E2File, Field, split_records
from flowfile_yxdb.decode import record_decoder
from flowfile_yxdb.errors import DecodeError, NotYxdbError
from flowfile_yxdb.spatial import SPATIAL_FORMATS, shapes_to_wkb

DEFAULT_BATCH_SIZE = 65_536

_SIMPLE_DTYPES: dict[str, pl.DataType] = {
    "Bool": pl.Boolean(),
    "Byte": pl.UInt8(),
    "Int16": pl.Int16(),
    "Int32": pl.Int32(),
    "Int64": pl.Int64(),
    "Float": pl.Float32(),
    "Double": pl.Float64(),
    "String": pl.String(),
    "WString": pl.String(),
    "V_String": pl.String(),
    "V_WString": pl.String(),
    "Date": pl.Date(),
    "DateTime": pl.Datetime("us"),
    "Time": pl.Time(),
    "Blob": pl.Binary(),
    "SpatialObj": pl.Binary(),
}

# Date, DateTime and Time decode to integers, which are cast to the temporal type in one go.
_PHYSICAL = {"Date": pl.Int32(), "DateTime": pl.Int64(), "Time": pl.Int64()}


def polars_dtype(field: Field) -> pl.DataType:
    """The Polars type a field reads as. SpatialObj stays the raw Alteryx (ESRI shape) bytes."""
    if field.type == "FixedDecimal":
        return pl.Decimal(precision=38, scale=field.scale or 0)
    try:
        return _SIMPLE_DTYPES[field.type]
    except KeyError:
        raise ValueError(f"field {field.name!r} has unsupported type {field.type!r}") from None


def yxdb_format(path: str | os.PathLike) -> str:
    """``"e1"`` for a classic-engine file, ``"e2"`` for an AMP-engine file; raises NotYxdbError otherwise."""
    with open(os.path.expanduser(path), "rb") as fh:
        head = fh.read(64)
    if head.startswith(E2_MAGIC):
        return "e2"
    if head.startswith(e1.MAGIC):
        return "e1"
    raise NotYxdbError(f"{os.fspath(path)} is not a .yxdb file")


def open_yxdb(path: str | os.PathLike) -> e1.E1File | E2File:
    """Open either kind of .yxdb file, chosen by its header."""
    return E2File(path) if yxdb_format(path) == "e2" else e1.E1File(path)


def read_schema(path: str | os.PathLike) -> list[Field]:
    """The fields declared in the file's metadata, without reading any records."""
    with open_yxdb(path) as f:
        return list(f.fields)


def polars_schema(path: str | os.PathLike) -> pl.Schema:
    """The schema ``read_yxdb`` returns for this file."""
    return pl.Schema({f.name: polars_dtype(f) for f in read_schema(path)})


def record_count(path: str | os.PathLike) -> int:
    """Number of records: from the header for E1, counted from the record blocks for E2 (no field is decoded)."""
    with open_yxdb(path) as f:
        if isinstance(f, e1.E1File):
            return f.record_count
        return sum(1 for _ in f.records())


def _frame(fields: list[Field], columns: list[list]) -> pl.DataFrame:
    data = {}
    for field, values in zip(fields, columns, strict=True):
        target = polars_dtype(field)
        physical = _PHYSICAL.get(field.type)
        if physical is not None:
            data[field.name] = pl.Series(field.name, values, dtype=physical).cast(target)
        else:
            data[field.name] = pl.Series(field.name, values, dtype=target)
    return pl.DataFrame(data, schema={f.name: polars_dtype(f) for f in fields})


def _e1_block_columns(f: e1.E1File) -> Iterator[list[list]]:
    """Yield column values for each run of records that ends in one decompressed E1 block."""
    speedups = _accel.speedups
    names = [field.name for field in f.fields]
    if speedups is not None:
        kinds = bytes(speedups.E1_KINDS[field.type] for field in f.fields)
        widths = array("i", f.widths)
        pure = [e1.field_decoder(field, width) for field, width in zip(f.fields, f.widths, strict=True)]

        def slow(j: int, rec: bytes, start: int, record: int):
            """Values the compiled fast path does not parse (unusual date text, FixedDecimal) go through Python."""
            try:
                return pure[j](rec, start)
            except e1.FieldError as e:
                raise DecodeError(str(e), record=record, field=names[j], offset=start) from None

        def consume(buf, pos, remaining, first_record):
            columns: list[list] = [[] for _ in f.fields]
            pos, n = speedups.decode_e1_records(
                buf,
                pos,
                remaining,
                kinds,
                widths,
                f.fixed_size,
                f.has_var,
                columns,
                first_record,
                names,
                slow,
                DecodeError,
            )
            return pos, n, columns

        yield from f.stream(consume, speedups.lzf_decompress)
        return
    decode = e1.record_decoder(f)
    for chunk_start, chunk in _numbered(f.stream(f.split_records)):
        rows = [decode(rec, chunk_start + i) for i, rec in enumerate(chunk)]
        yield [list(c) for c in zip(*rows, strict=True)] if f.fields else []


def _numbered(chunks: Iterator[list]) -> Iterator[tuple[int, list]]:
    record = 0
    for chunk in chunks:
        yield record, chunk
        record += len(chunk)


def _block_columns(f: e1.E1File | E2File) -> Iterator[list[list]]:
    """Yield one list of column values per record block, decoded by the compiled or the pure-Python path."""
    if isinstance(f, e1.E1File):
        yield from _e1_block_columns(f)
        return
    decode = record_decoder(f.fields, f.blob)  # also refuses unsupported field types up front
    speedups = _accel.speedups
    record = 0
    if speedups is not None:
        kinds = bytes(speedups.KINDS[field.type] for field in f.fields)
        names = [field.name for field in f.fields]
        for block in f.record_blocks():
            columns: list[list] = [[] for _ in f.fields]
            record += speedups.decode_block(block, kinds, names, columns, record, f.blob, DecodeError)
            yield columns
        return
    for block in f.record_blocks():
        rows = [decode(rec, record + i) for i, rec in enumerate(split_records(block))]
        record += len(rows)
        yield [list(c) for c in zip(*rows, strict=True)] if rows else [[] for _ in f.fields]


def _check_spatial(spatial: str) -> None:
    if spatial not in SPATIAL_FORMATS:
        raise ValueError(f"spatial must be one of {', '.join(map(repr, SPATIAL_FORMATS))}, not {spatial!r}")


def _converted(fields: list[Field], blocks: Iterator[list[list]], spatial: str) -> Iterator[list[list]]:
    """Convert the SpatialObj columns of every block to WKB when ``spatial="wkb"``."""
    targets = [(j, f.name) for j, f in enumerate(fields) if f.type == "SpatialObj"] if spatial == "wkb" else []
    if not targets:
        yield from blocks
        return
    record = 0
    for columns in blocks:
        for j, name in targets:
            columns[j] = shapes_to_wkb(columns[j], record, name)
        record += len(columns[0])
        yield columns


def iter_batches(
    path: str | os.PathLike, batch_size: int = DEFAULT_BATCH_SIZE, *, spatial: str = "esri"
) -> Iterator[pl.DataFrame]:
    """Yield the file as DataFrames of at most ``batch_size`` rows, so a large file is never one frame.

    ``spatial="esri"`` returns SpatialObj values as Alteryx stores them (ESRI shape bytes); ``spatial="wkb"``
    converts them to WKB (see :func:`~flowfile_yxdb.spatial.shape_to_wkb`).

    Raises :class:`~flowfile_yxdb.errors.DecodeError` at the first record that does not decode exactly.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    _check_spatial(spatial)
    with open_yxdb(path) as f:
        pending: list[list] = [[] for _ in f.fields]
        have = 0
        for columns in _converted(f.fields, _block_columns(f), spatial):
            for acc, values in zip(pending, columns, strict=True):
                acc.extend(values)
            have += len(columns[0]) if columns else 0
            while have >= batch_size:
                yield _frame(f.fields, [c[:batch_size] for c in pending])
                pending = [c[batch_size:] for c in pending]
                have -= batch_size
        if have:
            yield _frame(f.fields, pending)


def read_yxdb(path: str | os.PathLike, *, spatial: str = "esri") -> pl.DataFrame:
    """Read a whole .yxdb file (either engine) into one DataFrame.

    ``spatial="wkb"`` converts SpatialObj columns from Alteryx's ESRI shape bytes to WKB.
    """
    frames = list(iter_batches(path, spatial=spatial))
    if not frames:
        return pl.DataFrame(schema=polars_schema(path))
    return pl.concat(frames, rechunk=True) if len(frames) > 1 else frames[0]


def scan_yxdb(path: str | os.PathLike, batch_size: int = DEFAULT_BATCH_SIZE, *, spatial: str = "esri") -> pl.LazyFrame:
    """A LazyFrame over the file, read in batches when collected (a Polars IO plugin).

    ``spatial="wkb"`` converts SpatialObj columns from Alteryx's ESRI shape bytes to WKB.
    """
    from polars.io.plugins import register_io_source

    _check_spatial(spatial)

    schema = polars_schema(path)

    def source(with_columns, predicate, n_rows, size_hint) -> Iterator[pl.DataFrame]:
        """Polars passes ``n_rows`` as "the first n rows, before the predicate", so the limit is applied first."""
        size = size_hint or batch_size
        if n_rows is not None:
            if n_rows <= 0:
                return
            # Polars' size_hint (100,000 rows) would decode far more than a small limit needs before yielding.
            size = min(size, n_rows)
        remaining = n_rows
        for batch in iter_batches(path, size, spatial=spatial):
            if remaining is not None:
                batch = batch.head(remaining)
                remaining -= batch.height
            if predicate is not None:
                batch = batch.filter(predicate)
            if with_columns is not None:
                batch = batch.select(with_columns)
            yield batch
            if remaining == 0:
                return

    return register_io_source(source, schema=schema)
