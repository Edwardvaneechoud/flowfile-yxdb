"""Classic-engine (E1) files against Parquet written from them by another reader.

Point ``YXDB_E1_REFERENCE_DIR`` at a folder of ``.yxdb`` files with ``.parquet`` siblings, for example Alteryx's
sample data converted by Flowfile's ``yxdb``-based converter, which writes SpatialObj columns as ``<name>__spatial``
and widens small integers. Every value must match. Skipped when the variable is not set; the files are not public.
"""

import os
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest

import flowfile_yxdb as fy

pytestmark = pytest.mark.corpus
ROOT = os.environ.get("YXDB_E1_REFERENCE_DIR")
PAIRS = (
    sorted(p for p in Path(ROOT).rglob("*.yxdb") if p.with_suffix(".parquet").exists() and fy.yxdb_format(p) == "e1")
    if ROOT
    else []
)


@pytest.mark.skipif(not ROOT, reason="YXDB_E1_REFERENCE_DIR is not set")
@pytest.mark.parametrize("path", PAIRS, ids=[p.name for p in PAIRS])
def test_values_match_the_reference_parquet(path):
    ours, ref = fy.read_yxdb(path), pl.read_parquet(path.with_suffix(".parquet"))
    assert ours.height == ref.height
    for name in ours.columns:
        ref_name = name if name in ref.columns else f"{name}__spatial"
        a, b = ours[name].to_list(), ref[ref_name].to_list()
        if ours.schema[name] == pl.Decimal or isinstance(ours.schema[name], pl.Decimal):
            a = [None if v is None else Decimal(v).normalize() for v in a]
            b = [None if v is None else Decimal(v).normalize() for v in b]
        assert a == b, name
