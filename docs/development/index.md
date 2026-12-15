# Development

How to report issues, branch, write the changelog and open a pull request is
in [CONTRIBUTING.md](https://github.com/equinor/geodetic-engine/blob/main/CONTRIBUTING.md).
This page covers the environment, the checks and the documentation build.

## Environment

Use the devcontainer ({doc}`/getting-started/installation`). CI builds and
tests in the same image, so a local run gives the same answers as CI.

```bash
uv sync --extra dev --extra docs
uv run pytest tests/test_environment.py   # check the environment first
```

## Tests and checks

```bash
# The usual run: everything except the exhaustive dataset sweep (about 1,900 tests).
uv run pytest

# Everything, including the sweep of tests/testdataset (about 15,000 tests),
# on all logical cores. Arguments are passed through to pytest.
scripts/run_all_tests.sh

# What CI runs besides the tests.
uv run ruff check geodetic_engine tests
uv run ruff format --check geodetic_engine tests
uv run mypy geodetic_engine
uv run lint-imports
uv run python scripts/sync_pins.py --check
```

`pyproject.toml` deselects the `dataset` marker by default. The sweep is worth
running before a release, or after changing operation selection. It takes
minutes, not seconds, which is why it is opt-in. Tests marked `network` need a
reachable Georepository instance and credentials.

The bin grid property tests (`tests/bingrid/test_properties.py`, Hypothesis)
run a fixed set of examples by default, so that every machine gets the same
run. To draw fresh examples, as CI does in a separate step:

```bash
uv run pytest tests/bingrid/test_properties.py --hypothesis-profile=geodetic-engine-random
```

CI runs these as two separate GitHub workflows, so a red check says which kind
of problem it is:

- **Lint and type check** (`.github/workflows/lint.yml`): `ruff`, `mypy`,
  `lint-imports`, which checks the import contracts in `pyproject.toml` (see
  {doc}`/background/architecture`), and `scripts/sync_pins.py --check`, which
  fails when a copy of the PROJ and pyproj pins in `.devcontainer/pins.env` is
  stale.
- **Tests** (`.github/workflows/tests.yml`): the unit and integration tests,
  the bin grid property tests with fresh Hypothesis examples, then the dataset
  sweep, with a coverage floor of 80 % across the unit tests and the sweep.

## pyproj wheel builds

The **pyproj wheels** workflow caches the native PROJ build and its
dependencies separately for each platform and architecture. Linux caches a
manylinux image layer; macOS caches PROJ and its dependency prefix; Windows
caches PROJ separately from vcpkg's installed dependencies. Cache identities
include the source versions, build configuration, and relevant toolchain and
runner details. Every run still builds and smoke-tests each Python wheel.
Linux wheels are also tested in the unmodified manylinux image.

The first build for a set of inputs is cold. The workflow runs on the default
branch only: on a push that changes what the wheels are built from, such as
the pins or `pyproject.toml`, and by hand. Its caches are then saved for the
default branch, where every branch can restore them. It does not run on pull
requests. A pull request's caches would be scoped to that pull request, so
each one would rebuild the native dependencies, downloading them from their
upstream servers, and fail whenever one of those is down. To build a
branch's wheels before merging, run the workflow by hand on that branch with
**publish** unchecked. Publishing is refused anywhere but the default branch.
GitHub may evict unused caches, so a later run can be cold again.

A cold build downloads source archives. PROJ and libtiff are published on
`download.osgeo.org`, which at times answers 502 or stalls, so
`scripts/fetch_pyproj_sources.py` fetches both before the build: it tries
each mirror of an archive in turn and keeps the first download with the
pinned SHA-256. `.devcontainer/install-proj.sh` does the same for PROJ and
proj-data. The mirrors are GitHub's releases, the distfiles of FreeBSD,
MacPorts and the Yocto Project, OSUOSL's mirror of OSGeo, and OSGeo last.
pyproj's build script still downloads SQLite, curl, nghttp2 and OpenSSL
from their own servers, without a mirror; its download is patched to fail on
an HTTP error rather than save the error page as the archive.

`fetch_pyproj_sources.py` also runs behind a proxy that inspects TLS, whose
root CA the devcontainer image trusts. Python 3.13 refuses such a proxy's
certificates for their missing Authority Key Identifier, so the script turns
that one check off, as curl has it. It still verifies the certificate chain
and the host name. A mirror the proxy does not let through is passed over.

For a clean native rebuild, run the workflow manually with **rebuild_native**
checked. This bypasses both native and vcpkg cache restores and saves for that
run; it does not delete existing caches. If a restored cache fails validation,
delete the affected cache in GitHub Actions or use a clean rebuild to diagnose
it. Do not select **publish** unless a release is intended.

## The OSDU database in the release wheel

The release wheel ships `geodetic_engine/osdudb/_data/proj_data/proj.db`, the
official OSDU catalogue built into the pinned pyproj wheel's own database
({doc}`/getting-started/installation`). It is generated, gitignored and never
committed; the build backend includes it in the sdist and the wheel when it is
there. **pypi_release** builds it before `uv build`. To build the same file,
and a release like it, locally:

```bash
python scripts/build_bundled_osdudb.py
uv build
python scripts/check_installed_wheel.py dist/*.whl dist/*.tar.gz
```

Both scripts make a new environment with the pyproj wheel
`.devcontainer/pins.env` pins: the first with this checkout, the
second with the built wheel, reading the pins from the wheel itself. They need
network access to PyPI and the project's pyproj index. The second runs
`scripts/check_package_dist.py` there, which compares the shipped database's
metadata (PROJ release, database layout, EPSG version) with that pyproj's own
`proj.db`, then checks that OSDU lookups answer with no `PROJ_DATA` and no
build step, as CI does on Linux and Windows. No PROJ or pyproj version is
stated in these scripts or the workflows that run them, so moving the pins
needs no change to them.

The devcontainer reads `build/proj.db` through `PROJ_DATA` whether the file is
there or not, and the test suite runs with `GEODETIC_ENGINE_OSDU_DB=0`.

## Building the documentation

The documentation is built with [Sphinx](https://www.sphinx-doc.org/). Pages
are written in [MyST Markdown](https://myst-parser.readthedocs.io/), a Markdown
dialect with Sphinx's cross-referencing, so there is no reStructuredText to
learn.

```bash
uv run --extra docs sphinx-build -W --keep-going -b html docs docs/_build/html
```

Or build and serve it on <http://127.0.0.1:8000> in one step
(`--help` lists the options, including `--live` for rebuild-on-save):

```bash
scripts/build-docs.sh
```

Open `docs/_build/html/index.html` in a browser. For a live preview that
rebuilds on save:

```bash
uv run --extra docs sphinx-autobuild docs docs/_build/html
```

`-W` turns every warning into an error, and cross-references are checked
strictly (`nitpicky = True`). A broken link to a class or a page fails the
build, just as a failing test would. Run the docstring examples with:

```bash
uv run pytest --doctest-modules geodetic_engine -o addopts=""
```

If `sphinx-build` fails at startup with `unsupported locale setting`, set
`LC_ALL=C.UTF-8`. The devcontainer sets it for you.

### How the site is put together

| Path | What it is |
|---|---|
| `docs/conf.py` | Sphinx configuration: the [Furo](https://pradyunsg.me/furo/) theme, extensions, cross-reference checking |
| `docs/_static/custom.css`, `logo.svg`, `favicon.svg` | Site styling on top of Furo, and the logo |
| `docs/_ext/geodetic_docs.py` | Local extension: generates the API pages from `__all__`, copies the notebooks, resolves references to private module paths |
| `docs/_ext/kernel_startup.py` | Runs first in every kernel that executes a page: plotly figures as HTML a static page can show, and no browser tabs |
| `docs/figure/` | Figures as SVG files, with the scripts that draw them: `uv run python docs/figure/across_a_zone.py` |
| `docs/_templates/autosummary/` | Layout of each generated API page |
| `docs/getting-started/`, `docs/user-guide/`, `docs/background/` | Hand-written pages |
| `docs/api/` | **Generated** on every build from each subpackage's `__all__`; gitignored |
| `docs/examples/notebooks/` | **Copied** from `examples/` on every build; gitignored |
| `docs/_static/switcher.json` | The two versions the site serves, `stable` and `dev`, for a version switcher; Furo shows none, so the announcement bar links them |

Pages with a `file_format: mystnb` header are notebooks written as Markdown.
Their `{code-cell}` blocks run during the build, and the output is included in
the page. A cell expected to raise is tagged `raises-exception`. Any other
error fails the build. Results are cached in `docs/_build/.jupyter_cache`, so
only changed pages are re-run. The cache keys on a page's code alone, so after
changing `docs/_ext/kernel_startup.py`, delete it to re-run every page.

### Adding to the API reference

Nothing to do. Export the name from its subpackage's `__all__` and it gets a
page. A type that public functions return or accept but that is not exported
can be listed in `SUPPORTING` in `docs/_ext/geodetic_docs.py`.

### Adding a page

Create a `.md` file in the relevant section and add it to that section's
`toctree`. Use an executed page (`file_format: mystnb`) for anything that shows
coordinates, so the numbers cannot go stale.

## Docstring style

Docstrings use [Google style](https://sphinxcontrib-napoleon.readthedocs.io/en/latest/example_google.html),
rendered by `sphinx.ext.napoleon`:

```python
def transform(source_crs, target_crs, x, y=None, z=None, *, operation=None):
    """Transform points between two CRSs in one call.

    Longer description: when to use it, what it checks, what it refuses.

    Args:
        source_crs: CRS the input coordinates are in.
        operation: EPSG coordinate operation to apply, for example
            ``"EPSG:15670"``.

    Returns:
        The transformed coordinates and their provenance.

    Raises:
        AmbiguousOperationError: If no operation was given and the
            transformation involves an unbound datum change.

    Example:
        >>> result = transform("EPSG:4258", "EPSG:25832", (10.75, 59.91),
        ...                    operation="EPSG:16032")
        >>> result.operation.authority_code
        'EPSG:16032'
    """
```

- Every public name gets a one-line summary, then a description.
- Functions and methods list `Args`, `Returns`, and `Raises` with the
  package's own exceptions.
- Dataclasses list their fields under `Attributes`.
- Cross-reference with Sphinx roles: ``:class:`Transformation` ``,
  ``:func:`~geodetic_engine.geodesy.transform` ``. Refer to private helpers in
  double backticks, not with a role, because they have no page to link to.
- An `Example` is a doctest. It must run offline against the pinned PROJ. Mark
  a line `# doctest: +SKIP` only if it needs a network, credentials or a custom
  database. Use `...` for float tails; `ELLIPSIS` is enabled.

## Publishing the documentation

`.github/workflows/docs.yml` builds the site in the devcontainer image, like
the lint and test workflows:

- **Pull requests**: build with warnings as errors, run the doctests, run the
  link check (reported, not blocking), and upload the HTML as an artifact to
  download and review.
- **Push to `main`**: the same, then deploy to GitHub Pages under `/dev/`,
  with the latest release's documentation under `/stable/`.
- **A release (`0.3.4` onward)**: `pypi_release.yml` runs the workflow on the
  new `v<version>` tag. That run builds the release's documentation, attaches it
  to the GitHub release as `documentation-html.tar.gz`, and runs the workflow on
  `main` again, which deploys it as `/stable/`. A prerelease is never `/stable/`.

The site root redirects to `/stable/`, or to `/dev/` while no release has its
documentation attached (and the `dev/` banner omits the `Latest release` link
until then). `/stable/` is the highest final release with its documentation
attached, so a release whose documentation is still being built, or failed to
build, leaves the one before it in place. A release's documentation is built
once and kept, so `/stable/` does not change as `main` does. To rebuild it, run
the workflow on the release's tag (Actions → Documentation → Run workflow).

One-time repository setting: **Settings → Pages → Build and deployment →
Source: GitHub Actions**.
