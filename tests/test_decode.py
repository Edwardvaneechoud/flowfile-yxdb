"""Encoding rules on synthetic files: one test per rule, so a regression names the rule it broke."""

import datetime as dt
from decimal import Decimal

import polars as pl
import pytest
from e2_builder import (
    E2Builder,
    enc_binary_inline,
    enc_bool,
    enc_date,
    enc_datetime,
    enc_double,
    enc_fixed_decimal,
    enc_float,
    enc_int,
    enc_str,
    write_e2,
)

import flowfile_yxdb as fy
from flowfile_yxdb.__main__ import main

pytestmark = pytest.mark.usefixtures("impl")


def read_one(tmp_path, ftype, encoded_values, size=None, scale=None):
    path = write_e2(tmp_path / "t.yxdb", [("v", ftype, size, scale)], [[e for e in encoded_values]])
    return fy.read_yxdb(path)["v"]


@pytest.mark.parametrize("ftype", ["Int16", "Int32", "Int64"])
def test_one_byte_integers_are_unsigned(tmp_path, ftype):
    col = read_one(tmp_path, ftype, [b"\x07\x80", b"\x07\xff"])
    assert col.to_list() == [128, 255]


def test_two_byte_integers_are_signed(tmp_path):
    # Read unsigned this would be 65482; the Double copy of the same public dataset proves -54.
    col = read_one(tmp_path, "Int64", [b"\x08\xca\xff", b"\x08\x30\x75"])
    assert col.to_list() == [-54, 30000]


def test_integer_width_is_chosen_per_value_not_per_file(tmp_path):
    # Two Int32 values in one record, 4 bytes then 2 bytes: the public EPL salary file does exactly this.
    path = write_e2(
        tmp_path / "t.yxdb", [("annual", "Int32"), ("weekly", "Int32")], [[b"\x09\xc0\xcd\x17\x00\x08\x30\x75"]]
    )
    assert fy.read_yxdb(path).row(0) == (1_560_000, 30_000)


def test_values_that_overflow_signed_two_bytes_take_four(tmp_path):
    col = read_one(tmp_path, "Int64", [enc_int(56_348), enc_int(-(2**40)), enc_int(0)])
    assert col.to_list() == [56_348, -(2**40), 0]


def test_a_width_wider_than_the_type_is_refused(tmp_path):
    path = write_e2(tmp_path / "t.yxdb", [("v", "Int16")], [[b"\x09\x01\x00\x00\x00"]])
    with pytest.raises(fy.DecodeError, match="not a Int16 width") as e:
        fy.read_yxdb(path)
    assert (e.value.record, e.value.field) == (0, "v")


@pytest.mark.parametrize(
    ("ftype", "null_byte"),
    [
        ("Int16", 0x45),
        ("Int32", 0x49),
        ("Int64", 0x4A),
        ("Byte", 0x47),
        ("Double", 0x48),
        ("Double", 0x4C),
        ("Float", 0x4B),
        ("Date", 0x4D),
        ("DateTime", 0x4E),
        ("FixedDecimal", 0x4C),
        ("V_String", 0x41),
        ("Bool", 0x43),
    ],
)
def test_type_specific_null_bytes(tmp_path, ftype, null_byte):
    assert read_one(tmp_path, ftype, [bytes([null_byte])], scale=2 if ftype == "FixedDecimal" else None).to_list() == [
        None
    ]


@pytest.mark.parametrize(
    ("ftype", "generic_null"),
    [
        ("Int32", 0x00),
        ("Int64", 0x05),
        ("Double", 0x00),
        ("Double", 0x05),
        ("Float", 0x05),
        ("Date", 0x00),
        ("Date", 0x09),
        ("DateTime", 0x07),
        ("Time", 0x0B),
        ("Bool", 0x00),
        ("FixedDecimal", 0x00),
        ("V_String", 0x00),
        ("Blob", 0x00),
        ("SpatialObj", 0x00),
    ],
)
def test_a_byte_below_the_value_prefixes_is_not_a_null(tmp_path, ftype, generic_null):
    """No public file marks a null this way, so such a byte is a misread field and must not pass as one."""
    path = write_e2(
        tmp_path / "t.yxdb", [("v", ftype, None, 2 if ftype == "FixedDecimal" else None)], [[bytes([generic_null])]]
    )
    with pytest.raises(fy.DecodeError) as e:
        fy.read_yxdb(path)
    assert (e.value.record, e.value.field) == (0, "v")


def test_fields_read_over_another_types_bytes_raise_instead_of_returning_nulls(tmp_path):
    path = write_e2(tmp_path / "t.yxdb", [(c, "Date") for c in "abcd"], [[b"\x06\x07\x08\x09"]])
    with pytest.raises(fy.DecodeError, match="prefix 0x06 is not a Date"):
        fy.read_yxdb(path)


@pytest.mark.parametrize(
    ("ftype", "encoded"),
    [
        ("Double", b"\x07\x01\x02\x03"),
        ("Double", b"\x0b\x00\x00\x80\x3f"),
        ("Float", b"\x07"),
        ("Float", b"\x0a\x00\x80\x3f"),
        ("Date", b"\x0c\x7a\xa6"),
        ("Date", b"\x0e\x7a\xa6\x00\x00"),
        ("DateTime", b"\x0b\x01\x02\x03"),
        ("Time", b"\x0e\x01\x02"),
    ],
)
def test_a_width_no_public_file_uses_is_refused(tmp_path, ftype, encoded):
    path = write_e2(tmp_path / "t.yxdb", [("v", ftype)], [[encoded]])
    with pytest.raises(fy.DecodeError, match=f"is not a {ftype}"):
        fy.read_yxdb(path)


def test_strings_short_long_and_unicode(tmp_path):
    long = "x" * 300
    col = read_one(tmp_path, "V_WString", [enc_str("Alexis Sánchez"), enc_str(long), enc_str(""), enc_str(None)])
    assert col.to_list() == ["Alexis Sánchez", long, "", None]
    assert col.dtype == pl.String


def test_bool_float_double(tmp_path):
    path = write_e2(
        tmp_path / "t.yxdb",
        [("b", "Bool"), ("f", "Float"), ("d", "Double")],
        [
            [
                enc_bool(True) + enc_float(715.97) + enc_double(33_756_000.0),
                enc_bool(False) + enc_float(0) + enc_double(0),
            ]
        ],
    )
    df = fy.read_yxdb(path)
    assert df["b"].to_list() == [True, False]
    assert df["f"][0] == pytest.approx(715.97, rel=1e-6)
    assert df["d"].to_list() == [33_756_000.0, 0.0]
    assert df.schema == pl.Schema({"b": pl.Boolean, "f": pl.Float32, "d": pl.Float64})


def test_float_zero_is_the_same_byte_as_double_zero(tmp_path):
    # 702 zero balances in the public bank-churn file are stored this way; they used to come back as nulls.
    col = read_one(tmp_path, "Float", [b"\x06", enc_float(1.5), b"\x4b"])
    assert col.to_list() == [0.0, 1.5, None]


def test_dates_and_datetimes(tmp_path):
    t = dt.datetime(2022, 12, 17, 21, 52, 9, 120_000)
    path = write_e2(
        tmp_path / "t.yxdb", [("d", "Date"), ("t", "DateTime")], [[enc_date(dt.date(2016, 9, 5)) + enc_datetime(t)]]
    )
    df = fy.read_yxdb(path)
    assert df.row(0) == (dt.date(2016, 9, 5), t)
    assert df.schema == pl.Schema({"d": pl.Date, "t": pl.Datetime("us")})


def test_fixed_decimal_keeps_scale_and_sign(tmp_path):
    values = [Decimal("130.000000"), Decimal("-24.500000"), Decimal("4.000000")]
    col = read_one(tmp_path, "FixedDecimal", [enc_fixed_decimal(v, 6) for v in values], size=19, scale=6)
    assert col.to_list() == values
    assert col.dtype == pl.Decimal(38, 6)


def test_fixed_decimal_rejects_non_bcd_digits(tmp_path):
    path = write_e2(tmp_path / "t.yxdb", [("v", "FixedDecimal", 19, 0)], [[b"\x04\x01\x00\x3a"]])
    with pytest.raises(fy.DecodeError, match="not BCD"):
        fy.read_yxdb(path)


def test_fields_left_off_the_end_of_a_record_are_null(tmp_path):
    path = write_e2(tmp_path / "t.yxdb", [("a", "V_String"), ("b", "Int32"), ("c", "V_String")], [[enc_str("x")]])
    assert fy.read_yxdb(path).row(0) == ("x", None, None)


def test_leftover_bytes_raise_instead_of_returning_nulls(tmp_path):
    path = write_e2(tmp_path / "t.yxdb", [("a", "Int32")], [[enc_int(1), enc_int(2) + b"\x00"]])
    with pytest.raises(fy.DecodeError, match="1 bytes left") as e:
        fy.read_yxdb(path)
    assert e.value.record == 1


def test_a_value_cut_short_names_the_field(tmp_path):
    path = write_e2(tmp_path / "t.yxdb", [("id", "Int32"), ("name", "V_String")], [[enc_int(5) + b"\x85ab"]])
    with pytest.raises(fy.DecodeError, match="past the end") as e:
        fy.read_yxdb(path)
    assert e.value.field == "name"


def test_unknown_prefix_raises(tmp_path):
    path = write_e2(tmp_path / "t.yxdb", [("s", "V_String")], [[b"\x05abc"]])
    with pytest.raises(fy.DecodeError, match="unknown string prefix 0x05"):
        fy.read_yxdb(path)


def test_blob_spatial_and_string_values_stored_in_blob_blocks(tmp_path):
    b = E2Builder([("img", "Blob"), ("shape", "SpatialObj"), ("text", "V_WString")])
    image, shape, text = b"\x89PNG" + bytes(70_000), b"\x05\x00\x00\x00" + bytes(200), "y" * 70_000
    off_img, off_shape, off_text = b.add_blob(image), b.add_blob(shape), b.add_blob(text.encode())
    rec = (
        b"\x12"
        + off_img.to_bytes(8, "little")
        + b"\x13"
        + off_shape.to_bytes(8, "little")
        + b"\x11"
        + off_text.to_bytes(8, "little")
    )
    inline = enc_binary_inline(b"tiny", 0x02) + enc_binary_inline(bytes(300), 0x03) + enc_str("short")
    b.add_records([rec, inline], blob_flag=True)
    (tmp_path / "t.yxdb").write_bytes(b.build())
    df = fy.read_yxdb(tmp_path / "t.yxdb")
    assert df.row(0) == (image, shape, text)
    assert df.row(1) == (b"tiny", bytes(300), "short")


def test_batches_cross_block_boundaries(tmp_path):
    blocks = [[enc_int(i) for i in range(0, 3)], [enc_int(i) for i in range(3, 7)]]
    path = write_e2(tmp_path / "t.yxdb", [("i", "Int32")], blocks)
    batches = list(fy.iter_batches(path, batch_size=3))
    assert [b.height for b in batches] == [3, 3, 1]
    assert pl.concat(batches)["i"].to_list() == list(range(7))
    assert fy.record_count(path) == 7


def test_empty_file_keeps_its_schema(tmp_path):
    path = write_e2(tmp_path / "t.yxdb", [("a", "Int32"), ("b", "V_String")], [])
    df = fy.read_yxdb(path)
    assert df.height == 0
    assert df.schema == pl.Schema({"a": pl.Int32, "b": pl.String})


def test_scan_applies_projection_filter_and_limit(tmp_path):
    path = write_e2(
        tmp_path / "t.yxdb", [("i", "Int32"), ("s", "V_String")], [[enc_int(i) + enc_str(f"r{i}") for i in range(10)]]
    )
    out = fy.scan_yxdb(path, batch_size=4).filter(pl.col("i") % 2 == 0).select("s").head(3).collect()
    assert out["s"].to_list() == ["r0", "r2", "r4"]


def test_format_is_detected_from_the_header(tmp_path):
    e2_path = write_e2(tmp_path / "e2.yxdb", [("i", "Int32")], [[enc_int(1)]])
    assert fy.is_e2(e2_path) and fy.yxdb_format(e2_path) == "e2"
    e1_path = tmp_path / "e1.yxdb"
    e1_path.write_bytes(b"Alteryx Database File" + b"\0" * 600)
    assert not fy.is_e2(e1_path) and fy.yxdb_format(e1_path) == "e1"


def test_cli_info_and_parquet(tmp_path, capsys):
    path = write_e2(tmp_path / "t.yxdb", [("i", "Int32")], [[enc_int(1), enc_int(2)]])
    assert main(["info", path]) == 0
    assert "2 records, 1 fields" in capsys.readouterr().out
    assert main(["to-parquet", path, str(tmp_path / "t.parquet")]) == 0
    assert pl.read_parquet(tmp_path / "t.parquet")["i"].to_list() == [1, 2]
