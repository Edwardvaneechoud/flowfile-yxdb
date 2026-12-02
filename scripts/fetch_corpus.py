"""Download the public E2 test files listed in corpus/manifest.json into corpus/files/.

Each file is fetched from GitHub at the commit the manifest pins and checked against its SHA-256. Files inside an
Alteryx package (.yxzp, a zip) are listed as ``package.yxzp!/member.yxdb``: the package is fetched and only that
member is written. Files already present with the right hash are skipped.

    python scripts/fetch_corpus.py                 # everything (~190 MB)
    python scripts/fetch_corpus.py --max-mb 5      # skip files larger than 5 MB
"""

from __future__ import annotations

import argparse
import hashlib
import io
import sys
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
from support import load_manifest, local_path  # noqa: E402


def download(repo: str, commit: str, path: str) -> bytes:
    url = f"https://raw.githubusercontent.com/{repo}/{commit}/{urllib.parse.quote(path)}"
    req = urllib.request.Request(url, headers={"User-Agent": "flowfile-yxdb-corpus-fetch"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--max-mb", type=float, default=None, help="skip files larger than this")
    args = parser.parse_args()

    packages: dict[tuple[str, str, str], bytes] = {}
    fetched = skipped = failed = 0
    for entry in load_manifest():
        dest = local_path(entry)
        if dest.exists() and sha256(dest.read_bytes()) == entry["sha256"]:
            skipped += 1
            continue
        if args.max_mb is not None and entry["size"] > args.max_mb * 1e6:
            skipped += 1
            continue
        try:
            if "!/" in entry["path"]:
                package, member = entry["path"].split("!/", 1)
                key = (entry["repo"], entry["commit"], package)
                if key not in packages:
                    packages[key] = download(*key)
                with zipfile.ZipFile(io.BytesIO(packages[key])) as z:
                    data = z.read(member)
            else:
                data = download(entry["repo"], entry["commit"], entry["path"])
        except Exception as e:  # noqa: BLE001
            print(f"FAILED {entry['repo']} {entry['path']}: {e}")
            failed += 1
            continue
        if sha256(data) != entry["sha256"]:
            print(f"HASH MISMATCH {entry['repo']} {entry['path']}: not written")
            failed += 1
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        fetched += 1
        print(f"fetched {entry['repo']} {entry['path']}")
    print(f"{fetched} fetched, {skipped} already present or skipped, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
