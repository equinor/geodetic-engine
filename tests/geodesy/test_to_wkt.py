"""Exporting a CRS or coordinate operation as WKT, Esri's versions included."""

from __future__ import annotations

import json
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
from geodetic_engine.persistablereference import (
    UnsupportedMethodError,
    esriwkt,
    geogtran,
    to_persistable_reference,
)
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

(SHIFT, VELOCITY, NTF_CHAIN) = committed_esri_entries("geogtran", 1612, 10708, 7811)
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
            # Stated in WKT 2 alone; and a chain with an inverted step.
            "geogtran": [SHIFT, VELOCITY, NTF_CHAIN],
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


@pytest.mark.parametrize(
    ("version", "key"), [("WKT1_ESRI_PE", "wkt"), ("WKT2_ESRI_PE", "wkt2")]
)
def test_a_chain_with_an_inverted_step_is_the_one_registered_under_its_code(
    database: Path, version: str, key: str
) -> None:
    """pyproj's == reads the other side back from PROJJSON, so is false for it."""
    registered = CoordinateOperation.from_epsg(7811)
    assert registered != registered  # issue #88; this package does not use ==

    for found in (
        Operation.from_authority("EPSG", "7811"),
        # The same object, stated outright.
        Operation.from_user_input(registered),
    ):
        written = _in(database, lambda found=found: found.to_wkt(version))  # type: ignore[arg-type]
        assert written == NTF_CHAIN[key]
    # One Esri does not define is not found, rather than refused.
    with pytest.raises(NoEsriDefinitionError, match="defines no EPSG:4837"):
        _in(database, lambda: Operation.from_authority("EPSG", 4837).to_wkt(version))  # type: ignore[arg-type]
    # Its PROJJSON reads the step back the other way (OSGeo/PROJ#4866), so it
    # is not the operation registered under the code it states.
    copy = Operation.from_user_input(
        CoordinateOperation.from_json(registered.to_json())
    )
    assert copy.stated_authority_code == "EPSG:7811"
    with pytest.raises(
        UnsupportedEsriObjectError, match="not the operation registered"
    ):
        _in(database, lambda: copy.to_wkt(version))  # type: ignore[arg-type]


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
            "states no code",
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
    # The layout before WKT 2 was recorded: no wkt2, and no check naming it.
    with closing(sqlite3.connect(older)) as connection, connection:
        connection.executescript(
            "CREATE TABLE earlier AS SELECT table_name, auth_name, code, "
            "esri_type, wkid, latest_auth_name, latest_code, name, wkt, "
            "esri_version, deprecated, release, source "
            "FROM geodetic_engine_esri_definition WHERE wkt IS NOT NULL; "
            "DROP TABLE geodetic_engine_esri_definition; "
            "ALTER TABLE earlier RENAME TO geodetic_engine_esri_definition;"
        )
    utm = crs("EPSG:23031")

    assert _in(older, lambda: utm.to_wkt("WKT1_ESRI_PE")) == UTM31["wkt"]
    with pytest.raises(NoEsriDefinitionError, match="states no WKT 2 for EPSG:23031"):
        _in(older, lambda: utm.to_wkt("WKT2_ESRI_PE"))


def test_an_operation_esri_states_in_wkt2_alone_is_given_in_wkt2_alone(
    database: Path,
) -> None:
    def export(version: str) -> str:
        return Operation.from_authority("EPSG", 10708).to_wkt(version)

    with pytest.raises(NoEsriDefinitionError, match="only WKT 2: ask for WKT2_ESRI"):
        _in(database, lambda: export("WKT1_ESRI_PE"))
    assert _in(database, lambda: export("WKT2_ESRI_PE")) == VELOCITY["wkt2"]
    # Nor is Esri's WKT 2 taken for its GEOGTRAN, which has no such method.
    with pytest.raises(UnsupportedMethodError, match="method 1114"):
        _in(
            database,
            lambda: to_persistable_reference(CoordinateOperation.from_epsg(10708)),
        )


def _payload_without_auth_code(code: int) -> str:
    """A persistable reference of a CRS, its codes taken out."""
    written = json.loads(to_persistable_reference(CRS.from_epsg(code)))
    written["wkt"] = written["wkt"].rsplit(",AUTHORITY[", 1)[0] + "]"
    return json.dumps(written)


def test_a_crs_proj_only_takes_for_a_registered_one_gets_no_esri_text(
    database: Path,
) -> None:
    """PROJ identifies NGO 1948 (Oslo) / NGO zone VIII as EPSG:27398 it does not equal."""
    ngo = CoordinateReferenceSystem.from_user_input(_payload_without_auth_code(27398))
    assert ngo.crs.to_authority(min_confidence=100) == ("EPSG", "27398")
    with pytest.raises(UnsupportedEsriObjectError, match="states no code"):
        _in(database, lambda: ngo.to_wkt("WKT1_ESRI_PE"))


def test_a_crs_stating_a_code_it_is_not_gets_no_esri_text(database: Path) -> None:
    altered = CRS.from_epsg(23031).to_json_dict()
    altered["conversion"]["parameters"][1]["value"] = 4
    utm = CoordinateReferenceSystem.from_user_input(CRS.from_json_dict(altered))
    assert utm.stated_authority_code == "EPSG:23031"
    with pytest.raises(UnsupportedEsriObjectError, match="not the CRS registered"):
        _in(database, lambda: utm.to_wkt("WKT1_ESRI_PE"))


def test_axis_order_matters_to_esri_s_wkt2_only(database: Path) -> None:
    """ESRI WKT 1 states no axes; Esri's WKT 2 states the registered order."""
    swapped = CRS.from_epsg(4326).to_json_dict()
    swapped["coordinate_system"]["axis"].reverse()
    lon_lat = CoordinateReferenceSystem.from_user_input(CRS.from_json_dict(swapped))
    assert lon_lat.stated_authority_code == "EPSG:4326"
    assert _in(database, lambda: lon_lat.to_wkt("WKT1_ESRI_PE")) == WGS84["wkt"]
    with pytest.raises(UnsupportedEsriObjectError, match="not the CRS registered"):
        _in(database, lambda: lon_lat.to_wkt("WKT2_ESRI_PE"))


def test_a_bound_crs_is_refused_in_every_esri_version_before_the_database(
    database: Path,
) -> None:
    """A database without Esri's data does not turn the refusal into another."""
    towgs84 = "+proj=utm +zone=31 +ellps=intl +towgs84=-87,-98,-121 +units=m"
    for database_read, bound in ((database, BOUND_ID), (installed_proj_db(), towgs84)):
        for version in ("WKT1_ESRI", "WKT1_ESRI_PE", "WKT2_ESRI_PE"):
            with pytest.raises(UnsupportedEsriObjectError, match="bound to a"):
                _in(database_read, lambda b=bound, v=version: crs(b).to_wkt(v))


def test_a_lowercase_bound_crs_code_is_still_refused_as_bound(database: Path) -> None:
    """An unbound CRS stating a bound CRS's code in lowercase is still refused."""

    def export() -> str:
        bound = crs(BOUND_ID)
        assert bound.stated_authority_code is not None
        auth, _, code = bound.stated_authority_code.partition(":")
        assert bound.crs.source_crs is not None
        payload = json.dumps(
            {
                "type": "LBC",
                "wkt": bound.crs.source_crs.to_wkt("WKT1_ESRI"),
                "authCode": {"auth": auth.lower(), "code": code},
            }
        )
        return CoordinateReferenceSystem.from_persistable_reference(payload).to_wkt(
            "WKT1_ESRI_PE"
        )

    with pytest.raises(UnsupportedEsriObjectError, match="bound to a"):
        _in(database, export)


def test_proj_s_wkt_of_a_chain_applying_a_step_inverted_is_refused() -> None:
    """PROJ's WKT states the inverted step with its forward parameters."""
    chain = Operation.from_user_input("EPSG:4837")
    for version in ("WKT2_2019", "WKT1_ESRI"):
        with pytest.raises(ValueError, match="applies a datum transformation inverted"):
            chain.to_wkt(version)  # type: ignore[arg-type]
