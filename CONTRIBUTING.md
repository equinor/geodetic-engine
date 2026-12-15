# Contributing to geodetic-engine

Thank you for helping to improve `geodetic-engine`. This guide explains how to
report a problem, propose a change and get a pull request merged. The
[development guide](docs/development/index.md) covers the environment, the
checks and the documentation build in full; this page is the short path
through it.

- [Ground rules](#ground-rules)
- [Reporting a bug](#reporting-a-bug)
- [Proposing a feature](#proposing-a-feature)
- [Setting up the development environment](#setting-up-the-development-environment)
- [Making a change](#making-a-change)
- [Opening a pull request](#opening-a-pull-request)
- [Dependencies and pinned versions](#dependencies-and-pinned-versions)
- [Releases](#releases)
- [License](#license)

## Ground rules

`geodetic-engine` exists to return coordinates that someone can defend later.
A wrong coordinate that looks right is worse than no coordinate, so every
change is reviewed against the
[design guarantees](docs/background/guarantees.md):

- **The named operation is the one applied.** A datum change uses the
  transformation the caller named, or the one a bound CRS names. The library
  never picks one on the caller's behalf.
- **Refuse rather than approximate.** No ballpark transformation, no fallback
  to another operation when a grid is missing, and no time-dependent
  transformation without a coordinate epoch. A transformation that cannot be
  carried out exactly as specified raises an error.
- **Provenance on every result.** A result records the operation, grids,
  epoch, PROJ pipeline and `proj.db` fingerprints that produced it.
- **Always `xy` axis order** in the public API.

A change that would relax one of these needs an issue and agreement from the
maintainers before any code is written.

Be respectful and constructive in issues, reviews and discussions. Assume good
intent, keep criticism to the work, and help newcomers find their way.

## Reporting a bug

Search the existing issues on the repository's **Issues** tab first. If none
matches, open a new one with:

1. **The versions behind the answer.** Coordinates depend on PROJ, its EPSG
   dataset and the `proj.db` in use, so paste the output of:

   ```python
   from geodetic_engine import database
   print(database.info().versions())
   ```

2. **A minimal example** that reproduces the problem: the source and target
   CRS, the operation, and the input coordinates.
3. **What you expected, and where that value comes from**, for example a
   worked example in IOGP Guidance Note 7-2, a published control point or
   another engine. For a transformation, include `result.pipeline` and
   `result.operation`.
4. **The full traceback** for an unexpected exception.

An error that refuses an ambiguous or unsafe transformation, such as
`AmbiguousOperationError` or `MissingGridError`, is usually intended. If you
think the refusal is wrong, explain why in the issue.

## Proposing a feature

Open an issue that describes the problem to solve before opening a large pull
request. Say who needs it, what the call would look like, and how its result
can be checked. Agreeing on the approach first saves rework, particularly for
changes to the public API, to operation selection, or to the format of
results and provenance.

Small fixes, such as a typo, a broken link or a clearer error message, can go
straight to a pull request.

## Setting up the development environment

The library needs the pinned PROJ built from source and pyproj built against
it, because the EPSG dataset inside `proj.db` is part of every answer. The
supported environment is the devcontainer, which CI also uses, so a local run
gives the same answers as CI:

1. Install [Docker](https://docs.docker.com/get-docker/) and
   [VS Code](https://code.visualstudio.com/) with the
   [Dev Containers](https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-containers)
   extension.
2. Clone the repository, open it in VS Code and choose
   **Dev Containers: Reopen in Container**.

Creating the container builds PROJ, installs the `dev` and `docs` extras with
[uv](https://docs.astral.sh/uv/), builds the OSDU `proj.db` and runs the
environment checks. Without VS Code:

```bash
./.devcontainer/install-proj.sh                          # build the pinned PROJ
PROJ_DIR=/usr/local PROJ_WHEEL=false uv sync --extra dev # pyproj from source
uv run pytest tests/test_environment.py                  # verify
```

If `tests/test_environment.py` fails, fix that first. Any other failure would
otherwise be answered by a different PROJ or EPSG dataset and read as a
geodesy bug.

Python 3.13 is the minimum supported version; CI also tests 3.15.

## Making a change

### Branches

Create a branch from an up-to-date `origin/main`, **without** tracking it:

```bash
git fetch origin
git switch --no-track -c fix/short-description-issue-123 origin/main
git push -u origin HEAD
```

`--no-track` matters: a branch that tracks `origin/main` can be pushed
straight to `main` by an editor's sync button. Name the branch `feature/...`
or `fix/...`, ending with the issue number when there is one. Keep each branch
to one topic.

### Code style

- Format and lint with [Ruff](https://docs.astral.sh/ruff/) (line length 88,
  rules in [`pyproject.toml`](pyproject.toml)). The devcontainer installs the
  Ruff extension for VS Code.
- Type-check with [mypy](https://mypy-lang.org/) in strict mode. Type every
  function in `geodetic_engine`.
- The public API of a subpackage is its `__all__`. A name exported there gets
  an API reference page automatically.
- Respect the import contracts in `pyproject.toml`, which `lint-imports`
  checks; [Architecture](docs/background/architecture.md) explains the
  layering. `tests/test_layering.py` also checks which modules each
  subpackage loads; for example, importing `geodetic_engine.geodesy` or
  `geodetic_engine.catalog` must not load shapely.
- Raise the package's own exception types, with a message that says what was
  refused and how to fix the call.
- Write comments that explain *why*, not *what*.
- Every workaround for a defect or gap in PROJ, pyproj, the EPSG dataset, OSDU
  or ESRI WKT gets an entry in [`docs/workarounds.md`](docs/workarounds.md),
  with the symptom, the cause, what the package does, where the code is and
  when the workaround can be removed.

### Docstrings

Public names get [Google-style](https://sphinxcontrib-napoleon.readthedocs.io/en/latest/example_google.html)
docstrings: a one-line summary, a description, then `Args`, `Returns` and
`Raises`, and `Attributes` for dataclasses. An `Example` section is a doctest
that must run offline against the pinned PROJ. See
[Docstring style](docs/development/index.md#docstring-style) for the details.

### Tests

- A fix or a new behaviour comes with tests that fail without it. Put them in
  the directory under `tests/` that matches the subpackage, for example
  `tests/geodesy/` for `geodetic_engine/geodesy/`.
- Take expected coordinates from an independent source where one exists, such
  as a guidance-note worked example, a published value or another engine, and
  name that source in the test. A value copied from the package's own output
  only guards against change; say so where you use one.
- A test that points PROJ at another `proj.db` uses `reading_proj_data()` from
  [`tests/support.py`](tests/support.py) rather than calling
  `pyproj.datadir.set_data_dir()` on the test thread.
- Tests marked `network` need a reachable Georepository instance and
  credentials. Tests marked `dataset` are the exhaustive sweep of
  `tests/testdataset`, which is opt-in.

```bash
uv run pytest                                  # the usual run
uv run pytest tests/geodesy -k helmert         # a subset
scripts/run_all_tests.sh                       # everything, including the dataset sweep
uv run pytest --doctest-modules geodetic_engine -o addopts=""   # docstring examples
```

Run the dataset sweep after changing operation selection. CI enforces a
coverage floor of 80 % across the unit tests and the sweep.

### Documentation

The documentation is built with Sphinx from [MyST Markdown](https://myst-parser.readthedocs.io/)
under [`docs/`](docs/). Update the user guide when behaviour changes.

- Build with warnings as errors, as CI does:

  ```bash
  uv run --extra docs sphinx-build -W --keep-going -b html docs docs/_build/html
  ```

  Or build and serve it on <http://127.0.0.1:8000> with `scripts/build-docs.sh`.
- Add a new page to its section's `toctree`. Use an executed page
  (`file_format: mystnb`) for anything that shows coordinates, so the numbers
  cannot go stale.
- Edit example notebooks in [`examples/`](examples/). `docs/api/` and
  `docs/examples/notebooks/` are generated on every build and gitignored.

### Changelog

Record every change that a user, a packager or a contributor would notice in
[`CHANGELOG.md`](CHANGELOG.md), which follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/):

- Add the entry under `## Unreleased` at the top of the file, creating that
  heading if it is missing, in the right group: `Added`, `Changed`,
  `Deprecated`, `Removed`, `Fixed` or `Security`.
- Write for the reader of the release notes: what changed and what they will
  notice. End the entry with the issue or pull request number, as in `(#123)`.
- Do not rename `## Unreleased` to a version. The release does that, and the
  release workflow takes the GitHub release notes from the section headed
  `## X.Y.Z - YYYY-MM-DD`.

Refactoring and test changes with no visible effect need no entry.

## Opening a pull request

Before you open it, run what CI runs:

```bash
uv run ruff check geodetic_engine tests
uv run ruff format --check geodetic_engine tests
uv run mypy geodetic_engine
uv run lint-imports
uv run python scripts/sync_pins.py --check
uv run pytest
```

Then open a pull request against `main`, as a draft if you want early
feedback. In the description:

- Say what changes and why, and link the issue (`Closes #123`).
- Say how you tested it, and give the source of any new or changed expected
  values.
- Point out anything that needs a reviewer's particular attention, such as a
  change to public API, to results or to provenance.

Checklist:

- [ ] Tests cover the change and pass.
- [ ] Ruff, mypy, `lint-imports` and the pins check pass.
- [ ] Docstrings, the user guide and `docs/workarounds.md` are updated where
      relevant.
- [ ] `CHANGELOG.md` has an entry under `## Unreleased`.
- [ ] No credentials, local paths or generated files (`build/`, `local/`,
      `docs/api/`, the OSDU `proj.db`) are committed.

These workflows run on every pull request:

| Workflow | What it checks |
|---|---|
| **Lint and type check** | Ruff, mypy, the import contracts and the pins check |
| **Tests** | The test suite with coverage, Hypothesis property tests with fresh examples and the dataset sweep on Linux; the test suite on Python 3.15; the database tests and the installed wheel on Windows and Linux |
| **Documentation** | The Sphinx build with warnings as errors and the doctests; a non-blocking link check; the built HTML as a downloadable artifact |

The **pyproj wheels** workflow does not run on pull requests. If your change
touches what the wheels are built from, such as the pins or `pyproject.toml`,
a maintainer can run it by hand on your branch.

A maintainer reviews the pull request. Answer review comments with further
commits, and keep the branch up to date with `main`. A maintainer merges the
pull request once checks pass and it is approved.

## Dependencies and pinned versions

- Add a dependency with `uv add <package>`, or `uv add --optional dev
  <package>` for a development tool, and commit both `pyproject.toml` and
  `uv.lock`. CI installs with `uv sync --locked`, which fails on a stale
  lockfile.
- Give a lower bound. When a bound exists because of a security advisory or a
  known bug, say so in a comment next to it, as the existing entries do.
- The PROJ, proj-data and pyproj releases are stated in one place,
  [`.devcontainer/pins.env`](.devcontainer/pins.env). After changing it, run
  `uv run python scripts/sync_pins.py` to update every copy. To move to a new
  release, follow
  [runbooks/upgrading-proj-and-pyproj.md](runbooks/upgrading-proj-and-pyproj.md).

## Releases

Maintainers make releases; contributors do not change the version number.
A release is a commit titled `Bump version to X.Y.Z and update changelog for
release` that sets the version in `pyproject.toml` and `uv.lock` and renames
`## Unreleased` to `## X.Y.Z - YYYY-MM-DD`, followed by a run of the
**pypi_release** workflow. That workflow publishes `pygeodetic-engine` to PyPI,
tags `vX.Y.Z`, creates the GitHub release from the changelog section and
publishes the release's documentation as `stable/`. Version numbers follow
[PEP 440](https://peps.python.org/pep-0440/).

## License

`geodetic-engine` is licensed under the [Apache License 2.0](LICENSE). Unless
you state otherwise, a contribution you submit is licensed under the same
terms, as section 5 of the license sets out. Only contribute code or data that
you have the right to submit under that license. Third-party data or code must
come under a compatible license and be attributed in [`NOTICE`](NOTICE).
