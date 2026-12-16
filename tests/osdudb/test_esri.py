"""Recording Esri's ESRI WKT in a built proj.db.

A build given a release of Esri's projection engine data records the WKT Esri
states for each CRS and transformation the database holds, by code. The
releases are small, written by tests.support from the committed release's own
entries, so these need no network.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from geodetic_engine.osdudb import __main__ as cli
from geodetic_engine.osdudb.build import build
from geodetic_engine.osdudb.config import load_config
from geodetic_engine.osdudb.errors import ConfigurationError
from geodetic_engine.osdudb.esri import select_release
from geodetic_engine.projdb.cli import inspect_database
from geodetic_engine.projdb.schema import ESRI_DEFINITION_TYPES
from tests.support import (
    committed_esri_entries,
    committed_esri_release,
    write_esri_release,
)

from .conftest import make_config, write_catalog
from .test_cli import geographic

RELEASE_COLUMNS = (
    "table_name, auth_name, CAST(code AS TEXT), esri_type, wkid, latest_auth_name, "
    "latest_code, "
    "name, deprecated, release"
)


def _entries() -> dict[str, list[dict[str, Any]]]:
    """Esri entries of each case a build tells apart."""
    (wgs84,) = committed_esri_entries("geogcs", 4326)
    (utm31, mercator) = committed_esri_entries("projcs", 23031, 3857)
    (shift,) = committed_esri_entries("geogtran", 1612)
    return {
        "geogcs": [
            wgs84,
            # Listed as geographic, but proj.db's EPSG:23031 is projected.
            {**wgs84, "wkid": 23031, "latestWkid": 23031},
        ],
        "projcs": [
            utm31,
            mercator,
            # Esri moved ESRI:102100 to EPSG:3857; proj.db keeps ESRI:102100.
            # Stated here without WKT 2.
            {
                **mercator,
                "wkid": 102100,
                "authority": "Esri",
                "deprecated": "codechange",
                "wkt2": "",
            },
        ],
        "geogtran": [
            shift,
            {**shift, "wkid": 999001, "latestWkid": 999001, "authority": "Esri"},
            {**shift, "wkid": 999002, "latestWkid": 999002, "wkt": ""},
            # An old code of 1612's that proj.db does not hold.
            {**shift, "wkid": 999003, "latestWkid": 1612, "deprecated": "codechange"},
        ],
    }


def _build(
    tmp_path: Path, base_proj_db: Path, output_db: Path, **overrides: Any
) -> Any:
    catalog = write_catalog(tmp_path / "CRS_CT.json", geographic())
    return build(make_config(base_proj_db, output_db, catalog, **overrides))


def _rows(database: Path, columns: str = RELEASE_COLUMNS) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return connection.execute(
            f"SELECT {columns} FROM geodetic_engine_esri_definition "
            "ORDER BY auth_name, CAST(code AS INTEGER)"
        ).fetchall()


def test_a_build_records_esri_wkt_against_the_objects_proj_db_holds(
    tmp_path: Path, base_proj_db: Path, output_db: Path
) -> None:
    release = write_esri_release(tmp_path / "esri" / "3.6.0", _entries())

    report = _build(tmp_path, base_proj_db, output_db, esri_release=release)

    assert _rows(output_db) == [
        ("helmert_transformation", "EPSG", "1612", "geogtran", 1612, "EPSG", "1612",
         "ED_1950_To_WGS_1984_23", 0, "3.6.0"),
        ("projected_crs", "EPSG", "3857", "projcs", 3857, "EPSG", "3857",
         "WGS_1984_Web_Mercator_Auxiliary_Sphere", 0, "3.6.0"),
        ("geodetic_crs", "EPSG", "4326", "geogcs", 4326, "EPSG", "4326",
         "GCS_WGS_1984", 0, "3.6.0"),
        ("projected_crs", "EPSG", "23031", "projcs", 23031, "EPSG", "23031",
         "ED_1950_UTM_Zone_31N", 0, "3.6.0"),
        ("projected_crs", "ESRI", "102100", "projcs", 102100, "EPSG", "3857",
         "WGS_1984_Web_Mercator_Auxiliary_Sphere", 1, "3.6.0"),
    ]  # fmt: skip
    (shift,) = committed_esri_entries("geogtran", 1612)
    assert _rows(output_db, "wkt, wkt2")[0] == (shift["wkt"], shift["wkt2"])
    assert _rows(output_db, "wkt2")[-1] == (None,)
    section = report.esri_definitions
    assert {
        key: section[key] for key in ("enabled", "release", "recorded", "removed")
    } == {
        "enabled": True,
        "release": "3.6.0",
        "recorded": 5,
        "removed": 0,
    }
    assert section["by_type"]["geogtran"] == {
        "recorded": 1,
        "left_out": 2,
        "superseded_not_in_database": 1,
    }
    assert {(item["wkid"], item["reason"]) for item in section["left_out"]} == {
        (23031, "proj.db's EPSG:23031 is a projected_crs"),
        (999001, "proj.db has no ESRI:999001"),
        (999002, "no WKT"),
    }
    assert report.as_dict()["counts"]["esri_definitions_recorded"] == 5
    assert inspect_database(output_db)["esri_definitions_by_release"] == {"3.6.0": 5}


def test_a_directory_of_releases_gives_the_one_proj_db_comes_from(
    tmp_path: Path, base_proj_db: Path, output_db: Path
) -> None:
    releases = tmp_path / "esri"
    write_esri_release(releases / "3.5.0", {}, arcgis_pro="3.5", release="3.5.0")
    write_esri_release(releases / "3.6.0", _entries())

    report = _build(tmp_path, base_proj_db, output_db, esri_release=releases)

    assert report.esri_definitions["release"] == "3.6.0"


def _altered(release: Path) -> None:
    (release / "pe_list_projcs.json").write_text('{"x": []}', encoding="utf-8")


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (
            lambda root: write_esri_release(
                root / "3.5.0", {}, arcgis_pro="3.5", release="3.5.0"
            ),
            "documents ArcGIS Pro 3.5, but this database's ESRI objects come from",
        ),
        (
            lambda root: _altered(write_esri_release(root / "3.6.0", {})),
            "does not match the SHA-256 source.json records",
        ),
        (
            lambda root: (
                write_esri_release(root / "3.6.0", {}) / "license.txt"
            ).unlink(),
            "has no license.txt",
        ),
    ],
)
def test_a_release_that_does_not_fit_the_database_is_refused(
    tmp_path: Path, base_proj_db: Path, output_db: Path, setup: Any, message: str
) -> None:
    root = tmp_path / "esri"
    setup(root)
    release = next(root.iterdir())

    with pytest.raises(ConfigurationError, match=message):
        _build(tmp_path, base_proj_db, output_db, esri_release=release)
    assert not output_db.exists()


def test_a_directory_with_no_release_for_the_database_names_those_it_has(
    tmp_path: Path,
) -> None:
    write_esri_release(tmp_path / "3.5.0", {}, arcgis_pro="3.5", release="3.5.0")

    with pytest.raises(ConfigurationError, match=r"for ArcGIS Pro 3\.6, only 3\.5\.0"):
        select_release(tmp_path, "ArcGIS Pro 3.6")


def test_an_append_keeps_the_definitions_unless_it_records_another_release(
    tmp_path: Path, base_proj_db: Path, output_db: Path
) -> None:
    release = write_esri_release(tmp_path / "esri" / "3.6.0", _entries())
    _build(tmp_path, base_proj_db, output_db, esri_release=release)

    kept = _build(tmp_path, base_proj_db, output_db, append=True)
    assert kept.esri_definitions == {"enabled": False}
    assert len(_rows(output_db)) == 5

    (shift,) = committed_esri_entries("geogtran", 1612)
    other = write_esri_release(
        tmp_path / "other" / "3.6.0", {"geogtran": [shift]}, commit="f" * 40
    )
    replaced = _build(
        tmp_path, base_proj_db, output_db, append=True, esri_release=other
    )
    assert (
        replaced.esri_definitions["recorded"],
        replaced.esri_definitions["removed"],
    ) == (1, 5)
    assert _rows(output_db, "CAST(code AS TEXT), source") == [
        ("1612", f"Esri/projection-engine-db-doc@{'f' * 40}")
    ]


def test_a_table_of_an_earlier_layout_is_made_again_with_wkt2(
    tmp_path: Path, base_proj_db: Path, output_db: Path
) -> None:
    release = write_esri_release(tmp_path / "esri" / "3.6.0", _entries())
    _build(tmp_path, base_proj_db, output_db, esri_release=release)
    with closing(sqlite3.connect(output_db)) as connection, connection:
        connection.execute(
            "ALTER TABLE geodetic_engine_esri_definition DROP COLUMN wkt2"
        )

    report = _build(
        tmp_path, base_proj_db, output_db, append=True, esri_release=release
    )

    assert (
        report.esri_definitions["recorded"],
        report.esri_definitions["removed"],
    ) == (5, 5)
    (shift,) = committed_esri_entries("geogtran", 1612)
    assert _rows(output_db, "wkt2")[0] == (shift["wkt2"],)


def test_the_release_is_read_from_the_environment_and_the_command_line(
    tmp_path: Path,
) -> None:
    catalog = write_catalog(tmp_path / "CRS_CT.json", geographic())
    from_env = load_config(
        catalog=catalog,
        env={"GEODETIC_ENGINE_ESRI_RELEASE": "catalogs/esri"},
        load_dotenv_file=False,
    )
    assert from_env.esri_release == Path("catalogs/esri")

    parsed = cli._parser().parse_args(["build", str(catalog), "--esri", "elsewhere"])
    assert cli._overrides(parsed)["esri_release"] == Path("elsewhere")


def test_the_committed_release_is_the_one_proj_took_its_esri_objects_from() -> None:
    # Fails after a PROJ upgrade that moves ESRI.VERSION, until the release it
    # names is added with geodetic-osdudb download-esri.
    import pyproj

    version = pyproj.database.get_database_metadata("ESRI.VERSION")
    release = select_release(committed_esri_release().parent, version)

    for esri_type in ESRI_DEFINITION_TYPES:
        assert release.entries(esri_type), esri_type
    provenance = json.loads((release.path / "source.json").read_text(encoding="utf-8"))
    assert provenance["license"] == "Apache-2.0"
    assert (release.path / "license.txt").is_file()
