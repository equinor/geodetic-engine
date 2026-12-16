"""Building a database from a catalogue, end to end.

Each test builds a real proj.db from a copy of the official one and then
queries it, rather than asserting on intermediate row dictionaries, so what is
checked is what a consumer of the database would actually find in it.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from geodetic_engine.osdudb.build import build
from geodetic_engine.osdudb.catalog import (
    BOUND_CRS,
    GEODETIC_CRS,
    PROJECTED_CRS,
    OsduCatalog,
)
from geodetic_engine.persistablereference import (
    CatalogDatabaseError,
    Kind,
    bound_persistable_reference,
    bound_persistable_reference_from_catalog,
    persistable_reference_from_catalog,
)
from geodetic_engine.projdb.cli import inspect_database
from geodetic_engine.projdb.errors import ProjDbBuildError
from geodetic_engine.projdb.report import BuildReport, log_summary
from geodetic_engine.projdb.settings import AuthorityPreference
from geodetic_engine.projdb.validate import validate
from geodetic_engine.projdb.writer import ProjDbWriter
from tests.projdb.conftest import make_config as register_config

from .conftest import (
    AUTHORITY,
    CUSTOM_GEOGRAPHIC_WKT,
    CUSTOM_PROJECTED_WKT,
    CUSTOM_TRANSFORMATION_WKT,
    authority_code,
    crs_record,
    make_config,
    transformation_record,
    usage,
    write_catalog,
)

Build = Callable[..., BuildReport]


def test_failed_append_validation_preserves_published_artifacts(
    base_proj_db: Path,
    output_db: Path,
    catalog_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_catalog(catalog_path, geographic())
    config = make_config(base_proj_db, output_db, catalog_path)
    build(config)
    before = output_db.read_bytes()
    sidecar = output_db.with_suffix(".db.report.json")
    report_before = sidecar.read_bytes()

    def reject(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise ProjDbBuildError("validation regression")

    monkeypatch.setattr("geodetic_engine.projdb.common.validate", reject)
    with pytest.raises(ProjDbBuildError, match="validation regression"):
        build(replace(config, append=True))
    assert output_db.read_bytes() == before
    assert sidecar.read_bytes() == report_before


def test_overwrite_updates_crs_and_projection(
    base_proj_db: Path, output_db: Path, catalog_path: Path
) -> None:
    write_catalog(
        catalog_path,
        geographic(
            NameAlias=[
                {
                    "AliasName": "Old alias",
                    "AliasNameTypeID": "ns:reference-data--AliasNameType:OSDU:",
                }
            ]
        ),
        projected(),
    )
    config = make_config(base_proj_db, output_db, catalog_path)
    build(config)
    write_catalog(
        catalog_path,
        geographic(Name="Corrected"),
        projected(OGCWellKnownText2=CUSTOM_PROJECTED_WKT.replace("500000", "600000")),
    )
    report = build(replace(config, append=True, overwrite_rows=True))
    assert report.validation["status"] == "passed"
    with closing(sqlite3.connect(output_db)) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM alias_name WHERE auth_name='OSDU' AND code=4100 AND alt_name='Old alias'"
            ).fetchone()
            is None
        )
        assert (
            connection.execute(
                "SELECT name FROM geodetic_crs WHERE auth_name='OSDU' AND code=4100"
            ).fetchone()[0]
            == "Corrected"
        )
        assert (
            connection.execute(
                "SELECT param4_value FROM conversion_table WHERE auth_name='OSDU' AND code=17100"
            ).fetchone()[0]
            == 600000
        )


@pytest.mark.parametrize(
    "fields",
    [
        {"Method": authority_code("EPSG", 9607)},
        {"SourceCRS": authority_code("EPSG", 4326)},
        {"TargetCRS": authority_code("EPSG", 4258)},
    ],
)
def test_operation_metadata_cannot_contradict_wkt(
    base_proj_db: Path, output_db: Path, catalog_path: Path, fields: dict[str, Any]
) -> None:
    write_catalog(catalog_path, geographic(), helmert(**fields))
    report = build(make_config(base_proj_db, output_db, catalog_path))
    assert any("contradict" in str(item["reason"]) for item in report.skipped)
    with closing(sqlite3.connect(output_db)) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM helmert_transformation_table WHERE auth_name='OSDU' AND code=9100"
            ).fetchone()
            is None
        )


def geographic(**fields: Any) -> dict[str, Any]:
    """The custom geographic CRS, whose datum no EPSG dataset defines."""
    return crs_record(
        **{
            "Code": "4100",
            "Name": "Example 2020",
            "CoordinateReferenceSystemType": GEODETIC_CRS,
            "Kind": "geographic 2D",
            "OGCWellKnownText2": CUSTOM_GEOGRAPHIC_WKT,
            "Datum": authority_code(AUTHORITY, 6100, Name="Example Datum 2020"),
            "CoordinateSystem": authority_code("EPSG", 6422),
        }
        | fields
    )


def projected(**fields: Any) -> dict[str, Any]:
    """A projected CRS on it, whose conversion also lives only in the WKT."""
    return crs_record(
        **{
            "Code": "32100",
            "Name": "Example 2020 / UTM zone 31N",
            "CoordinateReferenceSystemType": PROJECTED_CRS,
            "Kind": "projected",
            "OGCWellKnownText2": CUSTOM_PROJECTED_WKT,
            "BaseCRS": authority_code(AUTHORITY, 4100),
            "Projection": authority_code(AUTHORITY, 17100, Name="Example UTM zone 31N"),
            "CoordinateSystem": authority_code("EPSG", 4400),
        }
        | fields
    )


def helmert(**fields: Any) -> dict[str, Any]:
    """A seven parameter transformation from it to WGS 84."""
    return transformation_record(
        **{
            "Code": "9100",
            "Name": "Example 2020 to WGS 84 (1)",
            "OGCWellKnownText2": CUSTOM_TRANSFORMATION_WKT,
            "SourceCRS": authority_code(AUTHORITY, 4100),
            "TargetCRS": authority_code("EPSG", 4326),
            "Method": authority_code(
                "EPSG", 9606, Name="Position Vector transformation (geog2D domain)"
            ),
            "Accuracy": 1.0,
            "CoordTfmVersion": "EXAMPLE-Test",
        }
        | fields
    )


def bound(**fields: Any) -> dict[str, Any]:
    """The two of them bound together, which is what OSDU publishes."""
    return crs_record(
        **{
            "Code": "4100001",
            "Name": "Example 2020 * EXAMPLE [4100,9100]",
            "CoordinateReferenceSystemType": BOUND_CRS,
            "Kind": "BoundGeographic2D",
            "SourceCRS": authority_code(AUTHORITY, 4100),
            "Transformation": authority_code(AUTHORITY, 9100),
            "CoordinateSystem": authority_code("EPSG", 6422),
        }
        | fields
    )


@pytest.fixture
def run(base_proj_db: Path, output_db: Path, catalog_path: Path) -> Build:
    """Write a catalogue, read it back and build from it."""

    def _run(*entries: dict[str, Any], **overrides: Any) -> BuildReport:
        write_catalog(catalog_path, *entries)
        config = make_config(base_proj_db, output_db, catalog_path, **overrides)
        return build(config, catalog=OsduCatalog.from_file(catalog_path))

    return _run


def rows(database: Path, statement: str, *parameters: Any) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return connection.execute(statement, parameters).fetchall()


@contextmanager
def proj_reading(database: Path) -> Iterator[None]:
    """Point PROJ at a built database, which it opens as ``proj.db``."""
    from pyproj import datadir

    previous = datadir.get_data_dir()
    search = os.pathsep.join([str(database.parent.resolve()), previous])
    os.environ["PROJ_DATA"] = search
    datadir.set_data_dir(search)
    try:
        yield
    finally:
        datadir.set_data_dir(previous)
        os.environ.pop("PROJ_DATA", None)


class TestBuildingBlocks:
    """A CRS's datum, ellipsoid and axes exist only inside its WKT."""

    def test_a_datum_and_ellipsoid_are_produced_from_the_wkt(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic())

        assert rows(
            output_db,
            "SELECT name, semi_major_axis, inv_flattening, semi_minor_axis, "
            "uom_auth_name, uom_code FROM ellipsoid WHERE auth_name = ? AND code = ?",
            AUTHORITY,
            "7100",
        ) == [("Example 1980", 6378137.0, 298.257222101, None, "EPSG", 9001)]

        assert rows(
            output_db,
            "SELECT name, ellipsoid_auth_name, ellipsoid_code, "
            "prime_meridian_auth_name, prime_meridian_code FROM geodetic_datum "
            "WHERE auth_name = ? AND code = ?",
            AUTHORITY,
            "6100",
        ) == [("Example Datum 2020", AUTHORITY, 7100, "EPSG", 8901)]

    def test_the_crs_references_what_was_produced(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic())
        assert rows(
            output_db,
            "SELECT type, coordinate_system_auth_name, coordinate_system_code, "
            "datum_auth_name, datum_code FROM geodetic_crs "
            "WHERE auth_name = ? AND code = ?",
            AUTHORITY,
            "4100",
        ) == [("geographic 2D", "EPSG", 6422, AUTHORITY, 6100)]

    def test_an_object_the_base_database_defines_is_not_reimported(
        self, run: Build
    ) -> None:
        # The prime meridian is EPSG:8901 and the coordinate system EPSG:6422,
        # both of which PROJ already ships.
        report = run(geographic())
        assert "prime_meridian" not in report.rows_by_table
        assert "coordinate_system" not in report.rows_by_table

    def test_a_conversion_is_produced_from_the_projected_crs_wkt(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic(), projected())
        # Parameter values are written in the units the authority states.
        assert rows(
            output_db,
            "SELECT name, method_auth_name, method_code, param2_code, param2_value, "
            "param2_uom_code, param3_value FROM conversion_table "
            "WHERE auth_name = ? AND code = ?",
            AUTHORITY,
            "17100",
        ) == [("Example UTM zone 31N", "EPSG", 9807, 8802, 3.0, 9102, 0.9996)]

    def test_the_projected_crs_references_its_base_and_conversion(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic(), projected())
        assert rows(
            output_db,
            "SELECT geodetic_crs_auth_name, geodetic_crs_code, conversion_auth_name, "
            "conversion_code FROM projected_crs WHERE auth_name = ? AND code = ?",
            AUTHORITY,
            "32100",
        ) == [(AUTHORITY, 4100, AUTHORITY, 17100)]


class TestTransformations:
    def test_helmert_parameters_land_in_their_named_columns(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic(), helmert())
        assert rows(
            output_db,
            "SELECT tx, ty, tz, translation_uom_code, rx, ry, rz, rotation_uom_code, "
            "scale_difference, scale_difference_uom_code, accuracy, operation_version "
            "FROM helmert_transformation_table WHERE auth_name = ? AND code = ?",
            AUTHORITY,
            "9100",
        ) == [
            (
                1.5,
                -2.5,
                3.5,
                9001,
                0.1,
                0.2,
                0.3,
                9104,
                4.5,
                9202,
                1.0,
                "EXAMPLE-Test",
            )
        ]

    def test_the_table_follows_the_parameters(self, run: Build) -> None:
        report = run(geographic(), helmert())
        assert report.rows_by_table.get("helmert_transformation_table") == 1
        assert "other_transformation" not in report.rows_by_table

    def test_a_transformation_whose_source_crs_is_absent_is_skipped(
        self, run: Build
    ) -> None:
        report = run(helmert())
        assert [item["code"] for item in report.skipped] == ["9100"]
        assert "SourceCRS" in str(report.skipped[0]["reason"])


class TestBoundCrs:
    def test_a_bound_crs_is_stored_as_a_text_definition(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic(), helmert(), bound())
        result = rows(
            output_db,
            "SELECT text_definition, coordinate_system_auth_name, datum_auth_name "
            "FROM geodetic_crs WHERE auth_name = ? AND code = ?",
            AUTHORITY,
            "4100001",
        )
        assert len(result) == 1
        definition, coordinate_system, datum = result[0]
        assert definition.startswith("BOUNDCRS[")
        # proj.db's CHECK constraints require the structured columns to be NULL
        # when a text definition is present.
        assert coordinate_system is None and datum is None

    def test_the_bound_crs_embeds_the_transformation_the_catalogue_names(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic(), helmert(), bound())
        definition = rows(
            output_db,
            "SELECT text_definition FROM geodetic_crs WHERE auth_name = ? AND code = ?",
            AUTHORITY,
            "4100001",
        )[0][0]
        assert "Example 2020 to WGS 84 (1)" in definition
        # An abridged transformation states the scale as 1 + s, so the 4.5 ppm
        # scale difference must appear as 1.0000045 rather than be dropped.
        assert "1.0000045" in definition
        assert '"X-axis rotation",0.1' in definition

    def test_a_bound_crs_whose_transformation_is_missing_is_skipped(
        self, run: Build
    ) -> None:
        report = run(geographic(), bound())
        assert [item["code"] for item in report.skipped] == ["4100001"]
        assert "transformation" in str(report.skipped[0]["reason"])


class TestUsageAndProvenance:
    def test_multi_authority_build_keeps_each_objects_usage_owner(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic(), projected(), authorities=frozenset({"EPSG", AUTHORITY}))

        assert rows(
            output_db,
            "SELECT auth_name, object_table_name, scope_auth_name, extent_auth_name "
            "FROM usage WHERE object_auth_name = ? ORDER BY object_table_name",
            AUTHORITY,
        ) == [
            (AUTHORITY, "geodetic_crs", "EPSG", "EPSG"),
            (AUTHORITY, "projected_crs", "EPSG", "EPSG"),
        ]
        assert rows(output_db, "PRAGMA foreign_key_check") == []

    def test_every_imported_crs_keeps_its_extent(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic(), projected())
        assert rows(
            output_db,
            "SELECT object_table_name, extent_auth_name, extent_code FROM usage "
            "WHERE auth_name = ? ORDER BY object_table_name",
            AUTHORITY,
        ) == [
            ("geodetic_crs", "EPSG", 1262),
            ("projected_crs", "EPSG", 1262),
        ]

    def test_an_extent_osdu_computed_is_kept_under_this_authority(
        self, run: Build, output_db: Path
    ) -> None:
        # A bound CRS's extent is an intersection OSDU computed and gave no
        # code; losing it would leave the CRS looking valid everywhere its base
        # CRS is.
        run(
            geographic(),
            helmert(),
            bound(Usages=[usage(extent_code=None, bounds=(50.2, 54.7, 9.9, 13.8))]),
        )
        assert rows(
            output_db,
            "SELECT south_lat, north_lat, west_lon, east_lon FROM extent "
            "WHERE auth_name = ?",
            AUTHORITY,
        ) == [(50.2, 54.7, 9.9, 13.8)]

    def test_aliases_are_imported_for_the_configured_naming_systems(
        self, run: Build, output_db: Path
    ) -> None:
        run(
            geographic(
                NameAlias=[
                    {
                        "AliasName": "Example 2020 local name",
                        "AliasNameTypeID": "ns:reference-data--AliasNameType:OSDU:",
                    },
                    {
                        "AliasName": "Somebody else's name",
                        "AliasNameTypeID": "ns:reference-data--AliasNameType:Other:",
                    },
                ]
            )
        )
        assert rows(
            output_db,
            "SELECT alt_name, source FROM alias_name WHERE auth_name = ?",
            AUTHORITY,
        ) == [("Example 2020 local name", AUTHORITY)]

    def test_an_inactive_record_is_imported_and_flagged(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(geographic(InactiveIndicator=True))
        assert rows(
            output_db,
            "SELECT deprecated FROM geodetic_crs WHERE auth_name = ? AND code = ?",
            AUTHORITY,
            "4100",
        ) == [(1,)]
        assert {item["code"] for item in report.deprecated_imported} == {"4100"}

    def test_inactive_records_can_be_left_out(self, run: Build) -> None:
        report = run(geographic(InactiveIndicator=True), include_deprecated=False)
        assert "geodetic_crs" not in report.rows_by_table

    def test_an_active_record_is_written_over_an_inactive_one_listed_first(
        self, run: Build, output_db: Path
    ) -> None:
        run(
            geographic(InactiveIndicator=True, Name="Example 2020 (retired)"),
            geographic(),
        )
        assert rows(
            output_db,
            "SELECT name, deprecated FROM geodetic_crs "
            "WHERE auth_name = ? AND code = ?",
            AUTHORITY,
            "4100",
        ) == [("Example 2020", 0)]

    def test_a_bound_crs_embeds_the_active_transformation_of_its_code(
        self, run: Build, output_db: Path
    ) -> None:
        """The one written for the code, though an inactive one is listed first."""
        shifted = CUSTOM_TRANSFORMATION_WKT.replace(
            '"X-axis translation",1.5', '"X-axis translation",9.5'
        )
        run(
            geographic(),
            helmert(InactiveIndicator=True, OGCWellKnownText2=shifted),
            helmert(),
            bound(),
        )
        ((tx,),) = rows(
            output_db,
            "SELECT tx FROM helmert_transformation_table "
            "WHERE auth_name = ? AND code = '9100'",
            AUTHORITY,
        )
        ((stored,),) = rows(
            output_db,
            "SELECT text_definition FROM geodetic_crs "
            "WHERE auth_name = ? AND code = '4100001'",
            AUTHORITY,
        )
        assert tx == 1.5
        assert '"X-axis translation",1.5' in stored

    def test_the_report_records_where_the_definitions_came_from(
        self, run: Build, catalog_path: Path, base_proj_db: Path
    ) -> None:
        report = run(geographic(), catalog_version="2024-06")
        assert report.source == str(catalog_path)
        assert report.source_version == "2024-06"
        assert report.authorities == [AUTHORITY]
        assert report.base_proj_db == str(base_proj_db)


class TestAuthorityRegistration:
    def test_the_authority_is_registered_with_proj(
        self, run: Build, output_db: Path
    ) -> None:
        # An object under an authority PROJ does not list is present in the
        # database, passes every foreign key, and is still "crs not found".
        run(geographic())
        assert rows(
            output_db,
            "SELECT auth_name FROM builtin_authorities WHERE auth_name = ?",
            AUTHORITY,
        ) == [(AUTHORITY,)]

    def test_an_authority_proj_already_lists_is_not_added_again(
        self, run: Build
    ) -> None:
        report = run(geographic(), authorities=frozenset({AUTHORITY, "EPSG"}))
        assert report.rows_by_table["builtin_authorities"] == 1

    def test_the_authority_enters_operation_selection(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic())
        assert rows(
            output_db,
            "SELECT allowed_authorities FROM authority_to_authority_preference "
            "WHERE source_auth_name = ? AND target_auth_name = 'any'",
            AUTHORITY,
        ) == [(f"{AUTHORITY},PROJ,EPSG",)]

    def test_preferences_can_be_left_alone(self, run: Build) -> None:
        report = run(geographic(), authority_preference=AuthorityPreference.NONE)
        assert report.authority_preferences == []


class TestRefusals:
    def test_a_record_of_another_authority_is_not_imported(self, run: Build) -> None:
        report = run(geographic(CodeSpace="SomebodyElse"))
        assert "geodetic_crs" not in report.rows_by_table

    def test_a_crs_needing_an_object_this_build_may_not_write_is_skipped(
        self, run: Build
    ) -> None:
        # The WKT defines the datum under OSDU, but only EPSG is configured, so
        # the datum would have to be invented under a code somebody else owns.
        report = run(geographic(CodeSpace="EPSG"), authorities=frozenset({"EPSG"}))
        assert len(report.skipped) == 1
        assert "not among the configured authorities" in str(
            report.skipped[0]["reason"]
        )

    def test_a_crs_whose_declared_datum_contradicts_its_wkt_is_skipped(
        self, run: Build
    ) -> None:
        # Resolving this either way attaches the CRS to a datum nobody meant.
        report = run(geographic(Datum=authority_code(AUTHORITY, 6999)))
        assert len(report.skipped) == 1
        assert "but its WKT defines" in str(report.skipped[0]["reason"])

    def test_a_projected_crs_whose_base_contradicts_its_wkt_is_skipped(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(geographic(), projected(BaseCRS=authority_code("EPSG", 4326)))

        assert len(report.skipped) == 1
        skipped = report.skipped[0]
        assert skipped["table"] == "projected_crs"
        assert skipped["code"] == "32100"
        assert "declares base CRS EPSG:4326" in str(skipped["reason"])
        assert "but its WKT defines OSDU:4100" in str(skipped["reason"])
        assert (
            rows(
                output_db,
                "SELECT code FROM projected_crs WHERE auth_name = ? AND code = ?",
                AUTHORITY,
                "32100",
            )
            == []
        )
        assert (
            rows(
                output_db,
                "SELECT code FROM conversion_table WHERE auth_name = ? AND code = ?",
                AUTHORITY,
                "17100",
            )
            == []
        )

    def test_a_record_without_wkt_is_skipped(self, run: Build) -> None:
        record = geographic()
        del record["data"]["OGCWellKnownText2"]
        report = run(record)
        assert "carries no WKT" in str(report.skipped[0]["reason"])

    def test_an_unsupported_method_is_skipped_and_reported(self, run: Build) -> None:
        report = run(
            geographic(), helmert(), unsupported_method_codes=frozenset({9606})
        )
        assert "9606 is not supported" in str(report.skipped[0]["reason"])

    def test_a_crs_kind_proj_db_has_no_type_for_is_skipped(self, run: Build) -> None:
        report = run(geographic(Kind="something else"))
        assert "unsupported geodetic CRS kind" in str(report.skipped[0]["reason"])


class TestProjCanReadTheResult:
    """The database is only worth anything if PROJ can construct it back."""

    def test_proj_constructs_every_imported_object(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(geographic(), projected(), helmert(), bound())
        summary = validate(
            output_db, authorities=[AUTHORITY], imported=report.imported_objects()
        )
        assert summary["crs_checked"] == 3
        # The map projection counts as an operation alongside the datum shift.
        assert summary["operations_checked"] == 2
        assert summary["missing_grids"] == []

    def test_the_bound_crs_applies_the_transformation_it_embeds(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic(), helmert(), bound())
        with proj_reading(output_db):
            from pyproj import CRS, Transformer

            bound_crs = CRS.from_authority(AUTHORITY, "4100001")
            to_wgs84 = Transformer.from_crs(
                bound_crs, CRS.from_epsg(4326), always_xy=True
            )
            assert "Example 2020 to WGS 84 (1)" in to_wgs84.description

            # The same seven parameters applied by hand, in the position vector
            # convention the method states.
            reference = Transformer.from_pipeline(
                "+proj=pipeline "
                "+step +proj=unitconvert +xy_in=deg +xy_out=rad "
                "+step +proj=cart +a=6378137 +rf=298.257222101 "
                "+step +proj=helmert +x=1.5 +y=-2.5 +z=3.5 "
                "+rx=0.1 +ry=0.2 +rz=0.3 +s=4.5 +convention=position_vector "
                "+step +inv +proj=cart +ellps=WGS84 "
                "+step +proj=unitconvert +xy_in=rad +xy_out=deg"
            )
            got = to_wgs84.transform(3.0, 60.0)
            want = reference.transform(3.0, 60.0)
            # A millimetre at this latitude is about 1e-8 degrees.
            assert got[0] == pytest.approx(want[0], abs=1e-9)
            assert got[1] == pytest.approx(want[1], abs=1e-9)

    def test_the_custom_projected_crs_projects(
        self, run: Build, output_db: Path
    ) -> None:
        run(geographic(), projected())
        with proj_reading(output_db):
            from pyproj import CRS, Transformer

            projected_crs = CRS.from_authority(AUTHORITY, "32100")
            # The conversion was read out of the WKT: UTM zone 31N on a GRS 1980
            # sized ellipsoid, so the natural origin maps to the false easting.
            forward = Transformer.from_crs(
                CRS.from_authority(AUTHORITY, "4100"), projected_crs, always_xy=True
            )
            easting, _ = forward.transform(3.0, 0.0)
            assert easting == pytest.approx(500000.0, abs=1e-6)


class TestDryRun:
    def test_the_whole_build_runs_and_is_then_discarded(
        self,
        base_proj_db: Path,
        output_db: Path,
        catalog_path: Path,
    ) -> None:
        write_catalog(catalog_path, geographic())
        config = make_config(base_proj_db, output_db, catalog_path)
        report = build(
            config, catalog=OsduCatalog.from_file(catalog_path), dry_run=True
        )
        assert report.status == "dry run"
        # Every constraint and collision check ran even though nothing is kept.
        assert report.rows_by_table["geodetic_crs"] == 1
        assert not output_db.exists()


CRS_ENTITY = "reference-data--CoordinateReferenceSystem"
CT_ENTITY = "reference-data--CoordinateTransformation"
GEOGRAPHIC_ID = f"{CRS_ENTITY}:Geographic2D:OSDU::4100"
HELMERT_ID = f"{CT_ENTITY}:OSDU::9100"
BOUND_ID = f"{CRS_ENTITY}:BoundGeographic2D:OSDU::4100_OSDU::9100"
OTHER_ID = f"{CRS_ENTITY}:BoundGeographic2D:OSDU::4100_OSDU::9101"
EPSG_PROJECTED_ID = f"{CRS_ENTITY}:Projected:EPSG::23031"
EPSG_TRANSFORMATION_ID = f"{CT_ENTITY}:EPSG::1612"


def with_id(entry: dict[str, Any], identifier: str) -> dict[str, Any]:
    """The record under its id, in the placeholder partition of a manifest."""
    return entry | {"id": f"{{{{NAMESPACE}}}}:{identifier}"}


def epsg_projected(**fields: Any) -> dict[str, Any]:
    """An EPSG record for a CRS the base proj.db already defines."""
    return with_id(
        crs_record(
            **{
                "CodeSpace": "EPSG",
                "Code": "23031",
                "Name": "ED50 / UTM zone 31N",
                "CoordinateReferenceSystemType": PROJECTED_CRS,
                "Kind": "projected",
            }
            | fields
        ),
        EPSG_PROJECTED_ID,
    )


def epsg_transformation(**fields: Any) -> dict[str, Any]:
    """An EPSG record for a transformation the base proj.db already defines."""
    return with_id(
        transformation_record(
            **{"CodeSpace": "EPSG", "Code": "1612", "Name": "ED50 to WGS 84 (23)"}
            | fields
        ),
        EPSG_TRANSFORMATION_ID,
    )


def identified_catalogue() -> tuple[dict[str, Any], ...]:
    """Every kind of record OSDU publishes, each under its id."""
    return (
        with_id(geographic(), GEOGRAPHIC_ID),
        with_id(helmert(), HELMERT_ID),
        with_id(bound(), BOUND_ID),
        epsg_projected(),
        epsg_transformation(),
    )


def identifiers(database: Path) -> set[tuple[Any, ...]]:
    return set(
        rows(
            database,
            "SELECT identifier, table_name, auth_name, CAST(code AS TEXT), "
            "deprecated FROM geodetic_engine_osdu_object_identifier",
        )
    )


def identifier_aliases(database: Path) -> set[tuple[Any, ...]]:
    return set(
        rows(
            database,
            "SELECT alt_name, table_name, auth_name, CAST(code AS TEXT) "
            "FROM alias_name WHERE source = 'OSDU_ID'",
        )
    )


class TestOsduIds:
    """Every record's id, recorded against the object it names."""

    def test_every_record_is_recorded_under_its_id_without_the_partition(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(*identified_catalogue())
        assert identifiers(output_db) == {
            (GEOGRAPHIC_ID, "geodetic_crs", AUTHORITY, "4100", 0),
            (HELMERT_ID, "helmert_transformation", AUTHORITY, "9100", 0),
            (BOUND_ID, "geodetic_crs", AUTHORITY, "4100001", 0),
            # Neither EPSG object is imported, being in the base proj.db
            # already; both ids are recorded all the same.
            (EPSG_PROJECTED_ID, "projected_crs", "EPSG", "23031", 0),
            (EPSG_TRANSFORMATION_ID, "helmert_transformation", "EPSG", "1612", 0),
        }
        assert report.identifiers["mapped"] == 5
        assert report.identifiers["written"] == 5
        assert report.identifiers["unmapped"] == []
        assert report.as_dict()["counts"]["identifiers_recorded"] == 5

    def test_each_id_is_also_a_proj_alias(self, run: Build, output_db: Path) -> None:
        report = run(*identified_catalogue())
        assert identifier_aliases(output_db) == {
            (identifier, table, auth, code)
            for identifier, table, auth, code, _ in identifiers(output_db)
        }
        assert report.identifiers["aliases_written"] == 5

    def test_the_aliases_can_be_left_out(self, run: Build, output_db: Path) -> None:
        report = run(*identified_catalogue(), osdu_id_aliases=False)
        assert identifier_aliases(output_db) == set()
        assert len(identifiers(output_db)) == 5
        assert report.identifiers["aliases_written"] == 0

    def test_the_data_id_serves_when_the_record_has_no_id(
        self, run: Build, output_db: Path
    ) -> None:
        record = epsg_projected()
        del record["id"]
        record["data"]["ID"] = "Projected:EPSG::23031"
        run(record)
        assert {row[0] for row in identifiers(output_db)} == {EPSG_PROJECTED_ID}

    def test_an_id_naming_nothing_is_reported_with_the_reason(
        self, run: Build, output_db: Path
    ) -> None:
        absent = epsg_projected(Code="99999999")
        anonymous = epsg_transformation()
        del anonymous["id"]
        report = run(
            with_id(geographic(), GEOGRAPHIC_ID),
            # Skipped: the transformation it binds is not in the catalogue.
            with_id(bound(), BOUND_ID),
            absent,
            anonymous,
        )
        reasons = {
            item["identifier"]: item["reason"]
            for item in report.identifiers["unmapped"]
        }
        assert "this build left OSDU:4100001 out" in reasons[BOUND_ID]
        assert "not in the base proj.db" in reasons[EPSG_PROJECTED_ID]
        assert reasons[""] == "the record states no id"
        assert {row[0] for row in identifiers(output_db)} == {GEOGRAPHIC_ID}
        # The skip carries the id, so a caller naming it is told why.
        assert report.skipped[0]["identifier"] == BOUND_ID

    def test_an_id_published_for_two_objects_is_recorded_for_neither(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(epsg_projected(), epsg_projected(Code="23032"))
        assert identifiers(output_db) == set()
        assert len(report.identifiers["unmapped"]) == 2
        assert all(
            "more than one object" in item["reason"]
            for item in report.identifiers["unmapped"]
        )

    def test_an_id_is_ambiguous_even_when_only_one_of_its_objects_is_here(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(epsg_projected(), epsg_projected(Code="99999999"))
        assert identifiers(output_db) == set()
        assert len(report.identifiers["unmapped"]) == 2
        assert all(
            "more than one object" in item["reason"]
            for item in report.identifiers["unmapped"]
        )

    def test_an_inactive_record_is_recorded_as_inactive(
        self, run: Build, output_db: Path
    ) -> None:
        run(epsg_projected(InactiveIndicator=True))
        assert identifiers(output_db) == {
            (EPSG_PROJECTED_ID, "projected_crs", "EPSG", "23031", 1)
        }

    def test_inactive_records_can_be_left_out(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(epsg_projected(InactiveIndicator=True), include_deprecated=False)
        assert identifiers(output_db) == set()
        assert report.identifiers["unmapped"] == []

    def test_disagreement_with_proj_is_reported_not_acted_on(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(epsg_projected(Name="ED50 / UTM 31 (renamed)"))
        assert len(identifiers(output_db)) == 1
        assert [item["identifier"] for item in report.identifiers["warnings"]] == [
            EPSG_PROJECTED_ID
        ]

    def test_appending_the_same_catalogue_again_changes_nothing(
        self, run: Build, output_db: Path
    ) -> None:
        run(epsg_projected(), epsg_transformation())
        again = run(epsg_projected(), epsg_transformation(), append=True)
        assert again.identifiers["mapped"] == 2
        assert again.identifiers["written"] == 0
        assert again.identifiers["aliases_written"] == 0
        assert len(identifiers(output_db)) == 2
        assert len(identifier_aliases(output_db)) == 2

    def test_an_append_that_would_move_an_id_is_refused(
        self, run: Build, output_db: Path
    ) -> None:
        run(epsg_projected())
        with pytest.raises(ProjDbBuildError, match="already names"):
            run(epsg_projected(Code="23032"), append=True)
        assert {row[3] for row in identifiers(output_db)} == {"23031"}

    def test_overwriting_moves_the_id_and_its_alias(
        self, run: Build, output_db: Path
    ) -> None:
        run(epsg_projected())
        run(epsg_projected(Code="23032"), append=True, overwrite_rows=True)
        assert {row[3] for row in identifiers(output_db)} == {"23032"}
        assert {row[3] for row in identifier_aliases(output_db)} == {"23032"}

    def test_an_append_that_makes_an_earlier_id_ambiguous_is_refused(
        self, run: Build, output_db: Path
    ) -> None:
        run(epsg_projected())
        with pytest.raises(ProjDbBuildError, match="would name nothing"):
            run(epsg_projected(), epsg_projected(Code="23032"), append=True)
        assert {row[3] for row in identifiers(output_db)} == {"23031"}

    def test_overwriting_removes_an_id_the_append_makes_ambiguous(
        self, run: Build, output_db: Path
    ) -> None:
        """It stops resolving, rather than go on naming the earlier object."""
        run(referenced(epsg_projected(), PROJECTED_REFERENCE))
        report = run(
            epsg_projected(),
            epsg_projected(Code="23032"),
            append=True,
            overwrite_rows=True,
        )
        assert identifiers(output_db) == set()
        assert identifier_aliases(output_db) == set()
        assert references(output_db) == {}
        (moved,) = report.overrides["identifiers"]
        assert moved["identifier"] == EPSG_PROJECTED_ID
        assert moved["now"].startswith("nothing: ")
        assert report.overrides["persistable_references_removed"] == [EPSG_PROJECTED_ID]

    def test_a_moved_id_reports_the_reference_it_takes_with_it(
        self, run: Build, output_db: Path
    ) -> None:
        """It stated the earlier object, so it goes, even with references off."""
        run(referenced(epsg_projected(), PROJECTED_REFERENCE))
        report = run(
            epsg_projected(Code="23032"),
            append=True,
            overwrite_rows=True,
            osdu_persistable_references=False,
        )
        assert references(output_db) == {}
        assert report.overrides["persistable_references_removed"] == [EPSG_PROJECTED_ID]
        assert report.overrides["persistable_references"] == []

    def test_a_moved_id_with_a_new_reference_reports_it_replaced(
        self, run: Build, output_db: Path
    ) -> None:
        run(referenced(epsg_projected(), PROJECTED_REFERENCE))
        restated = PROJECTED_REFERENCE | {"name": "ED_1950_UTM_Zone_32N"}
        report = run(
            referenced(epsg_projected(Code="23032"), restated),
            append=True,
            overwrite_rows=True,
        )
        assert references(output_db)[EPSG_PROJECTED_ID][-1] == payload(restated)
        (replaced,) = report.overrides["persistable_references"]
        assert replaced["identifier"] == EPSG_PROJECTED_ID
        assert replaced["previous_sha256"] != replaced["sha256"]
        assert report.overrides["persistable_references_removed"] == []

    def test_one_object_published_active_and_inactive_is_not_ambiguous(
        self, run: Build, output_db: Path
    ) -> None:
        stale = PROJECTED_REFERENCE | {"ver": "PE_10_3_1"}
        report = run(
            referenced(epsg_projected(InactiveIndicator=True), stale),
            referenced(epsg_projected(), PROJECTED_REFERENCE),
        )
        assert identifiers(output_db) == {
            (EPSG_PROJECTED_ID, "projected_crs", "EPSG", "23031", 0)
        }
        assert report.identifiers["unmapped"] == []
        # The active record's reference, not refused as two different ones.
        assert references(output_db)[EPSG_PROJECTED_ID][-1] == payload(
            PROJECTED_REFERENCE
        )

    def test_an_id_whose_record_turns_inactive_is_marked_inactive(
        self, run: Build, output_db: Path
    ) -> None:
        """Even with inactive records left out, it stops resolving as active."""
        run(epsg_projected())
        inactive = epsg_projected(InactiveIndicator=True)
        with pytest.raises(ProjDbBuildError, match="already names"):
            run(inactive, append=True, include_deprecated=False)
        report = run(
            inactive, append=True, include_deprecated=False, overwrite_rows=True
        )
        assert identifiers(output_db) == {
            (EPSG_PROJECTED_ID, "projected_crs", "EPSG", "23031", 1)
        }
        assert report.identifiers["marked_inactive"] == 1
        # Left out otherwise: nothing else is recorded for it.
        again = run(inactive, append=True, include_deprecated=False)
        assert again.identifiers["marked_inactive"] == 0

    def test_validation_refuses_an_alias_that_disagrees_with_its_id(
        self, run: Build, output_db: Path
    ) -> None:
        run(epsg_projected())
        assert validate(output_db, authorities=[AUTHORITY])["identifiers_checked"] == 1
        with closing(sqlite3.connect(output_db)) as connection, connection:
            connection.execute(
                "UPDATE alias_name SET code = 23032 WHERE source = 'OSDU_ID'"
            )
        with pytest.raises(ProjDbBuildError, match="disagree"):
            validate(output_db, authorities=[AUTHORITY])

    def test_validation_refuses_an_id_naming_nothing(
        self, run: Build, output_db: Path
    ) -> None:
        run(epsg_projected())
        with closing(sqlite3.connect(output_db)) as connection, connection:
            connection.execute(
                "DROP TRIGGER geodetic_engine_osdu_object_identifier_insert_trigger"
            )
            connection.execute(
                "INSERT INTO geodetic_engine_osdu_object_identifier VALUES "
                "('OSDU', 'dangling', 'projected_crs', 'EPSG', '99999999', 0, NULL)"
            )
        with pytest.raises(ProjDbBuildError, match="does not define"):
            validate(output_db, authorities=[AUTHORITY])

    def test_inspect_counts_the_ids(self, run: Build, output_db: Path) -> None:
        run(epsg_projected(), epsg_transformation())
        assert inspect_database(output_db)["identifiers_by_scheme"] == {"OSDU": 2}

    def test_a_bound_record_has_the_pair_it_binds_recorded(
        self, run: Build, output_db: Path
    ) -> None:
        """As the record states them, so its reference can be found by the pair."""
        report = run(*identified_catalogue())
        assert rows(
            output_db,
            "SELECT identifier, base_crs_auth_name, base_crs_code, "
            "transformation_auth_name, transformation_code "
            "FROM geodetic_engine_osdu_bound_crs",
        ) == [(BOUND_ID, AUTHORITY, "4100", AUTHORITY, "9100")]
        assert report.identifiers["bound_crs_pairs"] == 1
        assert report.as_dict()["counts"]["bound_crs_pairs_recorded"] == 1
        assert report.validation["bound_crs_pairs_checked"] == 1
        assert inspect_database(output_db)["bound_crs_pairs_by_scheme"] == {"OSDU": 1}
        again = run(*identified_catalogue(), append=True)
        assert again.identifiers["bound_crs_pairs_written"] == 0

    def test_appending_to_a_build_from_before_pairs_does_not_fake_them(
        self, run: Build, output_db: Path
    ) -> None:
        """The table it creates says nothing of the bound records already there."""
        run(*referenced_catalogue())
        pair = ("OSDU:4100", "OSDU:9100")
        found = bound_persistable_reference_from_catalog(*pair, database=output_db)
        assert found is not None
        assert found.identifier == BOUND_ID
        with closing(sqlite3.connect(output_db)) as connection, connection:
            connection.execute("DROP TABLE geodetic_engine_osdu_bound_crs")
        run(epsg_projected(), append=True)
        assert rows(output_db, "SELECT * FROM geodetic_engine_osdu_bound_crs") == []
        with pytest.raises(CatalogDatabaseError, match="1 bound CRS record"):
            bound_persistable_reference_from_catalog(*pair, database=output_db)

    def test_a_bound_record_publishing_no_early_bound_reference_is_refused(
        self, run: Build, output_db: Path
    ) -> None:
        """The build records it with a warning; as a bound reference it binds nothing."""
        geographic_entry, helmert_entry, bound_entry, *_ = identified_catalogue()
        report = run(
            referenced(geographic_entry, GEOGRAPHIC_REFERENCE),
            referenced(helmert_entry, HELMERT_REFERENCE),
            referenced(bound_entry, GEOGRAPHIC_REFERENCE),
        )
        assert BOUND_ID in {
            item["identifier"] for item in report.persistable_references["warnings"]
        }
        with pytest.raises(CatalogDatabaseError, match="not early bound"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )

    def test_a_bound_record_stating_no_reference_is_not_generated_for(
        self, run: Build, output_db: Path
    ) -> None:
        """The lookup says why none is recorded, from the build's own report."""
        run(*identified_catalogue())
        with pytest.raises(
            CatalogDatabaseError, match="states no persistableReference"
        ):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )

    def test_a_reference_from_before_pairs_is_kept_only_for_the_binding_it_states(
        self, run: Build, output_db: Path
    ) -> None:
        """Recording pairs later must not pair a reference with another binding."""

        def before_pairs() -> None:
            with closing(sqlite3.connect(output_db)) as connection, connection:
                connection.execute("DROP TABLE geodetic_engine_osdu_bound_crs")

        pair = ("OSDU:4100", "OSDU:9100")
        run(*referenced_catalogue())
        before_pairs()
        # Neither the bound CRS nor the reference is restated: it cannot be told.
        with pytest.raises(ProjDbBuildError, match="did not record the same"):
            run(*referenced_catalogue(), append=True, osdu_persistable_references=False)
        # The same reference again: the record stating the pair publishes it.
        run(*referenced_catalogue(), append=True)
        found = bound_persistable_reference_from_catalog(*pair, database=output_db)
        assert found is not None
        assert found.payload == payload(BOUND_REFERENCE)
        # The bound CRS exactly as it was: its binding is the one recorded for.
        before_pairs()
        kept = run(
            *referenced_catalogue(),
            append=True,
            overwrite_rows=True,
            osdu_persistable_references=False,
        )
        assert kept.overrides["persistable_references_removed"] == []
        assert references(output_db)[BOUND_ID][-1] == payload(BOUND_REFERENCE)
        # Restated with another shift: what the reference binds is not on record.
        before_pairs()
        geographic_entry, _, bound_entry, *others = referenced_catalogue()
        shifted = CUSTOM_TRANSFORMATION_WKT.replace(
            '"X-axis translation",1.5', '"X-axis translation",2.5'
        )
        assert shifted != CUSTOM_TRANSFORMATION_WKT
        changed = run(
            geographic_entry,
            with_id(helmert(OGCWellKnownText2=shifted), HELMERT_ID),
            bound_entry,
            *others,
            append=True,
            overwrite_rows=True,
            osdu_persistable_references=False,
        )
        assert changed.overrides["persistable_references_removed"] == [BOUND_ID]
        with pytest.raises(CatalogDatabaseError, match="no persistable reference"):
            bound_persistable_reference_from_catalog(*pair, database=output_db)

    def test_a_pair_is_found_however_its_codes_are_spelled(
        self, run: Build, output_db: Path
    ) -> None:
        """A record id resolves to the code proj.db stores, ``04100`` as 4100."""
        zero_padded = bound(SourceCRS=authority_code(AUTHORITY, "04100"))
        run(
            with_id(geographic(Code="04100"), GEOGRAPHIC_ID),
            helmert(),
            referenced(with_id(zero_padded, BOUND_ID), BOUND_REFERENCE),
        )
        for pair in (
            (GEOGRAPHIC_ID, "OSDU:9100"),
            ("OSDU:04100", "OSDU:9100"),
            ("osdu:4100", "OSDU:09100"),
        ):
            found = bound_persistable_reference_from_catalog(*pair, database=output_db)
            assert found is not None, pair
            assert found.identifier == BOUND_ID

    def test_a_bound_record_without_an_id_is_not_generated_for(
        self, run: Build, output_db: Path
    ) -> None:
        """Its bound CRS is in the database and its pair nowhere, so none can be told."""
        geographic_entry, helmert_entry, *_ = referenced_catalogue()
        report = run(
            geographic_entry, helmert_entry, referenced(bound(), BOUND_REFERENCE)
        )
        assert report.identifiers["bound_crs_pairs"] == 0
        with pytest.raises(
            CatalogDatabaseError, match="OSDU:4100001: the record states no id"
        ):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "EPSG:1612", database=output_db
            )

    def test_a_bound_crs_of_another_source_is_no_catalogue_record(
        self, run: Build, output_db: Path
    ) -> None:
        """A register's bound CRSs have no OSDU id either, and publish nothing."""
        run(*referenced_catalogue())
        assert '"identifiers": {}' in register_report(("geodetic_crs", "4100002"))
        with closing(sqlite3.connect(output_db)) as connection, connection:
            columns = ", ".join(
                row[1]
                for row in connection.execute("PRAGMA table_info(geodetic_crs)")
                if row[1] != "code"
            )
            connection.execute(
                f"INSERT INTO geodetic_crs ({columns}, code) SELECT {columns}, "
                "4100002 FROM geodetic_crs WHERE auth_name = 'OSDU' AND code = 4100001"
            )
            record_build(connection, register_report(("geodetic_crs", "4100002")))
        found = bound_persistable_reference_from_catalog(
            "OSDU:4100", "OSDU:9100", database=output_db
        )
        assert found is not None
        assert found.identifier == BOUND_ID
        assert (
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "EPSG:1612", database=output_db
            )
            is None
        )

    @pytest.mark.parametrize(
        ("restatement", "authorities"),
        [
            ({"Transformation": authority_code(AUTHORITY, 9999)}, [AUTHORITY]),
            ({"Transformation": {"Name": "unnamed"}}, [AUTHORITY]),
            ({"SourceCRS": authority_code("EPSG", 4230)}, ["ANOTHER"]),
        ],
        ids=["cannot-be-assembled", "states-no-pair", "authority-not-imported"],
    )
    @pytest.mark.parametrize("overwrite_rows", [False, True])
    def test_a_bound_crs_this_build_did_not_assemble_keeps_its_pair_and_reference(
        self,
        run: Build,
        output_db: Path,
        restatement: dict[str, Any],
        authorities: list[str],
        overwrite_rows: bool,
    ) -> None:
        """It still binds what an earlier build wrote, not what the record states now."""
        run(*referenced_catalogue())
        geographic_entry, helmert_entry, *_ = referenced_catalogue()
        report = run(
            geographic_entry,
            helmert_entry,
            referenced(
                with_id(bound(**restatement), BOUND_ID),
                BOUND_REFERENCE | {"name": "Example 2020 * restated"},
            ),
            append=True,
            overwrite_rows=overwrite_rows,
            authorities=frozenset(authorities),
        )
        assert BOUND_ID in {
            item["identifier"] for item in report.identifiers["warnings"]
        }
        assert report.overrides["bound_crs_pairs"] == []
        assert report.overrides["persistable_references_removed"] == []
        found = bound_persistable_reference_from_catalog(
            "OSDU:4100", "OSDU:9100", database=output_db
        )
        assert found is not None
        assert found.payload == payload(BOUND_REFERENCE)

    def test_a_bound_crs_this_build_did_not_assemble_gets_no_pair_it_cannot_check(
        self, run: Build, output_db: Path
    ) -> None:
        """Built before pairs were recorded, what the bound CRS binds is not on record."""
        run(*referenced_catalogue())
        with closing(sqlite3.connect(output_db)) as connection, connection:
            connection.execute("DROP TABLE geodetic_engine_osdu_bound_crs")
        geographic_entry, helmert_entry, *_ = referenced_catalogue()
        report = run(
            geographic_entry,
            helmert_entry,
            referenced(
                with_id(
                    bound(Transformation=authority_code(AUTHORITY, 9999)), BOUND_ID
                ),
                BOUND_REFERENCE | {"name": "Example 2020 * restated"},
            ),
            append=True,
            overwrite_rows=True,
        )
        assert BOUND_ID in {
            item["identifier"] for item in report.identifiers["warnings"]
        }
        assert rows(output_db, "SELECT * FROM geodetic_engine_osdu_bound_crs") == []
        assert references(output_db)[BOUND_ID][-1] == payload(BOUND_REFERENCE)
        with pytest.raises(CatalogDatabaseError, match="1 bound CRS record"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9999", database=output_db
            )

    def test_a_bound_record_this_build_did_not_assemble_keeps_its_id(
        self, run: Build, output_db: Path
    ) -> None:
        """Moved to another bound CRS, its pair and reference would go with it."""
        other_id = f"{CRS_ENTITY}:BoundGeographic2D:OSDU::4100_OSDU::9101"
        second = helmert(
            Code="9101",
            Name="Example 2020 to WGS 84 (2)",
            OGCWellKnownText2=CUSTOM_TRANSFORMATION_WKT.replace(
                'ID["OSDU",9100]', 'ID["OSDU",9101]'
            ),
        )
        run(
            *referenced_catalogue(),
            with_id(second, f"{CT_ENTITY}:OSDU::9101"),
            with_id(
                bound(
                    Code="4100002",
                    Name="Example 2020 * other",
                    Transformation=authority_code(AUTHORITY, 9101),
                ),
                other_id,
            ),
        )
        geographic_entry, helmert_entry, *_ = referenced_catalogue()
        moved = bound(Code="4100002", Transformation=authority_code(AUTHORITY, 9101))
        report = run(
            geographic_entry,
            helmert_entry,
            referenced(with_id(moved, BOUND_ID), BOUND_REFERENCE),
            append=True,
            overwrite_rows=True,
            authorities=frozenset({"ANOTHER"}),
        )
        assert BOUND_ID in {
            item["identifier"] for item in report.identifiers["warnings"]
        }
        assert (BOUND_ID, "geodetic_crs", AUTHORITY, "4100001", 0) in identifiers(
            output_db
        )
        found = bound_persistable_reference_from_catalog(
            "OSDU:4100", "OSDU:9100", database=output_db
        )
        assert found is not None
        assert found.identifier == BOUND_ID

    @pytest.mark.parametrize("recorded", [False, True], ids=["off", "on"])
    def test_a_bound_crs_assembled_with_another_shift_keeps_no_earlier_reference(
        self, run: Build, output_db: Path, recorded: bool
    ) -> None:
        """Same pair, other parameters: the earlier reference stated the earlier."""
        run(*referenced_catalogue())
        geographic_entry, _, bound_entry, *others = referenced_catalogue()
        shifted = CUSTOM_TRANSFORMATION_WKT.replace(
            '"X-axis translation",1.5', '"X-axis translation",2.5'
        )
        report = run(
            geographic_entry,
            referenced(
                with_id(helmert(OGCWellKnownText2=shifted), HELMERT_ID),
                HELMERT_REFERENCE,
            ),
            bound_entry,
            *others,
            append=True,
            overwrite_rows=True,
            osdu_persistable_references=recorded,
        )
        assert report.overrides["bound_crs_pairs"] == []
        removed = report.overrides["persistable_references_removed"]
        if recorded:
            # Recorded again by this build, so it states the bound CRS as it is.
            assert BOUND_ID not in removed
            assert references(output_db)[BOUND_ID][-1] == payload(BOUND_REFERENCE)
            return
        assert BOUND_ID in removed
        with pytest.raises(CatalogDatabaseError, match="no persistable reference"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )

    def test_a_bound_crs_of_an_authority_not_imported_keeps_its_reference(
        self, run: Build, output_db: Path
    ) -> None:
        """The record states the same pair, but publishes another shift."""
        run(*referenced_catalogue())
        geographic_entry, _, _, *others = referenced_catalogue()
        shifted = CUSTOM_TRANSFORMATION_WKT.replace(
            '"X-axis translation",1.5', '"X-axis translation",2.5'
        )
        run(
            geographic_entry,
            referenced(
                with_id(helmert(OGCWellKnownText2=shifted), HELMERT_ID),
                HELMERT_REFERENCE,
            ),
            referenced(
                with_id(bound(), BOUND_ID),
                BOUND_REFERENCE | {"name": "Example 2020 * shifted"},
            ),
            *others,
            append=True,
            overwrite_rows=True,
            authorities=frozenset({"ANOTHER"}),
        )
        # The bound CRS is not written again, so its reference is not either.
        assert references(output_db)[BOUND_ID][-1] == payload(BOUND_REFERENCE)

    def test_an_append_without_overwriting_records_no_pair_for_another_binding(
        self, run: Build, output_db: Path
    ) -> None:
        """The bound CRS there binds what an earlier build wrote, not the record."""
        second = helmert(
            Code="9101",
            Name="Example 2020 to WGS 84 (2)",
            OGCWellKnownText2=CUSTOM_TRANSFORMATION_WKT.replace(
                'ID["OSDU",9100]', 'ID["OSDU",9101]'
            ),
        )
        second_id = f"{CT_ENTITY}:OSDU::9101"
        run(
            *referenced_catalogue(),
            with_id(second, second_id),
            osdu_persistable_references=False,
        )
        with closing(sqlite3.connect(output_db)) as connection, connection:
            connection.execute("DROP TABLE geodetic_engine_osdu_bound_crs")
        geographic_entry, helmert_entry, *_ = referenced_catalogue()
        rebound = bound(Transformation=authority_code(AUTHORITY, 9101))
        report = run(
            geographic_entry,
            helmert_entry,
            with_id(second, second_id),
            referenced(with_id(rebound, BOUND_ID), BOUND_REFERENCE),
            append=True,
        )
        assert BOUND_ID in {
            item["identifier"] for item in report.identifiers["warnings"]
        }
        assert rows(output_db, "SELECT * FROM geodetic_engine_osdu_bound_crs") == []
        assert BOUND_ID not in references(output_db)
        with pytest.raises(CatalogDatabaseError, match="1 bound CRS record"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9101", database=output_db
            )

    def test_a_bound_crs_a_register_wrote_last_is_the_registers(
        self, run: Build, output_db: Path
    ) -> None:
        """Even where a catalogue once wrote that code, without an id, unbound."""
        run(*identified_catalogue()[:3], projected())
        with closing(sqlite3.connect(output_db)) as connection, connection:
            (bound_definition,) = connection.execute(
                "SELECT text_definition FROM geodetic_crs WHERE code = 4100001"
            ).fetchone()
            connection.execute(
                "UPDATE projected_crs SET text_definition = ?, "
                "geodetic_crs_auth_name = NULL, geodetic_crs_code = NULL, "
                "conversion_auth_name = NULL, conversion_code = NULL, "
                "coordinate_system_auth_name = NULL, coordinate_system_code = NULL "
                "WHERE auth_name = 'OSDU' AND code = 32100",
                (bound_definition,),
            )
            record_build(connection, register_report(("projected_crs", "32100")))
        assert (
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "EPSG:1612", database=output_db
            )
            is None
        )

    def test_a_catalogue_bound_record_without_an_id_counts_over_a_register(
        self, run: Build, output_db: Path
    ) -> None:
        """The catalogue publishes a bound record of it, so its pair is not known."""
        run(*referenced_catalogue())
        with closing(sqlite3.connect(output_db)) as connection, connection:
            for table in (
                "geodetic_engine_osdu_bound_crs",
                "geodetic_engine_osdu_persistable_reference",
                "geodetic_engine_osdu_object_identifier",
            ):
                connection.execute(
                    f"DELETE FROM {table} WHERE identifier = ?", (BOUND_ID,)
                )
            connection.execute(
                "DELETE FROM alias_name WHERE alt_name = ? AND source = 'OSDU_ID'",
                (BOUND_ID,),
            )
            # The bound CRS as a register wrote it: no catalogue build did.
            for sequence, text in connection.execute(
                "SELECT sequence, report FROM geodetic_engine_build_history"
            ).fetchall():
                stated = json.loads(text)
                stated["imported"] = [
                    item for item in stated["imported"] if item["code"] != "4100001"
                ]
                connection.execute(
                    "UPDATE geodetic_engine_build_history SET report = ? "
                    "WHERE sequence = ?",
                    (json.dumps(stated), sequence),
                )
            record_build(connection, register_report(("geodetic_crs", "4100001")))
        geographic_entry, helmert_entry, *_ = referenced_catalogue()
        run(
            geographic_entry,
            helmert_entry,
            referenced(bound(), BOUND_REFERENCE),
            append=True,
        )
        with pytest.raises(
            CatalogDatabaseError, match="OSDU:4100001: the record states no id"
        ):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )

    def test_records_of_one_code_are_each_checked_against_their_own_definition(
        self, run: Build, output_db: Path
    ) -> None:
        """One assembled as written does not vouch for another binding otherwise."""
        report = run(
            *referenced_catalogue(),
            second_transformation(),
            referenced(
                with_id(
                    bound(Transformation=authority_code(AUTHORITY, 9101)), OTHER_ID
                ),
                BOUND_REFERENCE | {"name": "Example 2020 * other"},
            ),
        )
        assert rows(
            output_db, "SELECT identifier FROM geodetic_engine_osdu_bound_crs"
        ) == [(BOUND_ID,)]
        (unmapped,) = [
            item
            for item in report.identifiers["unmapped"]
            if item["identifier"] == OTHER_ID
        ]
        assert unmapped["type"] == BOUND_CRS
        assert (
            "the bound CRS of another record of the code, binding OSDU:4100 to "
            "OSDU:9100" in unmapped["reason"]
        )
        # Its pair is recorded nowhere, though the bound CRS has an id.
        with pytest.raises(CatalogDatabaseError, match=f"its record '{OTHER_ID}'"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9101", database=output_db
            )

    def test_a_record_sharing_a_code_counts_until_its_id_is_recorded(
        self, run: Build, output_db: Path
    ) -> None:
        """Appending the catalogue once the record has a code of its own."""
        shared = bound(Transformation=authority_code(AUTHORITY, 9101))
        run(
            *referenced_catalogue(),
            second_transformation(),
            referenced(with_id(shared, OTHER_ID), OTHER_REFERENCE),
        )
        own = bound(Code="4100002", Transformation=authority_code(AUTHORITY, 9101))
        run(
            *referenced_catalogue(),
            second_transformation(),
            referenced(with_id(own, OTHER_ID), OTHER_REFERENCE),
            append=True,
        )
        found = bound_persistable_reference_from_catalog(
            "OSDU:4100", "OSDU:9101", database=output_db
        )
        assert found is not None
        assert (found.identifier, found.code) == (OTHER_ID, "4100002")

    def test_a_record_with_no_id_sharing_a_code_counts_until_it_is_written_again(
        self, run: Build, output_db: Path
    ) -> None:
        """An id another record of the code has does not vouch for it."""
        shared = bound(Transformation=authority_code(AUTHORITY, 9101))
        run(
            *referenced_catalogue(),
            second_transformation(),
            referenced(shared, OTHER_REFERENCE),
        )
        with pytest.raises(
            CatalogDatabaseError,
            match="OSDU:4100001: another record of it: the record states no id",
        ):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9101", database=output_db
            )
        # Written again from a catalogue that no longer publishes the record.
        run(
            *referenced_catalogue(),
            second_transformation(),
            append=True,
            overwrite_rows=True,
        )
        found = bound_persistable_reference_from_catalog(
            "OSDU:4100", "OSDU:9100", database=output_db
        )
        assert found is not None
        assert found.identifier == BOUND_ID

    def test_an_id_whose_records_bind_two_pairs_is_recorded_for_neither(
        self, run: Build, output_db: Path
    ) -> None:
        """Else one's reference would be recorded under the other's pair."""
        geographic_entry, helmert_entry, _, *others = referenced_catalogue()
        report = run(
            geographic_entry,
            helmert_entry,
            with_id(bound(), BOUND_ID),
            second_transformation(),
            referenced(
                with_id(
                    bound(Transformation=authority_code(AUTHORITY, 9101)), BOUND_ID
                ),
                OTHER_REFERENCE,
            ),
            *others,
        )
        assert BOUND_ID not in {row[0] for row in identifiers(output_db)}
        assert rows(output_db, "SELECT * FROM geodetic_engine_osdu_bound_crs") == []
        assert BOUND_ID not in references(output_db)
        reasons = [
            item["reason"]
            for item in report.identifiers["unmapped"]
            if item["identifier"] == BOUND_ID
        ]
        assert len(reasons) == 2
        assert all(
            "more than one binding (OSDU:4100 to OSDU:9100; OSDU:4100 to OSDU:9101)"
            in reason
            for reason in reasons
        )
        with pytest.raises(CatalogDatabaseError, match="OSDU:4100001"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )

    @pytest.mark.parametrize(
        "inactive_first", [False, True], ids=["active-first", "inactive-first"]
    )
    def test_an_inactive_record_binding_another_pair_leaves_its_id_alone(
        self, run: Build, output_db: Path, inactive_first: bool
    ) -> None:
        """The active record speaks for the id, its pair and its reference."""
        geographic_entry, helmert_entry, bound_entry, *others = referenced_catalogue()
        inactive = referenced(
            with_id(
                bound(
                    Transformation=authority_code(AUTHORITY, 9101),
                    InactiveIndicator=True,
                ),
                BOUND_ID,
            ),
            OTHER_REFERENCE,
        )
        duplicates = (
            (inactive, bound_entry) if inactive_first else (bound_entry, inactive)
        )
        run(
            geographic_entry,
            helmert_entry,
            second_transformation(),
            *duplicates,
            *others,
        )
        found = bound_persistable_reference_from_catalog(
            "OSDU:4100", "OSDU:9100", database=output_db
        )
        assert found is not None
        assert references(output_db)[BOUND_ID][-1] == payload(BOUND_REFERENCE)
        ((stored,),) = rows(
            output_db,
            "SELECT text_definition FROM geodetic_crs "
            "WHERE auth_name = ? AND code = '4100001'",
            AUTHORITY,
        )
        assert "Example 2020 to WGS 84 (1)" in stored

    def test_bound_crs_an_ambiguous_id_left_are_no_records_once_it_is_recorded(
        self, run: Build, output_db: Path
    ) -> None:
        """Recorded under a code of its own, no record of theirs is unaccounted."""
        geographic_entry, helmert_entry, _, *others = referenced_catalogue()
        run(
            geographic_entry,
            helmert_entry,
            with_id(bound(), BOUND_ID),
            with_id(bound(Code="4100002"), BOUND_ID),
            *others,
        )
        with pytest.raises(CatalogDatabaseError, match="more than one object"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )
        run(
            geographic_entry,
            helmert_entry,
            referenced(with_id(bound(Code="4100003"), BOUND_ID), BOUND_REFERENCE),
            *others,
            append=True,
        )
        found = bound_persistable_reference_from_catalog(
            "OSDU:4100", "OSDU:9100", database=output_db
        )
        assert found is not None
        assert (found.identifier, found.code) == (BOUND_ID, "4100003")

    def test_a_change_held_in_the_write_ahead_log_is_read(
        self, run: Build, output_db: Path
    ) -> None:
        """In WAL mode a commit leaves the database file as it was."""
        run(*referenced_catalogue())
        with closing(sqlite3.connect(output_db)) as writer:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            assert bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )
            before = output_db.stat()
            with writer:
                writer.execute(
                    "DELETE FROM geodetic_engine_osdu_persistable_reference "
                    "WHERE identifier = ?",
                    (BOUND_ID,),
                )
            after = output_db.stat()
            assert (after.st_size, after.st_mtime_ns) == (
                before.st_size,
                before.st_mtime_ns,
            )
            with pytest.raises(
                CatalogDatabaseError, match="but no persistable reference"
            ):
                bound_persistable_reference_from_catalog(
                    "OSDU:4100", "OSDU:9100", database=output_db
                )

    def test_a_definition_changed_in_the_write_ahead_log_is_bound_afresh(
        self, run: Build, output_db: Path
    ) -> None:
        """The database PROJ reads, changed in place in WAL mode."""
        geographic_entry, helmert_entry, *_ = referenced_catalogue()
        run(geographic_entry, helmert_entry)
        with closing(sqlite3.connect(output_db)) as writer, proj_reading(output_db):
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            before = bound_persistable_reference("OSDU:4100", "OSDU:9100")
            with writer:
                writer.execute(
                    "UPDATE helmert_transformation_table SET tx = 2.5 "
                    "WHERE auth_name = ? AND code = '9100'",
                    (AUTHORITY,),
                )
            after = bound_persistable_reference("OSDU:4100", "OSDU:9100")
        assert before.is_generated
        assert after.is_generated
        assert before.persistable_reference != after.persistable_reference

    @pytest.mark.parametrize(
        "kept_by",
        [{}, {"overwrite_rows": True, "authorities": frozenset({"ANOTHER"})}],
        ids=["an append without overwriting", "an authority not imported"],
    )
    def test_a_recorded_id_restated_with_a_pair_not_recorded_counts_until_it_is(
        self, run: Build, output_db: Path, kept_by: dict[str, Any]
    ) -> None:
        """Its id kept as it was, a lookup by the new pair would generate."""
        run(*referenced_catalogue(), second_transformation())
        geographic_entry, helmert_entry, _, *others = referenced_catalogue()
        restated = (
            geographic_entry,
            helmert_entry,
            second_transformation(),
            referenced(
                with_id(
                    bound(Transformation=authority_code(AUTHORITY, 9101)), BOUND_ID
                ),
                OTHER_REFERENCE,
            ),
            *others,
        )
        report = run(*restated, append=True, **kept_by)
        with pytest.raises(CatalogDatabaseError, match="could not record that"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9101", database=output_db
            )
        # The pair recorded for the id is still found.
        kept = bound_persistable_reference_from_catalog(
            "OSDU:4100", "OSDU:9100", database=output_db
        )
        assert kept is not None
        assert kept.identifier == BOUND_ID
        (warning,) = [
            item
            for item in report.identifiers["warnings"]
            if item["identifier"] == BOUND_ID and "recorded" in item
        ]
        assert warning["pair"] == ["OSDU", "4100", "OSDU", "9101"]
        assert warning["recorded"]["pair"] == ["OSDU", "4100", "OSDU", "9100"]
        # Written again as the record states it, which records its pair.
        run(*restated, append=True, overwrite_rows=True)
        found = bound_persistable_reference_from_catalog(
            "OSDU:4100", "OSDU:9101", database=output_db
        )
        assert found is not None
        assert found.identifier == BOUND_ID

    def restate_under_an_absent_code(self, run: Build) -> BuildReport:
        """Restate BOUND_ID at OSDU:4100002, binding OSDU:9101, but not write it.

        The build does not import OSDU, so the code is in no table.
        """
        run(*referenced_catalogue(), second_transformation())
        geographic_entry, helmert_entry, _, *others = referenced_catalogue()
        restated = bound(Code="4100002", Transformation=authority_code(AUTHORITY, 9101))
        return run(
            geographic_entry,
            helmert_entry,
            second_transformation(),
            referenced(with_id(restated, BOUND_ID), OTHER_REFERENCE),
            *others,
            append=True,
            authorities=frozenset({"ANOTHER"}),
        )

    def test_a_restated_record_under_a_code_not_in_the_database_counts(
        self, run: Build, output_db: Path
    ) -> None:
        """Its id is kept as it was, which the report says, rather than naming nothing."""
        report = self.restate_under_an_absent_code(run)
        assert BOUND_ID not in {
            item["identifier"] for item in report.identifiers["unmapped"]
        }
        (warning,) = [
            item
            for item in report.identifiers["warnings"]
            if item["identifier"] == BOUND_ID
        ]
        assert (warning["code"], warning["pair"]) == (
            "4100002",
            ["OSDU", "4100", "OSDU", "9101"],
        )
        assert warning["recorded"]["code"] == "4100001"
        with pytest.raises(CatalogDatabaseError, match="could not record that"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9101", database=output_db
            )

    def test_a_restated_record_counts_until_its_id_is_stated_as_recorded(
        self, run: Build, base_proj_db: Path, output_db: Path
    ) -> None:
        """An object written later at the code it states is no word on the id."""
        self.restate_under_an_absent_code(run)
        unrelated = geodetic_crs_row(output_db, "4100") | {
            "code": "4100002",
            "name": "Example 2020 of a register",
        }
        overwrite_as_register(base_proj_db, output_db, unrelated)
        with pytest.raises(CatalogDatabaseError, match="could not record that"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9101", database=output_db
            )
        # The catalogue states the id again with the pair recorded for it.
        report = run(*referenced_catalogue(), second_transformation(), append=True)
        assert report.identifiers["restatements_settled"] == [BOUND_ID]
        assert (
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9101", database=output_db
            )
            is None
        )

    def test_a_restated_record_counts_whatever_its_code_holds_now(
        self, run: Build, base_proj_db: Path, output_db: Path
    ) -> None:
        """Its new code holds an unbound CRS, a register's, which an append keeps."""
        run(*referenced_catalogue(), second_transformation())
        unbound = geodetic_crs_row(output_db, "4100") | {
            "code": "4100002",
            "name": "Example 2020 of a register",
        }
        overwrite_as_register(base_proj_db, output_db, unbound)
        geographic_entry, helmert_entry, _, *others = referenced_catalogue()
        restated = bound(Code="4100002", Transformation=authority_code(AUTHORITY, 9101))
        run(
            geographic_entry,
            helmert_entry,
            second_transformation(),
            referenced(with_id(restated, BOUND_ID), OTHER_REFERENCE),
            *others,
            append=True,
        )
        with pytest.raises(CatalogDatabaseError, match="could not record that"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9101", database=output_db
            )

    def test_moving_one_id_off_a_bound_crs_leaves_its_other_records_counted(
        self, run: Build, output_db: Path
    ) -> None:
        """Another record of the code, its id not recorded, still binds its pair."""
        shared = bound(Transformation=authority_code(AUTHORITY, 9101))
        run(
            *referenced_catalogue(),
            second_transformation(),
            referenced(with_id(shared, OTHER_ID), OTHER_REFERENCE),
        )
        geographic_entry, helmert_entry, _, *others = referenced_catalogue()
        moved = referenced(with_id(bound(Code="4100002"), BOUND_ID), BOUND_REFERENCE)
        report = run(
            geographic_entry,
            helmert_entry,
            second_transformation(),
            moved,
            *others,
            append=True,
            overwrite_rows=True,
        )
        assert [item["identifier"] for item in report.overrides["identifiers"]] == [
            BOUND_ID
        ]
        with pytest.raises(CatalogDatabaseError, match=f"its record '{OTHER_ID}'"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9101", database=output_db
            )

    @pytest.mark.parametrize(
        "reported", ["structured", "as-text"], ids=["structured", "as-text"]
    )
    def test_a_bound_crs_its_id_was_removed_from_is_no_records(
        self, run: Build, output_db: Path, reported: str
    ) -> None:
        """The id now published for two other objects, no record states the binding.

        A build before this version reported the move as text only.
        """
        run(*referenced_catalogue())
        geographic_entry, helmert_entry, _, *others = referenced_catalogue()
        report = run(
            geographic_entry,
            helmert_entry,
            with_id(epsg_projected(), BOUND_ID),
            with_id(epsg_projected(Code="23032"), BOUND_ID),
            *others,
            append=True,
            overwrite_rows=True,
        )
        (removed,) = report.overrides["identifiers"]
        assert removed["identifier"] == BOUND_ID
        assert removed["previous"] == "geodetic_crs OSDU:4100001"
        assert removed["now"].startswith("nothing: ")
        if reported == "as-text":
            with closing(sqlite3.connect(output_db)) as connection, connection:
                for sequence, text in connection.execute(
                    "SELECT sequence, report FROM geodetic_engine_build_history"
                ).fetchall():
                    stated = json.loads(text)
                    for item in stated["overrides"].get("identifiers", []):
                        item.pop("previous_object", None)
                        item.pop("now_object", None)
                    connection.execute(
                        "UPDATE geodetic_engine_build_history SET report = ? "
                        "WHERE sequence = ?",
                        (json.dumps(stated), sequence),
                    )
        assert (
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )
            is None
        )

    def test_a_bound_crs_its_id_was_removed_from_counts_records_still_stating_it(
        self, run: Build, output_db: Path
    ) -> None:
        """Removed for binding two pairs there, its records' pairs are not recorded."""
        run(*referenced_catalogue(), second_transformation())
        geographic_entry, helmert_entry, bound_entry, *others = referenced_catalogue()
        report = run(
            geographic_entry,
            helmert_entry,
            second_transformation(),
            bound_entry,
            referenced(
                with_id(
                    bound(Transformation=authority_code(AUTHORITY, 9101)), BOUND_ID
                ),
                OTHER_REFERENCE,
            ),
            *others,
            append=True,
            overwrite_rows=True,
        )
        (removed,) = report.overrides["identifiers"]
        assert removed["now"].startswith("nothing: ")
        with pytest.raises(CatalogDatabaseError, match="OSDU:4100001"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )

    def test_every_id_naming_a_changed_bound_crs_loses_its_reference(
        self, run: Build, output_db: Path
    ) -> None:
        """Not only the ids this build states: each stated the earlier shift."""
        copy_id = f"{CRS_ENTITY}:BoundGeographic2D:OSDU::4100_OSDU::9100_copy"
        run(
            *referenced_catalogue(),
            referenced(with_id(bound(), copy_id), BOUND_REFERENCE | {"name": "copy"}),
        )
        geographic_entry, _, bound_entry, *others = referenced_catalogue()
        shifted = CUSTOM_TRANSFORMATION_WKT.replace(
            '"X-axis translation",1.5', '"X-axis translation",2.5'
        )
        report = run(
            geographic_entry,
            referenced(
                with_id(helmert(OGCWellKnownText2=shifted), HELMERT_ID),
                HELMERT_REFERENCE,
            ),
            bound_entry,
            *others,
            append=True,
            overwrite_rows=True,
        )
        assert report.overrides["persistable_references_removed"] == [copy_id]
        assert copy_id not in references(output_db)
        # Recorded again by this build, so it states the bound CRS as it is.
        assert references(output_db)[BOUND_ID][-1] == payload(BOUND_REFERENCE)

    def test_a_register_restating_a_bound_crs_unbound_takes_its_pair_with_it(
        self, run: Build, base_proj_db: Path, output_db: Path
    ) -> None:
        """Before validation, though a register records no pairs itself."""
        run(*referenced_catalogue())
        unbound = geodetic_crs_row(output_db, "4100") | {"code": "4100001"}
        overrides = overwrite_as_register(base_proj_db, output_db, unbound)
        assert overrides["bound_crs_pairs_removed"] == [BOUND_ID]
        assert overrides["persistable_references_removed"] == [BOUND_ID]
        assert rows(output_db, "SELECT * FROM geodetic_engine_osdu_bound_crs") == []
        assert BOUND_ID not in references(output_db)

    @pytest.mark.parametrize("pairs", ["none for the id", "not yet recorded"])
    def test_a_register_changing_a_bound_crs_takes_references_without_a_pair(
        self, run: Build, base_proj_db: Path, output_db: Path, pairs: str
    ) -> None:
        """A catalogue recording the first pair would take one to state the change."""
        run(*referenced_catalogue())
        with closing(sqlite3.connect(output_db)) as connection, connection:
            connection.execute(
                "DELETE FROM geodetic_engine_osdu_bound_crs"
                if pairs == "none for the id"
                else "DROP TABLE geodetic_engine_osdu_bound_crs"
            )
        shifted_crs = geodetic_crs_row(output_db, "4100001")
        shifted_crs["text_definition"] = shifted_crs["text_definition"].replace(
            '"X-axis translation",1.5', '"X-axis translation",2.5'
        )
        overrides = overwrite_as_register(base_proj_db, output_db, shifted_crs)
        assert overrides["persistable_references_removed"] == [BOUND_ID]
        assert BOUND_ID not in references(output_db)
        # The catalogue now publishes that shift, its references left out.
        geographic_entry, _, bound_entry, *others = referenced_catalogue()
        shifted = CUSTOM_TRANSFORMATION_WKT.replace(
            '"X-axis translation",1.5', '"X-axis translation",2.5'
        )
        run(
            geographic_entry,
            referenced(
                with_id(helmert(OGCWellKnownText2=shifted), HELMERT_ID),
                HELMERT_REFERENCE,
            ),
            bound_entry,
            *others,
            append=True,
            overwrite_rows=True,
            osdu_persistable_references=False,
        )
        with pytest.raises(CatalogDatabaseError, match="but no persistable reference"):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )

    def test_a_bound_crs_its_id_moved_off_is_no_records(
        self, run: Build, output_db: Path
    ) -> None:
        """A record now under another code leaves the earlier bound CRS to none."""
        run(*referenced_catalogue())
        geographic_entry, helmert_entry, _, *others = referenced_catalogue()
        moved = referenced(with_id(bound(Code="4100002"), BOUND_ID), BOUND_REFERENCE)
        report = run(
            geographic_entry,
            helmert_entry,
            moved,
            *others,
            append=True,
            overwrite_rows=True,
        )
        assert report.overrides["identifiers"] == [
            {
                "identifier": BOUND_ID,
                "previous": "geodetic_crs OSDU:4100001",
                "now": "geodetic_crs OSDU:4100002",
                "previous_object": {
                    "table_name": "geodetic_crs",
                    "auth_name": AUTHORITY,
                    "code": "4100001",
                },
                "now_object": {
                    "table_name": "geodetic_crs",
                    "auth_name": AUTHORITY,
                    "code": "4100002",
                },
            }
        ]
        found = bound_persistable_reference_from_catalog(
            "OSDU:4100", "OSDU:9100", database=output_db
        )
        assert found is not None
        assert (found.identifier, found.code) == (BOUND_ID, "4100002")

    def test_a_bound_crs_its_id_moved_off_is_the_catalogues_once_written_again(
        self, run: Build, output_db: Path
    ) -> None:
        """By the build that moved the id, for a record stating none."""
        run(*referenced_catalogue())
        geographic_entry, helmert_entry, _, *others = referenced_catalogue()
        moved = referenced(with_id(bound(Code="4100002"), BOUND_ID), BOUND_REFERENCE)
        run(
            geographic_entry,
            helmert_entry,
            moved,
            referenced(bound(), BOUND_REFERENCE),
            *others,
            append=True,
            overwrite_rows=True,
        )
        with pytest.raises(
            CatalogDatabaseError, match="OSDU:4100001: the record states no id"
        ):
            bound_persistable_reference_from_catalog(
                "OSDU:4100", "OSDU:9100", database=output_db
            )

    def test_validation_refuses_a_pair_for_an_id_naming_no_bound_crs(
        self, run: Build, output_db: Path
    ) -> None:
        run(*identified_catalogue())
        with closing(sqlite3.connect(output_db)) as connection, connection:
            connection.execute(
                "INSERT INTO geodetic_engine_osdu_bound_crs VALUES "
                "('OSDU', ?, 'EPSG', '23031', 'EPSG', '1612', NULL)",
                (EPSG_PROJECTED_ID,),
            )
        with pytest.raises(ProjDbBuildError, match="do not name a bound CRS"):
            validate(output_db, authorities=[AUTHORITY])

    def test_ids_resolve_through_geodesy(self, run: Build, output_db: Path) -> None:
        """The point of recording them: an OSDU id works where a code does."""
        from geodetic_engine.geodesy import (
            CoordinateReferenceSystem,
            Transformation,
            UnresolvableCRSError,
        )

        run(*identified_catalogue())
        with proj_reading(output_db):
            bound_crs = CoordinateReferenceSystem.from_user_input(
                f"opendes:{BOUND_ID}:"
            )
            assert bound_crs.crs.is_bound
            assert "Example 2020 to WGS 84 (1)" in bound_crs.crs.to_wkt()

            stated = Transformation(
                f"opendes:{GEOGRAPHIC_ID}",
                "EPSG:4326",
                operation=f"opendes:{HELMERT_ID}",
            )
            assert stated.operation.authority_code == "OSDU:9100"
            via_bound = Transformation(f"opendes:{BOUND_ID}", "EPSG:4326")
            point = [(3.0, 60.0)]
            (got,) = via_bound.transform(point).coordinates.to_list()
            (want,) = stated.transform(point).coordinates.to_list()
            assert got == pytest.approx(want, abs=1e-12)

            epsg = CoordinateReferenceSystem.from_user_input(
                f"another-partition:{EPSG_PROJECTED_ID}"
            )
            assert epsg.authority_code == "EPSG:23031"
            with pytest.raises(UnresolvableCRSError, match="records no OSDU id"):
                CoordinateReferenceSystem.from_user_input(
                    f"opendes:{CRS_ENTITY}:Projected:EPSG::23032"
                )


# ESRI WKT the way OSDU's persistableReference states it.
GEOGCS_EXAMPLE = (
    'GEOGCS["GCS_Example_2020",DATUM["D_Example_2020",SPHEROID["Example_1980",'
    '6378137.0,298.257222101]],PRIMEM["Greenwich",0.0],'
    'UNIT["Degree",0.0174532925199433],AUTHORITY["OSDU",4100]]'
)
GEOGCS_WGS84 = (
    'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,'
    '298.257223563]],PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]'
)
GEOGCS_ED50 = (
    'GEOGCS["GCS_European_1950",DATUM["D_European_1950",'
    'SPHEROID["International_1924",6378388.0,297.0]],PRIMEM["Greenwich",0.0],'
    'UNIT["Degree",0.0174532925199433]]'
)
PROJCS_23031 = (
    f'PROJCS["ED_1950_UTM_Zone_31N",{GEOGCS_ED50},'
    'PROJECTION["Transverse_Mercator"],PARAMETER["False_Easting",500000.0],'
    'PARAMETER["False_Northing",0.0],PARAMETER["Central_Meridian",3.0],'
    'PARAMETER["Scale_Factor",0.9996],PARAMETER["Latitude_Of_Origin",0.0],'
    'UNIT["Meter",1.0],AUTHORITY["EPSG",23031]]'
)


def geogtran(name: str, source: str, code: str, auth: str = "EPSG") -> str:
    return (
        f'GEOGTRAN["{name}",{source},{GEOGCS_WGS84},METHOD["Position_Vector"],'
        'PARAMETER["X_Axis_Translation",-116.641],'
        'PARAMETER["Y_Axis_Translation",-56.931],'
        'PARAMETER["Z_Axis_Translation",-110.559],'
        'PARAMETER["X_Axis_Rotation",0.893],PARAMETER["Y_Axis_Rotation",0.921],'
        'PARAMETER["Z_Axis_Rotation",-0.917],PARAMETER["Scale_Difference",-3.52],'
        f'OPERATIONACCURACY[1.0],AUTHORITY["{auth}",{code}]]'
    )


def envelope(
    kind: str, auth: str | None, code: str, name: str, **members: Any
) -> dict[str, Any]:
    stated: dict[str, Any] = {}
    if auth is not None:
        stated["authCode"] = {"auth": auth, "code": code}
    return stated | members | {"name": name, "type": kind, "ver": "PE_10_9_1"}


def payload(data: dict[str, Any]) -> str:
    """A persistableReference string, compact as OSDU publishes it."""
    return json.dumps(data, separators=(",", ":"))


def legacy_payload(kind: str, code: str, name: str, **members: Any) -> str:
    """A persistableReference string in the legacy (v1) format, URL-encoded."""
    stated = members | {
        "Type": kind,
        "EngineVersion": "PE_10_3_1",
        "Name": name,
        "AuthorityCode": {"Authority": "EPSG", "Code": code},
    }
    return quote(payload(stated))


GEOGRAPHIC_REFERENCE = envelope(
    "LBC", "OSDU", "4100", "GCS_Example_2020", wkt=GEOGCS_EXAMPLE
)
HELMERT_REFERENCE = envelope(
    "ST",
    "OSDU",
    "9100",
    "Example_2020_To_WGS_1984_1",
    wkt=geogtran("Example_2020_To_WGS_1984_1", GEOGCS_EXAMPLE, "9100", "OSDU"),
)
BOUND_REFERENCE = envelope(
    "EBC",
    "OSDU",
    "4100001",
    "Example 2020 * EXAMPLE [4100,9100]",
    lateBoundCRS=GEOGRAPHIC_REFERENCE,
    singleCT=HELMERT_REFERENCE,
)
# What a bound record of the same code binding OSDU:9101 publishes.
OTHER_REFERENCE = BOUND_REFERENCE | {"name": "Example 2020 * other"}


def second_transformation() -> dict[str, Any]:
    """OSDU:9101, from Example 2020 with another shift, under its id."""
    return with_id(
        helmert(
            Code="9101",
            Name="Example 2020 to WGS 84 (2)",
            OGCWellKnownText2=CUSTOM_TRANSFORMATION_WKT.replace(
                'ID["OSDU",9100]', 'ID["OSDU",9101]'
            ).replace('"X-axis translation",1.5', '"X-axis translation",9.5'),
        ),
        f"{CT_ENTITY}:OSDU::9101",
    )


PROJECTED_REFERENCE = envelope(
    "LBC", "EPSG", "23031", "ED_1950_UTM_Zone_31N", wkt=PROJCS_23031
)
TRANSFORMATION_REFERENCE = envelope(
    "ST",
    "EPSG",
    "1612",
    "ED_1950_To_WGS_1984_23",
    wkt=geogtran("ED_1950_To_WGS_1984_23", GEOGCS_ED50, "1612"),
)


def referenced(
    entry: dict[str, Any], reference: dict[str, Any] | Any
) -> dict[str, Any]:
    """The record, publishing a persistableReference."""
    stated = payload(reference) if isinstance(reference, dict) else reference
    entry["data"]["PersistableReference"] = stated
    return entry


def referenced_catalogue() -> tuple[dict[str, Any], ...]:
    """The identified catalogue, every record publishing its reference."""
    geographic_entry, helmert_entry, bound_entry, projected, transformation = (
        identified_catalogue()
    )
    return (
        referenced(geographic_entry, GEOGRAPHIC_REFERENCE),
        referenced(helmert_entry, HELMERT_REFERENCE),
        referenced(bound_entry, BOUND_REFERENCE),
        referenced(projected, PROJECTED_REFERENCE),
        referenced(transformation, TRANSFORMATION_REFERENCE),
    )


def register_report(*imported: tuple[str, str]) -> str:
    """The report of a register build that wrote these objects, as it is stored.

    A register build fills in no id sections, but writes them, empty.
    """
    return BuildReport(
        built_at="2026-12-15T00:00:00+00:00",
        proj_version="9.9.0",
        epsg_version="v13.102",
        proj_data_version="1.25",
        database_layout_version="1.7",
        source="https://georepository.example.test",
        source_version="1.0",
        authorities=[AUTHORITY],
        include_deprecated=True,
        base_proj_db="proj.db",
        output_db="proj.db",
        imported=[
            {"table": table, "auth_name": AUTHORITY, "code": code}
            for table, code in imported
        ],
    ).to_json()


def record_build(connection: sqlite3.Connection, report: str) -> None:
    """Add a build's report to a database's history, as a build does."""
    connection.execute(
        "INSERT INTO geodetic_engine_build_history (report) VALUES (?)", (report,)
    )


def geodetic_crs_row(database: Path, code: str) -> dict[str, Any]:
    """The geodetic CRS a database holds under an OSDU code, by column."""
    with closing(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        return dict(
            connection.execute(
                "SELECT * FROM geodetic_crs WHERE auth_name = ? AND code = ?",
                (AUTHORITY, code),
            ).fetchone()
        )


def overwrite_as_register(
    base_proj_db: Path, database: Path, crs: dict[str, Any]
) -> dict[str, Any]:
    """Write a geodetic CRS over an earlier one, as a register build does.

    Appending with ``overwrite_rows``, validated and recorded as such a build
    is, which records no ids, pairs or references.

    Returns:
        The build's overrides.
    """
    config = register_config(
        base_proj_db,
        database,
        authorities=frozenset({AUTHORITY}),
        append=True,
        overwrite_rows=True,
    )
    with ProjDbWriter(config) as writer:
        writer.insert("geodetic_crs", [crs])
        overrides = writer.overrides()
        writer.commit(validate=lambda built: validate(built, authorities=[AUTHORITY]))
    with closing(sqlite3.connect(database)) as connection, connection:
        record_build(connection, register_report(("geodetic_crs", crs["code"])))
    return overrides


def references(database: Path) -> dict[str, tuple[Any, ...]]:
    """Each recorded reference by id: kind, stated authority, version, payload."""
    return {
        identifier: tuple(rest)
        for identifier, *rest in rows(
            database,
            "SELECT identifier, kind, stated_auth_name, stated_code, version, "
            "persistable_reference FROM geodetic_engine_osdu_persistable_reference",
        )
    }


class TestPersistableReferences:
    """Every record's persistableReference, recorded verbatim against its id."""

    def test_every_identified_record_has_its_reference_recorded_verbatim(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(*referenced_catalogue())
        assert references(output_db) == {
            GEOGRAPHIC_ID: (
                "LBC",
                "OSDU",
                "4100",
                "PE_10_9_1",
                payload(GEOGRAPHIC_REFERENCE),
            ),
            HELMERT_ID: ("ST", "OSDU", "9100", "PE_10_9_1", payload(HELMERT_REFERENCE)),
            BOUND_ID: ("EBC", "OSDU", "4100001", "PE_10_9_1", payload(BOUND_REFERENCE)),
            # Neither EPSG object is imported, being in the base proj.db
            # already; both references are recorded all the same.
            EPSG_PROJECTED_ID: (
                "LBC",
                "EPSG",
                "23031",
                "PE_10_9_1",
                payload(PROJECTED_REFERENCE),
            ),
            EPSG_TRANSFORMATION_ID: (
                "ST",
                "EPSG",
                "1612",
                "PE_10_9_1",
                payload(TRANSFORMATION_REFERENCE),
            ),
        }
        stated = report.persistable_references
        assert stated["enabled"] is True
        assert (stated["recorded"], stated["written"], stated["unchanged"]) == (5, 5, 0)
        assert stated["missing"] == stated["invalid"] == stated["warnings"] == []
        counts = report.as_dict()["counts"]
        assert counts["persistable_references_recorded"] == 5
        assert counts["persistable_references_missing"] == 0
        assert counts["persistable_references_invalid"] == 0

    def test_the_view_names_the_object_each_reference_is_for(
        self, run: Build, output_db: Path
    ) -> None:
        run(*referenced_catalogue())
        assert set(
            rows(
                output_db,
                "SELECT table_name, auth_name, CAST(code AS TEXT), kind "
                "FROM geodetic_engine_osdu_persistable_reference_view",
            )
        ) == {
            ("geodetic_crs", AUTHORITY, "4100", "LBC"),
            ("helmert_transformation", AUTHORITY, "9100", "ST"),
            ("geodetic_crs", AUTHORITY, "4100001", "EBC"),
            ("projected_crs", "EPSG", "23031", "LBC"),
            ("helmert_transformation", "EPSG", "1612", "ST"),
        }

    def test_a_legacy_reference_is_recorded_as_published(
        self, run: Build, output_db: Path
    ) -> None:
        """Verbatim, under the kind and authority code it states the legacy way."""
        projected = legacy_payload(
            "LBCRS", "23031", "ED_1950_UTM_Zone_31N", WKT=PROJCS_23031
        )
        transformation = legacy_payload(
            "STRF",
            "1612",
            "ED_1950_To_WGS_1984_23",
            WKT=TRANSFORMATION_REFERENCE["wkt"],
        )
        report = run(
            referenced(epsg_projected(), projected),
            referenced(epsg_transformation(), transformation),
        )
        assert references(output_db) == {
            EPSG_PROJECTED_ID: ("LBC", "EPSG", "23031", "PE_10_3_1", projected),
            EPSG_TRANSFORMATION_ID: (
                "ST",
                "EPSG",
                "1612",
                "PE_10_3_1",
                transformation,
            ),
        }
        stated = report.persistable_references
        assert stated["missing"] == stated["invalid"] == stated["warnings"] == []
        found = persistable_reference_from_catalog(
            EPSG_PROJECTED_ID, database=output_db
        )
        assert found is not None
        assert (found.kind, found.payload) == (Kind.LATE_BOUND_CRS, projected)
        assert found.parse().to_crs().to_epsg() == 23031
        assert json.loads(found.pretty())["WKT"] == PROJCS_23031

    def test_a_record_stating_none_is_listed_and_the_build_passes(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(
            epsg_projected(),
            referenced(epsg_transformation(), "  "),
        )
        assert references(output_db) == {}
        assert report.status == "passed"
        assert {
            item["identifier"]: item["reason"]
            for item in report.persistable_references["missing"]
        } == {
            EPSG_PROJECTED_ID: "the record states no PersistableReference",
            EPSG_TRANSFORMATION_ID: "the record's PersistableReference is empty",
        }
        assert report.as_dict()["counts"]["persistable_references_missing"] == 2
        # The ids are recorded all the same: a missing reference costs nothing else.
        assert len(identifiers(output_db)) == 2

    @pytest.mark.parametrize(
        ("stated", "reason"),
        [
            ("not json", "cannot be read"),
            ('{"type":"XYZ","wkt":"GEOGCS[]"}', "cannot be read"),
            (42, "JSON int"),
            (
                payload(envelope("LBC", "EPSG", "23031", "x", wkt='PROJCS["x",')),
                "WKT is malformed",
            ),
            (payload(envelope("EBC", "EPSG", "23031", "x")), "malformed"),
            (
                payload(
                    envelope(
                        "EBC",
                        "EPSG",
                        "23031",
                        "x",
                        lateBoundCRS=payload(
                            envelope("LBC", "EPSG", "23031", "x", wkt='PROJCS["x",')
                        ),
                        singleCT=TRANSFORMATION_REFERENCE,
                    )
                ),
                "WKT is malformed",
            ),
            (payload(TRANSFORMATION_REFERENCE), "states a single transformation"),
            (legacy_payload("NOPE", "23031", "x", WKT=PROJCS_23031), "cannot be read"),
            (
                legacy_payload(
                    "EBCRS",
                    "23031",
                    "x",
                    LB_CRS=legacy_payload("LBCRS", "23031", "x", WKT='PROJCS["x",'),
                    TRF=legacy_payload(
                        "STRF", "1612", "x", WKT=TRANSFORMATION_REFERENCE["wkt"]
                    ),
                ),
                "WKT is malformed",
            ),
        ],
        ids=[
            "not-json",
            "unknown-kind",
            "not-a-string",
            "bad-wkt",
            "no-ct",
            "bad-wkt-in-a-string-encoded-member",
            "wrong-entity",
            "unknown-legacy-type",
            "bad-wkt-in-a-legacy-member",
        ],
    )
    def test_a_reference_that_cannot_be_used_is_not_recorded(
        self, run: Build, output_db: Path, stated: Any, reason: str
    ) -> None:
        report = run(referenced(epsg_projected(), stated))
        assert references(output_db) == {}
        assert report.status == "passed"
        (invalid,) = report.persistable_references["invalid"]
        assert invalid["identifier"] == EPSG_PROJECTED_ID
        assert reason in invalid["reason"]
        assert report.as_dict()["counts"]["persistable_references_invalid"] == 1

    def test_disagreements_are_recorded_with_a_warning(
        self, run: Build, output_db: Path
    ) -> None:
        """The string is the catalogue's word; its authCode is only provenance."""
        report = run(
            referenced(
                epsg_transformation(),
                TRANSFORMATION_REFERENCE
                | {"authCode": {"auth": "OSDU", "code": "1612"}},
            ),
            referenced(
                epsg_projected(),
                {
                    key: value
                    for key, value in PROJECTED_REFERENCE.items()
                    if key != "authCode"
                },
            ),
        )
        assert set(references(output_db)) == {EPSG_PROJECTED_ID, EPSG_TRANSFORMATION_ID}
        warnings = {
            item["identifier"]: item["warning"]
            for item in report.persistable_references["warnings"]
        }
        assert (
            "states authCode OSDU:1612, but the record is EPSG:1612"
            in (warnings[EPSG_TRANSFORMATION_ID])
        )
        assert "states no authCode" in warnings[EPSG_PROJECTED_ID]

    def test_an_early_bound_reference_on_an_unbound_crs_is_kept_with_a_warning(
        self, run: Build, output_db: Path
    ) -> None:
        early = envelope(
            "EBC",
            "EPSG",
            "23031",
            "ED50 * [23031,1612]",
            lateBoundCRS=PROJECTED_REFERENCE,
            singleCT=TRANSFORMATION_REFERENCE,
        )
        report = run(referenced(epsg_projected(), early))
        assert references(output_db)[EPSG_PROJECTED_ID][0] == "EBC"
        (warning,) = report.persistable_references["warnings"]
        assert "early bound CRS" in warning["warning"]

    def test_records_whose_id_names_nothing_are_counted_not_recorded(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(referenced(epsg_projected(Code="99999999"), PROJECTED_REFERENCE))
        assert references(output_db) == {}
        assert report.persistable_references["unlinked"] == 1

    def test_one_id_publishing_two_references_records_neither(
        self, run: Build, output_db: Path
    ) -> None:
        changed = PROJECTED_REFERENCE | {"name": "ED50 / UTM 31N (other)"}
        report = run(
            referenced(epsg_projected(), PROJECTED_REFERENCE),
            referenced(epsg_projected(), changed),
        )
        assert references(output_db) == {}
        (invalid,) = report.persistable_references["invalid"]
        assert "2 different persistableReferences" in invalid["reason"]

    def test_references_can_be_left_out(self, run: Build, output_db: Path) -> None:
        report = run(*referenced_catalogue(), osdu_persistable_references=False)
        assert report.persistable_references == {"enabled": False}
        assert len(identifiers(output_db)) == 5
        assert not rows(
            output_db,
            "SELECT 1 FROM sqlite_master WHERE name = "
            "'geodetic_engine_osdu_persistable_reference'",
        )

    def test_inactive_records_left_out_have_no_reference(
        self, run: Build, output_db: Path
    ) -> None:
        report = run(
            referenced(epsg_projected(InactiveIndicator=True), PROJECTED_REFERENCE),
            include_deprecated=False,
        )
        assert references(output_db) == {}
        assert report.persistable_references["unlinked"] == 0

    def test_appending_the_same_catalogue_again_changes_nothing(
        self, run: Build, output_db: Path
    ) -> None:
        run(*referenced_catalogue())
        again = run(*referenced_catalogue(), append=True)
        stated = again.persistable_references
        assert (stated["recorded"], stated["written"], stated["unchanged"]) == (5, 0, 5)
        assert len(references(output_db)) == 5

    def test_an_append_that_would_change_a_reference_is_refused(
        self, run: Build, output_db: Path
    ) -> None:
        run(referenced(epsg_projected(), PROJECTED_REFERENCE))
        newer = PROJECTED_REFERENCE | {"ver": "PE_10_10_0"}
        with pytest.raises(ProjDbBuildError, match="different persistableReference"):
            run(referenced(epsg_projected(), newer), append=True)
        assert references(output_db)[EPSG_PROJECTED_ID][3] == "PE_10_9_1"

    def test_overwriting_replaces_a_changed_reference(
        self, run: Build, output_db: Path
    ) -> None:
        run(referenced(epsg_projected(), PROJECTED_REFERENCE))
        newer = PROJECTED_REFERENCE | {"ver": "PE_10_10_0"}
        report = run(
            referenced(epsg_projected(), newer), append=True, overwrite_rows=True
        )
        assert references(output_db)[EPSG_PROJECTED_ID][4] == payload(newer)
        assert report.persistable_references["written"] == 1

    def test_moving_an_id_moves_its_reference(
        self, run: Build, output_db: Path
    ) -> None:
        run(referenced(epsg_projected(), PROJECTED_REFERENCE))
        run(epsg_projected(Code="23032"), append=True, overwrite_rows=True)
        # The id now names EPSG:23032, whose record states no reference, so the
        # reference stated for EPSG:23031 is not handed out for it.
        assert references(output_db) == {}

    def test_validation_checks_each_reference(
        self, run: Build, output_db: Path
    ) -> None:
        run(*referenced_catalogue())
        checked = validate(output_db, authorities=[AUTHORITY])
        assert checked["persistable_references_checked"] == 5
        with closing(sqlite3.connect(output_db)) as connection, connection:
            connection.execute(
                "UPDATE geodetic_engine_osdu_persistable_reference "
                "SET persistable_reference = replace(persistable_reference, "
                "'PE_10_9_1', 'PE_10_10_0') WHERE kind = 'ST'"
            )
        with pytest.raises(ProjDbBuildError, match="digest"):
            validate(output_db, authorities=[AUTHORITY])

    def test_validation_refuses_a_reference_for_another_kind_of_object(
        self, run: Build, output_db: Path
    ) -> None:
        run(referenced(epsg_projected(), PROJECTED_REFERENCE))
        with closing(sqlite3.connect(output_db)) as connection, connection:
            connection.execute(
                "UPDATE geodetic_engine_osdu_persistable_reference SET kind = 'ST'"
            )
        with pytest.raises(ProjDbBuildError, match="different kind"):
            validate(output_db, authorities=[AUTHORITY])

    def test_inspect_counts_the_references_by_kind(
        self, run: Build, output_db: Path
    ) -> None:
        run(*referenced_catalogue())
        assert inspect_database(output_db)["persistable_references_by_kind"] == {
            "EBC": 1,
            "LBC": 2,
            "ST": 2,
        }

    def test_the_summary_warns_of_what_was_not_recorded(
        self, run: Build, caplog: pytest.LogCaptureFixture
    ) -> None:
        report = run(referenced(epsg_projected(), "not json"), epsg_transformation())
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="geodetic_engine.projdb.report"):
            log_summary(report)
        warnings = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]
        assert any("1 record(s) state no persistableReference" in m for m in warnings)
        assert any("NOT recorded" in m for m in warnings)
        assert any(EPSG_PROJECTED_ID in m for m in warnings)

    def test_references_are_looked_up_through_the_api(
        self, run: Build, output_db: Path
    ) -> None:
        """The point of recording them: the exact string for any object named."""
        from geodetic_engine.geodesy import CoordinateReferenceSystem, transform
        from geodetic_engine.persistablereference import (
            Kind,
            missing_reference_reason,
            persistable_reference_from_catalog,
        )

        stating_none = with_id(
            crs_record(
                CodeSpace="EPSG",
                Code="23032",
                Name="ED50 / UTM zone 32N",
                CoordinateReferenceSystemType=PROJECTED_CRS,
                Kind="projected",
            ),
            f"{CRS_ENTITY}:Projected:EPSG::23032",
        )
        run(*referenced_catalogue(), stating_none)
        found = persistable_reference_from_catalog(
            f"opendes:{BOUND_ID}:", database=output_db
        )
        assert found is not None
        assert found.kind is Kind.EARLY_BOUND_CRS
        assert found.payload == payload(BOUND_REFERENCE)
        assert found.authority_code == f"{AUTHORITY}:4100001"
        assert (
            persistable_reference_from_catalog("EPSG:1612", database=output_db)
            is not None
        )
        assert (
            persistable_reference_from_catalog("EPSG:23032", database=output_db) is None
        )
        assert "states no persistableReference" in missing_reference_reason(
            "EPSG:23032", database=output_db
        )
        with proj_reading(output_db):
            bound_crs = CoordinateReferenceSystem.from_user_input(f"opendes:{BOUND_ID}")
            stored = bound_crs.persistable_reference_from_catalog()
            assert stored is not None and stored.identifier == BOUND_ID
            result = transform(
                "EPSG:23031",
                "EPSG:4326",
                [(500000.0, 6600000.0)],
                operation=f"opendes:{EPSG_TRANSFORMATION_ID}",
            )
            stored = result.operation.persistable_reference_from_catalog()
            assert stored is not None and stored.identifier == EPSG_TRANSFORMATION_ID

    @pytest.mark.parametrize("newer", [None, "not json"], ids=["none", "unusable"])
    def test_an_append_without_a_usable_reference_keeps_the_earlier_one(
        self, run: Build, output_db: Path, newer: str | None
    ) -> None:
        """Kept, as a changed reference would be, and reported as kept."""
        from geodetic_engine.persistablereference import (
            missing_reference_reason,
            persistable_reference_from_catalog,
        )

        run(referenced(epsg_projected(), PROJECTED_REFERENCE))
        record = (
            epsg_projected() if newer is None else referenced(epsg_projected(), newer)
        )
        report = run(record, append=True)
        stated = report.persistable_references
        assert stated["missing"] == stated["invalid"] == []
        assert stated["kept"] == 1
        (warning,) = stated["warnings"]
        assert "an earlier build recorded is kept" in warning["warning"]
        assert references(output_db)[EPSG_PROJECTED_ID][4] == payload(
            PROJECTED_REFERENCE
        )
        found = persistable_reference_from_catalog("EPSG:23031", database=output_db)
        assert found is not None
        assert "is recorded" in missing_reference_reason(
            "EPSG:23031", database=output_db
        )

    @pytest.mark.parametrize("newer", [None, "not json"], ids=["none", "unusable"])
    def test_overwriting_removes_a_reference_the_catalogue_no_longer_states(
        self, run: Build, output_db: Path, newer: str | None
    ) -> None:
        from geodetic_engine.persistablereference import (
            persistable_reference_from_catalog,
        )

        run(referenced(epsg_projected(), PROJECTED_REFERENCE))
        record = (
            epsg_projected() if newer is None else referenced(epsg_projected(), newer)
        )
        report = run(record, append=True, overwrite_rows=True)
        stated = report.persistable_references
        assert stated["removed"] == 1
        (entry,) = stated["missing"] + stated["invalid"]
        assert "an earlier build recorded for it was removed" in entry["reason"]
        assert references(output_db) == {}
        assert (
            persistable_reference_from_catalog("EPSG:23031", database=output_db) is None
        )

    def test_a_reference_recorded_later_is_not_reported_missing(
        self, run: Build, output_db: Path
    ) -> None:
        """The history still lists the first build's gap; the row wins."""
        from geodetic_engine.persistablereference import missing_reference_reason

        run(epsg_projected())
        run(referenced(epsg_projected(), PROJECTED_REFERENCE), append=True)
        assert missing_reference_reason("EPSG:23031", database=output_db) == (
            "a persistable reference is recorded for EPSG:23031"
        )
