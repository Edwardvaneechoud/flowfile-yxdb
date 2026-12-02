"""Field decoding: turn one record's bytes into one value per field.

Every value starts with a prefix byte. Decoders return plain Python values in the form the column builder wants:
str, int, float, bool, bytes, Decimal; Date as days since 1970-01-01, DateTime as microseconds since 1970-01-01,
Time as nanoseconds since midnight. A record must decode to exactly its length; anything else raises.

Only the prefix bytes FORMAT.md lists for a type are accepted. A byte that no file has shown for that type raises,
so a misread field cannot pass as a null.
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from decimal import Decimal

from flowfile_yxdb.container import Field
from flowfile_yxdb.errors import DecodeError

# Alteryx counts days from 1899-12-30; Unix from 1970-01-01, 25569 days later.
OLE_TO_UNIX_DAYS = 25569
US_PER_DAY = 86_400_000_000

STRING_TYPES = {"String", "WString", "V_String", "V_WString"}
INT_WIDTHS = {"Byte": 1, "Int16": 2, "Int32": 4, "Int64": 8}
# Integer prefix -> number of value bytes. One byte is unsigned (0-255); two, four and eight bytes are signed.
INT_PREFIX_WIDTH = {0x06: 0, 0x07: 1, 0x08: 2, 0x09: 4, 0x0A: 8}
# A null is one byte, specific to the type.
TYPE_NULL = {
    "Bool": 0x43,
    "Int16": 0x45,
    "Byte": 0x47,
    "Double": 0x48,
    "Int32": 0x49,
    "Int64": 0x4A,
    "Float": 0x4B,
    "FixedDecimal": 0x4C,
    "Date": 0x4D,
    "DateTime": 0x4E,
    "Time": 0x4F,
}
BINARY_LONG_PREFIX = {"Blob": 0x02, "SpatialObj": 0x03}
STRING_NULL = 0x41
BINARY_NULLS = (0x41, 0x43)
ZERO = 0x06

Decoder = Callable[[bytes, int], tuple[object, int]]


class _FieldError(Exception):
    pass


def _string_decoder(blob: Callable[[int], bytes]) -> Decoder:
    def dec(rec: bytes, p: int):
        b = rec[p]
        if b & 0x80:
            n = b & 0x7F
            end = p + 1 + n
            raw = rec[p + 1 : end]
        elif b == STRING_NULL:
            return None, p + 1
        elif b == 0x01:
            n = rec[p + 1] | (rec[p + 2] << 8)
            end = p + 3 + n
            raw = rec[p + 3 : end]
        elif b == 0x11:
            # The whole blob block is the value; the reference is its file offset, as for Blob and SpatialObj.
            raw = blob(struct.unpack_from("<Q", rec, p + 1)[0])
            end = p + 9
        else:
            raise _FieldError(f"unknown string prefix {b:#04x}")
        if end > len(rec):
            raise _FieldError("string runs past the end of the record")
        try:
            return raw.decode("utf-8"), end
        except UnicodeDecodeError as e:
            raise _FieldError(f"string is not UTF-8: {e}") from e

    return dec


def _binary_decoder(ftype: str, blob: Callable[[int], bytes]) -> Decoder:
    long_prefix = BINARY_LONG_PREFIX[ftype]
    ref_prefix = long_prefix | 0x10

    def dec(rec: bytes, p: int):
        b = rec[p]
        if b & 0x80:
            end = p + 1 + (b & 0x7F)
            value = rec[p + 1 : end]
        elif b in BINARY_NULLS:
            return None, p + 1
        elif b == long_prefix:
            n = rec[p + 1] | (rec[p + 2] << 8)
            end = p + 3 + n
            value = rec[p + 3 : end]
        elif b == ref_prefix:
            offset = struct.unpack_from("<Q", rec, p + 1)[0]
            return blob(offset), p + 9
        else:
            raise _FieldError(f"unknown {ftype} prefix {b:#04x}")
        if end > len(rec):
            raise _FieldError(f"{ftype} runs past the end of the record")
        return bytes(value), end

    return dec


def _int_decoder(ftype: str) -> Decoder:
    max_width = INT_WIDTHS[ftype]
    type_null = TYPE_NULL[ftype]

    def dec(rec: bytes, p: int):
        b = rec[p]
        if b == type_null:
            return None, p + 1
        n = INT_PREFIX_WIDTH.get(b)
        if n is None:
            raise _FieldError(f"prefix {b:#04x} is not a {ftype}")
        if n > max_width:
            raise _FieldError(f"prefix {b:#04x} is not a {ftype} width")
        end = p + 1 + n
        if end > len(rec):
            raise _FieldError(f"{ftype} runs past the end of the record")
        return int.from_bytes(rec[p + 1 : end], "little", signed=n >= 2), end

    return dec


def _bool(rec: bytes, p: int):
    b = rec[p]
    if b == 0x15:
        return True, p + 1
    if b == 0x14:
        return False, p + 1
    if b == TYPE_NULL["Bool"]:
        return None, p + 1
    raise _FieldError(f"prefix {b:#04x} is not a Bool")


def _ieee_decoder(ftype: str) -> Decoder:
    """Double and Float: 0x06 is 0.0, otherwise a prefix and the full IEEE 754 little-endian value."""
    if ftype == "Double":
        prefix, width, fmt, nulls = 0x0C, 8, "<d", (0x48, 0x4C)
    else:
        prefix, width, fmt, nulls = 0x0B, 4, "<f", (0x4B,)

    def dec(rec: bytes, p: int):
        b = rec[p]
        if b == ZERO:
            return 0.0, p + 1
        if b in nulls:
            return None, p + 1
        if b != prefix:
            raise _FieldError(f"prefix {b:#04x} is not a {ftype}")
        end = p + 1 + width
        if end > len(rec):
            raise _FieldError(f"{ftype} runs past the end of the record")
        return struct.unpack_from(fmt, rec, p + 1)[0], end

    return dec


def _fixed_uint(rec: bytes, p: int, prefix: int, nbytes: int, ftype: str):
    """Unsigned value of a fixed byte count after its prefix; returns (value or None, end)."""
    b = rec[p]
    if b == TYPE_NULL[ftype]:
        return None, p + 1
    if b != prefix:
        raise _FieldError(f"prefix {b:#04x} is not a {ftype}")
    end = p + 1 + nbytes
    if end > len(rec):
        raise _FieldError(f"{ftype} runs past the end of the record")
    return int.from_bytes(rec[p + 1 : end], "little"), end


def _date(rec: bytes, p: int):
    days, end = _fixed_uint(rec, p, 0x0D, 3, "Date")
    return (None if days is None else days - OLE_TO_UNIX_DAYS), end


def _datetime(rec: bytes, p: int):
    raw, end = _fixed_uint(rec, p, 0x0E, 6, "DateTime")
    if raw is None:
        return None, end
    days, centis = raw >> 24, raw & 0xFFFFFF
    return (days - OLE_TO_UNIX_DAYS) * US_PER_DAY + centis * 10_000, end


def _time(rec: bytes, p: int):
    # Not seen in any public file: the encoding is extrapolated from DateTime's time part (see FORMAT.md).
    centis, end = _fixed_uint(rec, p, 0x0F, 3, "Time")
    return (None if centis is None else centis * 10_000_000), end


def _fixed_decimal(rec: bytes, p: int):
    """Packed BCD: 0x04, digit-count prefix, sign/scale byte, then two digits per byte."""
    b = rec[p]
    if b == TYPE_NULL["FixedDecimal"]:
        return None, p + 1
    if b != 0x04:
        raise _FieldError(f"prefix {b:#04x} is not a FixedDecimal")
    prefix, sign_scale = rec[p + 1], rec[p + 2]
    nbytes = prefix // 2 + 1
    end = p + 3 + nbytes
    if end > len(rec):
        raise _FieldError("FixedDecimal runs past the end of the record")
    digits = rec[p + 3 : end].hex()[: prefix + 1]
    if not digits.isdigit():
        raise _FieldError(f"FixedDecimal digits {digits!r} are not BCD")
    value = Decimal(int(digits)).scaleb(-(sign_scale & 0x7F))
    return (-value if sign_scale & 0x80 else value), end


def field_decoder(field: Field, blob: Callable[[int], bytes]) -> Decoder:
    t = field.type
    if t in STRING_TYPES:
        return _string_decoder(blob)
    if t in BINARY_LONG_PREFIX:
        return _binary_decoder(t, blob)
    if t in INT_WIDTHS:
        return _int_decoder(t)
    if t in ("Double", "Float"):
        return _ieee_decoder(t)
    simple = {"Bool": _bool, "Date": _date, "DateTime": _datetime, "Time": _time, "FixedDecimal": _fixed_decimal}
    if t in simple:
        return simple[t]
    raise DecodeError(f"field type {t!r} is not supported", field=field.name)


def record_decoder(fields: list[Field], blob: Callable[[int], bytes]) -> Callable[[bytes, int], list]:
    """Build a function that decodes one record (and takes its record number for error messages)."""
    decoders = [field_decoder(f, blob) for f in fields]
    names = [f.name for f in fields]
    count = len(decoders)

    def decode(rec: bytes, record: int) -> list:
        row = []
        p = 0
        size = len(rec)
        i = 0
        try:
            for i in range(count):
                if p == size:
                    # A record may stop early: the fields it leaves out are null.
                    row.extend([None] * (count - i))
                    return row
                value, p = decoders[i](rec, p)
                row.append(value)
        except _FieldError as e:
            raise DecodeError(str(e), record=record, field=names[i], offset=p) from None
        except (IndexError, struct.error):
            message = "value runs past the end of the record"
            raise DecodeError(message, record=record, field=names[i], offset=p) from None
        if p != size:
            raise DecodeError(f"{size - p} bytes left after the last field", record=record, offset=p)
        return row

    return decode
