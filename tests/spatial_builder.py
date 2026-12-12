"""Build ESRI shape bytes (Alteryx SpatialObj values) and parse WKB, independently of flowfile_yxdb.spatial."""

from __future__ import annotations

import struct

POINT, POLYLINE, POLYGON, MULTIPOINT = 1, 3, 5, 8


def square(x0: float, y0: float, size: float, clockwise: bool = True) -> list[tuple[float, float]]:
    """A closed square ring; clockwise is an ESRI outer ring, counter-clockwise a hole."""
    pts = [(x0, y0), (x0 + size, y0), (x0 + size, y0 + size), (x0, y0 + size), (x0, y0)]
    return pts[::-1] if clockwise else pts


def esri_point(x: float, y: float) -> bytes:
    return struct.pack("<idd", POINT, x, y)


def _bbox(points: list[tuple[float, float]]) -> bytes:
    xs, ys = [p[0] for p in points] or [0.0], [p[1] for p in points] or [0.0]
    return struct.pack("<4d", min(xs), min(ys), max(xs), max(ys))


def esri_parts(kind: int, parts: list[list[tuple[float, float]]]) -> bytes:
    """A PolyLine (3) or Polygon (5) of these parts, in this order."""
    points = [p for part in parts for p in part]
    starts, n = [], 0
    for part in parts:
        starts.append(n)
        n += len(part)
    return (
        struct.pack("<i", kind)
        + _bbox(points)
        + struct.pack("<ii", len(parts), len(points))
        + struct.pack(f"<{len(parts)}i", *starts)
        + b"".join(struct.pack("<dd", *p) for p in points)
    )


def esri_multipoint(points: list[tuple[float, float]]) -> bytes:
    return (
        struct.pack("<i", MULTIPOINT)
        + _bbox(points)
        + struct.pack("<i", len(points))
        + b"".join(struct.pack("<dd", *p) for p in points)
    )


def parse_wkb(data: bytes):
    """Parse little-endian 2D WKB into (type name, coordinates); every byte must be consumed."""
    value, end = _parse(data, 0)
    assert end == len(data), f"{len(data) - end} bytes after the geometry"
    return value


def _points(data: bytes, pos: int) -> tuple[list[tuple[float, float]], int]:
    (n,) = struct.unpack_from("<I", data, pos)
    pos += 4
    return [struct.unpack_from("<dd", data, pos + 16 * i) for i in range(n)], pos + 16 * n


def _parse(data: bytes, pos: int):
    assert data[pos] == 1, "not little-endian WKB"
    (kind,) = struct.unpack_from("<I", data, pos + 1)
    pos += 5
    if kind == 1:
        return ("Point", struct.unpack_from("<dd", data, pos)), pos + 16
    if kind == 2:
        pts, pos = _points(data, pos)
        return ("LineString", pts), pos
    (n,) = struct.unpack_from("<I", data, pos)
    pos += 4
    items = []
    for _ in range(n):
        if kind == 3:
            item, pos = _points(data, pos)
        else:
            item, pos = _parse(data, pos)
            item = item[1]
        items.append(item)
    names = {3: "Polygon", 4: "MultiPoint", 5: "MultiLineString", 6: "MultiPolygon"}
    return (names[kind], items), pos


def signed_area(ring: list[tuple[float, float]]) -> float:
    return sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(ring, ring[1:], strict=False)) / 2
