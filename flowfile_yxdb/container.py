"""The E2 container: header, XML schema, block stream and record framing.

Layout (see FORMAT.md for the evidence behind each part)::

    [100-byte header] [UTF-8 <RecordInfo> XML] [block] [block] ... [0x00] [footer ending in "YXE2"]

Blocks start with a type byte: 0x02 record block, 0x01 blob (one large value), 0x03/0x04 spatial index (skipped).
"""

from __future__ import annotations

import mmap
import os
import struct
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass

from flowfile_yxdb._snappy import decompress_raw
from flowfile_yxdb.errors import DecodeError, NotYxdbError

MAGIC = b"Alteryx e2 Database file"
E1_MAGIC = b"Alteryx Database File"
HEADER_SIZE = 100
SNAPPY_MARKER = 0x0A
BLOB_FLAG = 0x80000000

BLOCK_END = 0x00
BLOCK_BLOB = 0x01
BLOCK_RECORDS = 0x02
SPATIAL_INDEX_BLOCKS = (0x03, 0x04)


@dataclass(frozen=True)
class Field:
    """One column of the file's schema, as Alteryx declares it in the metadata XML."""

    name: str
    type: str
    size: int | None = None
    scale: int | None = None


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def parse_schema(xml_text: str) -> list[Field]:
    """Read the <Field> entries of the metadata's <RecordInfo>."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise DecodeError(f"metadata is not valid XML: {e}") from e
    record_info = root if root.tag == "RecordInfo" else root.find(".//RecordInfo")
    if record_info is None:
        raise DecodeError("metadata has no <RecordInfo>")
    return [
        Field(
            name=f.attrib.get("name", ""),
            type=f.attrib.get("type", ""),
            size=_int_or_none(f.attrib.get("size")),
            scale=_int_or_none(f.attrib.get("scale")),
        )
        for f in record_info.findall("Field")
    ]


def is_e2(path: str | os.PathLike) -> bool:
    """True when the file starts with the AMP-engine (E2) magic."""
    with open(os.path.expanduser(path), "rb") as fh:
        return fh.read(len(MAGIC)) == MAGIC


class E2File:
    """An open E2 file, memory-mapped. Use as a context manager, or call ``close()``."""

    def __init__(self, path: str | os.PathLike):
        self.path = os.path.expanduser(path)
        self._fh = open(self.path, "rb")
        try:
            size = os.fstat(self._fh.fileno()).st_size
            head = self._fh.read(HEADER_SIZE)
            if not head.startswith(MAGIC):
                hint = ""
                if head.startswith(E1_MAGIC):
                    hint = " It is a classic-engine (E1) file; read it with the `yxdb` package."
                raise NotYxdbError(f"{self.path} is not an AMP-engine (E2) .yxdb file.{hint}")
            if size < HEADER_SIZE:
                raise DecodeError(f"file is {size} bytes, shorter than the {HEADER_SIZE}-byte header")
            self._data = mmap.mmap(self._fh.fileno(), 0, access=mmap.ACCESS_READ)
        except BaseException:
            self._fh.close()
            raise
        meta_len = struct.unpack_from("<I", self._data, 96)[0]
        meta_end = HEADER_SIZE + meta_len
        if meta_end > len(self._data):
            self.close()
            raise DecodeError(f"metadata length {meta_len} runs past the end of the file", offset=96)
        try:
            xml_text = self._data[HEADER_SIZE:meta_end].decode("utf-8")
        except UnicodeDecodeError as e:
            self.close()
            raise DecodeError(f"metadata is not UTF-8: {e}", offset=HEADER_SIZE) from e
        self.metadata_xml = xml_text
        self.fields = parse_schema(xml_text)
        self._data_start = meta_end

    def close(self) -> None:
        data = getattr(self, "_data", None)
        if data is not None:
            data.close()
            self._data = None
        self._fh.close()

    def __enter__(self) -> E2File:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _u32(self, offset: int) -> int:
        if offset + 4 > len(self._data):
            raise DecodeError("block header runs past the end of the file", offset=offset)
        return struct.unpack_from("<I", self._data, offset)[0]

    def _snappy_at(self, start: int, size: int) -> bytes:
        if start + size > len(self._data):
            raise DecodeError(f"block of {size} bytes runs past the end of the file", offset=start)
        if size < 1 or self._data[start] != SNAPPY_MARKER:
            raise DecodeError("block does not start with the 0x0A Snappy marker", offset=start)
        try:
            return decompress_raw(self._data[start + 1 : start + size])
        except ValueError as e:
            raise DecodeError(f"block does not decompress: {e}", offset=start) from e

    def record_blocks(self) -> Iterator[bytes]:
        """Yield the decompressed content of every 0x02 record block, in file order."""
        pos = self._data_start
        end = len(self._data)
        while pos < end:
            kind = self._data[pos]
            if kind == BLOCK_END:
                return
            size = self._u32(pos + 1)
            if kind == BLOCK_RECORDS:
                yield self._snappy_at(pos + 5, size)
                pos += 5 + size
            elif kind == BLOCK_BLOB:
                pos += 1 + 4 + 4 + 16 + size
            elif kind in SPATIAL_INDEX_BLOCKS:
                pos += 1 + 4 + size + 4
            else:
                raise DecodeError(f"unknown block type {kind:#04x}", offset=pos)
        raise DecodeError("block stream ends without the 0x00 end marker", offset=pos)

    def records(self) -> Iterator[bytes]:
        """Yield every record's bytes, in file order."""
        for block in self.record_blocks():
            yield from split_records(block)

    def blob(self, offset: int) -> bytes:
        """Decompress the one value held by the 0x01 blob block that starts at a file offset."""
        if offset >= len(self._data) or self._data[offset] != BLOCK_BLOB:
            raise DecodeError("blob reference does not point at a blob block", offset=offset)
        size = self._u32(offset + 1)
        return self._snappy_at(offset + 25, size)


def split_records(block: bytes) -> Iterator[bytes]:
    """Split one decompressed record block into records.

    Block layout: u32 inner size, u32 record count, u32 size of record 0, record 0, then for every further record a
    u32 size and the record. Bit 31 of a size marks a record that references blob blocks and is not part of the size.
    """
    if len(block) < 12:
        raise DecodeError(f"record block is {len(block)} bytes, shorter than its 12-byte header")
    count, size = struct.unpack_from("<II", block, 4)
    pos = 12
    for i in range(count):
        if i:
            if pos + 4 > len(block):
                raise DecodeError(f"record block ends before record {i} of {count}")
            size = struct.unpack_from("<I", block, pos)[0]
            pos += 4
        size &= ~BLOB_FLAG
        if pos + size > len(block):
            raise DecodeError(f"record {i} of {count} runs past the end of its block")
        yield block[pos : pos + size]
        pos += size
    if pos != len(block):
        raise DecodeError(f"record block has {len(block) - pos} bytes after its {count} records")
