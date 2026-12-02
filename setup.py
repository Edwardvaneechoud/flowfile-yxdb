"""Build the Cython extension flowfile_yxdb._speedups; all other metadata is in pyproject.toml.

It needs a C compiler. Set FLOWFILE_YXDB_PURE_BUILD=1 to install the pure-Python reader only.
"""

import os
import sys

from setuptools import Extension, setup

ext_modules = []
if not os.environ.get("FLOWFILE_YXDB_PURE_BUILD"):
    from Cython.Build import cythonize

    args = ["/O2"] if sys.platform == "win32" else ["-O3"]
    ext_modules = cythonize(
        [Extension("flowfile_yxdb._speedups", ["flowfile_yxdb/_speedups.pyx"], extra_compile_args=args)],
        compiler_directives={"language_level": 3},
        quiet=True,
    )

setup(ext_modules=ext_modules)
