"""Verify that a release carries the official OSDU catalogue and its database.

    python scripts/check_package_dist.py dist/*.whl [dist/*.tar.gz]

The wheel must hold the catalogue with matching provenance, each release of
Esri's projection engine data with its licence and the files its source.json
records, and the proj.db built from them, alone in its directory, built from
the pinned pyproj wheel's own database, recording the ESRI WKT of the Esri
release that database's ESRI objects come from. Its metadata (PROJ release,
database layout, EPSG version) must be that database's, read from the pyproj
installed here, which must link the PROJ release the wheel's own
geodetic_engine/_pins.env pins; or from --reference-proj-db. Nothing is pinned
here. An sdist given as well must carry the same database.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import tarfile
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

try:
    from sync_pins import package_module, pins_module
except ImportError:  # imported as scripts.check_package_dist, by the tests
    from scripts.sync_pins import package_module, pins_module

# geodetic_engine/_sqlite.py's, which puts a path into the URI as it is:
# Path.as_uri() makes a UNC path's server the URI's authority, which SQLite
# refuses, so a database on a network share could not be read.
_sqlite = package_module("_sqlite")
read_only: Callable[[str | os.PathLike[str]], sqlite3.Connection] = _sqlite.read_only

_DATA = "geodetic_engine/osdudb/_data/"
_CATALOG = _DATA + "CRS_CT_osdu_official_crs_catalog.json"
_PROVENANCE = _DATA + "CRS_CT_osdu_official_crs_catalog.source.json"
_DATABASE_DIRECTORY = _DATA + "proj_data/"
# One directory per release of Esri's projection engine data.
_ESRI = _DATA + "esri/"
_ESRI_RELEASE = re.compile(re.escape(_ESRI) + r"([^/]+)/source\.json")
_DATABASE = _DATABASE_DIRECTORY + "proj.db"
_PINS = "geodetic_engine/_pins.env"
_REQUIRED = (
    "geodetic_engine/_environment.py",
    "geodetic_engine/_pins.py",
    _PINS,
    "geodetic_engine/_bundled_database.py",
    "geodetic_engine/osdudb/__main__.py",
    "geodetic_engine/osdudb/official.py",
    _CATALOG,
    _PROVENANCE,
    _DATABASE,
)
# What a build of the official catalogue records its source_version against.
_OFFICIAL_SOURCE = "osdu/data/data-definitions"
_HISTORY_TABLE = "geodetic_engine_build_history"
_IDENTIFIER_TABLE = "geodetic_engine_osdu_object_identifier"
_REFERENCE_TABLE = "geodetic_engine_osdu_persistable_reference"
_BOUND_CRS_TABLE = "geodetic_engine_osdu_bound_crs"
_ESRI_TABLE = "geodetic_engine_esri_definition"
_ESRI_PROJECT = "Esri/projection-engine-db-doc"
# Where the pinned pyproj wheel keeps its own database.
_WHEEL_BASE = re.compile(r"pyproj[\\/]proj_dir[\\/]share[\\/]proj[\\/]proj\.db$")


def wheel_pins(path: Path) -> Any:
    """The pins a wheel ships, as the package reads them on import."""
    with zipfile.ZipFile(path) as wheel:
        text = wheel.read(_PINS).decode("utf-8")
    return pins_module().parse(text, f"{path}!{_PINS}")


def stock_proj_db(search_path: str) -> Path:
    """The first proj.db on a PROJ search path that this package did not build."""
    for directory in search_path.split(os.pathsep):
        candidate = Path(directory) / "proj.db"
        if candidate.is_file():
            with closing(read_only(candidate)) as connection:
                if not _has_table(connection, _HISTORY_TABLE):
                    return candidate.resolve()
    raise ValueError(f"no proj.db this package did not build on {search_path}")


def installed_proj_db(proj_version: str) -> Path:
    """The pinned PROJ release's own proj.db, from the pyproj installed here."""
    try:
        import pyproj
    except ImportError as error:
        raise ValueError(
            "no pyproj is installed here: run this with the Python of an "
            "environment holding the pinned pyproj wheel, or pass "
            "--reference-proj-db"
        ) from error
    if pyproj.proj_version_str != proj_version:
        raise ValueError(
            f"the pyproj installed here links PROJ {pyproj.proj_version_str}, "
            f"not the pinned {proj_version}"
        )
    return stock_proj_db(pyproj.datadir.get_data_dir())


def official_source_version(provenance: dict[str, Any]) -> str:
    """The source_version a build of the official catalogue records."""
    commit = provenance.get("commit")
    return f"{_OFFICIAL_SOURCE}@{commit or 'sha256:' + str(provenance['sha256'])}"


def esri_releases(directory: Path) -> list[dict[str, Any]]:
    """The ``source.json`` of each release of Esri's data in a directory."""
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(directory.glob("*/source.json"))
    ]


def check_database(
    database: Path,
    *,
    provenance: dict[str, Any],
    proj_version: str,
    reference: Path,
    esri: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Check a bundled OSDU proj.db, opened read-only as PROJ opens it.

    Args:
        database: The bundled database.
        provenance: The bundled catalogue's ``.source.json``.
        proj_version: The PROJ release the package pins.
        reference: That release's own proj.db, the one the build started from.
        esri: The ``source.json`` of each bundled release of Esri's data.

    Returns:
        A summary of what it holds.

    Raises:
        ValueError: If it is not the official catalogue built from the pinned
            PROJ release's own database, or cannot be read where installed.
    """
    try:
        with closing(read_only(reference)) as connection:
            expected = dict(connection.execute("SELECT key, value FROM metadata"))
    except sqlite3.Error as error:
        raise ValueError(f"{reference} cannot be read: {error}") from error
    if expected.get("PROJ.VERSION") != proj_version:
        raise ValueError(
            f"{reference} is for PROJ {expected.get('PROJ.VERSION')}, not the "
            f"pinned {proj_version}"
        )
    try:
        with closing(read_only(database)) as connection:
            return _check_contents(
                connection, provenance=provenance, expected=expected, esri=esri
            ) | {"reference": str(reference)}
    except sqlite3.Error as error:
        raise ValueError(f"the bundled proj.db cannot be read: {error}") from error


def _has_table(connection: sqlite3.Connection, table: str) -> bool:
    return bool(
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
    )


def _check_contents(
    connection: sqlite3.Connection,
    *,
    provenance: dict[str, Any],
    expected: dict[str, str],
    esri: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    # A WAL database needs a writable directory even to be read, and
    # site-packages often is not one.
    (journal,) = connection.execute("PRAGMA journal_mode").fetchone()
    if str(journal).lower() == "wal":
        raise ValueError("the bundled proj.db is in WAL mode")
    if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise ValueError("the bundled proj.db fails SQLite's integrity check")

    # A build keeps its base's metadata, so this holds only for a database
    # built on the pinned PROJ's own: same release, layout and EPSG dataset.
    metadata = dict(connection.execute("SELECT key, value FROM metadata"))
    differing = [
        f"{key}={metadata.get(key)!r}, not {value!r}"
        for key, value in sorted(expected.items())
        if metadata.get(key) != value
    ]
    if differing:
        raise ValueError(
            "the bundled proj.db's metadata differs from the pinned PROJ's own "
            f"proj.db: {'; '.join(differing)}"
        )
    proj_version = metadata["PROJ.VERSION"]
    layout = (
        f"{metadata.get('DATABASE.LAYOUT.VERSION.MAJOR')}."
        f"{metadata.get('DATABASE.LAYOUT.VERSION.MINOR')}"
    )

    tables = {
        name
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    for table in (
        _HISTORY_TABLE,
        _IDENTIFIER_TABLE,
        _REFERENCE_TABLE,
        _BOUND_CRS_TABLE,
        _ESRI_TABLE,
    ):
        if table not in tables:
            raise ValueError(f"the bundled proj.db has no {table} table")
    counts = {
        table: connection.execute(
            f"SELECT count(*) FROM {table} WHERE auth_name = 'OSDU'"
        ).fetchone()[0]
        for table in ("geodetic_crs", "projected_crs")
    }
    for table in (_IDENTIFIER_TABLE, _REFERENCE_TABLE, _BOUND_CRS_TABLE):
        counts[table] = connection.execute(
            f"SELECT count(*) FROM {table} WHERE scheme = 'OSDU'"
        ).fetchone()[0]
    empty = sorted(table for table, count in counts.items() if not count)
    if empty:
        raise ValueError(f"the bundled proj.db has no OSDU rows in {', '.join(empty)}")

    # The ESRI WKT of the one Esri release its ESRI objects come from.
    esri_version = metadata.get("ESRI.VERSION")
    matching = [
        release
        for release in esri
        if f"ArcGIS Pro {release.get('arcgis_pro')}" == esri_version
    ]
    if not matching:
        raise ValueError(
            f"no bundled release of Esri's projection engine data documents "
            f"{esri_version}, which the bundled proj.db's ESRI objects come from"
        )
    # The latest by number, as a build takes it: 3.6.10 after 3.6.2.
    latest = max(
        matching,
        key=lambda release: tuple(
            int(number) for number in re.findall(r"\d+", str(release.get("release")))
        ),
    )
    expected_esri = (
        str(latest.get("release")),
        f"{_ESRI_PROJECT}@{latest.get('commit')}",
    )
    recorded_esri = [
        (str(release), str(source))
        for release, source in connection.execute(
            f"SELECT DISTINCT release, source FROM {_ESRI_TABLE}"
        )
    ]
    if recorded_esri != [expected_esri]:
        raise ValueError(
            f"the bundled proj.db records the ESRI WKT of {recorded_esri or 'none'}, "
            f"not of Esri's release {expected_esri[0]} ({expected_esri[1]})"
        )
    esri_columns = {
        str(column[1])
        for column in connection.execute(f"PRAGMA table_info({_ESRI_TABLE})")
    }
    if "wkt2" not in esri_columns:
        raise ValueError(f"the bundled proj.db's {_ESRI_TABLE} records no WKT 2")
    counts[_ESRI_TABLE] = connection.execute(
        f"SELECT count(*) FROM {_ESRI_TABLE}"
    ).fetchone()[0]

    reports = [
        json.loads(report)
        for (report,) in connection.execute(
            f"SELECT report FROM {_HISTORY_TABLE} ORDER BY sequence"
        )
    ]
    if len(reports) != 1:
        raise ValueError(
            f"the bundled proj.db records {len(reports)} builds, not one fresh build"
        )
    report = reports[0]
    source_version = official_source_version(provenance)
    if report.get("source_version") != source_version:
        raise ValueError(
            f"the bundled proj.db was built from {report.get('source_version')}, "
            f"not the bundled catalogue {source_version}"
        )
    if report.get("authorities") != ["OSDU"]:
        raise ValueError(
            f"the bundled proj.db imports {report.get('authorities')}, not OSDU only"
        )
    if (report.get("proj_version"), report.get("database_layout_version")) != (
        proj_version,
        layout,
    ):
        raise ValueError("the bundled proj.db's build report names another PROJ")
    if not _WHEEL_BASE.search(str(report.get("base_proj_db"))):
        raise ValueError(
            f"the bundled proj.db was built on {report.get('base_proj_db')}, not "
            "the pinned pyproj wheel's own proj.db"
        )
    if (report.get("esri_definitions") or {}).get("recorded") != counts[_ESRI_TABLE]:
        raise ValueError(
            "the bundled proj.db's build report does not record the ESRI WKT it holds"
        )
    return {
        "proj_version": proj_version,
        "layout": layout,
        "source_version": source_version,
        "osdu_counts": counts,
    }


def check_wheel(path: Path, reference: Path | None = None) -> dict[str, Any]:
    """Reject missing, duplicated, or mismatched release resources.

    Args:
        path: The wheel.
        reference: The pinned PROJ release's own proj.db; found from the
            pyproj installed here when omitted.

    Returns:
        A summary of the bundled database, with its SHA-256 and size.
    """
    with zipfile.ZipFile(path) as wheel:
        names = wheel.namelist()
        for name in _REQUIRED:
            if names.count(name) != 1:
                raise ValueError(f"{name} must appear exactly once")
        beside = sorted(
            name
            for name in names
            if name.startswith(_DATABASE_DIRECTORY) and name != _DATABASE
        )
        if beside:
            raise ValueError(
                f"{_DATABASE_DIRECTORY} must hold proj.db alone, not also {beside}"
            )
        for name in ("LICENSE", "NOTICE"):
            matches = [
                entry
                for entry in names
                if entry.endswith((f".dist-info/licenses/{name}", f".dist-info/{name}"))
            ]
            if len(matches) != 1:
                raise ValueError(f"the wheel must include exactly one {name}")
        catalog = wheel.read(_CATALOG)
        metadata = json.loads(wheel.read(_PROVENANCE))
        database = wheel.read(_DATABASE)
        esri = _wheel_esri_releases(wheel, names)
    proj_version = wheel_pins(path).proj_version
    digest = hashlib.sha256(catalog).hexdigest()
    if not isinstance(metadata, dict) or metadata.get("sha256") != digest:
        raise ValueError("the bundled OSDU catalogue does not match its provenance")
    if reference is None:
        reference = installed_proj_db(proj_version)
    with tempfile.TemporaryDirectory() as directory:
        extracted = Path(directory) / "proj.db"
        extracted.write_bytes(database)
        # As read-only as an installation in a system site-packages.
        extracted.chmod(0o444)
        try:
            summary = check_database(
                extracted,
                provenance=metadata,
                proj_version=proj_version,
                reference=reference,
                esri=esri,
            )
        finally:
            extracted.chmod(0o644)
    return summary | {
        "sha256": hashlib.sha256(database).hexdigest(),
        "size": len(database),
    }


def _wheel_esri_releases(
    wheel: zipfile.ZipFile, names: list[str]
) -> list[dict[str, Any]]:
    """The Esri releases a wheel ships, each verified against its source.json.

    Raises:
        ValueError: If it ships none, or one without its licence or with a file
            that is missing or does not match the digest recorded for it.
    """
    releases = []
    for name in sorted(names):
        if (match := _ESRI_RELEASE.fullmatch(name)) is None:
            continue
        directory = f"{_ESRI}{match[1]}/"
        provenance = json.loads(wheel.read(name))
        if f"{directory}license.txt" not in names:
            raise ValueError(f"{directory} must hold Esri's license.txt")
        for file, recorded in sorted((provenance.get("files") or {}).items()):
            if f"{directory}{file}" not in names:
                raise ValueError(f"{directory} lacks {file}, which source.json lists")
            digest = hashlib.sha256(wheel.read(f"{directory}{file}")).hexdigest()
            if digest != recorded.get("sha256"):
                raise ValueError(f"{directory}{file} does not match its source.json")
        releases.append(provenance)
    if not releases:
        raise ValueError(f"the wheel ships no release of Esri's data in {_ESRI}")
    return releases


def check_sdist(path: Path, database_sha256: str) -> None:
    """Reject an sdist that lacks the wheel's bundled database."""
    with tarfile.open(path) as sdist:
        members = [
            member
            for member in sdist.getmembers()
            if member.name.partition("/")[2] == _DATABASE
        ]
        if len(members) != 1:
            raise ValueError(f"{_DATABASE} must appear exactly once")
        stream = sdist.extractfile(members[0])
        if stream is None:
            raise ValueError(f"{_DATABASE} is not a file")
        with stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != database_sha256:
        raise ValueError(f"{_DATABASE} differs from the wheel's")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0] if __doc__ else None
    )
    parser.add_argument("wheel", type=Path, help="the built project wheel")
    parser.add_argument("sdist", type=Path, nargs="?", help="the built sdist")
    parser.add_argument(
        "--reference-proj-db",
        type=Path,
        help=(
            "the pinned PROJ release's own proj.db; by default the one of the "
            "pyproj installed here"
        ),
    )
    args = parser.parse_args()
    try:
        summary = check_wheel(args.wheel, args.reference_proj_db)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        raise SystemExit(f"{args.wheel}: {error}") from error
    counts = summary["osdu_counts"]
    print(
        f"{args.wheel}: bundled OSDU catalogue and database verified: "
        f"{os.path.getsize(args.wheel) / 1e6:.1f} MB wheel, "
        f"proj.db {summary['size'] / 1e6:.1f} MB for PROJ "
        f"{summary['proj_version']} (layout {summary['layout']}, as "
        f"{summary['reference']}), "
        f"{summary['source_version']}, {counts['geodetic_crs']} geodetic and "
        f"{counts['projected_crs']} projected OSDU CRSs, "
        f"{counts[_IDENTIFIER_TABLE]} OSDU ids, "
        f"{counts[_REFERENCE_TABLE]} persistable references, "
        f"{counts[_ESRI_TABLE]} Esri definitions"
    )
    if args.sdist is not None:
        try:
            check_sdist(args.sdist, summary["sha256"])
        except (OSError, ValueError, tarfile.TarError) as error:
            raise SystemExit(f"{args.sdist}: {error}") from error
        print(f"{args.sdist}: carries the same proj.db")


if __name__ == "__main__":
    main()
