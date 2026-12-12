# flowfile-yxdb

Read Alteryx `.yxdb` files into [Polars](https://pola.rs), whichever engine wrote them.

Alteryx writes `.yxdb` in two unrelated layouts that share the extension: the classic engine's ("E1", header
`Alteryx Database File`) and the AMP engine's ("E2", header `Alteryx e2 Database file`, the default in recent
Designer versions). `read_yxdb` looks at the header and reads either one.

Reading is strict. A record that does not decode exactly raises `DecodeError` naming the record and field; it never
comes back as a row of nulls.

Part of the [Flowfile](https://github.com/Edwardvaneechoud/Flowfile) project family.

## Use

```python
import flowfile_yxdb as fy

df = fy.read_yxdb("output.yxdb")  # one DataFrame
for batch in fy.iter_batches("big.yxdb", 65_536):  # bounded memory
    ...
lf = fy.scan_yxdb("big.yxdb")  # LazyFrame (Polars IO plugin)
geo = fy.read_yxdb("areas.yxdb", spatial="wkb")  # SpatialObj columns as WKB

fy.read_schema("output.yxdb")  # Alteryx field names and types
fy.yxdb_format("unknown.yxdb")  # "e1" or "e2"; NotYxdbError for anything else
```

```bash
flowfile-yxdb info output.yxdb
flowfile-yxdb to-parquet output.yxdb output.parquet
flowfile-yxdb to-parquet areas.yxdb areas.parquet --spatial wkb
```

| Alteryx type | Polars type |
|---|---|
| Bool | Boolean |
| Byte, Int16, Int32, Int64 | UInt8, Int16, Int32, Int64 |
| Float, Double | Float32, Float64 |
| FixedDecimal | Decimal(38, scale) |
| String, WString, V_String, V_WString | String |
| Date, DateTime, Time | Date, Datetime("us"), Time |
| Blob, SpatialObj | Binary (SpatialObj as Alteryx's ESRI shape bytes, or WKB with `spatial="wkb"`) |

## Status

Polars is the only runtime dependency. Decompression (Snappy for E2, LZF for E1) and record decoding are compiled
with Cython (`flowfile_yxdb/_speedups.pyx`, built by `setup.py` at install time); the pure-Python modules
(`_snappy.py` and `decode.py` for E2, `e1.py` for E1) are the fallback and the reference, and the tests run both on
the same files.
`fy.is_compiled()` says which one is in use; `FLOWFILE_YXDB_PURE=1` forces pure Python, and
`FLOWFILE_YXDB_PURE_BUILD=1` installs without a C compiler.

| On this machine (Apple silicon, Python 3.12) | Compiled | Pure Python |
|---|---|---|
| 182-file test corpus, 193 MB | 4.1 s | 32.7 s |
| `pcardSmallSampleClean.yxdb`, 1,012,364 rows × 17 | 1.5 s | 10.0 s |
| `market_data.yxdb`, 1,328,524 rows × 5 | 0.35 s | 3.7 s |

### E1 (classic engine)

E1 is documented (Alteryx published a reader, OpenYXDB). On Alteryx's own sample data, 92 E1 files give exactly the
values the [`yxdb`](https://pypi.org/project/yxdb/) package gives (6.4 million cells, compared through Parquet that
Flowfile's `yxdb`-based converter wrote); `tests/test_e1_reference.py` repeats this when `YXDB_E1_REFERENCE_DIR`
points at such a folder. It also reads the `Time` fields `yxdb` 1.1.1 cannot, and spatial files, whose spatial-index
blocks follow the last record.

### E2 (AMP engine)

Tested against 182 public E2 files from 56 GitHub repositories: all 182 decode and none is refused.

Decoding without an error is not proof that the values are right. So every field type that occurs in the corpus is also checked against truth carried inside the files themselves (`tests/test_corpus.py`):

| Type | Check |
|---|---|
| Integers | money columns equal the Double copy of the same 13,101 rows; annual salary = 52 × weekly |
| Double, DateTime | trip duration = stop time − start time (56,164 rows) |
| DateTime | equals the email header text it was parsed from (26,751 rows) |
| Date | equals the text it was parsed from (1,012,364 rows); birthday equals year, month and day columns |
| Float | equals float32 of the text copy of the same codes (13,101 rows); 702 zeros are zeros in the CSV they came from |
| Long strings | a 37,048-character value stored in a blob block parses as JSON; a 15.5 MB filing is complete |
| FixedDecimal | Profit = (Sale Price − Cost per Item) × Quantity (1,500 rows) |
| Bool | `Readmit` = `Sequence ID > 1` (8,365 rows) |
| Blob | 24 images are complete PNGs with valid checksums |
| SpatialObj | 200,000 points equal their Latitude/Longitude columns; county polygons lie inside Maine |

Not covered, because no public file has them: Time, WString, negative 4-byte and any 8-byte integers, and nulls of
Bool, Byte, Int16, FixedDecimal, DateTime and Blob. A prefix byte that no public file shows for a type is refused.

The main difference from earlier work is the integer encoding: a prefix gives a width of 1 (unsigned), 2, 4 or 8
(signed) bytes per value. There is no per-file "base" to guess. [FORMAT.md](FORMAT.md) describes both formats, the
evidence for each part of E2, and what is still unknown (Time and WString have never been seen in a public E2 file).

### Spatial

Alteryx stores a SpatialObj value as an ESRI shape. `spatial="wkb"` (on `read_yxdb`, `iter_batches`, `scan_yxdb`
and the CLI's `to-parquet --spatial wkb`), or `fy.shape_to_wkb` for one value, converts Point, PolyLine, Polygon and
MultiPoint to WKB, which Shapely, GeoPandas and DuckDB read. Coordinates are copied as stored; the file does not say
their coordinate system. The part that needs care is polygons: ESRI lists rings flat, WKB nests holes in their outer
ring (see the docstring of `flowfile_yxdb/spatial.py` for the rule).

All 241,158 spatial values in the corpus (220,116 points, 21,042 polygons with up to 1,630 parts) give the same
geometry as [pyshp](https://pypi.org/project/pyshp/) reading the same shapes; `tests/test_corpus.py` checks that no
vertex is lost and that every hole lies in its outer ring. 592 of those polygons are invalid by Shapely's rules
(rings that touch themselves), as they are in the source. Shapes with Z or M values have not been seen in an Alteryx
file and raise `DecodeError`. The conversion adds about 0.2 s per 100,000 single-ring polygons; polygons with holes
or several parts cost more (about 1 s per 100,000 that have four outer rings with a hole each).

## Tests

```bash
uv sync                                  # also compiles the Cython extension (needs a C compiler)
uv run pytest -m "not corpus"            # synthetic files: every rule and error path, compiled and pure
uv run python scripts/fetch_corpus.py    # ~190 MB of public files, pinned by commit and SHA-256
uv run pytest                            # adds the corpus: baseline digests and cross-checks
uv build                                 # sdist and a platform wheel with the extension
```

CI (`.github/workflows/test.yml`) runs lint, the synthetic tests on Linux, macOS and Windows for Python 3.10–3.14
(compiled and pure), and the corpus tests. Releases: see [RELEASING.md](RELEASING.md).

uv rebuilds the extension when `_speedups.pyx`, `setup.py` or `pyproject.toml` change (`[tool.uv] cache-keys`).

The corpus files belong to their authors and are never committed: `corpus/manifest.json` lists where each one comes
from, and `scripts/fetch_corpus.py` downloads them into the ignored `corpus/files/`. The digests in the manifest are a
regression baseline for this reader. After a deliberate change, `scripts/update_baseline.py` rewrites them; review
that diff.

## Credits

The corpus started from Sigilweaver's [YXDB-Sources](https://github.com/Sigilweaver/YXDB-Sources) index.

## License

MIT
