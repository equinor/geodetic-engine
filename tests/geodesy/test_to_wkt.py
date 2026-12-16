"""Exporting a CRS or coordinate operation as WKT, Esri's versions included."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from pyproj import CRS
from pyproj.crs import CoordinateOperation
from pyproj.enums import WktVersion

from geodetic_engine.geodesy import (
    CoordinateReferenceSystem,
    EsriDataUnavailableError,
    NoEsriDefinitionError,
    Operation,
    UnsupportedCRSError,
    UnsupportedEsriObjectError,
)
from geodetic_engine.osdudb.build import build
from geodetic_engine.persistablereference import esriwkt, geogtran
from tests.osdudb.conftest import make_config, write_catalog
from tests.osdudb.test_build import (
    BOUND_ID,
    EPSG_PROJECTED_ID,
    EPSG_TRANSFORMATION_ID,
    GEOGRAPHIC_ID,
    HELMERT_ID,
    identified_catalogue,
)
from tests.support import (
    committed_esri_entries,
    installed_proj_db,
    reading_proj_data,
    write_esri_release,
)

(SHIFT,) = committed_esri_entries("geogtran", 1612)
(UTM31, MERCATOR) = committed_esri_entries("projcs", 23031, 3857)
(WGS84,) = committed_esri_entries("geogcs", 4326)


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A built proj.db with OSDU ids and a little of Esri's data."""
    root = tmp_path_factory.mktemp("esri")
    release = write_esri_release(
        root / "esri" / "3.6.0",
        {
            "geogcs": [WGS84],
            "projcs": [
                UTM31,
                MERCATOR,
                {
                    **MERCATOR,
                    "wkid": 102100,
                    "authority": "Esri",
                    "deprecated": "codechange",
                },
            ],
            "geogtran": [SHIFT],
        },
    )
    catalog = write_catalog(root / "CRS_CT.json", *identified_catalogue())
    output = root / "db" / "proj.db"
    build(make_config(installed_proj_db(), output, catalog, esri_release=release))
    return output


def _in(database: Path, export: Callable[[], Any]) -> Any:
    """Run an export with PROJ reading a database."""
    return reading_proj_data(database.parent, export)


def crs(value: str) -> CoordinateReferenceSystem:
    if value.startswith("reference-data--"):
        return CoordinateReferenceSystem.from_osdu_id(value)
    return CoordinateReferenceSystem.from_user_input(value)


@pytest.mark.parametrize(
    ("value", "version", "expected"),
    [
        ("EPSG:23031", "WKT1_ESRI_PE", UTM31["wkt"]),
        ("EPSG:23031", "WKT2_ESRI_PE", UTM31["wkt2"]),
        ("EPSG:23031", "wkt1_esri_pe", UTM31["wkt"]),
        (EPSG_PROJECTED_ID, "WKT1_ESRI_PE", UTM31["wkt"]),
        (CRS.from_epsg(4326).to_wkt(), "WKT1_ESRI_PE", WGS84["wkt"]),
        # Esri moved ESRI:102100 to EPSG:3857 and states both alike.
        ("ESRI:102100", "WKT1_ESRI_PE", MERCATOR["wkt"]),
    ],
)
def test_a_crs_gives_esri_s_text_for_the_code_it_was_resolved_from(
    database: Path, value: str, version: str, expected: str
) -> None:
    assert _in(database, lambda: crs(value).to_wkt(version)) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["EPSG:1612", EPSG_TRANSFORMATION_ID])
@pytest.mark.parametrize(
    ("version", "key"), [("WKT1_ESRI_PE", "wkt"), ("WKT2_ESRI_PE", "wkt2")]
)
def test_an_operation_gives_esri_s_text_for_the_code_it_was_resolved_by(
    database: Path, value: str, version: str, key: str
) -> None:
    written = _in(database, lambda: Operation.from_user_input(value).to_wkt(version))  # type: ignore[arg-type]

    assert written == SHIFT[key]


def test_proj_s_versions_are_proj_s_rendering() -> None:
    utm = CoordinateReferenceSystem.from_user_input("EPSG:23031")
    assert utm.to_wkt() == utm.crs.to_wkt()
    assert utm.to_wkt(WktVersion.WKT1_ESRI, pretty=True) == utm.crs.to_wkt(
        "WKT1_ESRI", pretty=True
    )
    shift = Operation.from_user_input("EPSG:1612")
    assert shift.to_wkt("WKT2_2015") == shift.operation.to_wkt("WKT2_2015")


def test_wkt1_esri_of_a_transformation_is_assembled_from_proj_s_definition(
    database: Path,
) -> None:
    shift = Operation.from_user_input("EPSG:1612")
    assembled = esriwkt.write(geogtran(shift.operation))
    assert assembled.endswith(',AUTHORITY["EPSG",1612]]')
    # Without AUTHORITY, as PROJ writes a CRS and Esri either.
    assert (
        shift.to_wkt("WKT1_ESRI")
        == assembled.removesuffix(',AUTHORITY["EPSG",1612]]') + "]"
    )
    assert shift.to_wkt("WKT1_ESRI", pretty=True).splitlines()[0] == (
        'GEOGTRAN["ED50 to WGS 84 (23)",'
    )
    # OSDU's own transformations have no Esri text, but can be written so.
    osdu = _in(database, lambda: Operation.from_user_input(HELMERT_ID))
    assert _in(database, lambda: osdu.to_wkt("WKT1_ESRI")).startswith("GEOGTRAN[")
    with pytest.raises(NoEsriDefinitionError, match="defines no"):
        _in(database, lambda: osdu.to_wkt("WKT1_ESRI_PE"))


def test_esri_s_text_can_be_laid_out_for_reading(database: Path) -> None:
    utm = crs("EPSG:23031")
    laid_out = _in(database, lambda: utm.to_wkt("WKT2_ESRI_PE", pretty=True))
    assert laid_out.splitlines()[1] == '    BASEGEOGCRS["GCS_European_1950",'
    assert "".join(line.strip() for line in laid_out.splitlines()) == UTM31["wkt2"]


def _altered() -> Operation:
    definition = CoordinateOperation.from_epsg(1612).to_json_dict()
    return Operation.from_user_input(
        CoordinateOperation.from_json_dict(definition | {"parameters": []})
    )


@pytest.mark.parametrize(
    ("export", "error", "message"),
    [
        (
            lambda: crs("EPSG:4258").to_wkt("WKT1_ESRI_PE"),
            NoEsriDefinitionError,
            r"defines no EPSG:4258 \(a geodetic CRS\)",
        ),
        (
            lambda: crs(GEOGRAPHIC_ID).to_wkt("WKT1_ESRI_PE"),
            NoEsriDefinitionError,
            "defines no",
        ),
        (
            lambda: crs(BOUND_ID).to_wkt("WKT1_ESRI_PE"),
            UnsupportedEsriObjectError,
            "bound to a transformation",
        ),
        (
            lambda: crs(BOUND_ID).to_wkt("WKT1_ESRI"),
            UnsupportedEsriObjectError,
            "PROJ would write the CRS alone",
        ),
        (
            lambda: crs(
                "+proj=utm +zone=31 +ellps=intl +towgs84=-87,-98,-121 +units=m"
            ).to_wkt("WKT1_ESRI"),
            UnsupportedEsriObjectError,
            "bound to a transformation",
        ),
        (
            lambda: crs("+proj=utm +zone=31 +ellps=intl +units=m").to_wkt(
                "WKT1_ESRI_PE"
            ),
            UnsupportedEsriObjectError,
            "neither resolved from a code",
        ),
        (
            lambda: crs("EPSG:4978").to_wkt("WKT1_ESRI"),
            UnsupportedCRSError,
            "PROJ cannot write",
        ),
        (
            lambda: Operation.from_user_input("EPSG:16031").to_wkt("WKT1_ESRI_PE"),
            UnsupportedEsriObjectError,
            "is a conversion",
        ),
        (
            lambda: Operation.from_user_input("EPSG:8517").to_wkt("WKT1_ESRI"),
            UnsupportedEsriObjectError,
            "cannot be written as ESRI WKT 1",
        ),
        (
            lambda: _altered().to_wkt("WKT1_ESRI_PE"),
            UnsupportedEsriObjectError,
            "not the operation registered as EPSG:1612",
        ),
        (
            lambda: Operation.from_user_input("EPSG:1612").to_wkt("WKT1_GDAL"),
            ValueError,
            "cannot state a coordinate operation",
        ),
        (
            lambda: crs("EPSG:23031").to_wkt("WKT3"),  # type: ignore[arg-type]
            ValueError,
            "is not a WKT version",
        ),
    ],
)
def test_what_cannot_be_written_is_told_apart(
    database: Path,
    export: Callable[[], str],
    error: type[Exception],
    message: str,
) -> None:
    with pytest.raises(error, match=message):
        _in(database, export)


def test_a_database_without_esri_s_data_says_so() -> None:
    utm = crs("EPSG:23031")
    with pytest.raises(EsriDataUnavailableError, match="records no WKT"):
        _in(installed_proj_db(), lambda: utm.to_wkt("WKT1_ESRI_PE"))


def test_a_database_built_before_wkt2_was_recorded_still_gives_esri_wkt1(
    database: Path, tmp_path: Path
) -> None:
    older = tmp_path / "proj.db"
    shutil.copyfile(database, older)
    with closing(sqlite3.connect(older)) as connection, connection:
        connection.execute(
            "ALTER TABLE geodetic_engine_esri_definition DROP COLUMN wkt2"
        )
    utm = crs("EPSG:23031")

    assert _in(older, lambda: utm.to_wkt("WKT1_ESRI_PE")) == UTM31["wkt"]
    with pytest.raises(NoEsriDefinitionError, match="states no WKT 2 for EPSG:23031"):
        _in(older, lambda: utm.to_wkt("WKT2_ESRI_PE"))
