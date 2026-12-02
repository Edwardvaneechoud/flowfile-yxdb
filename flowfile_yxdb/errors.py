"""Exceptions raised by the reader."""

from __future__ import annotations


class YxdbError(Exception):
    """Base class for every error this package raises."""


class NotYxdbError(YxdbError):
    """The file is not a .yxdb file of either kind (classic engine E1 or AMP engine E2)."""


class DecodeError(YxdbError):
    """A part of a .yxdb file could not be decoded.

    The reader never turns undecodable bytes into nulls: it stops and says where. ``record`` is the zero-based
    record number in the file, ``field`` the field name from the file's schema and ``offset`` the byte offset
    inside the record (or inside the file, for container errors).
    """

    def __init__(self, message: str, *, record: int | None = None, field: str | None = None, offset: int | None = None):
        self.reason = message
        self.record = record
        self.field = field
        self.offset = offset
        where = []
        if record is not None:
            where.append(f"record {record}")
        if field is not None:
            where.append(f"field {field!r}")
        if offset is not None:
            where.append(f"offset {offset}")
        super().__init__(f"{message} ({', '.join(where)})" if where else message)
