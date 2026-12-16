"""Looking up the ESRI WKT Esri's data states for a CRS or transformation."""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from pyproj import CRS
from pyproj.crs import CoordinateOperation

from geodetic_engine.geodesy import (
    CoordinateReferenceSystem,
    EsriDataUnavailableError,
    EsriDefinition,
    NoEsriDefinitionError,
    UnsupportedEsriObjectError,
    esri_definition,
    resolve_operation,
)
from geodetic_engine.osdudb.build import build
from tests.osdudb.conftest import make_config, write_catalog
from tests.osdudb.test_build import (
    BOUND_ID,
    EPSG_PROJECTED_ID,
    EPSG_TRANSFORMATION_ID,
    GEOGRAPHIC_ID,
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
COMMIT = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A built proj.db with OSDU ids and a little of Esri's data."""
    root = tmp_path_factory.mktemp("esri")
    release = write_esri_release(
        root / "esri" / "3.6.0",
        {
            "geogcs": committed_esri_entries("geogcs", 4326),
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
        commit=COMMIT,
    )
    catalog = write_catalog(root / "CRS_CT.json", *identified_catalogue())
    output = root / "db" / "proj.db"
    build(make_config(installed_proj_db(), output, catalog, esri_release=release))
    return output


def test_a_code_gives_esri_s_definition_with_where_it_came_from(
    database: Path,
) -> None:
    found = esri_definition("EPSG:23031", database=database)

    assert found == EsriDefinition(
        authority_code="EPSG:23031",
        entity="crs",
        esri_type="projcs",
        wkid=23031,
        latest_authority_code="EPSG:23031",
        name="ED_1950_UTM_Zone_31N",
        wkt=UTM31["wkt"],
        wkt2=UTM31["wkt2"],
        esri_version=UTM31["version"],
        deprecated=False,
        release="3.6.0",
        source=f"Esri/projection-engine-db-doc@{COMMIT}",
    )
    assert found.superseded is False
    assert found.to_wkt() == UTM31["wkt"]


def test_a_code_esri_superseded_says_which_code_esri_lists_it_under_now(
    database: Path,
) -> None:
    found = esri_definition("esri:102100", database=database)

    assert (found.authority_code, found.latest_authority_code) == (
        "ESRI:102100",
        "EPSG:3857",
    )
    assert (found.superseded, found.deprecated, found.wkt) == (
        True,
        True,
        MERCATOR["wkt"],
    )


@pytest.mark.parametrize(
    ("value", "entity", "expected"),
    [
        (f"osdu:{EPSG_PROJECTED_ID}:", None, "EPSG:23031"),
        (EPSG_TRANSFORMATION_ID, "operation", "EPSG:1612"),
        ("Projected:EPSG::23031", "crs", "EPSG:23031"),
        (CoordinateReferenceSystem.from_user_input("EPSG:23031"), "crs", "EPSG:23031"),
        (CRS.from_wkt(CRS.from_epsg(4326).to_wkt()), None, "EPSG:4326"),
        (resolve_operation("EPSG:1612"), None, "EPSG:1612"),
        (CoordinateOperation.from_authority("EPSG", "1612"), "operation", "EPSG:1612"),
    ],
)
def test_ids_resolved_crss_and_registered_operations_are_looked_up_by_their_code(
    database: Path, value: Any, entity: Any, expected: str
) -> None:
    found = esri_definition(value, entity=entity, database=database)

    assert found.authority_code == expected


def test_esri_s_wkt2_is_given_verbatim_or_laid_out(database: Path) -> None:
    found = esri_definition("EPSG:23031", database=database)

    assert found.to_wkt2() == UTM31["wkt2"]
    assert found.to_wkt2().startswith('PROJCRS["ED_1950_UTM_Zone_31N",')
    assert found.to_wkt2().endswith('ID["EPSG","23031"]]')
    laid_out = found.to_wkt2(pretty=True)
    assert laid_out.splitlines()[1] == '    BASEGEOGCRS["GCS_European_1950",'
    assert "".join(line.strip() for line in laid_out.splitlines()) == UTM31["wkt2"]


def test_a_database_built_before_wkt2_was_recorded_still_gives_esri_wkt(
    database: Path, tmp_path: Path
) -> None:
    older = tmp_path / "proj.db"
    shutil.copyfile(database, older)
    with closing(sqlite3.connect(older)) as connection, connection:
        connection.execute(
            "ALTER TABLE geodetic_engine_esri_definition DROP COLUMN wkt2"
        )

    found = esri_definition("EPSG:23031", database=older)

    assert (found.wkt, found.wkt2) == (UTM31["wkt"], None)
    with pytest.raises(NoEsriDefinitionError, match="states no WKT 2 for EPSG:23031"):
        found.to_wkt2()


def test_the_wkt_can_state_its_authority_and_be_laid_out_for_reading(
    database: Path,
) -> None:
    found = esri_definition("EPSG:1612", database=database)

    assert (
        found.to_wkt(authority=True) == f'{SHIFT["wkt"][:-1]},AUTHORITY["EPSG",1612]]'
    )
    laid_out = found.to_wkt(pretty=True, indent=2)
    assert laid_out.splitlines()[:2] == [
        'GEOGTRAN["ED_1950_To_WGS_1984_23",',
        '  GEOGCS["GCS_European_1950",',
    ]
    assert "".join(line.strip() for line in laid_out.splitlines()) == SHIFT["wkt"]


@pytest.mark.parametrize(
    ("value", "entity", "error", "message"),
    [
        ("EPSG:99999", None, NoEsriDefinitionError, "names nothing"),
        (
            "EPSG:4258",
            None,
            NoEsriDefinitionError,
            r"defines no EPSG:4258 \(a geodetic CRS\)",
        ),
        (GEOGRAPHIC_ID, None, NoEsriDefinitionError, "defines no"),
        ("EPSG:16031", None, UnsupportedEsriObjectError, "is a conversion"),
        (BOUND_ID, None, UnsupportedEsriObjectError, "bound to a transformation"),
        (
            "EPSG:1612",
            "crs",
            UnsupportedEsriObjectError,
            "names a transformation, not a CRS",
        ),
        (
            EPSG_PROJECTED_ID,
            "operation",
            UnsupportedEsriObjectError,
            "not of a coordinate operation",
        ),
        (
            CRS.from_proj4("+proj=utm +zone=31 +ellps=intl +units=m +no_defs"),
            None,
            UnsupportedEsriObjectError,
            "neither resolved from a code",
        ),
        (
            CRS.from_epsg(23031).to_wkt(),
            None,
            ValueError,
            "neither an OSDU record id nor an AUTH:CODE",
        ),
        (23031, None, TypeError, "got int"),
    ],
)
def test_what_esri_s_data_cannot_answer_is_told_apart(
    database: Path, value: Any, entity: Any, error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        esri_definition(value, entity=entity, database=database)


def test_a_bound_crs_object_is_refused_rather_than_taken_for_its_base(
    database: Path,
) -> None:
    bound = CRS.from_proj4(
        "+proj=utm +zone=31 +ellps=intl +towgs84=-87,-98,-121 +units=m +no_defs"
    )
    with pytest.raises(UnsupportedEsriObjectError, match="bound to a transformation"):
        esri_definition(bound, database=database)


def test_an_operation_stated_otherwise_than_its_code_is_refused(
    database: Path,
) -> None:
    other = CoordinateOperation.from_json_dict(
        CoordinateOperation.from_authority("EPSG", "1612").to_json_dict()
        | {"name": "altered", "parameters": []}
    )
    with pytest.raises(
        UnsupportedEsriObjectError, match="not the operation registered"
    ):
        esri_definition(other, database=database)


def test_a_database_built_without_esri_s_data_says_so() -> None:
    with pytest.raises(EsriDataUnavailableError, match="records no ESRI WKT"):
        esri_definition("EPSG:23031", database=installed_proj_db())


def test_the_database_proj_reads_is_used_by_default(database: Path) -> None:
    found = reading_proj_data(
        database.parent, lambda: esri_definition(EPSG_PROJECTED_ID)
    )

    assert found.name == "ED_1950_UTM_Zone_31N"
