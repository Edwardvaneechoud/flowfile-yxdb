import os

import pytest

from flowfile_yxdb import _accel


@pytest.fixture(params=["compiled", "pure"])
def impl(request, monkeypatch):
    """Run a test once through the compiled extension and once through the pure-Python reader."""
    if request.param == "compiled":
        if _accel.speedups is None:
            if os.environ.get("FLOWFILE_YXDB_PURE"):
                pytest.skip("FLOWFILE_YXDB_PURE is set")
            pytest.fail("the compiled extension is not built: run `uv sync`")
    else:
        monkeypatch.setattr(_accel, "speedups", None)
    return request.param
