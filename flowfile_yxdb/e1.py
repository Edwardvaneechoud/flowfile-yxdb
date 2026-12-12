"""The classic-engine (E1) .yxdb format: container, LZF blocks and fixed-offset records.

Layout (see FORMAT.md)::

    [512-byte header] [UTF-16 <RecordInfo> XML] [block] [block] ... [block index]

Each block is a u32 length (bit 31 set: stored uncompressed) and LZF-compressed bytes. Decompressed blocks form one
stream of records, and a record may continue into the next block. A record is the fixed-width part (every field at
a fixed offset), then, when the schema has variable-length fields, a u32 length and that many bytes of values.
"""

from __future__ import annotations

import mmap
import os
import struct
from collections.abc import Callable, Iterator
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from flowfile_yxdb.container import Field, parse_schema
from flowfile_yxdb.errors import DecodeError, NotYxdbError

MAGIC = b"Alteryx Database File"
HEADER_SIZE = 512
UNCOMPRESSED_FLAG = 0x80000000

UNIX_EPOCH = date(1970, 1, 1)
VAR_TYPES = {"V_String", "V_WString", "Blob", "SpatialObj"}
FIXED_WIDTH = {
    "Bool": 1,
    "Byte": 2,
    "Int16": 3,
    "Int32": 5,
    "Int64": 9,
    "Float": 5,
    "Double": 9,
    "Date": 11,
    "DateTime": 20,
    "Time": 9,
}


def lzf_decompress_py(src: bytes) -> bytes:
    """Decompress one LZF block (liblzf format)."""
    out = bytearray()
    ip, n = 0, len(src)
    while ip < n:
        ctrl = src[ip]
        ip += 1
        if ctrl < 32:
            length = ctrl + 1
            if ip + length > n:
                raise ValueError("lzf: literal runs past the end of the block")
            out += src[ip : ip + length]
            ip += length
            continue
        length = ctrl >> 5
        if length == 7:
            if ip >= n:
                raise ValueError("lzf: truncated length")
            length += src[ip]
            ip += 1
        if ip >= n:
            raise ValueError("lzf: truncated back-reference")
        ref = len(out) - ((ctrl & 0x1F) << 8) - 1 - src[ip]
        ip += 1
        if ref < 0:
            raise ValueError("lzf: back-reference before the start of the block")
        length += 2
        if len(out) - ref >= length:
            out += out[ref : ref + length]
        else:
            for i in range(length):
                out.append(out[ref + i])
    return bytes(out)


def field_width(field: Field) -> int:
    """Bytes the field takes in the fixed-width part of a record."""
    t = field.type
    if t in VAR_TYPES:
        return 4
    if t in FIXED_WIDTH:
        return FIXED_WIDTH[t]
    if t in ("String", "FixedDecimal"):
        return (field.size or 0) + 1
    if t == "WString":
        return (field.size or 0) * 2 + 1
    raise DecodeError(f"field type {t!r} is not supported", field=field.name)


class E1File:
    """An open E1 file, memory-mapped. Use as a context manager, or call ``close()``."""

    def __init__(self, path: str | os.PathLike):
        self.path = os.path.expanduser(path)
        self._fh = open(self.path, "rb")
        try:
            head = self._fh.read(HEADER_SIZE)
            if not head.startswith(MAGIC):
                raise NotYxdbError(f"{self.path} is not a classic-engine (E1) .yxdb file")
            if len(head) < HEADER_SIZE:
                raise DecodeError(f"file is {len(head)} bytes, shorter than the {HEADER_SIZE}-byte header")
            self._data = mmap.mmap(self._fh.fileno(), 0, access=mmap.ACCESS_READ)
        except BaseException:
            self._fh.close()
            raise
        meta_chars = struct.unpack_from("<I", self._data, 80)[0]
        self._spatial_index = struct.unpack_from("<Q", self._data, 88)[0]
        self._block_index = struct.unpack_from("<Q", self._data, 96)[0]
        self.record_count = struct.unpack_from("<q", self._data, 104)[0]
        meta_end = HEADER_SIZE + meta_chars * 2
        if meta_end > len(self._data):
            self.close()
            raise DecodeError(f"metadata length {meta_chars} runs past the end of the file", offset=80)
        try:
            xml_text = self._data[HEADER_SIZE:meta_end].decode("utf-16-le").rstrip("\x00")
        except UnicodeDecodeError as e:
            self.close()
            raise DecodeError(f"metadata is not UTF-16: {e}", offset=HEADER_SIZE) from e
        self.metadata_xml = xml_text
        self.fields = parse_schema(xml_text)
        self.widths = [field_width(f) for f in self.fields]
        self.fixed_size = sum(self.widths)
        self.has_var = any(f.type in VAR_TYPES for f in self.fields)
        self._data_start = meta_end

    def close(self) -> None:
        data = getattr(self, "_data", None)
        if data is not None:
            data.close()
            self._data = None
        self._fh.close()

    def __enter__(self) -> E1File:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def blocks(self, decompress: Callable[[bytes], bytes] = lzf_decompress_py) -> Iterator[bytes]:
        """Yield every decompressed record block, in file order. Records end where the spatial index or the block
        index starts, whichever comes first."""
        ends = [p for p in (self._spatial_index, self._block_index) if self._data_start < p <= len(self._data)]
        end = min(ends) if ends else len(self._data)
        pos = self._data_start
        while pos < end:
            if pos + 4 > end:
                raise DecodeError("block length runs into the block index", offset=pos)
            word = struct.unpack_from("<I", self._data, pos)[0]
            size = word & ~UNCOMPRESSED_FLAG
            if pos + 4 + size > end:
                raise DecodeError(f"block of {size} bytes runs into the block index", offset=pos)
            raw = self._data[pos + 4 : pos + 4 + size]
            if word & UNCOMPRESSED_FLAG:
                yield raw
            else:
                try:
                    yield decompress(raw)
                except ValueError as e:
                    raise DecodeError(f"block does not decompress: {e}", offset=pos) from e
            pos += 4 + size

    def stream(self, consume: Callable, decompress: Callable[[bytes], bytes] = lzf_decompress_py) -> Iterator:
        """Feed the record stream to ``consume(buf, pos, remaining, first_record) -> (pos, count, result)``.

        ``consume`` takes as many complete records from ``buf`` as it can, starting at ``pos``; the bytes of a
        record cut by a block boundary are carried into the next call. Yields each non-empty ``result``.
        """
        total = self.record_count
        buf, p, done = b"", 0, 0
        for block in self.blocks(decompress):
            buf = buf[p:] + block if p < len(buf) else block
            p, n, result = consume(buf, 0, total - done, done)
            done += n
            if n:
                yield result
            if done == total:
                # The last record ends its block; files with spatial fields carry spatial-index blocks after it.
                if p != len(buf):
                    raise DecodeError(f"{len(buf) - p} bytes left in the block after the last record")
                return
        if done != total:
            raise DecodeError(f"file holds {done} complete records, the header says {total}")

    def split_records(self, buf: bytes, p: int, remaining: int, first_record: int) -> tuple[int, int, list[bytes]]:
        """A ``consume`` for :meth:`stream` that returns the complete records' bytes."""
        fixed, has_var = self.fixed_size, self.has_var
        head = fixed + 4 if has_var else fixed
        size, records = len(buf), []
        while len(records) < remaining and size - p >= head:
            end = p + head + (struct.unpack_from("<I", buf, p + fixed)[0] if has_var else 0)
            if end > size:
                break
            records.append(buf[p:end])
            p = end
        return p, len(records), records


class FieldError(Exception):
    """A value that does not decode; turned into DecodeError with the record and field."""


def _var_bytes(rec: bytes, start: int) -> bytes | None:
    """A variable-length value from its 4-byte slot: empty, null, inline (up to 3 bytes) or at an offset."""
    word = struct.unpack_from("<I", rec, start)[0]
    if word == 0:
        return b""
    if word == 1:
        return None
    if word & 0x80000000:
        raise FieldError(f"variable-length slot {word:#010x} has bit 31 set")
    inline = word >> 28
    if inline:
        return rec[start : start + inline]
    at = start + word
    if at >= len(rec):
        raise FieldError("variable-length offset points past the end of the record")
    first = rec[at]
    if first & 1:
        length, at = first >> 1, at + 1
    else:
        length, at = struct.unpack_from("<I", rec, at)[0] // 2, at + 4
    if at + length > len(rec):
        raise FieldError("variable-length value runs past the end of the record")
    return rec[at : at + length]


def _text(raw: bytes) -> str:
    end = raw.find(b"\0")
    return (raw if end < 0 else raw[:end]).decode("ascii")


def _wide(raw: bytes) -> str:
    for i in range(0, len(raw) - 1, 2):
        if raw[i] == 0 and raw[i + 1] == 0:
            raw = raw[:i]
            break
    return raw.decode("utf-16-le")


def field_decoder(field: Field, width: int):
    """A function (record bytes, offset) -> value, in the physical form the column builder wants."""
    t = field.type
    flag = width - 1  # offset of the null-flag byte for fixed types

    if t in VAR_TYPES:

        def var(rec, start):
            raw = _var_bytes(rec, start)
            if raw is None:
                return None
            if t == "V_String":
                return raw.decode("latin-1")
            if t == "V_WString":
                return raw.decode("utf-16-le")
            return bytes(raw)

        return var
    if t == "Bool":

        def boolean(rec, start):
            b = rec[start]
            if b > 2:
                raise FieldError(f"byte {b:#04x} is not a Bool")
            return None if b == 2 else b == 1

        return boolean
    if t in ("Byte", "Int16", "Int32", "Int64"):
        signed = t != "Byte"

        def integer(rec, start):
            if rec[start + flag]:
                return None
            return int.from_bytes(rec[start : start + flag], "little", signed=signed)

        return integer
    if t in ("Float", "Double"):
        fmt = "<f" if t == "Float" else "<d"

        def ieee(rec, start):
            return None if rec[start + flag] else struct.unpack_from(fmt, rec, start)[0]

        return ieee
    if t == "String":

        def narrow(rec, start):
            if rec[start + flag]:
                return None
            raw = rec[start : start + flag]
            end = raw.find(b"\0")
            return (raw if end < 0 else raw[:end]).decode("latin-1")

        return narrow
    if t == "WString":

        def wide(rec, start):
            return None if rec[start + flag] else _wide(rec[start : start + flag])

        return wide
    if t == "FixedDecimal":

        def fixed_decimal(rec, start):
            if rec[start + flag]:
                return None
            text = _text(rec[start : start + flag])
            try:
                return Decimal(text)
            except InvalidOperation:
                raise FieldError(f"FixedDecimal text {text!r} is not a number") from None

        return fixed_decimal
    if t in ("Date", "DateTime", "Time"):

        def temporal(rec, start):
            if rec[start + flag]:
                return None
            text = _text(rec[start : start + flag])
            try:
                if t == "Date":
                    return (date.fromisoformat(text) - UNIX_EPOCH).days
                if t == "DateTime":
                    d = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
                    return ((d.date() - UNIX_EPOCH).days * 86400 + d.hour * 3600 + d.minute * 60 + d.second) * 1_000_000
                h, m, s = (int(x) for x in text.split(":"))
                return ((h * 60 + m) * 60 + s) * 1_000_000_000
            except ValueError:
                raise FieldError(f"{t} text {text!r} is not valid") from None

        return temporal
    raise DecodeError(f"field type {t!r} is not supported", field=field.name)


def record_decoder(f: E1File) -> Callable[[bytes, int], list]:
    """Build a function that decodes one record (and takes its record number for error messages)."""
    decoders, offsets, names = [], [], []
    offset = 0
    for field, width in zip(f.fields, f.widths, strict=True):
        decoders.append(field_decoder(field, width))
        offsets.append(offset)
        names.append(field.name)
        offset += width
    pairs = list(zip(decoders, offsets, strict=True))

    def decode(rec: bytes, record: int) -> list:
        i = 0
        try:
            row = []
            for i in range(len(pairs)):
                dec, start = pairs[i]
                row.append(dec(rec, start))
            return row
        except FieldError as e:
            raise DecodeError(str(e), record=record, field=names[i], offset=offsets[i]) from None
        except (IndexError, struct.error, UnicodeDecodeError) as e:
            raise DecodeError(f"value does not decode: {e}", record=record, field=names[i], offset=offsets[i]) from None

    return decode
