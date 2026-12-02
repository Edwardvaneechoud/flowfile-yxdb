import pytest
from e2_builder import snappy_literal, varint

from flowfile_yxdb import _accel, _snappy


@pytest.fixture
def decompress(impl):
    return _accel.speedups.decompress_raw if impl == "compiled" else _snappy.decompress_raw_py


def test_literal_only_block_round_trips(decompress):
    data = bytes(range(256)) * 3
    assert decompress(snappy_literal(data)) == data


def test_long_literal_length_field(decompress):
    data = bytes(range(200))
    block = varint(200) + bytes([60 << 2, 199]) + data  # tag 60: the literal length follows in one byte
    assert decompress(block) == data


def test_short_copy_that_overlaps_its_own_output_repeats_the_pattern(decompress):
    # "ab" as a literal, then copy-1: length 6, offset 2 -> "abababab"
    block = bytes([8, (2 - 1) << 2]) + b"ab" + bytes([0b000_010_01, 2])
    assert decompress(block) == b"abababab"


def test_two_byte_offset_copy(decompress):
    literal = b"0123456789"
    block = bytes([20, (10 - 1) << 2]) + literal + bytes([(10 - 1) << 2 | 2]) + (10).to_bytes(2, "little")
    assert decompress(block) == literal * 2


def test_four_byte_offset_copy(decompress):
    literal = b"abcdefgh"
    block = bytes([16, (8 - 1) << 2]) + literal + bytes([(8 - 1) << 2 | 3]) + (8).to_bytes(4, "little")
    assert decompress(block) == literal * 2


def test_copy_before_any_output_is_refused(decompress):
    with pytest.raises(ValueError, match="copy offset"):
        decompress(bytes([4, 0b000_000_01, 1]))


def test_length_mismatch_is_refused(decompress):
    block = bytearray(snappy_literal(b"abc"))
    block[0] = 4
    with pytest.raises(ValueError, match="decoded 3 bytes"):
        decompress(bytes(block))


def test_output_longer_than_declared_is_refused(decompress):
    block = bytearray(snappy_literal(b"abcd"))
    block[0] = 2
    with pytest.raises(ValueError):
        decompress(bytes(block))
