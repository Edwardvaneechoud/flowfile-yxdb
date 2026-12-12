"""Read Alteryx .yxdb files, from the classic (E1) and the AMP (E2) engine, into Polars.

>>> import flowfile_yxdb as fy
>>> df = fy.read_yxdb("output.yxdb")            # one DataFrame
>>> for batch in fy.iter_batches("big.yxdb"):   # bounded memory
...     ...
>>> lf = fy.scan_yxdb("big.yxdb")               # lazy

Reading is strict: a record that does not decode to exactly its length raises DecodeError naming the record and
field, rather than coming back as nulls.
"""

from flowfile_yxdb._accel import is_compiled
from flowfile_yxdb.container import Field, is_e2
from flowfile_yxdb.errors import DecodeError, NotYxdbError, YxdbError
from flowfile_yxdb.reader import (
    iter_batches,
    open_yxdb,
    polars_dtype,
    polars_schema,
    read_schema,
    read_yxdb,
    record_count,
    scan_yxdb,
    yxdb_format,
)
from flowfile_yxdb.spatial import shape_to_wkb

__version__ = "0.1.1"

__all__ = [
    "DecodeError",
    "Field",
    "NotYxdbError",
    "YxdbError",
    "is_compiled",
    "is_e2",
    "iter_batches",
    "open_yxdb",
    "polars_dtype",
    "polars_schema",
    "read_schema",
    "read_yxdb",
    "record_count",
    "scan_yxdb",
    "shape_to_wkb",
    "yxdb_format",
]
