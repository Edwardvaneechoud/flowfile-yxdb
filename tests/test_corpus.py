"""Public E2 files: a regression baseline for all of them, and cross-checks against independent truth.

Run ``python scripts/fetch_corpus.py`` first; files that are not present are skipped.
"""

import json
import re
import struct
import zlib

import polars as pl
import pytest
from spatial_builder import parse_wkb, signed_area
from support import frame_digest, load_manifest, local_path

import flowfile_yxdb as fy
from flowfile_yxdb import _accel

pytestmark = pytest.mark.corpus
MANIFEST = load_manifest()


def corpus_file(repo: str, path: str):
    entry = next(e for e in MANIFEST if e["repo"] == repo and e["path"] == path)
    p = local_path(entry)
    if not p.exists():
        pytest.skip(f"{repo}/{path} not fetched")
    return p


@pytest.mark.parametrize("entry", MANIFEST, ids=[f"{e['repo']}/{e['path']}" for e in MANIFEST])
def test_matches_baseline(entry):
    p = local_path(entry)
    if not p.exists():
        pytest.skip("not fetched")
    df = fy.read_yxdb(p)
    assert df.height == entry["records"]
    assert frame_digest(df) == entry["digest"]


SMALL = [e for e in MANIFEST if e["size"] < 300_000]


@pytest.mark.parametrize("entry", SMALL, ids=[f"{e['repo']}/{e['path']}" for e in SMALL])
def test_pure_python_reader_matches_baseline(entry, monkeypatch):
    """The baseline runs through the compiled path; this keeps the pure-Python fallback checked on real files."""
    monkeypatch.setattr(_accel, "speedups", None)
    p = local_path(entry)
    if not p.exists():
        pytest.skip("not fetched")
    assert frame_digest(fy.read_yxdb(p)) == entry["digest"]


def test_epl_salaries_use_four_and_two_byte_integers_in_one_record():
    df = fy.read_yxdb(
        corpus_file(
            "FL-Marine/Alteryx-Work-Flows",
            "Alteryx Designer Core Certification Mega Bundle/Section 4 Alteryx Designer: Zero to Hero/Datasets & Workflows/EPL_2018_alteryx.yxdb",
        )
    )
    pay = {r["Player_Name"]: (r["Annual_Salary_GBP"], r["Weekly_Salary_GBP"]) for r in df.iter_rows(named=True)}
    assert pay["Alexis Sánchez"] == (18_200_000, 350_000)
    assert pay["Alex Smithies"] == (1_560_000, 30_000)
    assert all(annual == weekly * 52 for annual, weekly in pay.values())


def test_negative_two_byte_integers_match_the_double_copy_of_the_same_data():
    """The integer copy was made by parsing text such as "-54,509.8" up to the first comma, so it holds -54."""
    ints = fy.read_yxdb(
        corpus_file("habramsohn/MSBA-Portfolio", "Analytics/EHR Data Transformation.yxzp!/Task1Output.yxdb")
    )
    doubles = fy.read_yxdb(corpus_file("relee713/alteryx", "Task1Output.yxdb"))
    assert ints["Master Patient ID"].cast(pl.String).to_list() == doubles["Master Patient ID"].to_list()
    for col in [
        "Total Account Balance $",
        "Total Account Adjustment $",
        "Total Account Charge $",
        "Total Account Payment $",
    ]:
        expected = [None if v is None else int(re.match(r"-?\d+", f"{v:,.1f}").group()) for v in doubles[col].to_list()]
        assert ints[col].to_list() == expected, col


def test_task2_output_equals_its_sibling_as_a_set_of_rows():
    """relee713's Task2Output holds the same rows as Task3Output, minus 4 columns."""
    task2 = fy.read_yxdb(corpus_file("relee713/alteryx", "Task2Output.yxdb"))
    task3 = fy.read_yxdb(corpus_file("relee713/alteryx", "Task3Output.yxdb")).select(task2.columns)
    key = pl.all().sort_by(task2.columns)
    assert task2.select(key).equals(task3.select(key))


def test_citybike_stop_minus_start_is_the_trip_duration():
    df = fy.read_yxdb(
        corpus_file("PacktPublishing/Alteryx-Designer-Cookbook", "ch3/Recipe2/DATA/CityBike_extract.yxdb")
    )
    err = df.select(
        ((pl.col("STOPTIME") - pl.col("STARTTIME")).dt.total_milliseconds() / 1000 - pl.col("TRIPDURATION")).abs()
    )
    off = err.to_series()
    # One trip crosses a daylight-saving change and is off by exactly an hour.
    assert off.filter(off > 0.011).to_list() == [3600.0]


def test_dates_match_the_text_column_they_were_parsed_from():
    """The workflow parsed d-Mon-yy text into Date and left other text formats null; the decoded column agrees."""
    df = fy.read_yxdb(corpus_file("ashercurtis/ACCTG521_Labs", "Class06and07_Pcard/pcardSmallSampleClean.yxdb"))
    for date_col, text_col in [("TransactionDate", "Transaction Date"), ("PostedDate", "Post Date")]:
        expected = df[text_col].str.strptime(pl.Date, "%d-%b-%y", strict=False)
        assert df[date_col].equals(expected), date_col


def test_citybike_birthday_matches_its_year_month_day_columns():
    df = fy.read_yxdb(
        corpus_file("PacktPublishing/Alteryx-Designer-Cookbook", "ch3/Recipe2/DATA/CityBike_extract.yxdb")
    )
    parts = df.select(pl.date("BIRTH_YEAR", "BIRTH_MONTH", pl.col("BIRTH_DAY").cast(pl.Int32))).to_series()
    assert df["BIRTHDAY"].equals(parts, check_names=False)
    assert df["BIRTHDAY"].cast(pl.String).to_list() == df["BIRTHDAY_STR"].to_list()


def test_datetimes_match_the_email_header_text():
    df = fy.read_yxdb(corpus_file("ashercurtis/ACCTG522_Labs", "Class08_sentiment/parsedData.yxdb"))
    text = df["emailDate"].str.extract(r"^\w+, (\d+ \w+ \d{4} \d\d:\d\d:\d\d)")
    expected = text.str.strptime(pl.Datetime("us"), "%d %b %Y %H:%M:%S")
    assert df["DateTime_Out"].equals(expected, check_names=False)


def test_floats_match_the_text_copy_of_the_same_codes():
    floats = fy.read_yxdb(
        corpus_file("habramsohn/MSBA-Portfolio", "Analytics/EHR Data Transformation.yxzp!/Task1Output.yxdb")
    )
    text = fy.read_yxdb(corpus_file("relee713/alteryx", "Task1Output.yxdb"))
    for col in ["Primary ICD Diagnosis Code", "Admit ICD Diangosis Code", "Primary ICD Procedure Code"]:
        assert floats[col].equals(text[col].cast(pl.Float32, strict=False)), col  # "V24.0" or empty: null in both


def test_float_zeros_are_zeros_not_nulls():
    """Every one of these 702 rows has Balance 0 in Customer-Churn-Records.csv, in the same repository and commit;
    the other 1,298 equal float32 of the CSV's value (compared by RowNumber on 2026-12-02)."""
    balance = fy.read_yxdb(corpus_file("Muruganandanj/BANK-CUSTOMER-CHURN-ALTERYX", "PREDCITIONS.yxdb"))["Balance"]
    assert balance.null_count() == 0
    assert (balance == 0).sum() == 702
    assert balance.filter(balance != 0).min() == pytest.approx(3768.69, rel=1e-6)


def test_long_strings_stored_in_blob_blocks_are_whole():
    puzzle = fy.read_yxdb(corpus_file("AkimasaKajitani/AdventOfCode", "2015/Day12/2015_12_input.yxdb"))["Input"][0]
    assert len(puzzle) == 37_048
    assert isinstance(json.loads(puzzle), list)
    filing = fy.read_yxdb(
        corpus_file(
            "ashercurtis/ACCTG521_Labs",
            "Class20_FinalProjectHelpers/1 Extract MDA/extractMDA_item7.yxzp!/_externals/1/Tesla_10K-Alteryx.yxdb",
        )
    )["DownloadData"][0]
    assert len(filing) == 15_527_801
    assert filing.startswith("<SEC-DOCUMENT>") and filing.rstrip().endswith("</SEC-DOCUMENT>")


def test_spatial_points_match_the_latitude_and_longitude_columns():
    df = fy.read_yxdb(corpus_file("ramana4849/ALTERYX_INTERNSHIP", "examples/Tree_Survey_2018.yxdb"))
    for shape, lat, lon in zip(df["Centroid"], df["Latitude"], df["Longitude"], strict=True):
        assert struct.unpack_from("<idd", shape) == (1, lon, lat)


def test_spatial_polygons_lie_inside_their_region():
    df = fy.read_yxdb(
        corpus_file("lisahitchlh/Alteryx", "Alteryx Weekly Challenges/450/450_solution.yxzp!/Maine_Counties.yxdb")
    )
    for shape in df["SpatialObj_County"]:
        kind, xmin, ymin, xmax, ymax = struct.unpack_from("<idddd", shape)
        assert kind == 5 and -71.2 < xmin < xmax < -66.8 and 42.9 < ymin < ymax < 47.5


def _esri_rings(shape: bytes) -> list[list[tuple[float, float]]]:
    nparts, npoints = struct.unpack_from("<ii", shape, 36)
    starts = list(struct.unpack_from(f"<{nparts}i", shape, 44)) + [npoints]
    base = 44 + 4 * nparts
    return [
        [struct.unpack_from("<dd", shape, base + 16 * i) for i in range(a, b)]
        for a, b in zip(starts, starts[1:], strict=False)
    ]


def _bbox(ring):
    return min(x for x, _ in ring), min(y for _, y in ring), max(x for x, _ in ring), max(y for _, y in ring)


def test_every_spatial_value_converts_to_wkb_without_losing_a_vertex():
    """Points keep their bytes; a polygon's rings come back whole, each hole in a clockwise ring that bounds it.

    One Maine county has a ring of four collinear points (zero area): it is kept, as a hole.
    """
    checked = 0
    for entry in MANIFEST:
        p = local_path(entry)
        names = [f.name for f in fy.read_schema(p) if f.type == "SpatialObj"] if p.exists() else []
        if not names:
            continue
        raw, converted = fy.read_yxdb(p).select(names), fy.read_yxdb(p, spatial="wkb").select(names)
        for name in names:
            for shape, out in zip(raw[name], converted[name], strict=True):
                if shape is None:
                    assert out is None
                    continue
                kind, value = parse_wkb(out)
                checked += 1
                if kind == "Point":
                    assert struct.pack("<idd", 1, *value) == shape
                    continue
                assert kind in ("Polygon", "MultiPolygon")
                polygons = [value] if kind == "Polygon" else value
                rings = _esri_rings(shape)
                assert sorted(r for poly in polygons for r in poly) == sorted(rings)
                assert len(polygons) == sum(signed_area(r) < 0 for r in rings)
                for shell, *holes in polygons:
                    sx0, sy0, sx1, sy1 = _bbox(shell)
                    assert signed_area(shell) < 0
                    for hole in holes:
                        hx0, hy0, hx1, hy1 = _bbox(hole)
                        assert signed_area(hole) >= 0 and sx0 <= hx0 and sy0 <= hy0 and hx1 <= sx1 and hy1 <= sy1
    if not checked:
        pytest.skip("no file with a SpatialObj column fetched")


def test_fixed_decimals_satisfy_the_profit_formula():
    df = fy.read_yxdb(
        corpus_file(
            "kumarritik24/Sales-Performance-Optimization-DC-Industries", "answers/Order Data Complete_backup.yxdb"
        )
    )
    for profit, price, cost, qty in zip(
        df["Profit"], df["Sale Price"], df["Cost per Item"], df["Quantity"], strict=True
    ):
        assert profit == (price - cost) * qty


def test_blobs_are_complete_images_with_valid_checksums():
    df = fy.read_yxdb(corpus_file("MalavikaKatta/Blood-Cell-Classification-Alteryx", "blood_cell_holdout.yxdb"))
    for image in df["image"].to_list() + df["image_processed"].to_list():
        assert image[:8] == b"\x89PNG\r\n\x1a\n"
        pos, chunk = 8, b""
        while chunk != b"IEND":
            (length,) = struct.unpack(">I", image[pos : pos + 4])
            chunk, body = image[pos + 4 : pos + 8], image[pos + 8 : pos + 8 + length]
            assert zlib.crc32(chunk + body) == struct.unpack(">I", image[pos + 8 + length : pos + 12 + length])[0]
            pos += 12 + length
        assert pos == len(image)


def test_bools_match_the_rule_that_set_them():
    df = fy.read_yxdb(corpus_file("relee713/alteryx", "Task3Output.yxdb"))
    assert df["Readmit"].equals(df["Sequence ID"] > 1, check_names=False)
