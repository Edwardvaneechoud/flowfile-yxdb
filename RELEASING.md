# Releasing

Releases are built and published by `.github/workflows/release.yml` through PyPI trusted publishing: no API token is
stored anywhere.

## Once

1. Create the GitHub repository `Edwardvaneechoud/flowfile-yxdb` (public) and push `main`.
2. In the repository's **Settings → Environments**, create `pypi` and `testpypi`. Adding yourself as a required
   reviewer on `pypi` makes every release wait for your click.
3. On [pypi.org](https://pypi.org/manage/account/publishing/), add a **pending trusted publisher**:
   project `flowfile-yxdb`, owner `Edwardvaneechoud`, repository `flowfile-yxdb`, workflow `release.yml`,
   environment `pypi`. Do the same on [test.pypi.org](https://test.pypi.org/manage/account/publishing/) with
   environment `testpypi`.

## Every release

1. Set the version in `pyproject.toml` and in `flowfile_yxdb/__init__.py` (`__version__`); the workflow refuses a
   tag that does not match both.
2. Optional dry run: **Actions → Release → Run workflow**, target `testpypi`. Then check it installs:
   `pip install -i https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ flowfile-yxdb`
3. Tag and push: `git tag v0.1.0 && git push origin v0.1.0`.

## What gets published

| Build | Where | Platforms |
|---|---|---|
| Compiled wheels (cibuildwheel) | `wheels` job | CPython 3.10–3.14 on Linux x86_64 and aarch64 (manylinux), macOS arm64 and x86_64, Windows x86_64 |
| Pure-Python wheel (`py3-none-any`) | `sdist-and-pure` job | everything else; pip picks it only when no compiled wheel fits |
| Source distribution | `sdist-and-pure` job | builds the extension on install (needs a C compiler) |

Every compiled wheel runs the synthetic tests on its own platform before upload, and the pure wheel runs them in a
fresh environment. Free-threaded (`cp314t`) and musl Linux wheels are not built yet.
