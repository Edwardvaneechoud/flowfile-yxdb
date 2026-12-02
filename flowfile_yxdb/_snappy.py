"""Raw-block Snappy decompression, the compression E2 record and blob blocks use.

The compiled decoder in _speedups is used when it is built; the pure-Python one below is the fallback and the
reference the tests compare it against.
"""

from __future__ import annotations

from flowfile_yxdb import _accel


def decompress_raw_py(buf: bytes | memoryview) -> bytes:
    """Decompress one raw Snappy block: a varint uncompressed length, then literal and copy elements."""
    buf = bytes(buf)
    pos, expected, shift = 0, 0, 0
    while True:
        if pos >= len(buf):
            raise ValueError("snappy: truncated length varint")
        b = buf[pos]
        pos += 1
        expected |= (b & 0x7F) << shift
        shift += 7
        if b < 0x80:
            break
    out = bytearray()
    end = len(buf)
    while pos < end:
        tag = buf[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:
            length = tag >> 2
            if length >= 60:
                extra = length - 59
                length = int.from_bytes(buf[pos : pos + extra], "little")
                pos += extra
            length += 1
            if pos + length > end:
                raise ValueError("snappy: literal runs past the end of the block")
            out += buf[pos : pos + length]
            pos += length
            continue
        if kind == 1:
            length = ((tag >> 2) & 7) + 4
            offset = ((tag >> 5) << 8) | buf[pos]
            pos += 1
        elif kind == 2:
            length = (tag >> 2) + 1
            offset = int.from_bytes(buf[pos : pos + 2], "little")
            pos += 2
        else:
            length = (tag >> 2) + 1
            offset = int.from_bytes(buf[pos : pos + 4], "little")
            pos += 4
        if offset == 0 or offset > len(out):
            raise ValueError(f"snappy: copy offset {offset} outside the {len(out)} bytes decoded so far")
        start = len(out) - offset
        if offset >= length:
            out += out[start : start + length]
        else:
            chunk = bytes(out[start:])
            reps, rest = divmod(length, offset)
            out += chunk * reps + chunk[:rest]
    if len(out) != expected:
        raise ValueError(f"snappy: decoded {len(out)} bytes, the block says {expected}")
    return bytes(out)


def decompress_raw(buf: bytes | memoryview) -> bytes:
    """Decompress one raw Snappy block, compiled when the extension is built."""
    if _accel.speedups is not None:
        return _accel.speedups.decompress_raw(bytes(buf))
    return decompress_raw_py(buf)
