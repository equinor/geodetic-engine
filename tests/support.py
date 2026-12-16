"""Helpers shared by test modules that read PROJ's own data directory."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pyproj
import pytest

from geodetic_engine.projdb.schema import BUILD_HISTORY_TABLE, ESRI_DEFINITION_TYPES

# The releases of Esri's projection engine data committed in the repository.
COMMITTED_ESRI = Path(__file__).resolve().parents[1] / "catalogs" / "esri"

# Directory names holding what a file: URI reads as syntax: "#" begins a
# fragment, "?" a query and "%" an escape. Each is legal in a file name, so a
# database may be installed under one; Windows forbids only the "?".
URI_SYNTAX_DIRECTORIES = (
    pytest.param("with#hash", id="hash"),
    pytest.param("with%41percent", id="percent"),
    pytest.param(
        "with?query",
        id="query",
        marks=pytest.mark.skipif(os.name == "nt", reason="Windows forbids '?'"),
    ),
)


def installed_proj_db() -> Path:
    """The ``proj.db`` PROJ was installed with: the first on its search path
    that this package did not build.

    ``PROJ_DATA`` may list several directories. The devcontainer's puts
    ``local/proj-data`` first, whose ``proj.db`` links to ``build/proj.db``
    once the OSDU catalogue is built into it, then the installed data
    directory, then ``local/grids``. Tests copy this database as a clean base,
    so a database this package built is skipped. An opt-in patched copy
    (``link-local-grids.sh --patched-copy``) is not a build and is returned
    when it comes first.
    """
    for directory in pyproj.datadir.get_data_dir().split(os.pathsep):
        candidate = Path(directory) / "proj.db"
        if candidate.is_file() and not _built_here(candidate):
            return candidate
    raise FileNotFoundError("no proj.db on PROJ's search path that was not built here")


def reading_proj_data[T](directory: Path | str, check: Callable[[], T]) -> T:
    """Run ``check`` with PROJ reading ``directory``, in a thread of its own.

    pyproj gives each thread its own PROJ context, and ``set_data_dir()``
    resets the caller's. Objects this thread's caches still hold would then be
    identified against a cold context, after which PROJ builds a datum
    ensemble as a plain datum ("An identified CRS can turn a datum ensemble
    into a datum" in docs/workarounds.md). Switching in another thread leaves
    this thread's context as it is.
    """
    previous = pyproj.datadir.get_data_dir()

    def switched() -> T:
        pyproj.datadir.set_data_dir(str(directory))
        try:
            return check()
        finally:
            pyproj.datadir.set_data_dir(previous)

    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(switched).result()


def _built_here(database: Path) -> bool:
    try:
        with closing(
            sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        ) as connection:
            row = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (BUILD_HISTORY_TABLE,),
            ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def committed_esri_release() -> Path:
    """The committed Esri release PROJ's ESRI objects come from."""
    version = pyproj.database.get_database_metadata("ESRI.VERSION")
    for provenance in sorted(COMMITTED_ESRI.glob("*/source.json")):
        stated = json.loads(provenance.read_text(encoding="utf-8"))
        if f"ArcGIS Pro {stated.get('arcgis_pro')}" == version:
            return provenance.parent
    raise FileNotFoundError(f"no release in {COMMITTED_ESRI} documents {version}")


def committed_esri_entries(esri_type: str, *wkids: int) -> list[dict[str, Any]]:
    """Entries of one list of the committed Esri release, by code, in order."""
    path = committed_esri_release() / f"pe_list_{esri_type}.json"
    (entries,) = [
        value
        for value in json.loads(path.read_text(encoding="utf-8")).values()
        if isinstance(value, list)
    ]
    found = {entry["wkid"]: entry for entry in entries}
    return [found[wkid] for wkid in wkids]


def write_esri_release(
    directory: Path,
    entries: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    arcgis_pro: str | None = None,
    release: str = "3.6.0",
    commit: str = "0123456789abcdef0123456789abcdef01234567",
) -> Path:
    """A release of Esri's data, as geodetic-osdudb download-esri writes one.

    Every list a build reads is written, empty unless ``entries`` gives it
    entries. The ArcGIS Pro version defaults to the one PROJ's ESRI objects
    come from, so that a build takes the release.
    """
    if arcgis_pro is None:
        version = str(pyproj.database.get_database_metadata("ESRI.VERSION"))
        arcgis_pro = version.removeprefix("ArcGIS Pro ")
    directory.mkdir(parents=True, exist_ok=True)
    files: dict[str, dict[str, Any]] = {}
    contents = {"license.txt": b"Apache License, Version 2.0\n"}
    for esri_type in ESRI_DEFINITION_TYPES:
        contents[f"pe_list_{esri_type}.json"] = json.dumps(
            {f"{esri_type}s": list(entries.get(esri_type, ()))}
        ).encode()
    for name, content in contents.items():
        (directory / name).write_bytes(content)
        files[name] = {"sha256": hashlib.sha256(content).hexdigest()}
    (directory / "source.json").write_text(
        json.dumps(
            {
                "license": "Apache-2.0",
                "commit": commit,
                "release": release,
                "arcgis_pro": arcgis_pro,
                "files": files,
            }
        ),
        encoding="utf-8",
    )
    return directory
