"""Recompute each corpus file's record count, field types and value digest into corpus/manifest.json.

The digests are a regression baseline: they pin what this reader returns today, not an independent truth. Run it
only after a change you have checked (tests/test_corpus.py holds the independent cross-checks), and review the diff.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
from support import MANIFEST, frame_digest, local_path  # noqa: E402

import flowfile_yxdb as fy  # noqa: E402


def main() -> int:
    doc = json.loads(MANIFEST.read_text())
    updated = missing = 0
    for entry in doc["files"]:
        path = local_path(entry)
        if not path.exists():
            missing += 1
            continue
        df = fy.read_yxdb(path)
        entry["records"] = df.height
        entry["field_types"] = sorted({f.type for f in fy.read_schema(path)})
        entry["digest"] = frame_digest(df)
        updated += 1
    MANIFEST.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
    print(f"{updated} entries updated, {missing} not present locally (run scripts/fetch_corpus.py)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
