"""SpatialObj values to WKB.

An Alteryx SpatialObj value is an ESRI shapefile record body (without the 8-byte record header): a little-endian
i32 shape type, then the shape. ``shape_to_wkb`` turns Point (1), PolyLine (3), Polygon (5) and MultiPoint (8) into
little-endian WKB, copying the coordinates as they are; the null shape (0) becomes null. Shapes with Z or M values
(11-28) and MultiPatch (31) have not been seen in an Alteryx file and are refused.

ESRI stores a polygon as a flat list of rings: outer rings clockwise, holes counter-clockwise (a ring of zero area
counts as a hole). WKB needs each hole inside its outer ring, so rings are grouped:

* with one clockwise ring, every other ring is one of its holes (no geometry test, so a hole touching the outer ring
  at a vertex, which the corpus has, is kept as a hole);
* with several, a hole belongs to the smallest outer ring that contains it;
* a ring that no outer ring contains becomes a polygon of its own, as GDAL does.

One group is a WKB Polygon, several a MultiPolygon; a PolyLine of one part is a LineString, of several a
MultiLineString. Ring direction and vertex order are kept, so the conversion loses nothing.
"""

from __future__ import annotations

import struct
import sys
from array import array
from math import fsum
from operator import mul

from flowfile_yxdb import _accel
from flowfile_yxdb.errors import DecodeError

NULL_SHAPE, POINT, POLYLINE, POLYGON, MULTIPOINT = 0, 1, 3, 5, 8
UNSUPPORTED = {
    11: "PointZ",
    13: "PolyLineZ",
    15: "PolygonZ",
    18: "MultiPointZ",
    21: "PointM",
    23: "PolyLineM",
    25: "PolygonM",
    28: "MultiPointM",
    31: "MultiPatch",
}

WKB_POINT, WKB_LINESTRING, WKB_POLYGON = 1, 2, 3
WKB_MULTIPOINT, WKB_MULTILINESTRING, WKB_MULTIPOLYGON = 4, 5, 6

SPATIAL_FORMATS = ("esri", "wkb")


def _header(wkb_type: int, count: int) -> bytes:
    return b"\x01" + struct.pack("<II", wkb_type, count)


_POINT_HEADER = b"\x01" + struct.pack("<I", WKB_POINT)


def _parts(shape: bytes, name: str) -> list[tuple[int, int]]:
    """The (byte offset, point count) of every part of a PolyLine or Polygon, after checking the layout."""
    if len(shape) < 44:
        raise ValueError(f"{name} is {len(shape)} bytes, shorter than its 44-byte header")
    nparts, npoints = struct.unpack_from("<ii", shape, 36)
    if nparts < 0 or npoints < 0:
        raise ValueError(f"{name} has {nparts} parts and {npoints} points")
    expected = 44 + 4 * nparts + 16 * npoints
    if len(shape) != expected:
        raise ValueError(f"{name} with {nparts} parts and {npoints} points is {len(shape)} bytes, not {expected}")
    if nparts == 0:
        if npoints:
            raise ValueError(f"{name} has {npoints} points and no parts")
        return []
    starts = struct.unpack_from(f"<{nparts}i", shape, 44)
    if starts[0] != 0 or any(b <= a for a, b in zip(starts, starts[1:], strict=False)) or starts[-1] >= npoints:
        raise ValueError(f"{name} part starts {list(starts)} do not divide its {npoints} points")
    base = 44 + 4 * nparts
    ends = starts[1:] + (npoints,)
    return [(base + 16 * a, b - a) for a, b in zip(starts, ends, strict=True)]


def _coords(shape: bytes, off: int, count: int) -> tuple[array, array]:
    xy = array("d")
    xy.frombytes(shape[off : off + 16 * count])
    if sys.byteorder == "big":
        xy.byteswap()
    return xy[0::2], xy[1::2]


def ring_signed_area_py(shape: bytes, off: int, count: int) -> float:
    """Shoelace area of the ring of ``count`` points at byte ``off``, positive for a counter-clockwise ring.

    Computed relative to the first vertex to keep precision with large (projected) coordinates.
    """
    xs, ys = _coords(shape, off, count)
    dx = [x - xs[0] for x in xs]
    dy = [y - ys[0] for y in ys]
    return fsum(map(mul, dx[:-1], dy[1:])) / 2 - fsum(map(mul, dx[1:], dy[:-1])) / 2


def ring_bbox_py(shape: bytes, off: int, count: int) -> tuple[float, float, float, float]:
    xs, ys = _coords(shape, off, count)
    return min(xs), min(ys), max(xs), max(ys)


def _point_in_ring(x: float, y: float, xs: array, ys: array) -> bool:
    inside = False
    for i in range(len(xs)):
        x0, y0, x1, y1 = xs[i - 1], ys[i - 1], xs[i], ys[i]
        if (y0 > y) != (y1 > y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside


def ring_inside_py(shape: bytes, hole_off: int, hole_count: int, shell_off: int, shell_count: int) -> bool:
    """Whether a ring lies inside another, judged by its first vertex that is not also a vertex of the other."""
    hole, shell = _coords(shape, hole_off, hole_count), _coords(shape, shell_off, shell_count)
    shell_vertices = set(zip(*shell, strict=True))
    for x, y in zip(*hole, strict=True):
        if (x, y) not in shell_vertices:
            return _point_in_ring(x, y, *shell)
    xs, ys = hole
    return _point_in_ring((xs[0] + xs[1]) / 2, (ys[0] + ys[1]) / 2, *shell) if len(xs) > 1 else False


def _kernels():
    speedups = _accel.speedups
    if speedups is not None:
        return speedups.ring_signed_area, speedups.ring_bbox, speedups.ring_inside
    return ring_signed_area_py, ring_bbox_py, ring_inside_py


def _polygon_groups(shape: bytes, parts: list[tuple[int, int]]) -> list[list[int]]:
    """Group the ring indices into polygons: each group is an outer ring followed by its holes."""
    if len(parts) == 1:
        return [[0]]
    signed_area, bbox, inside = _kernels()
    areas = [signed_area(shape, *p) for p in parts]
    shells = [i for i, a in enumerate(areas) if a < 0]
    holes = [i for i, a in enumerate(areas) if a >= 0]
    if len(shells) == 1:
        return [[shells[0], *holes]]
    owner: dict[int, int] = {}
    if shells:
        boxes = {i: bbox(shape, *parts[i]) for i in shells}
        smallest_first = sorted(shells, key=lambda i: -areas[i])
        for h in holes:
            hx0, hy0, hx1, hy1 = bbox(shape, *parts[h])
            for s in smallest_first:
                sx0, sy0, sx1, sy1 = boxes[s]
                if sx0 <= hx0 and sy0 <= hy0 and hx1 <= sx1 and hy1 <= sy1 and inside(shape, *parts[h], *parts[s]):
                    owner[h] = s
                    break
    groups = {i: [i] for i in range(len(parts)) if i not in owner}
    for h in holes:
        if h in owner:
            groups[owner[h]].append(h)
    return [groups[i] for i in sorted(groups)]


def _ring_wkb(shape: bytes, part: tuple[int, int]) -> bytes:
    off, count = part
    return struct.pack("<I", count) + shape[off : off + 16 * count]


def shape_to_wkb(shape: bytes | None) -> bytes | None:
    """Convert one SpatialObj value (Alteryx's ESRI shape bytes) to little-endian WKB; null stays null.

    Raises ValueError for a shape type that is not supported or bytes that do not match their shape's layout.
    """
    if shape is None:
        return None
    shape = bytes(shape)
    if len(shape) < 4:
        raise ValueError(f"spatial object is {len(shape)} bytes, shorter than its 4-byte shape type")
    kind = struct.unpack_from("<i", shape)[0]
    if kind == POINT:
        if len(shape) != 20:
            raise ValueError(f"Point is {len(shape)} bytes, not 20")
        return _POINT_HEADER + shape[4:20]
    if kind == POLYGON:
        parts = _parts(shape, "Polygon")
        groups = _polygon_groups(shape, parts) if parts else []
        polygons = [_header(WKB_POLYGON, len(g)) + b"".join(_ring_wkb(shape, parts[i]) for i in g) for g in groups]
        if len(polygons) == 1:
            return polygons[0]
        if not polygons:
            return _header(WKB_POLYGON, 0)
        return _header(WKB_MULTIPOLYGON, len(polygons)) + b"".join(polygons)
    if kind == POLYLINE:
        parts = _parts(shape, "PolyLine")
        lines = [b"\x01" + struct.pack("<I", WKB_LINESTRING) + _ring_wkb(shape, p) for p in parts]
        if len(lines) == 1:
            return lines[0]
        if not lines:
            return _header(WKB_LINESTRING, 0)
        return _header(WKB_MULTILINESTRING, len(lines)) + b"".join(lines)
    if kind == MULTIPOINT:
        if len(shape) < 40:
            raise ValueError(f"MultiPoint is {len(shape)} bytes, shorter than its 40-byte header")
        count = struct.unpack_from("<i", shape, 36)[0]
        if count < 0 or len(shape) != 40 + 16 * count:
            raise ValueError(f"MultiPoint with {count} points is {len(shape)} bytes, not {40 + 16 * max(count, 0)}")
        return _header(WKB_MULTIPOINT, count) + b"".join(
            _POINT_HEADER + shape[p : p + 16] for p in range(40, 40 + 16 * count, 16)
        )
    if kind == NULL_SHAPE:
        if len(shape) != 4:
            raise ValueError(f"null shape is {len(shape)} bytes, not 4")
        return None
    name = UNSUPPORTED.get(kind)
    if name is not None:
        raise ValueError(f"shape type {kind} ({name}) is not supported: no Alteryx file with it has been seen")
    raise ValueError(f"unknown shape type {kind}")


def shapes_to_wkb(values: list, first_record: int, field: str) -> list:
    """Convert one column's values; a value that does not convert raises DecodeError naming its record and field."""
    out = []
    for i, value in enumerate(values):
        try:
            out.append(shape_to_wkb(value))
        except ValueError as e:
            message = f"spatial object does not convert to WKB: {e}"
            raise DecodeError(message, record=first_record + i, field=field) from None
    return out
