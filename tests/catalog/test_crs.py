"""Listing CRSs: agreement with pyproj, and every filter."""

from __future__ import annotations

import math
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pyproj
import pytest
from pyproj.aoi import AreaOfInterest
from pyproj.crs import BoundCRS, CoordinateOperation
from pyproj.database import query_crs_info

from geodetic_engine import catalog
from geodetic_engine.catalog import (
    CrsKind,
    InvalidFilterError,
    ObjectRef,
    UnknownAuthorityError,
)
from geodetic_engine.geodesy import CoordinateReferenceSystem
from tests.support import installed_proj_db, reading_proj_data


def _codes(listing: catalog.Listing[Any]) -> set[str]:
    return {entry.authority_code for entry in listing}


def test_lists_every_crs_pyproj_lists_once() -> None:
    expected = {
        f"{info.auth_name}:{info.code}"
        for info in query_crs_info(allow_deprecated=True)
    }
    listed = catalog.crs(deprecated=None)
    assert _codes(listed) == expected
    assert len(listed) == len(expected)


def test_leaves_deprecated_out_as_pyproj_does() -> None:
    expected = {
        f"{info.auth_name}:{info.code}" for info in query_crs_info(auth_name="EPSG")
    }
    assert _codes(catalog.crs(authority="EPSG")) == expected


def test_lists_only_deprecated_on_request_with_replacements() -> None:
    deprecated = catalog.crs(authority="EPSG", deprecated=True)
    assert deprecated
    assert all(entry.deprecated for entry in deprecated)
    replaced = catalog.crs(code="EPSG:2156", deprecated=True).one()
    assert "EPSG:2195" in replaced.replaced_by


def test_is_ordered_by_authority_then_numeric_code() -> None:
    codes = [int(e.code) for e in catalog.crs(authority="EPSG", limit=500)]
    assert codes == sorted(codes)


@pytest.mark.parametrize(
    ("code", "kind", "projjson_type"),
    [
        ("EPSG:4326", CrsKind.GEOGRAPHIC_2D, "GeographicCRS"),
        ("EPSG:4979", CrsKind.GEOGRAPHIC_3D, "GeographicCRS"),
        ("EPSG:4978", CrsKind.GEOCENTRIC, "GeodeticCRS"),
        ("EPSG:25832", CrsKind.PROJECTED, "ProjectedCRS"),
        ("EPSG:5941", CrsKind.VERTICAL, "VerticalCRS"),
        ("EPSG:9518", CrsKind.COMPOUND, "CompoundCRS"),
        ("EPSG:5800", CrsKind.ENGINEERING, "EngineeringCRS"),
    ],
)
def test_reports_the_kind_and_the_projjson_type(
    code: str, kind: CrsKind, projjson_type: str
) -> None:
    entry = catalog.crs(code=code).one()
    assert entry.kind is kind
    assert entry.projjson_type == projjson_type
    assert entry.to_json_dict()["type"] == projjson_type


def test_finds_engineering_crss_pyproj_reports_as_plain_crs() -> None:
    # pyproj's own engineering filter finds none.
    assert not query_crs_info(pj_types=pyproj.enums.PJType.ENGINEERING_CRS)
    found = catalog.crs(authority="EPSG", kind="engineering")
    assert "EPSG:5800" in _codes(found)
    assert {entry.kind for entry in found} == {CrsKind.ENGINEERING}


def test_kind_accepts_several_and_any_case() -> None:
    found = catalog.crs(authority="EPSG", kind=["Geographic_2D", CrsKind.VERTICAL])
    assert {e.kind for e in found} == {CrsKind.GEOGRAPHIC_2D, CrsKind.VERTICAL}


def test_an_unknown_kind_names_the_choices() -> None:
    with pytest.raises(InvalidFilterError, match="'projected'"):
        catalog.crs(kind="map")


@pytest.mark.parametrize("datum", ["EPSG:6258", "ETRS89", 6258])
def test_datum_by_code_name_or_alias(datum: object) -> None:
    found = catalog.crs(authority="EPSG", kind="projected", datum=datum)
    assert "EPSG:25832" in _codes(found)
    assert "EPSG:32632" not in _codes(found)
    # EPSG also records "ETRS89" as an alias of ETRS89-IRE [ETRF2000].
    named = {"EPSG:6258", "EPSG:6173"}
    assert all(any(d.authority_code in named for d in e.datums) for e in found)


def test_datum_refuses_a_code_that_is_no_datum() -> None:
    with pytest.raises(InvalidFilterError, match="EPSG:4326 is not a datum"):
        catalog.crs(datum="EPSG:4326")


def test_datum_refuses_an_unknown_name() -> None:
    with pytest.raises(InvalidFilterError, match="no datum named"):
        catalog.crs(datum="Not a datum")


@pytest.mark.parametrize("base", ["EPSG:4258", "ETRS89", "EUREF89"])
def test_base_crs_is_the_registered_crs_not_just_the_datum(base: str) -> None:
    candidates = ("EPSG:4258", "EPSG:25832", "EPSG:32632")
    assert _codes(catalog.crs(code=candidates, base_crs=base)) == {"EPSG:25832"}
    assert not catalog.crs(code="EPSG:25832", base_crs="EPSG:4937")


def test_base_alternatives_combine_with_other_filters_before_paging() -> None:
    found = catalog.crs(
        authority="EPSG",
        code=(4326, 25832, 32632),
        base_crs=iter(("EPSG:4258", "EPSG:4326")),
        name="UTM",
        limit=1,
        offset=1,
    )
    assert found.one().authority_code == "EPSG:32632"
    assert found.filters["base_crs"] == ["EPSG:4258", "EPSG:4326"]
    with pytest.raises(InvalidFilterError, match="base CRS"):
        catalog.crs(base_crs="EPSG:999999999")


def test_derived_projected_crs_matches_only_its_immediate_base(tmp_path: Path) -> None:
    database = tmp_path / "proj.db"
    shutil.copyfile(installed_proj_db(), database)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            """
            INSERT INTO derived_projected_crs (
                auth_name, code, name, coordinate_system_auth_name,
                coordinate_system_code, base_crs_auth_name, base_crs_code,
                conversion_auth_name, conversion_code, deprecated
            )
            SELECT 'TEST', 'derived', 'Example derived projected CRS',
                coordinate_system_auth_name, coordinate_system_code,
                auth_name, code, conversion_auth_name, conversion_code, 0
            FROM projected_crs WHERE auth_name = 'EPSG' AND code = 32632
            """
        )

    def check() -> None:
        assert catalog.crs(code="TEST:derived", base_crs="EPSG:32632").one().kind == (
            CrsKind.DERIVED_PROJECTED
        )
        assert not catalog.crs(code="TEST:derived", base_crs="EPSG:4326")
        assert not catalog.crs(code="TEST:derived", based_on_wgs84=True)

    reading_proj_data(tmp_path, check)


def test_a_compound_crs_reports_both_datums_and_every_axis_unit() -> None:
    entry = catalog.crs(code="EPSG:9518").one()
    assert [d.authority_code for d in entry.datums] == ["EPSG:6326", "EPSG:1027"]
    assert entry.coordinate_system is None
    assert [u.name for u in entry.axis_units][-1] == "metre"
    assert len(entry.axis_units) == 3


def test_datums_agree_with_pyproj() -> None:
    sample = catalog.crs(
        authority="EPSG", kind=["geographic_2d", "projected", "vertical"]
    )[::97]
    for entry in sample:
        datum = pyproj.CRS.from_authority(entry.auth_name, entry.code).datum
        if not entry.datums or datum is None:
            continue
        assert entry.datums[0].name == datum.name, entry


def test_coordinate_system_and_units_agree_with_pyproj() -> None:
    for code in ("EPSG:25832", "EPSG:2263", "EPSG:4979", "EPSG:5941"):
        entry = catalog.crs(code=code).one()
        crs = pyproj.CRS.from_user_input(code)
        assert entry.coordinate_system is not None
        assert entry.coordinate_system.code == str(
            crs.coordinate_system.to_json_dict()["id"]["code"]
        )
        assert [u.code for u in entry.axis_units] == [
            a.unit_code for a in crs.axis_info
        ]


def test_unit_filter_finds_crss_in_us_survey_feet() -> None:
    found = catalog.crs(authority="EPSG", unit="US survey foot")
    assert "EPSG:2263" in _codes(found)
    assert all(
        any(u.authority_code == "EPSG:9003" for u in entry.axis_units)
        for entry in found
    )


def test_the_name_degree_finds_both_degree_units_but_codes_stay_exact() -> None:
    geographic = ("EPSG:4326", "EPSG:4979")
    for role in ("unit", "horizontal_unit"):
        assert _codes(catalog.crs(code=geographic, **{role: "Degree"})) == set(
            geographic
        )
    assert not catalog.crs(code=geographic, unit="EPSG:9102")
    assert _codes(catalog.crs(unit="degree")) == _codes(
        catalog.crs(unit=("EPSG:9102", "EPSG:9122"))
    )
    assert catalog.crs(unit="degree (supplier to define representation)").to_list() == (
        catalog.crs(unit="EPSG:9122").to_list()
    )


def test_axes_match_by_role_before_paging() -> None:
    codes = ("EPSG:4326", "EPSG:4979", "EPSG:5715", "EPSG:9518")
    assert _codes(catalog.crs(code=codes, horizontal_unit="EPSG:9122")) == {
        "EPSG:4326",
        "EPSG:4979",
        "EPSG:9518",
    }
    assert _codes(catalog.crs(code=codes, vertical_unit="metre")) == {
        "EPSG:4979",
        "EPSG:5715",
        "EPSG:9518",
    }
    page = catalog.crs(
        code=codes,
        horizontal_unit="EPSG:9122",
        vertical_unit="metre",
        offset=1,
        limit=1,
    )
    assert page.one().authority_code == "EPSG:9518"


def test_horizontal_units_include_polar_axes_but_not_geocentric_axes() -> None:
    codes = ("EPSG:3031", "EPSG:4978", "EPSG:5715")
    assert _codes(catalog.crs(code=codes, horizontal_unit="metre")) == {"EPSG:3031"}
    assert _codes(catalog.crs(code=codes, vertical_unit="metre")) == {"EPSG:5715"}
    assert _codes(catalog.crs(code=codes, unit="metre")) == set(codes)


def test_osdu_unit_filters_match_registered_unit_identities() -> None:
    survey_foot = "osdu:reference-data--UnitOfMeasure:ftUS:"
    expected = _codes(catalog.crs(unit="EPSG:9003"))
    assert "EPSG:2263" in expected
    assert "EPSG:2223" not in expected
    assert _codes(catalog.crs(unit=survey_foot)) == expected
    assert _codes(catalog.crs(horizontal_unit=survey_foot, code=(2263, 2223))) == {
        "EPSG:2263"
    }
    assert catalog.crs(
        code="EPSG:4979",
        horizontal_unit="reference-data--UnitOfMeasure:dega",
        vertical_unit="another:reference-data--UnitOfMeasure:m:17",
    )
    grad = _codes(catalog.crs(unit="EPSG:9105"))
    assert "EPSG:4807" in grad
    assert _codes(catalog.crs(unit="osdu:reference-data--UnitOfMeasure:gon:")) == grad


@pytest.mark.parametrize("role", ["unit", "horizontal_unit", "vertical_unit"])
def test_unknown_osdu_unit_ids_are_refused(role: str) -> None:
    with pytest.raises(InvalidFilterError, match="not-a-unit"):
        catalog.crs(**{role: "osdu:reference-data--UnitOfMeasure:not-a-unit:"})


def test_based_on_wgs84_uses_registered_identity() -> None:
    wgs84 = {"EPSG:32632", "EPSG:4326"}
    other = {"EPSG:25832", "EPSG:4979", "IGNF:UTM32W84", "OGC:CRS84"}
    codes = wgs84 | other
    assert _codes(catalog.crs(code=codes, based_on_wgs84=True)) == wgs84
    assert _codes(catalog.crs(code=codes, based_on_wgs84=False)) == other


@pytest.fixture
def bound_database(tmp_path: Path) -> Path:
    """A copy of the installed proj.db with bound CRSs on different hubs."""
    database = tmp_path / "proj.db"
    shutil.copyfile(installed_proj_db(), database)

    def bound_wkt(source: int, hub: int, operation: int) -> str:
        return BoundCRS(
            pyproj.CRS.from_epsg(source),
            pyproj.CRS.from_epsg(hub),
            CoordinateOperation.from_epsg(operation),
        ).to_wkt()

    projected = {
        "bound-grid": ("Bound WGS 84 grid", bound_wkt(32632, 6990, 9189)),
        "ed50-wgs84": ("ED50 grid bound to WGS 84", bound_wkt(23032, 4326, 1612)),
        "ed50-etrs89": ("ED50 grid bound to ETRS89", bound_wkt(23032, 4258, 1626)),
    }
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executemany(
            "INSERT INTO projected_crs (auth_name, code, name, text_definition, "
            "deprecated) VALUES ('TEST', ?, ?, ?, 0)",
            [(code, *row) for code, row in projected.items()],
        )
        connection.execute(
            "INSERT INTO geodetic_crs (auth_name, code, name, text_definition, "
            "type, deprecated) VALUES ('TEST', 'bound-geog', 'Bound WGS 84', "
            "?, 'geographic 2D', 0)",
            (bound_wkt(4326, 6990, 9189),),
        )
    return tmp_path


def test_based_on_wgs84_can_match_a_bound_source_with_a_different_hub(
    bound_database: Path,
) -> None:
    def check() -> None:
        found = catalog.crs(authority="TEST", based_on_wgs84=True)
        assert _codes(found) == {"TEST:bound-geog", "TEST:bound-grid"}
        assert all(entry.bound for entry in found)

    reading_proj_data(bound_database, check)


def test_bound_and_wgs84_together_need_a_wgs84_base_or_hub(
    bound_database: Path,
) -> None:
    def check() -> None:
        assert len(catalog.crs(authority="TEST", bound=True)) == 4
        either = catalog.crs(
            authority="TEST", kind="projected", bound=True, based_on_wgs84=True
        )
        assert _codes(either) == {"TEST:bound-grid", "TEST:ed50-wgs84"}
        assert _codes(catalog.crs(authority="TEST", hub_crs="EPSG:4326")) == {
            "TEST:ed50-wgs84"
        }
        assert _codes(catalog.crs(authority="TEST", hub_crs="ETRS89")) == {
            "TEST:ed50-etrs89"
        }
        assert _codes(catalog.crs(authority="TEST", hub_crs=(6990, "EPSG:4258"))) == {
            "TEST:bound-geog",
            "TEST:bound-grid",
            "TEST:ed50-etrs89",
        }

    reading_proj_data(bound_database, check)


def test_hub_crs_matches_no_unbound_crs_and_refuses_unknown_references() -> None:
    assert not catalog.crs(code=("EPSG:4326", "EPSG:32632"), hub_crs="EPSG:4326")
    for unknown in ("EPSG:999999999", "EPSG:6326"):
        with pytest.raises(InvalidFilterError, match="hub CRS"):
            catalog.crs(hub_crs=unknown)


@pytest.mark.parametrize("kind", ["projected", "geographic_2d"])
def test_every_bound_or_wgs84_result_is_unbound_wgs84_or_bound_to_it(
    kind: str,
) -> None:
    found = catalog.crs(kind=kind, bound=True, based_on_wgs84=True).to_list()
    unbound = [entry for entry in found if not entry.bound]
    assert unbound == catalog.crs(kind=kind, bound=False, based_on_wgs84=True).to_list()
    wgs84 = {"authority": "EPSG", "code": 4326}
    assert all(
        entry.to_json_dict()["target_crs"].get("id") == wgs84
        for entry in found
        if entry.bound
    )


def test_coordinate_system_kind_filter() -> None:
    found = catalog.crs(authority="EPSG", coordinate_system_kind="ellipsoidal")
    assert {e.kind for e in found} <= {CrsKind.GEOGRAPHIC_2D, CrsKind.GEOGRAPHIC_3D}


def test_projection_method_filter() -> None:
    found = catalog.crs(
        authority="EPSG", projection_method=re.compile("^Transverse Mercator$")
    )
    assert "EPSG:25832" in _codes(found)
    assert {e.projection_method for e in found} == {"Transverse Mercator"}


def test_name_matches_aliases_and_patterns() -> None:
    assert "EPSG:3044" in _codes(catalog.crs(authority="EPSG", name="ETRS89-TM32"))
    found = catalog.crs(authority="EPSG", name=re.compile(r"UTM zone 3[12]N$"))
    assert {"EPSG:25831", "EPSG:25832", "EPSG:32631"} <= _codes(found)


@pytest.mark.parametrize(
    "bounds",
    [
        (10.0, 59.0, 11.0, 60.0),
        (-10.0, 50.0, 30.0, 72.0),
        (170.0, -50.0, -170.0, -30.0),
        (-180.0, -90.0, 180.0, 90.0),
    ],
)
@pytest.mark.parametrize("contains", [False, True])
def test_area_of_interest_is_pyprojs(
    bounds: tuple[float, float, float, float], contains: bool
) -> None:
    expected = {
        f"{info.auth_name}:{info.code}"
        for info in query_crs_info(
            auth_name="EPSG",
            area_of_interest=AreaOfInterest(*bounds),
            contains=contains,
        )
    }
    found = catalog.crs(authority="EPSG", area_of_interest=bounds, contains=contains)
    assert _codes(found) == expected


def test_a_point_one_float_step_outside_an_area_is_found_as_proj_finds_it() -> None:
    # PROJ widens a point by one float step before it tests an area across the
    # antimeridian, so the point reaches an area it lies just north of.
    area = next(
        area
        for entry in catalog.crs(authority="EPSG")
        for area in entry.areas_of_use
        if area.west > area.east and area.north < 90
    )
    north = math.nextafter(area.north, math.inf)
    point = (180.0, north, 180.0, north)
    expected = {
        f"{info.auth_name}:{info.code}"
        for info in query_crs_info(
            auth_name="EPSG", area_of_interest=AreaOfInterest(*point)
        )
    }
    found = catalog.crs(authority="EPSG", area_of_interest=point)
    assert _codes(found) == expected
    assert any(area in entry.areas_of_use for entry in found)


def test_area_name_filter() -> None:
    found = catalog.crs(authority="EPSG", area_name="Norway", kind="projected")
    assert "EPSG:25832" in _codes(found)
    assert all(any("Norway" in a.name for a in e.areas_of_use) for e in found)


def test_bound_is_false_in_a_stock_database() -> None:
    entry = catalog.crs(code="EPSG:4230").one()
    assert entry.bound is False
    assert entry.projjson_type == "GeographicCRS"


@pytest.mark.parametrize(
    "code",
    [
        "EPSG:25832",
        ["EPSG:25832"],
        ObjectRef("EPSG", "25832", "ETRS89 / UTM zone 32N"),
        (c for c in ["epsg:25832"]),
    ],
)
def test_code_forms(code: object) -> None:
    assert _codes(catalog.crs(code=code)) == {"EPSG:25832"}  # type: ignore[arg-type]


def test_a_bare_code_matches_any_authority() -> None:
    found = catalog.crs(code=4326)
    assert "EPSG:4326" in _codes(found)
    assert {e.code for e in found} == {"4326"}


def test_an_entry_is_a_code() -> None:
    entry = catalog.crs(code="EPSG:25832").one()
    assert catalog.crs(code=entry).one() == entry


def test_code_outside_the_authority_filter_is_refused() -> None:
    with pytest.raises(InvalidFilterError, match="outside authority"):
        catalog.crs(authority="ESRI", code="EPSG:4326")


def test_an_unknown_authority_lists_the_known_ones() -> None:
    with pytest.raises(UnknownAuthorityError, match="EPSG"):
        catalog.crs(authority="EPSGG")


def test_authority_is_matched_without_case() -> None:
    assert catalog.crs(authority="epsg", code="4326").one().auth_name == "EPSG"


@pytest.mark.parametrize(
    "bounds",
    [(0, 0, 1), (0, 10, 1, 5), (0, 0, 200, 1), (0, -95, 1, 1), ("a", 0, 1, 1)],
)
def test_a_malformed_area_of_interest_is_refused(bounds: object) -> None:
    with pytest.raises(InvalidFilterError, match="area_of_interest"):
        catalog.crs(area_of_interest=bounds)  # type: ignore[arg-type]


def test_resolve_builds_the_crs_geodesy_would() -> None:
    entry = catalog.crs(code="EPSG:25832").one()
    resolved = entry.resolve()
    assert isinstance(resolved, CoordinateReferenceSystem)
    assert resolved.authority_code == "EPSG:25832"


def test_resolve_uses_from_authority_without_touching_user_input_cache() -> None:
    from geodetic_engine.geodesy.crs import _cached, _cached_authority

    entry = catalog.crs(authority="ESRI", limit=1).one()
    _cached.cache_clear()
    _cached_authority.cache_clear()

    resolved = entry.resolve()

    assert _cached.cache_info().misses == 0
    assert _cached_authority.cache_info().misses == 1
    assert entry.resolve() is resolved
    assert entry.to_json_dict() == resolved.crs.to_json_dict()


def test_to_json_dict_is_pyprojs_projjson(projjson_validator: Any) -> None:
    entry = catalog.crs(code="EPSG:25832").one()
    definition = entry.to_json_dict()
    assert definition == pyproj.CRS.from_epsg(25832).to_json_dict()
    projjson_validator.validate(definition)


def test_to_json_dict_does_not_evict_conversion_crs_caches() -> None:
    from geodetic_engine.geodesy.crs import _cached, _cached_authority

    _cached.cache_clear()
    _cached_authority.cache_clear()
    CoordinateReferenceSystem.from_user_input("EPSG:25832")
    CoordinateReferenceSystem.from_authority("EPSG", "25832")
    before_user_input = _cached.cache_info()
    before_authority = _cached_authority.cache_info()

    document = catalog.crs(authority="EPSG", limit=300).to_json_dict(
        include_definitions=True
    )
    assert document["count"] == 300
    for auth in ("ESRI", "IGNF"):
        entry = catalog.crs(authority=auth, limit=1).one()
        assert entry.to_json_dict()["type"] == entry.projjson_type

    assert _cached.cache_info() == before_user_input
    assert _cached_authority.cache_info() == before_authority

    CoordinateReferenceSystem.from_user_input("EPSG:25832")
    CoordinateReferenceSystem.from_authority("EPSG", "25832")
    assert _cached.cache_info().hits == before_user_input.hits + 1
    assert _cached.cache_info().misses == before_user_input.misses
    assert _cached_authority.cache_info().hits == before_authority.hits + 1
    assert _cached_authority.cache_info().misses == before_authority.misses


def test_bound_crs_export_and_resolve_use_known_code(tmp_path: Path) -> None:
    from geodetic_engine.geodesy.crs import _cached, _cached_authority

    database = tmp_path / "proj.db"
    shutil.copyfile(installed_proj_db(), database)

    def bound_wkt(source: int, hub: int, operation: int) -> str:
        return BoundCRS(
            pyproj.CRS.from_epsg(source),
            pyproj.CRS.from_epsg(hub),
            CoordinateOperation.from_epsg(operation),
        ).to_wkt()

    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executemany(
            "INSERT INTO projected_crs (auth_name, code, name, text_definition, "
            "deprecated) VALUES ('TEST', ?, ?, ?, 0)",
            [
                ("shared-1612", "Shared ED50 bound", bound_wkt(23032, 4326, 1612)),
                ("shared-1626", "Shared ED50 bound", bound_wkt(23032, 4258, 1626)),
                ("unique-bound", "Unique ED50 name", bound_wkt(23032, 4326, 1612)),
            ],
        )
        connection.execute(
            """
            INSERT INTO projected_crs (
                auth_name, code, name, coordinate_system_auth_name,
                coordinate_system_code, geodetic_crs_auth_name, geodetic_crs_code,
                conversion_auth_name, conversion_code, deprecated
            )
            SELECT 'TEST', 'unbound-same-name', 'Unique ED50 name',
                coordinate_system_auth_name, coordinate_system_code,
                geodetic_crs_auth_name, geodetic_crs_code,
                conversion_auth_name, conversion_code, 0
            FROM projected_crs WHERE auth_name = 'EPSG' AND code = 23032
            """
        )

    def check() -> None:
        _cached.cache_clear()
        _cached_authority.cache_clear()
        before_user_input = _cached.cache_info()
        before_authority = _cached_authority.cache_info()

        document = catalog.crs(authority="TEST").to_json_dict(include_definitions=True)
        assert _cached.cache_info() == before_user_input
        assert _cached_authority.cache_info() == before_authority

        by_code = {item["id"]["code"]: item["definition"] for item in document["items"]}
        assert by_code["shared-1612"]["type"] == "BoundCRS"
        assert by_code["shared-1612"]["transformation"]["id"]["code"] == 1612
        assert by_code["shared-1626"]["type"] == "BoundCRS"
        assert by_code["shared-1626"]["transformation"]["id"]["code"] == 1626
        assert by_code["unbound-same-name"]["type"] == "ProjectedCRS"

        for code in ("shared-1612", "shared-1626", "unique-bound"):
            entry = catalog.crs(code=f"TEST:{code}").one()
            resolved = entry.resolve()
            assert resolved.crs.is_bound
            assert resolved.stated_authority_code == f"TEST:{code}"
            assert resolved.crs.to_json_dict() == by_code[code]

        unbound = catalog.crs(code="TEST:unbound-same-name").one().resolve()
        assert not unbound.crs.is_bound
        assert unbound.stated_authority_code == "TEST:unbound-same-name"
        assert unbound.crs.to_json_dict() == by_code["unbound-same-name"]

        # from_user_input agrees with from_authority on a code written as such.
        for written in (
            "TEST:unbound-same-name",
            "urn:ogc:def:crs:TEST::unbound-same-name",
        ):
            by_input = CoordinateReferenceSystem.from_user_input(written)
            assert not by_input.crs.is_bound
            assert by_input.stated_authority_code == "TEST:unbound-same-name"
        for code in ("shared-1612", "shared-1626"):
            by_input = CoordinateReferenceSystem.from_user_input(f"TEST:{code}")
            assert by_input.stated_authority_code == f"TEST:{code}"
            assert by_input.crs.to_json_dict() == by_code[code]

    reading_proj_data(tmp_path, check)


def test_to_json_dict_falls_back_when_bound_wkt_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import dataclasses
    import logging

    from geodetic_engine.catalog import _crs as crs_catalog

    entry = catalog.crs(code="EPSG:25832").one()
    expected = pyproj.CRS.from_epsg(25832).to_json_dict()
    marked_bound = dataclasses.replace(entry, bound=True)

    monkeypatch.setattr(
        crs_catalog, "bound_definition", lambda _auth, _code: "BOUNDCRS[unreadable"
    )
    with caplog.at_level(logging.WARNING, logger="geodetic_engine.catalog._crs"):
        assert marked_bound.to_json_dict() == expected
    assert "could not be read back" in caplog.text

    unbound_wkt = pyproj.CRS.from_epsg(4326).to_wkt()
    monkeypatch.setattr(
        crs_catalog, "bound_definition", lambda _auth, _code: unbound_wkt
    )
    assert marked_bound.to_json_dict() == expected
