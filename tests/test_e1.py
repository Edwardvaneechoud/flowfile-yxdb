"""Classic-engine (E1) rules on synthetic files, run through both the compiled and the pure-Python reader."""

import datetime as dt
import struct
from decimal import Decimal

import polars as pl
import pytest
from e1_builder import build_e1, record_bytes, write_e1

import flowfile_yxdb as fy
from flowfile_yxdb import _accel, e1, reader

pytestmark = pytest.mark.usefixtures("impl")

ALL_TYPES = [
    ("byte", "Byte"),
    ("flag", "Bool"),
    ("i16", "Int16"),
    ("i32", "Int32"),
    ("i64", "Int64"),
    ("dec", "FixedDecimal", 19, 6),
    ("f", "Float"),
    ("d", "Double"),
    ("s", "String", 8),
    ("ws", "WString", 8),
    ("vs", "V_String", 1000),
    ("vws", "V_WString", 1000),
    ("day", "Date"),
    ("at", "DateTime"),
    ("clock", "Time"),
    ("blob", "Blob"),
    ("shape", "SpatialObj"),
]
ROW = [
    200,
    True,
    -16,
    -32,
    -(2**40),
    "123.450000",
    678.9,
    0.12345,
    "Peña",
    "AΩ",
    "short",
    "wide ünïcode",
    dt.date(2020, 1, 1),
    dt.datetime(2020, 2, 3, 4, 5, 6),
    dt.time(23, 59, 1),
    b"\x89PNG",
    b"\x01\x00\x00\x00" + bytes(16),
]


def test_every_type_round_trips(tmp_path):
    path = write_e1(tmp_path / "t.yxdb", ALL_TYPES, [ROW, [None] * len(ALL_TYPES)])
    df = fy.read_yxdb(path)
    first = df.row(0)
    assert first[:5] == (200, True, -16, -32, -(2**40))
    assert first[5] == Decimal("123.450000")
    assert first[6] == pytest.approx(678.9, rel=1e-6)
    assert first[7:] == (
        0.12345,
        "Peña",
        "AΩ",
        "short",
        "wide ünïcode",
        dt.date(2020, 1, 1),
        dt.datetime(2020, 2, 3, 4, 5, 6),
        dt.time(23, 59, 1),
        b"\x89PNG",
        ROW[-1],
    )
    assert df.row(1) == (None,) * len(ALL_TYPES)
    assert fy.yxdb_format(path) == "e1"
    assert df.schema["byte"] == pl.UInt8 and df.schema["clock"] == pl.Time and df.schema["dec"] == pl.Decimal(38, 6)


@pytest.mark.parametrize("value", ["", "a", "abc", "abcd", "x" * 127, "y" * 128, "z" * 5000])
def test_variable_length_values_inline_small_and_large(tmp_path, value):
    """Empty, inline in the slot (up to 3 bytes), a one-byte length header (up to 127) and a four-byte one."""
    path = write_e1(tmp_path / "t.yxdb", [("v", "V_String", 10_000), ("w", "V_WString", 10_000)], [[value, value]])
    assert fy.read_yxdb(path).row(0) == (value, value)


def test_records_crossing_block_boundaries(tmp_path):
    fields = [("i", "Int32"), ("s", "V_String", 100)]
    rows = [[i, "v" * (i % 40)] for i in range(500)]
    path = write_e1(tmp_path / "t.yxdb", fields, rows, cut_every=37)
    df = pl.concat(fy.iter_batches(path, batch_size=64))
    assert df["i"].to_list() == list(range(500))
    assert df["s"].to_list() == ["v" * (i % 40) for i in range(500)]
    assert fy.record_count(path) == 500


def test_spatial_index_blocks_after_the_last_record_are_skipped(tmp_path):
    fields = [("i", "Int32")]
    data = build_e1(fields, [record_bytes(fields, [7])], trailing_blocks=[b"\x01" * 64])
    (tmp_path / "t.yxdb").write_bytes(data)
    assert fy.read_yxdb(tmp_path / "t.yxdb")["i"].to_list() == [7]


def test_bytes_after_the_last_record_in_its_block_raise(tmp_path):
    fields = [("i", "Int32")]
    data = build_e1(fields, [record_bytes(fields, [7]) + b"\x00\x00"])
    (tmp_path / "t.yxdb").write_bytes(data)
    with pytest.raises(fy.DecodeError, match="bytes left in the block"):
        fy.read_yxdb(tmp_path / "t.yxdb")


def test_fewer_records_than_the_header_says_raise(tmp_path):
    fields = [("i", "Int32")]
    (tmp_path / "t.yxdb").write_bytes(build_e1(fields, [record_bytes(fields, [1])], header_count=2))
    with pytest.raises(fy.DecodeError, match="1 complete records, the header says 2"):
        fy.read_yxdb(tmp_path / "t.yxdb")


def test_invalid_values_name_the_record_and_field(tmp_path):
    fields = [("i", "Int32"), ("day", "Date")]
    path = write_e1(tmp_path / "t.yxdb", fields, [[1, dt.date(2020, 1, 1)], [2, "2020-02-30"]])
    with pytest.raises(fy.DecodeError, match="not valid") as e:
        fy.read_yxdb(path)
    assert (e.value.record, e.value.field) == (1, "day")


def test_bool_byte_out_of_range_raises(tmp_path):
    fields = [("flag", "Bool")]
    (tmp_path / "t.yxdb").write_bytes(build_e1(fields, [b"\x07"]))
    with pytest.raises(fy.DecodeError, match="not a Bool"):
        fy.read_yxdb(tmp_path / "t.yxdb")


def test_scan_and_schema_work_for_e1(tmp_path):
    path = write_e1(tmp_path / "t.yxdb", [("i", "Int32"), ("s", "String", 4)], [[i, f"r{i}"] for i in range(10)])
    assert fy.polars_schema(path) == pl.Schema({"i": pl.Int32, "s": pl.String})
    out = fy.scan_yxdb(path, batch_size=3).filter(pl.col("i") > 6).collect()
    assert out["s"].to_list() == ["r7", "r8", "r9"]


def test_scan_limit_decodes_no_bigger_batches_than_the_limit(tmp_path, monkeypatch):
    path = write_e1(tmp_path / "t.yxdb", [("i", "Int32")], [[i] for i in range(50)])
    sizes = []
    real = reader.iter_batches

    def spy(p, batch_size, **kwargs):
        sizes.append(batch_size)
        return real(p, batch_size, **kwargs)

    monkeypatch.setattr(reader, "iter_batches", spy)
    assert fy.scan_yxdb(path).limit(2).collect()["i"].to_list() == [0, 1]
    assert sizes and max(sizes) == 2
    assert fy.scan_yxdb(path).limit(40).filter(pl.col("i") > 35).collect()["i"].to_list() == [36, 37, 38, 39]


def test_not_a_yxdb_file_is_refused(tmp_path):
    path = tmp_path / "x.yxdb"
    path.write_bytes(b"PK\x03\x04 a zip, not a yxdb" + bytes(600))
    with pytest.raises(fy.NotYxdbError):
        fy.read_yxdb(path)


def lzf_impls():
    impls = [e1.lzf_decompress_py]
    if _accel.speedups is not None:
        impls.append(_accel.speedups.lzf_decompress)
    return impls


@pytest.mark.parametrize("lzf", lzf_impls(), ids=lambda f: f.__module__)
def test_lzf_literal_and_overlapping_back_reference(lzf):
    # literal "ab", then a back-reference: length 4+2=6, distance 2 -> "ab" repeated
    block = bytes([1]) + b"ab" + bytes([(4 << 5) | 0, 1])
    assert lzf(block) == b"abababab"


@pytest.mark.parametrize("lzf", lzf_impls(), ids=lambda f: f.__module__)
def test_lzf_long_back_reference(lzf):
    literal = bytes(range(10))
    block = bytes([9]) + literal + bytes([(7 << 5) | 0, 20, 9])  # length 7+20+2 = 29, distance 10
    assert lzf(block) == (literal * 4)[:39]


@pytest.mark.parametrize("lzf", lzf_impls(), ids=lambda f: f.__module__)
def test_lzf_reference_before_the_start_raises(lzf):
    with pytest.raises(ValueError, match="before the start"):
        lzf(bytes([(1 << 5) | 0, 0]))


def test_block_header_bit_marks_uncompressed_blocks(tmp_path):
    fields = [("i", "Int32")]
    data = bytearray(build_e1(fields, [record_bytes(fields, [5])]))
    pos = 512 + struct.unpack_from("<I", data, 80)[0] * 2
    assert struct.unpack_from("<I", data, pos)[0] & 0x80000000
    (tmp_path / "t.yxdb").write_bytes(bytes(data))
    assert fy.read_yxdb(tmp_path / "t.yxdb")["i"].to_list() == [5]


def test_a_leading_tilde_is_the_home_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    write_e1(tmp_path / "home.yxdb", [("id", "Int32")], [[1]])
    assert fy.yxdb_format("~/home.yxdb") == "e1"
    assert fy.read_yxdb("~/home.yxdb")["id"].to_list() == [1]
