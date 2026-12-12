"""Command line: ``flowfile-yxdb info FILE`` and ``flowfile-yxdb to-parquet FILE OUT``."""

from __future__ import annotations

import argparse
import sys

from flowfile_yxdb.errors import YxdbError
from flowfile_yxdb.reader import polars_dtype, read_schema, record_count, scan_yxdb, yxdb_format


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="flowfile-yxdb", description="Read Alteryx .yxdb files (classic and AMP engine)."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    info = sub.add_parser("info", help="print the schema and record count")
    info.add_argument("file")
    conv = sub.add_parser("to-parquet", help="convert to Parquet, streaming in batches")
    conv.add_argument("file")
    conv.add_argument("out")
    conv.add_argument(
        "--spatial", choices=["esri", "wkb"], default="esri", help="SpatialObj columns as ESRI shape bytes or WKB"
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "info":
            fields = read_schema(args.file)
            kind = {"e1": "classic engine (E1)", "e2": "AMP engine (E2)"}[yxdb_format(args.file)]
            print(f"{args.file}: {kind}, {record_count(args.file)} records, {len(fields)} fields")
            for f in fields:
                extra = f" size={f.size}" if f.size is not None else ""
                extra += f" scale={f.scale}" if f.scale is not None else ""
                print(f"  {f.name}: {f.type}{extra} -> {polars_dtype(f)}")
        else:
            scan_yxdb(args.file, spatial=args.spatial).sink_parquet(args.out)
            print(f"wrote {args.out}")
    except YxdbError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
