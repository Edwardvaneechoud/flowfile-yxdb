"""Build small E2 files for tests, following the layout in FORMAT.md.

The value encoders mirror what Alteryx writes as far as the public files show; Snappy output is literal-only,
which every Snappy decoder must accept.
"""

from __future__ import annotations

import datetime as dt
import struct
from decimal import Decimal
from xml.sax.saxutils import quoteattr

MAGIC = b"Alteryx e2 Database file"
OLE_EPOCH = dt.date(1899, 12, 30)


def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def snappy_literal(data: bytes) -> bytes:
    """Raw Snappy block made only of literal elements (at most 60 bytes each)."""
    out = bytearray(varint(len(data)))
    for i in range(0, len(data), 60):
        chunk = data[i : i + 60]
        out.append((len(chunk) - 1) << 2)
        out += chunk
    return bytes(out)


class E2Builder:
    """Assemble header, metadata, blob blocks and record blocks into file bytes."""

    def __init__(self, fields: list[tuple]):
        lines = ["<RecordInfo>"]
        for f in fields:
            name, ftype, *rest = f
            attrs = f"name={quoteattr(name)} type={quoteattr(ftype)}"
            if rest and rest[0] is not None:
                attrs += f' size="{rest[0]}"'
            if len(rest) > 1 and rest[1] is not None:
                attrs += f' scale="{rest[1]}"'
            lines.append(f"  <Field {attrs} />")
        lines.append("</RecordInfo>\n")
        self.meta = "\n".join(lines).encode("utf-8")
        self.body = bytearray()

    @property
    def _next_offset(self) -> int:
        return 100 + len(self.meta) + len(self.body)

    def add_blob(self, value: bytes) -> int:
        """Add a 0x01 blob block; returns its file offset, which records reference."""
        offset = self._next_offset
        payload = b"\x0a" + snappy_literal(value)
        self.body += bytes([0x01]) + struct.pack("<II", len(payload), len(value)) + b"\0" * 16 + payload
        return offset

    def add_records(self, records: list[bytes], blob_flag: bool = False) -> None:
        """Add one 0x02 record block holding these records."""
        flag = 0x80000000 if blob_flag else 0
        content = bytearray(struct.pack("<II", len(records), (len(records[0]) | flag) if records else 0))
        for i, rec in enumerate(records):
            if i:
                content += struct.pack("<I", len(rec) | flag)
            content += rec
        content = struct.pack("<I", len(content) - 4) + content  # inner size = decompressed length - 8
        payload = b"\x0a" + snappy_literal(bytes(content))
        self.body += bytes([0x02]) + struct.pack("<I", len(payload)) + payload

    def build(self) -> bytes:
        header = MAGIC.ljust(64, b" ") + struct.pack("<II", 0x00440208, 0x40000001) + b"\0" * 24
        header += struct.pack("<I", len(self.meta))
        footer = b"\xff" * 8 + b"\0" * 28 + b"YXE2"
        return header + self.meta + bytes(self.body) + b"\x00" + footer


def write_e2(path, fields: list[tuple], blocks: list[list[bytes]]) -> str:
    b = E2Builder(fields)
    for records in blocks:
        b.add_records(records)
    path.write_bytes(b.build())
    return str(path)


INT_NULL = {"Byte": 0x47, "Int16": 0x45, "Int32": 0x49, "Int64": 0x4A}


def enc_int(v: int | None, ftype: str = "Int32") -> bytes:
    if v is None:
        return bytes([INT_NULL[ftype]])
    if v == 0:
        return b"\x06"
    if 0 < v <= 0xFF:
        return bytes([0x07, v])
    for prefix, width in ((0x08, 2), (0x09, 4), (0x0A, 8)):
        if -(1 << (8 * width - 1)) <= v < (1 << (8 * width - 1)):
            return bytes([prefix]) + v.to_bytes(width, "little", signed=True)
    raise OverflowError(v)


def enc_str(s: str | None) -> bytes:
    if s is None:
        return b"\x41"
    raw = s.encode("utf-8")
    if len(raw) <= 0x7F:
        return bytes([0x80 | len(raw)]) + raw
    return b"\x01" + struct.pack("<H", len(raw)) + raw


def enc_bool(v: bool | None) -> bytes:
    return b"\x43" if v is None else (b"\x15" if v else b"\x14")


def enc_double(v: float | None) -> bytes:
    if v is None:
        return b"\x48"
    if v == 0:
        return b"\x06"
    return b"\x0c" + struct.pack("<d", v)


def enc_float(v: float | None) -> bytes:
    if v is None:
        return b"\x4b"
    if v == 0:
        return b"\x06"
    return b"\x0b" + struct.pack("<f", v)


def enc_date(d: dt.date | None) -> bytes:
    if d is None:
        return b"\x4d"
    return b"\x0d" + (d - OLE_EPOCH).days.to_bytes(3, "little")


def enc_datetime(t: dt.datetime | None) -> bytes:
    if t is None:
        return b"\x4e"
    days = (t.date() - OLE_EPOCH).days
    centis = (t.hour * 3600 + t.minute * 60 + t.second) * 100 + t.microsecond // 10_000
    return b"\x0e" + ((days << 24) | centis).to_bytes(6, "little")


def enc_fixed_decimal(v: Decimal | None, scale: int) -> bytes:
    if v is None:
        return b"\x4c"
    digits = str(abs(int(v.scaleb(scale))))
    prefix = len(digits) - 1
    nbytes = prefix // 2 + 1
    packed = bytes.fromhex(digits.ljust(nbytes * 2, "0"))
    return bytes([0x04, prefix, (0x80 if v < 0 else 0) | scale]) + packed


def enc_binary_inline(v: bytes | None, long_prefix: int) -> bytes:
    if v is None:
        return b"\x43"
    if len(v) <= 0x7F:
        return bytes([0x80 | len(v)]) + v
    return bytes([long_prefix]) + struct.pack("<H", len(v)) + v
