# cython: language_level=3, boundscheck=False, wraparound=False, initializedcheck=False, cdivision=True
"""Compiled hot paths. E2: Snappy decompression and whole-block record decoding. E1: LZF and record decoding.

Mirrors _snappy.py and decode.py, which stay the reference: the tests run both on the same files, and FORMAT.md
explains each rule. Values come out in the same physical form (Date as days since 1970, DateTime as microseconds,
Time as nanoseconds) and errors carry the same messages.
"""

from cpython.bytes cimport PyBytes_AS_STRING, PyBytes_FromStringAndSize
from cpython.unicode cimport PyUnicode_DecodeLatin1, PyUnicode_DecodeUTF8, PyUnicode_DecodeUTF16
from libc.stdint cimport int64_t, uint8_t, uint32_t, uint64_t
from libc.stdlib cimport free, malloc, realloc
from libc.string cimport memchr, memcpy

from decimal import Decimal

KINDS = {
    "String": 1, "WString": 1, "V_String": 1, "V_WString": 1, "Blob": 2, "SpatialObj": 3,
    "Byte": 4, "Int16": 5, "Int32": 6, "Int64": 7, "Bool": 8, "Double": 9, "Float": 10,
    "Date": 11, "DateTime": 12, "Time": 13, "FixedDecimal": 14,
}
cdef enum:
    K_STRING = 1
    K_BLOB = 2
    K_SPATIAL = 3
    K_BYTE = 4
    K_INT16 = 5
    K_INT32 = 6
    K_INT64 = 7
    K_BOOL = 8
    K_DOUBLE = 9
    K_FLOAT = 10
    K_DATE = 11
    K_DATETIME = 12
    K_TIME = 13
    K_FIXED = 14

cdef int64_t OLE_TO_UNIX_DAYS = 25569
cdef int64_t US_PER_DAY = 86400000000


cdef inline uint64_t read_uint(const uint8_t* p, Py_ssize_t n) noexcept nogil:
    cdef uint64_t v = 0
    cdef Py_ssize_t i
    for i in range(n):
        v |= (<uint64_t>p[i]) << (8 * i)
    return v


cdef inline int64_t read_int(const uint8_t* p, Py_ssize_t n) noexcept nogil:
    cdef uint64_t v = read_uint(p, n)
    if n < 8 and (v >> (8 * n - 1)) & 1:
        v |= (~(<uint64_t>0)) << (8 * n)
    return <int64_t>v


def decompress_raw(const uint8_t[::1] src):
    """Decompress one raw Snappy block."""
    cdef Py_ssize_t n = src.shape[0]
    cdef Py_ssize_t pos = 0, outpos = 0, length, offset, i, extra, cap
    cdef uint64_t expected = 0
    cdef int shift = 0
    cdef uint8_t b, tag
    while True:
        if pos >= n:
            raise ValueError("snappy: truncated length varint")
        b = src[pos]
        pos += 1
        expected |= (<uint64_t>(b & 0x7F)) << shift
        shift += 7
        if b < 0x80:
            break
        if shift > 35:
            raise ValueError("snappy: length varint is too long")
    cap = <Py_ssize_t>expected
    out = PyBytes_FromStringAndSize(NULL, cap)
    cdef uint8_t* dst = <uint8_t*>PyBytes_AS_STRING(out)
    while pos < n:
        tag = src[pos]
        pos += 1
        if (tag & 3) == 0:
            length = tag >> 2
            if length >= 60:
                extra = length - 59
                if pos + extra > n:
                    raise ValueError("snappy: literal length runs past the end of the block")
                length = <Py_ssize_t>read_uint(&src[pos], extra)
                pos += extra
            length += 1
            if pos + length > n:
                raise ValueError("snappy: literal runs past the end of the block")
            if outpos + length > cap:
                raise ValueError(f"snappy: output is longer than the {cap} bytes the block says")
            memcpy(dst + outpos, &src[pos], length)
            pos += length
            outpos += length
            continue
        if (tag & 3) == 1:
            if pos + 1 > n:
                raise ValueError("snappy: copy runs past the end of the block")
            length = ((tag >> 2) & 7) + 4
            offset = ((tag >> 5) << 8) | src[pos]
            pos += 1
        elif (tag & 3) == 2:
            if pos + 2 > n:
                raise ValueError("snappy: copy runs past the end of the block")
            length = (tag >> 2) + 1
            offset = <Py_ssize_t>read_uint(&src[pos], 2)
            pos += 2
        else:
            if pos + 4 > n:
                raise ValueError("snappy: copy runs past the end of the block")
            length = (tag >> 2) + 1
            offset = <Py_ssize_t>read_uint(&src[pos], 4)
            pos += 4
        if offset == 0 or offset > outpos:
            raise ValueError(f"snappy: copy offset {offset} outside the {outpos} bytes decoded so far")
        if outpos + length > cap:
            raise ValueError(f"snappy: output is longer than the {cap} bytes the block says")
        if offset >= length:
            memcpy(dst + outpos, dst + outpos - offset, length)
        else:
            for i in range(length):
                dst[outpos + i] = dst[outpos - offset + i]
        outpos += length
    if outpos != cap:
        raise ValueError(f"snappy: decoded {outpos} bytes, the block says {cap}")
    return out


def decode_block(const uint8_t[::1] block, const uint8_t[::1] kinds, list names, list columns,
                 Py_ssize_t first_record, blob, error_cls):
    """Decode every record of one decompressed record block, appending each field's value to columns[field].

    Returns the number of records. Raises error_cls (DecodeError) at the first byte that does not fit.
    """
    cdef Py_ssize_t block_size = block.shape[0]
    cdef Py_ssize_t nfields = kinds.shape[0]
    if block_size < 12:
        raise error_cls(f"record block is {block_size} bytes, shorter than its 12-byte header")
    cdef const uint8_t* base = &block[0]
    cdef uint32_t count = <uint32_t>read_uint(base + 4, 4)
    cdef Py_ssize_t rsize = <Py_ssize_t>read_uint(base + 8, 4)
    cdef Py_ssize_t pos = 12, r, j, p, n, start, maxw
    cdef const uint8_t* rec
    cdef uint8_t b, kind, tnull, ibase, long_prefix
    cdef uint64_t u
    cdef int64_t iv
    cdef double d
    cdef float fl
    cdef uint32_t u32
    cdef list col
    cdef str tname

    for r in range(count):
        if r:
            if pos + 4 > block_size:
                raise error_cls(f"record block ends before record {r} of {count}")
            rsize = <Py_ssize_t>read_uint(base + pos, 4)
            pos += 4
        rsize &= 0x7FFFFFFF
        if pos + rsize > block_size:
            raise error_cls(f"record {r} of {count} runs past the end of its block")
        rec = base + pos
        p = 0
        for j in range(nfields):
            col = <list>columns[j]
            if p == rsize:
                col.append(None)  # a record may stop early: the fields it leaves out are null
                continue
            kind = kinds[j]
            b = rec[p]

            if kind == K_STRING:
                if b & 0x80:
                    n = b & 0x7F
                    start = p + 1
                elif b == 0x41:
                    col.append(None)
                    p += 1
                    continue
                elif b == 0x01:
                    if p + 3 > rsize:
                        raise error_cls("value runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                    n = rec[p + 1] | (rec[p + 2] << 8)
                    start = p + 3
                elif b == 0x11:
                    if p + 9 > rsize:
                        raise error_cls("value runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                    raw = blob(read_uint(rec + p + 1, 8))  # the whole blob block is the value
                    try:
                        col.append(raw.decode("utf-8"))
                    except UnicodeDecodeError as e:
                        raise error_cls(f"string is not UTF-8: {e}", record=first_record + r, field=names[j], offset=p) from None
                    p += 9
                    continue
                else:
                    raise error_cls(f"unknown string prefix {b:#04x}", record=first_record + r, field=names[j], offset=p)
                if start + n > rsize:
                    raise error_cls("string runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                try:
                    col.append(PyUnicode_DecodeUTF8(<const char*>(rec + start), n, "strict"))
                except UnicodeDecodeError as e:
                    raise error_cls(f"string is not UTF-8: {e}", record=first_record + r, field=names[j], offset=p) from None
                p = start + n

            elif kind == K_BLOB or kind == K_SPATIAL:
                if kind == K_BLOB:
                    tname, long_prefix = "Blob", 0x02
                else:
                    tname, long_prefix = "SpatialObj", 0x03
                if b & 0x80:
                    n = b & 0x7F
                    start = p + 1
                elif b == 0x41 or b == 0x43:
                    col.append(None)
                    p += 1
                    continue
                elif b == long_prefix:
                    if p + 3 > rsize:
                        raise error_cls("value runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                    n = rec[p + 1] | (rec[p + 2] << 8)
                    start = p + 3
                elif b == (long_prefix | 0x10):
                    if p + 9 > rsize:
                        raise error_cls("value runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                    col.append(blob(<Py_ssize_t>read_uint(rec + p + 1, 8)))
                    p += 9
                    continue
                else:
                    raise error_cls(f"unknown {tname} prefix {b:#04x}", record=first_record + r, field=names[j], offset=p)
                if start + n > rsize:
                    raise error_cls(f"{tname} runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                col.append(PyBytes_FromStringAndSize(<const char*>(rec + start), n))
                p = start + n

            elif kind == K_BYTE or kind == K_INT16 or kind == K_INT32 or kind == K_INT64:
                if kind == K_BYTE:
                    tnull, maxw, tname = 0x47, 1, "Byte"
                elif kind == K_INT16:
                    tnull, maxw, tname = 0x45, 2, "Int16"
                elif kind == K_INT32:
                    tnull, maxw, tname = 0x49, 4, "Int32"
                else:
                    tnull, maxw, tname = 0x4A, 8, "Int64"
                if b == tnull:
                    col.append(None)
                    p += 1
                    continue
                if b == 0x06:
                    n = 0
                elif b == 0x07:
                    n = 1
                elif b == 0x08:
                    n = 2
                elif b == 0x09:
                    n = 4
                elif b == 0x0A:
                    n = 8
                else:
                    raise error_cls(f"prefix {b:#04x} is not a {tname}", record=first_record + r, field=names[j], offset=p)
                if n > maxw:
                    raise error_cls(f"prefix {b:#04x} is not a {tname} width", record=first_record + r, field=names[j], offset=p)
                if p + 1 + n > rsize:
                    raise error_cls(f"{tname} runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                if n == 0:
                    col.append(0)
                elif n == 1:
                    col.append(rec[p + 1])  # one byte is unsigned
                else:
                    col.append(read_int(rec + p + 1, n))
                p += 1 + n

            elif kind == K_BOOL:
                if b == 0x15:
                    col.append(True)
                elif b == 0x14:
                    col.append(False)
                elif b == 0x43:
                    col.append(None)
                else:
                    raise error_cls(f"prefix {b:#04x} is not a Bool", record=first_record + r, field=names[j], offset=p)
                p += 1

            elif kind == K_DOUBLE or kind == K_FLOAT:
                if kind == K_DOUBLE:
                    ibase, n, tname = 0x0C, 8, "Double"
                else:
                    ibase, n, tname = 0x0B, 4, "Float"
                if b == 0x06:
                    col.append(0.0)
                    p += 1
                    continue
                if (kind == K_DOUBLE and (b == 0x48 or b == 0x4C)) or (kind == K_FLOAT and b == 0x4B):
                    col.append(None)
                    p += 1
                    continue
                if b != ibase:
                    raise error_cls(f"prefix {b:#04x} is not a {tname}", record=first_record + r, field=names[j], offset=p)
                if p + 1 + n > rsize:
                    raise error_cls(f"{tname} runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                u = read_uint(rec + p + 1, n)
                if kind == K_DOUBLE:
                    memcpy(&d, &u, 8)
                    col.append(d)
                else:
                    u32 = <uint32_t>u
                    memcpy(&fl, &u32, 4)
                    col.append(<double>fl)
                p += 1 + n

            elif kind == K_DATE or kind == K_DATETIME or kind == K_TIME:
                if kind == K_DATE:
                    ibase, tnull, n, tname = 0x0D, 0x4D, 3, "Date"
                elif kind == K_DATETIME:
                    ibase, tnull, n, tname = 0x0E, 0x4E, 6, "DateTime"
                else:
                    ibase, tnull, n, tname = 0x0F, 0x4F, 3, "Time"
                if b == tnull:
                    col.append(None)
                    p += 1
                    continue
                if b != ibase:
                    raise error_cls(f"prefix {b:#04x} is not a {tname}", record=first_record + r, field=names[j], offset=p)
                if p + 1 + n > rsize:
                    raise error_cls(f"{tname} runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                u = read_uint(rec + p + 1, n)
                if kind == K_DATE:
                    col.append(<int64_t>u - OLE_TO_UNIX_DAYS)
                elif kind == K_DATETIME:
                    col.append((<int64_t>(u >> 24) - OLE_TO_UNIX_DAYS) * US_PER_DAY + <int64_t>(u & 0xFFFFFF) * 10000)
                else:
                    col.append(<int64_t>u * 10000000)
                p += 1 + n

            elif kind == K_FIXED:
                if b == 0x4C:
                    col.append(None)
                    p += 1
                    continue
                if b != 0x04:
                    raise error_cls(f"prefix {b:#04x} is not a FixedDecimal", record=first_record + r, field=names[j], offset=p)
                if p + 3 > rsize:
                    raise error_cls("value runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                n = rec[p + 1] // 2 + 1
                if p + 3 + n > rsize:
                    raise error_cls("FixedDecimal runs past the end of the record", record=first_record + r, field=names[j], offset=p)
                digits = PyBytes_FromStringAndSize(<const char*>(rec + p + 3), n).hex()[: rec[p + 1] + 1]
                if not digits.isdigit():
                    raise error_cls(f"FixedDecimal digits {digits!r} are not BCD", record=first_record + r, field=names[j], offset=p)
                value = Decimal(int(digits)).scaleb(-(rec[p + 2] & 0x7F))
                col.append(-value if rec[p + 2] & 0x80 else value)
                p += 3 + n

            else:
                raise error_cls(f"field kind {kind} is not supported", field=names[j])

        if p != rsize:
            raise error_cls(f"{rsize - p} bytes left after the last field", record=first_record + r, offset=p)
        pos += rsize
    if pos != block_size:
        raise error_cls(f"record block has {block_size - pos} bytes after its {count} records")
    return count


# -- E1 (classic engine) ------------------------------------------------------------------------------------------
# Mirrors e1.py. Date, DateTime and Time text that the fast path cannot parse, and every FixedDecimal, go through
# the pure-Python decoder (the ``slow`` callback), so both paths accept and reject exactly the same values.

E1_KINDS = {
    "V_String": 1, "V_WString": 2, "Blob": 3, "SpatialObj": 3, "Byte": 4, "Int16": 5, "Int32": 6, "Int64": 7,
    "Bool": 8, "Double": 9, "Float": 10, "Date": 11, "DateTime": 12, "Time": 13, "FixedDecimal": 14,
    "String": 15, "WString": 16,
}
cdef enum:
    E1_VSTRING = 1
    E1_VWSTRING = 2
    E1_BINARY = 3
    E1_BYTE = 4
    E1_INT16 = 5
    E1_INT32 = 6
    E1_INT64 = 7
    E1_BOOL = 8
    E1_DOUBLE = 9
    E1_FLOAT = 10
    E1_DATE = 11
    E1_DATETIME = 12
    E1_TIME = 13
    E1_FIXED = 14
    E1_STRING = 15
    E1_WSTRING = 16


def lzf_decompress(const uint8_t[::1] src):
    """Decompress one LZF block (liblzf format)."""
    cdef Py_ssize_t n = src.shape[0], ip = 0, op = 0, cap = n * 4 + 1024, length, ref, i
    cdef uint8_t ctrl
    cdef uint8_t* out = <uint8_t*>malloc(cap)
    cdef uint8_t* grown
    if out == NULL:
        raise MemoryError()
    try:
        while ip < n:
            ctrl = src[ip]
            ip += 1
            if ctrl < 32:
                length = ctrl + 1
                if ip + length > n:
                    raise ValueError("lzf: literal runs past the end of the block")
            else:
                length = ctrl >> 5
                if length == 7:
                    if ip >= n:
                        raise ValueError("lzf: truncated length")
                    length += src[ip]
                    ip += 1
                if ip >= n:
                    raise ValueError("lzf: truncated back-reference")
                ref = op - ((ctrl & 0x1F) << 8) - 1 - src[ip]
                ip += 1
                if ref < 0:
                    raise ValueError("lzf: back-reference before the start of the block")
                length += 2
            while op + length > cap:
                cap *= 2
                grown = <uint8_t*>realloc(out, cap)
                if grown == NULL:
                    raise MemoryError()
                out = grown
            if ctrl < 32:
                memcpy(out + op, &src[ip], length)
                ip += length
            else:
                for i in range(length):  # byte by byte: the reference may overlap what it produces
                    out[op + i] = out[ref + i]
            op += length
        return PyBytes_FromStringAndSize(<const char*>out, op)
    finally:
        free(out)


cdef inline bint read_digits(const uint8_t* p, int n, int* value) noexcept nogil:
    cdef int v = 0, i
    for i in range(n):
        if p[i] < 48 or p[i] > 57:
            return False
        v = v * 10 + (p[i] - 48)
    value[0] = v
    return True


cdef inline int64_t days_from_civil(int64_t y, int m, int d) noexcept nogil:
    """Days since 1970-01-01 (Howard Hinnant's algorithm; C division)."""
    cdef int64_t era, yoe, doy, doe
    if m <= 2:
        y -= 1
    era = (y if y >= 0 else y - 399) / 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) / 5 + d - 1
    doe = yoe * 365 + yoe / 4 - yoe / 100 + doy
    return era * 146097 + doe - 719468


cdef inline bint parse_date(const uint8_t* p, int64_t* days) noexcept nogil:
    """YYYY-MM-DD with a real calendar date; anything else returns False (the caller falls back to Python)."""
    cdef int y, m, d, dim
    if p[4] != 45 or p[7] != 45:
        return False
    if not (read_digits(p, 4, &y) and read_digits(p + 5, 2, &m) and read_digits(p + 8, 2, &d)):
        return False
    if y < 1 or m < 1 or m > 12 or d < 1:
        return False
    if m == 2:
        dim = 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28
    elif m == 4 or m == 6 or m == 9 or m == 11:
        dim = 30
    else:
        dim = 31
    if d > dim:
        return False
    days[0] = days_from_civil(y, m, d)
    return True


cdef inline bint parse_clock(const uint8_t* p, int64_t* seconds) noexcept nogil:
    """HH:MM:SS within a day; anything else returns False."""
    cdef int h, mi, s
    if p[2] != 58 or p[5] != 58:
        return False
    if not (read_digits(p, 2, &h) and read_digits(p + 3, 2, &mi) and read_digits(p + 6, 2, &s)):
        return False
    if h > 23 or mi > 59 or s > 59:
        return False
    seconds[0] = (h * 60 + mi) * 60 + s
    return True


def decode_e1_records(const uint8_t[::1] buf, Py_ssize_t pos, Py_ssize_t remaining, const uint8_t[::1] kinds,
                      const int[::1] widths, Py_ssize_t fixed, bint has_var, list columns, Py_ssize_t first_record,
                      list names, slow, error_cls):
    """Decode complete records from ``buf`` starting at ``pos``, at most ``remaining``, into ``columns``.

    Returns (position after the last complete record, number of records). A record cut off by the end of ``buf``
    is left for the next call.
    """
    cdef Py_ssize_t size = buf.shape[0], head = fixed + (4 if has_var else 0), n = 0, end, rlen, start, j
    cdef Py_ssize_t nfields = kinds.shape[0], flag, at, length, tiny
    cdef const uint8_t* base
    cdef const uint8_t* rec
    cdef const uint8_t* ptr
    cdef const void* hit
    cdef uint8_t kind, b
    cdef uint64_t word
    cdef int64_t days, secs
    cdef double dv
    cdef float fv
    cdef uint32_t u32
    cdef int byteorder
    cdef list col
    if size == 0:
        return pos, 0
    base = &buf[0]
    while n < remaining and size - pos >= head:
        end = pos + head + (<Py_ssize_t>read_uint(base + pos + fixed, 4) if has_var else 0)
        if end > size:
            break
        rec = base + pos
        rlen = end - pos
        record = first_record + n
        rec_obj = None
        start = 0
        for j in range(nfields):
            col = <list>columns[j]
            kind = kinds[j]
            flag = widths[j] - 1

            if kind == E1_VSTRING or kind == E1_VWSTRING or kind == E1_BINARY:
                word = read_uint(rec + start, 4)
                if word == 0:
                    col.append("" if kind != E1_BINARY else b"")
                elif word == 1:
                    col.append(None)
                elif word & 0x80000000:
                    raise error_cls(f"variable-length slot {word:#010x} has bit 31 set", record=record, field=names[j], offset=start)
                else:
                    tiny = <Py_ssize_t>(word >> 28)
                    if tiny:
                        ptr = rec + start
                        length = tiny
                    else:
                        at = start + <Py_ssize_t>word
                        if at >= rlen:
                            raise error_cls("variable-length offset points past the end of the record", record=record, field=names[j], offset=start)
                        if rec[at] & 1:
                            length = rec[at] >> 1
                            at += 1
                        else:
                            if at + 4 > rlen:
                                raise error_cls("variable-length value runs past the end of the record", record=record, field=names[j], offset=start)
                            length = <Py_ssize_t>(read_uint(rec + at, 4) // 2)
                            at += 4
                        if at + length > rlen:
                            raise error_cls("variable-length value runs past the end of the record", record=record, field=names[j], offset=start)
                        ptr = rec + at
                    if kind == E1_VSTRING:
                        col.append(PyUnicode_DecodeLatin1(<const char*>ptr, length, NULL))
                    elif kind == E1_VWSTRING:
                        byteorder = -1
                        try:
                            col.append(PyUnicode_DecodeUTF16(<const char*>ptr, length, "strict", &byteorder))
                        except UnicodeDecodeError as e:
                            raise error_cls(f"value does not decode: {e}", record=record, field=names[j], offset=start) from None
                    else:
                        col.append(PyBytes_FromStringAndSize(<const char*>ptr, length))

            elif kind == E1_BOOL:
                b = rec[start]
                if b > 2:
                    raise error_cls(f"byte {b:#04x} is not a Bool", record=record, field=names[j], offset=start)
                col.append(None if b == 2 else b == 1)

            elif rec[start + flag]:
                col.append(None)  # every remaining type ends in a null-flag byte

            elif kind == E1_BYTE:
                col.append(rec[start])
            elif kind == E1_INT16 or kind == E1_INT32 or kind == E1_INT64:
                col.append(read_int(rec + start, flag))
            elif kind == E1_DOUBLE:
                word = read_uint(rec + start, 8)
                memcpy(&dv, &word, 8)
                col.append(dv)
            elif kind == E1_FLOAT:
                u32 = <uint32_t>read_uint(rec + start, 4)
                memcpy(&fv, &u32, 4)
                col.append(<double>fv)

            elif kind == E1_STRING:
                hit = memchr(rec + start, 0, flag)
                length = (<const uint8_t*>hit - (rec + start)) if hit != NULL else flag
                col.append(PyUnicode_DecodeLatin1(<const char*>(rec + start), length, NULL))
            elif kind == E1_WSTRING:
                length = 0
                while length + 1 < flag and not (rec[start + length] == 0 and rec[start + length + 1] == 0):
                    length += 2
                byteorder = -1
                try:
                    col.append(PyUnicode_DecodeUTF16(<const char*>(rec + start), length, "strict", &byteorder))
                except UnicodeDecodeError as e:
                    raise error_cls(f"value does not decode: {e}", record=record, field=names[j], offset=start) from None

            elif kind == E1_DATE and parse_date(rec + start, &days):
                col.append(days)
            elif kind == E1_DATETIME and rec[start + 10] == 32 and parse_date(rec + start, &days) and parse_clock(rec + start + 11, &secs):
                col.append((days * 86400 + secs) * 1000000)
            elif kind == E1_TIME and parse_clock(rec + start, &secs):
                col.append(secs * 1000000000)
            else:
                if rec_obj is None:
                    rec_obj = PyBytes_FromStringAndSize(<const char*>rec, rlen)
                col.append(slow(j, rec_obj, start, record))

            start += widths[j]
        pos = end
        n += 1
    return pos, n


# SpatialObj rings (spatial.py holds the grouping logic and the pure-Python versions of these three kernels).
# A ring is ``count`` little-endian (x, y) doubles starting at byte ``off`` of the shape.

cdef inline double read_double(const uint8_t* p) noexcept nogil:
    cdef uint64_t u = read_uint(p, 8)
    cdef double d
    memcpy(&d, &u, 8)
    return d


cdef inline const uint8_t* ring_at(const uint8_t[::1] shape, Py_ssize_t off, Py_ssize_t count) except NULL:
    if count < 1 or off < 0 or off + 16 * count > shape.shape[0]:
        raise ValueError(f"ring of {count} points at byte {off} is outside the shape")
    return &shape[off]


def ring_signed_area(const uint8_t[::1] shape, Py_ssize_t off, Py_ssize_t count):
    """Shoelace area, positive for a counter-clockwise ring, relative to the first vertex."""
    cdef const uint8_t* p = ring_at(shape, off, count)
    cdef double x0 = read_double(p), y0 = read_double(p + 8)
    cdef double xa = 0, ya = 0, xb, yb, s = 0
    cdef Py_ssize_t i
    for i in range(1, count):
        xb = read_double(p + 16 * i) - x0
        yb = read_double(p + 16 * i + 8) - y0
        s += xa * yb - xb * ya
        xa = xb
        ya = yb
    return s / 2


def ring_bbox(const uint8_t[::1] shape, Py_ssize_t off, Py_ssize_t count):
    """(min x, min y, max x, max y) of a ring."""
    cdef const uint8_t* p = ring_at(shape, off, count)
    cdef double x0 = read_double(p), y0 = read_double(p + 8), x1 = x0, y1 = y0, x, y
    cdef Py_ssize_t i
    for i in range(1, count):
        x = read_double(p + 16 * i)
        y = read_double(p + 16 * i + 8)
        if x < x0:
            x0 = x
        if x > x1:
            x1 = x
        if y < y0:
            y0 = y
        if y > y1:
            y1 = y
    return x0, y0, x1, y1


cdef bint point_in_ring(double x, double y, const uint8_t* s, Py_ssize_t n) noexcept nogil:
    cdef bint inside = False
    cdef Py_ssize_t i
    cdef double xa = read_double(s + 16 * (n - 1)), ya = read_double(s + 16 * (n - 1) + 8), xb, yb
    for i in range(n):
        xb = read_double(s + 16 * i)
        yb = read_double(s + 16 * i + 8)
        if (ya > y) != (yb > y) and x < xa + (y - ya) * (xb - xa) / (yb - ya):
            inside = not inside
        xa = xb
        ya = yb
    return inside


def ring_inside(const uint8_t[::1] shape, Py_ssize_t hole_off, Py_ssize_t hole_count, Py_ssize_t shell_off,
                Py_ssize_t shell_count):
    """Whether a ring lies inside another, judged by its first vertex that is not also a vertex of the other."""
    cdef const uint8_t* h = ring_at(shape, hole_off, hole_count)
    cdef const uint8_t* s = ring_at(shape, shell_off, shell_count)
    cdef Py_ssize_t i, j
    cdef double x, y
    cdef bint shared
    for i in range(hole_count):
        x = read_double(h + 16 * i)
        y = read_double(h + 16 * i + 8)
        shared = False
        for j in range(shell_count):
            if read_double(s + 16 * j) == x and read_double(s + 16 * j + 8) == y:
                shared = True
                break
        if not shared:
            return point_in_ring(x, y, s, shell_count)
    if hole_count < 2:
        return False
    x = (read_double(h) + read_double(h + 16)) / 2
    y = (read_double(h + 8) + read_double(h + 24)) / 2
    return point_in_ring(x, y, s, shell_count)
