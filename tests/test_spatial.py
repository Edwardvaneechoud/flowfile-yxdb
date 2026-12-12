"""SpatialObj to WKB: one test per rule, run through the compiled ring kernels and the pure-Python ones."""

import struct

import polars as pl
import pytest
from e1_builder import write_e1
from e2_builder import E2Builder, enc_binary_inline, enc_int
from spatial_builder import (
    POLYGON,
    POLYLINE,
    esri_multipoint,
    esri_parts,
    esri_point,
    parse_wkb,
    square,
)

import flowfile_yxdb as fy
from flowfile_yxdb import _accel, spatial
from flowfile_yxdb.__main__ import main

pytestmark = pytest.mark.usefixtures("impl")


def wkb(shape):
    return parse_wkb(fy.shape_to_wkb(shape))


def test_point_copies_its_coordinates():
    out = fy.shape_to_wkb(esri_point(-1.25, 52.5))
    assert out == b"\x01\x01\x00\x00\x00" + struct.pack("<dd", -1.25, 52.5)


def test_null_and_null_shape_are_null():
    assert fy.shape_to_wkb(None) is None
    assert fy.shape_to_wkb(b"\0\0\0\0") is None


def test_one_ring_is_a_polygon_kept_as_written():
    ring = square(0, 0, 10)
    assert wkb(esri_parts(POLYGON, [ring])) == ("Polygon", [ring])


def test_counter_clockwise_ring_goes_into_the_one_clockwise_ring():
    shell, hole = square(0, 0, 10), square(2, 2, 3, clockwise=False)
    assert wkb(esri_parts(POLYGON, [hole, shell])) == ("Polygon", [shell, hole])


def test_with_one_outer_ring_a_hole_touching_it_at_a_vertex_stays_a_hole():
    shell = square(0, 0, 10)
    hole = [(0.0, 0.0), (5.0, 2.0), (2.0, 5.0), (0.0, 0.0)]  # counter-clockwise, sharing the corner (0, 0)
    assert wkb(esri_parts(POLYGON, [shell, hole])) == ("Polygon", [shell, hole])


def test_holes_go_to_the_outer_ring_that_contains_them():
    a, b = square(0, 0, 10), square(20, 0, 10)
    hole_a, hole_b = square(1, 1, 2, clockwise=False), square(21, 1, 2, clockwise=False)
    assert wkb(esri_parts(POLYGON, [a, b, hole_b, hole_a])) == ("MultiPolygon", [[a, hole_a], [b, hole_b]])


def test_a_hole_goes_to_the_smallest_outer_ring_around_it():
    outer, lake = square(0, 0, 100), square(10, 10, 80, clockwise=False)
    island, pond = square(20, 20, 60), square(40, 40, 5, clockwise=False)
    out = wkb(esri_parts(POLYGON, [outer, island, lake, pond]))
    assert out == ("MultiPolygon", [[outer, lake], [island, pond]])


def test_a_hole_sharing_a_vertex_with_one_of_several_outer_rings():
    a, b = square(0, 0, 10), square(20, 0, 10)
    hole = [(0.0, 0.0), (5.0, 2.0), (2.0, 5.0), (0.0, 0.0)]
    assert wkb(esri_parts(POLYGON, [b, a, hole])) == ("MultiPolygon", [[b], [a, hole]])


def test_a_ring_no_outer_ring_contains_is_a_polygon_of_its_own():
    a, b, stray = square(0, 0, 10), square(20, 0, 10), square(40, 0, 5, clockwise=False)
    assert wkb(esri_parts(POLYGON, [a, stray, b])) == ("MultiPolygon", [[a], [stray], [b]])
    assert wkb(esri_parts(POLYGON, [stray])) == ("Polygon", [stray])


def test_polygon_without_parts_is_empty():
    assert wkb(esri_parts(POLYGON, [])) == ("Polygon", [])


def test_polyline_is_a_linestring_or_a_multilinestring():
    one, two = [(0.0, 0.0), (1.0, 1.0)], [(5.0, 5.0), (6.0, 5.0), (7.0, 4.0)]
    assert wkb(esri_parts(POLYLINE, [one])) == ("LineString", one)
    assert wkb(esri_parts(POLYLINE, [one, two])) == ("MultiLineString", [one, two])


def test_multipoint():
    pts = [(0.0, 0.0), (1.5, -2.5)]
    assert wkb(esri_multipoint(pts)) == ("MultiPoint", pts)


@pytest.mark.parametrize(
    ("shape", "message"),
    [
        (b"\x01\0", "shorter than its 4-byte shape type"),
        (esri_point(1, 2) + b"\0", "Point is 21 bytes, not 20"),
        (esri_parts(POLYGON, [square(0, 0, 1)])[:-1], "is 127 bytes, not 128"),
        (struct.pack("<i", 15) + bytes(40), r"shape type 15 \(PolygonZ\) is not supported"),
        (struct.pack("<i", 99), "unknown shape type 99"),
    ],
)
def test_bytes_that_do_not_fit_their_shape_raise(shape, message):
    with pytest.raises(ValueError, match=message):
        fy.shape_to_wkb(shape)


def test_part_starts_must_divide_the_points():
    shape = bytearray(esri_parts(POLYGON, [square(0, 0, 1), square(5, 5, 1)]))
    struct.pack_into("<i", shape, 44, 1)  # the first part must start at point 0
    with pytest.raises(ValueError, match="do not divide"):
        fy.shape_to_wkb(bytes(shape))


def test_kernels_agree_on_large_projected_coordinates():
    ring = [(450000.0 + x, 300000.0 + y) for x, y in square(0, 0, 0.5)]
    shape = esri_parts(POLYGON, [ring])
    off = 44 + 4
    assert spatial.ring_signed_area_py(shape, off, 5) == pytest.approx(-0.25)
    if _accel.speedups is not None:
        assert _accel.speedups.ring_signed_area(shape, off, 5) == pytest.approx(-0.25)
        assert _accel.speedups.ring_bbox(shape, off, 5) == spatial.ring_bbox_py(shape, off, 5)
        with pytest.raises(ValueError, match="outside the shape"):
            _accel.speedups.ring_bbox(shape, off, 6)


def _e2_spatial_file(tmp_path, shapes_per_block):
    b = E2Builder([("id", "Int32"), ("geom", "SpatialObj")])
    i = 0
    for shapes in shapes_per_block:
        records = []
        for shape in shapes:
            records.append(enc_int(i) + (b"\x43" if shape is None else enc_binary_inline(shape, 0x03)))
            i += 1
        b.add_records(records)
    path = tmp_path / "t.yxdb"
    path.write_bytes(b.build())
    return path


def test_read_scan_and_batches_convert_spatial_columns(tmp_path):
    point, poly = esri_point(1.0, 2.0), esri_parts(POLYGON, [square(0, 0, 1)])
    path = _e2_spatial_file(tmp_path, [[point, None], [poly]])
    assert fy.read_yxdb(path)["geom"].to_list() == [point, None, poly]
    expected = [fy.shape_to_wkb(point), None, fy.shape_to_wkb(poly)]
    assert fy.read_yxdb(path, spatial="wkb")["geom"].to_list() == expected
    assert fy.scan_yxdb(path, spatial="wkb").collect()["geom"].to_list() == expected
    batches = list(fy.iter_batches(path, 2, spatial="wkb"))
    assert pl.concat(batches)["geom"].to_list() == expected
    assert fy.read_yxdb(path, spatial="wkb").schema == fy.polars_schema(path)


def test_e1_spatial_columns_convert(tmp_path):
    poly = esri_parts(POLYGON, [square(0, 0, 1)])
    path = write_e1(tmp_path / "t.yxdb", [("id", "Int32"), ("geom", "SpatialObj")], [[1, poly], [2, None]])
    assert fy.read_yxdb(path, spatial="wkb")["geom"].to_list() == [fy.shape_to_wkb(poly), None]


def test_a_shape_that_does_not_convert_names_its_record_and_field(tmp_path):
    path = _e2_spatial_file(tmp_path, [[esri_point(1, 2)], [esri_point(3, 4), b"\x05\0\0\0"]])
    with pytest.raises(fy.DecodeError, match=r"Polygon is 4 bytes.*record 2, field 'geom'"):
        fy.read_yxdb(path, spatial="wkb")
    assert fy.read_yxdb(path)["geom"][2] == b"\x05\0\0\0"  # the raw bytes still read


def test_unknown_spatial_option_is_refused(tmp_path):
    path = _e2_spatial_file(tmp_path, [[None]])
    for call in (fy.read_yxdb, fy.scan_yxdb):
        with pytest.raises(ValueError, match="spatial must be one of"):
            call(path, spatial="geojson")


def test_cli_writes_wkb(tmp_path):
    poly = esri_parts(POLYGON, [square(0, 0, 1)])
    path = _e2_spatial_file(tmp_path, [[poly]])
    assert main(["to-parquet", str(path), str(tmp_path / "t.parquet"), "--spatial", "wkb"]) == 0
    assert pl.read_parquet(tmp_path / "t.parquet")["geom"].to_list() == [fy.shape_to_wkb(poly)]
