"""Build small classic-engine (E1) files for tests, following the layout in FORMAT.md.

Blocks are written uncompressed (bit 31 of the length set), which E1 allows, so a test can cut the record stream
at any byte to exercise records that cross block boundaries.
"""

from __future__ import annotations

import datetime as dt
import struct
from xml.sax.saxutils import quoteattr

MAGIC = b"Alteryx Database File"
VAR_TYPES = {"V_String", "V_WString", "Blob", "SpatialObj"}


def xml_for(fields: list[tuple]) -> str:
    lines = ['<MetaInfo connection="Output"><RecordInfo>']
    for name, ftype, *rest in fields:
        attrs = f"name={quoteattr(name)} type={quoteattr(ftype)}"
        if rest and rest[0] is not None:
            attrs += f' size="{rest[0]}"'
        if len(rest) > 1 and rest[1] is not None:
            attrs += f' scale="{rest[1]}"'
        lines.append(f"<Field {attrs} />")
    lines.append("</RecordInfo></MetaInfo>")
    return "\n".join(lines)


def fixed_bytes(ftype: str, value, size: int | None = None) -> bytes:
    """The fixed-width part of one field: value bytes then a null-flag byte (Bool: 0, 1, 2)."""
    if ftype == "Bool":
        return bytes([2 if value is None else int(bool(value))])
    width = {
        "Byte": 1,
        "Int16": 2,
        "Int32": 4,
        "Int64": 8,
        "Float": 4,
        "Double": 8,
        "Date": 10,
        "DateTime": 19,
        "Time": 8,
    }.get(ftype)
    if ftype in ("String", "FixedDecimal"):
        width = size
    if ftype == "WString":
        width = size * 2
    if value is None:
        return b"\0" * width + b"\x01"
    if ftype == "Byte":
        raw = bytes([value])
    elif ftype in ("Int16", "Int32", "Int64"):
        raw = value.to_bytes(width, "little", signed=True)
    elif ftype == "Float":
        raw = struct.pack("<f", value)
    elif ftype == "Double":
        raw = struct.pack("<d", value)
    elif ftype == "Date":
        raw = value.isoformat().encode() if isinstance(value, dt.date) else value.encode()
    elif ftype == "DateTime":
        raw = value.strftime("%Y-%m-%d %H:%M:%S").encode() if isinstance(value, dt.datetime) else value.encode()
    elif ftype == "Time":
        raw = value.strftime("%H:%M:%S").encode() if isinstance(value, dt.time) else value.encode()
    elif ftype in ("String", "FixedDecimal"):
        raw = str(value).encode("latin-1")
    elif ftype == "WString":
        raw = value.encode("utf-16-le")
    else:
        raise ValueError(ftype)
    return raw.ljust(width, b"\0")[:width] + b"\x00"


def var_payload(ftype: str, value) -> bytes | None:
    if value is None:
        return None
    if ftype == "V_String":
        return value.encode("latin-1")
    if ftype == "V_WString":
        return value.encode("utf-16-le")
    return bytes(value)


def record_bytes(fields: list[tuple], values: list, force_offset: bool = False) -> bytes:
    """One record: the fixed part, then (if the schema has variable fields) a u32 length and the values."""
    slots, var_section, fixed = [], bytearray(), bytearray()
    for (_name, ftype, *rest), value in zip(fields, values, strict=True):
        if ftype in VAR_TYPES:
            slots.append((len(fixed), var_payload(ftype, value)))
            fixed += b"\0\0\0\0"
        else:
            fixed += fixed_bytes(ftype, value, rest[0] if rest else None)
    has_var = any(f[1] in VAR_TYPES for f in fields)
    if not has_var:
        return bytes(fixed)
    var_start = len(fixed) + 4
    for slot, payload in slots:
        if payload is None:
            word = 1
        elif not payload:
            word = 0
        elif len(payload) <= 3 and not force_offset:
            fixed[slot : slot + 4] = payload.ljust(3, b"\0") + bytes([0])
            fixed[slot + 3] |= len(payload) << 4
            continue
        else:
            word = var_start + len(var_section) - slot
            if len(payload) < 128:
                var_section += bytes([len(payload) << 1 | 1]) + payload
            else:
                var_section += struct.pack("<I", len(payload) * 2) + payload
        fixed[slot : slot + 4] = struct.pack("<I", word)
    return bytes(fixed) + struct.pack("<I", len(var_section)) + bytes(var_section)


def build_e1(
    fields: list[tuple],
    records: list[bytes],
    cut_every: int | None = None,
    trailing_blocks: list[bytes] = (),
    header_count: int | None = None,
) -> bytes:
    """Assemble an E1 file. ``cut_every`` splits the record stream into blocks of that many bytes."""
    meta = xml_for(fields).encode("utf-16-le") + b"\0\0"
    stream = b"".join(records)
    step = cut_every or max(len(stream), 1)
    chunks = [stream[i : i + step] for i in range(0, len(stream), step)] or []
    body = bytearray()
    offsets = []
    data_start = 512 + len(meta)
    for chunk in list(chunks) + list(trailing_blocks):
        offsets.append(data_start + len(body))
        body += struct.pack("<I", len(chunk) | 0x80000000) + chunk
    block_index = data_start + len(body)
    index = struct.pack("<I", len(offsets)) + b"".join(struct.pack("<Q", o) for o in offsets)
    header = bytearray(512)
    header[: len(MAGIC)] = MAGIC
    struct.pack_into("<I", header, 80, len(meta) // 2)
    struct.pack_into("<Q", header, 96, block_index)
    struct.pack_into("<q", header, 104, len(records) if header_count is None else header_count)
    struct.pack_into("<I", header, 112, 1)
    return bytes(header) + meta + bytes(body) + index


def write_e1(path, fields: list[tuple], rows: list[list], **kwargs) -> str:
    path.write_bytes(build_e1(fields, [record_bytes(fields, r) for r in rows], **kwargs))
    return str(path)
