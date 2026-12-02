"""Helpers shared by the corpus tests and scripts/update_baseline.py."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from decimal import Decimal
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "corpus" / "manifest.json"
FILES = ROOT / "corpus" / "files"


def load_manifest() -> list[dict]:
    return json.loads(MANIFEST.read_text())["files"]


def local_path(entry: dict) -> Path:
    """Where scripts/fetch_corpus.py puts a manifest entry."""
    name = entry["path"].split("!/")[-1].rsplit("/", 1)[-1]
    return FILES / entry["sha256"][:16] / name


def _canon(v) -> str:
    if v is None:
        return "∅"
    if isinstance(v, bool):
        return "T" if v else "F"
    if isinstance(v, bytes | bytearray):
        return "b:" + hashlib.sha256(v).hexdigest()
    if isinstance(v, float):
        return "f:" + repr(v)
    if isinstance(v, int | Decimal | str):
        return f"{type(v).__name__[0]}:{v}"
    if isinstance(v, dt.datetime | dt.date | dt.time):
        return "t:" + v.isoformat()
    raise TypeError(type(v))


def frame_digest(df: pl.DataFrame) -> str:
    """A digest of column names and every value, independent of the Polars version."""
    h = hashlib.sha256()
    for name in df.columns:
        h.update(b"\x01" + name.encode())
        for v in df[name].to_list():
            h.update(_canon(v).encode() + b"\x00")
    return h.hexdigest()
