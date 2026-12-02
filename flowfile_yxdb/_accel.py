"""Whether the compiled hot path (_speedups, built from _speedups.pyx) is used.

Set FLOWFILE_YXDB_PURE=1 to use the pure-Python reader even when the extension is built. Callers read
``speedups`` at call time, so tests can switch it off with monkeypatch.
"""

from __future__ import annotations

import os

try:
    from flowfile_yxdb import _speedups as speedups
except ImportError:  # not built: the pure-Python reader is used
    speedups = None

if os.environ.get("FLOWFILE_YXDB_PURE"):
    speedups = None


def is_compiled() -> bool:
    """True when reads use the compiled extension."""
    return speedups is not None
