"""The listing container, its exports, and the shared filter rules."""

from __future__ import annotations

import inspect
import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jsonschema
import pyproj
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pyproj.aoi import AreaOfInterest
from pyproj.database import get_database_metadata, query_crs_info

from geodetic_engine import catalog, database
from geodetic_engine.catalog import (
    CatalogError,
    InvalidFilterError,
    NotFoundError,
    NotUniqueError,
    _crs,
    _filters,
)
from geodetic_engine.geodesy import transform

ALL_KINDS = {
    "crs": lambda: catalog.crs(authority="EPSG", name="ETRS89", deprecated=None),
    "operations": lambda: catalog.operations(source_crs="EPSG:4230", deprecated=None),
    "datums": lambda: catalog.datums(authority="EPSG", limit=40, deprecated=None),
    "ellipsoids": lambda: catalog.ellipsoids(limit=40),
    "prime_meridians": lambda: catalog.prime_meridians(),
    "units": lambda: catalog.units(deprecated=None),
    "methods": lambda: catalog.methods(limit=40),
    "coordinate_systems": lambda: catalog.coordinate_systems(),
    "grids": lambda: catalog.grids(limit=40),
}


def test_nothing_is_read_until_the_listing_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    real = _crs.entries

    def counted(databases: Any) -> Any:
        calls.append(databases)
        return real(databases)

    monkeypatch.setattr(_crs, "entries", counted)
    listing = catalog.crs(authority="EPSG", kind="projected")
    assert calls == []
    assert "unread" in repr(listing)
    assert len(listing) > 1000
    read = len(calls)
    list(listing)
    listing.to_list()
    assert len(calls) == read > 0


def test_limit_and_offset_page_through_the_filtered_entries() -> None:
    whole = catalog.crs(authority="EPSG", kind="vertical")
    pages = [
        entry
        for offset in range(0, len(whole), 100)
        for entry in catalog.crs(
            authority="EPSG", kind="vertical", limit=100, offset=offset
        )
    ]
    assert pages == whole.to_list()
    assert len(catalog.crs(limit=0)) == 0


@pytest.mark.parametrize(("limit", "offset"), [(-1, 0), (1, -1), (1.5, 0), (True, 0)])
def test_malformed_paging_is_refused(limit: object, offset: object) -> None:
    with pytest.raises(InvalidFilterError):
        catalog.crs(limit=limit, offset=offset)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kind", "paging"),
    [
        ("crs", {"offset": 2**63 - 1, "limit": 1}),
        ("operations", {"offset": 2**63}),
        ("datums", {"offset": 1, "limit": sys.maxsize}),
    ],
)
def test_paging_past_what_can_be_sliced_is_refused_at_the_call(
    kind: str, paging: dict[str, int]
) -> None:
    with pytest.raises(InvalidFilterError, match=str(sys.maxsize)):
        getattr(catalog, kind)(**paging)


def test_an_offset_past_the_entries_gives_an_empty_listing() -> None:
    assert not catalog.crs(offset=sys.maxsize)
    assert catalog.operations(offset=sys.maxsize - 1, limit=1).to_list() == []


def test_one_and_first() -> None:
    assert catalog.crs(code="EPSG:4326").one().name == "WGS 84"
    assert catalog.crs(code="EPSG:999999999").first() is None
    with pytest.raises(NotFoundError):
        catalog.crs(code="EPSG:999999999").one()
    with pytest.raises(NotUniqueError, match=r"\d+ crs entries match"):
        catalog.crs(authority="EPSG", name="ETRS89 / UTM").one()


def test_a_listing_is_a_sequence() -> None:
    listing = catalog.crs(authority="EPSG", kind="geocentric")
    assert listing[0] == listing.first()
    assert listing[:2] == tuple(listing)[:2]
    assert listing[-1] in listing
    assert bool(listing)
    assert not catalog.crs(code="EPSG:999999999")


@pytest.mark.parametrize("kind", sorted(ALL_KINDS))
def test_dataframe_columns_are_the_same_whatever_the_rows(kind: str) -> None:
    listing = ALL_KINDS[kind]()
    frame = listing.to_dataframe()
    assert len(frame) == len(listing)
    empty = type(listing)(
        listing.kind,
        {},
        lambda: iter(()),
        columns=listing._columns,
        databases=listing._databases,
    ).to_dataframe()
    assert list(frame.columns) == list(empty.columns)


@pytest.mark.parametrize("kind", sorted(ALL_KINDS))
def test_every_export_validates(kind: str, listing_validator: Any) -> None:
    listing = ALL_KINDS[kind]()
    document = listing.to_json_dict(include_definitions=True)
    assert document["kind"] == kind
    assert document["count"] == len(listing) > 0
    assert document["$schema"] == catalog.LISTING_SCHEMA_URL
    assert "database" not in document
    listing_validator.validate(document)
    json.dumps(document)


def test_the_export_echoes_the_filters_as_json() -> None:
    listing = catalog.crs(
        authority=["epsg"],
        name=__import__("re").compile("UTM"),
        code=(c for c in ["EPSG:25832", 3044]),
        area_of_interest=AreaOfInterest(10, 59, 11, 60),
        limit=5,
    )
    assert listing.filters == {
        "authority": ["EPSG"],
        "name": {"pattern": "UTM"},
        "code": ["EPSG:25832", 3044],
        "area_of_interest": [10.0, 59.0, 11.0, 60.0],
        "contains": False,
        "deprecated": False,
        "limit": 5,
    }
    assert {e.authority_code for e in listing} == {"EPSG:25832", "EPSG:3044"}
    json.dumps(listing.to_json_dict())


def test_the_filters_handed_out_are_copies() -> None:
    listing = catalog.crs(authority="EPSG", code=["EPSG:4326", "EPSG:4258"])
    listing.filters["authority"].append("ESRI")
    exported = listing.to_json_dict()
    exported["filters"]["code"].clear()
    expected = {
        "authority": ["EPSG"],
        "code": ["EPSG:4326", "EPSG:4258"],
        "deprecated": False,
    }
    assert listing.filters == expected
    assert listing.to_json_dict()["filters"] == expected


def test_an_open_range_is_echoed_with_its_open_end() -> None:
    listing = catalog.datums(authority="EPSG", frame_reference_epoch=(2015, None))
    assert listing.filters["frame_reference_epoch"] == [2015, None]
    exported = json.loads(listing.to_json())["filters"]["frame_reference_epoch"]
    assert exported == [2015, None]
    again = catalog.datums(authority="EPSG", frame_reference_epoch=tuple(exported))
    assert again.to_list() == listing.to_list()


@pytest.mark.parametrize(
    "listing_of",
    [
        catalog.crs,
        catalog.operations,
        catalog.datums,
        catalog.ellipsoids,
        catalog.prime_meridians,
        catalog.units,
    ],
    ids=lambda function: function.__name__,
)
def test_asking_for_deprecated_objects_as_well_is_echoed(listing_of: Any) -> None:
    current = listing_of(authority="EPSG")
    deprecated = listing_of(authority="EPSG", deprecated=True)
    both = listing_of(authority="EPSG", deprecated=None)
    assert [
        listing.filters["deprecated"] for listing in (current, deprecated, both)
    ] == [
        False,
        True,
        None,
    ]
    assert len(both) == len(current) + len(deprecated)
    # The echoed filters ask for the same listing again.
    assert listing_of(**both.filters).to_list() == both.to_list()


def test_deprecated_objects_as_well_is_null_in_the_export(
    listing_validator: Any,
) -> None:
    document = json.loads(
        catalog.ellipsoids(authority="EPSG", deprecated=None).to_json()
    )
    assert document["filters"] == {"authority": ["EPSG"], "deprecated": None}
    listing_validator.validate(document)
    assert {item["deprecated"] for item in document["items"]} == {False, True}


def test_the_listing_names_the_database_that_answered_outside_its_export(
    listing_validator: Any,
) -> None:
    listing = catalog.crs(code="EPSG:4326")
    info = listing.database
    assert info == database.info()
    assert info.epsg_version == get_database_metadata("EPSG.VERSION")
    assert info.proj_version == pyproj.proj_version_str
    result = transform("EPSG:4230", "EPSG:4326", (2.5, 63.5), operation="EPSG:1612")
    assert info.fingerprints == result.database_fingerprints
    document = listing.to_json_dict()
    assert "database" not in document
    # The schema refuses the block it once required.
    with pytest.raises(jsonschema.ValidationError, match="database"):
        listing_validator.validate({**document, "database": info.to_json_dict()})


def test_authorities_carry_their_versions() -> None:
    found = {authority.name: authority for authority in catalog.authorities()}
    assert found["EPSG"].version == get_database_metadata("EPSG.VERSION")
    assert str(found["EPSG"]).startswith("EPSG v")


@pytest.fixture
def switched_database(tmp_path: Path) -> Iterator[None]:
    previous = pyproj.datadir.get_data_dir()
    yield
    pyproj.datadir.set_data_dir(previous)


def test_a_listing_refuses_a_database_switched_under_it(
    switched_database: None, tmp_path: Path
) -> None:
    listing = catalog.crs(authority="EPSG")
    previous = pyproj.datadir.get_data_dir()
    pyproj.datadir.set_data_dir(f"{previous}{os.pathsep}{tmp_path}")
    with pytest.raises(CatalogError, match="database changed"):
        len(listing)
    with pytest.raises(CatalogError, match="database changed"):
        _ = listing.database


def test_a_listing_already_read_refuses_to_be_exported_after_a_switch(
    switched_database: None, tmp_path: Path
) -> None:
    listing = catalog.crs(code="EPSG:4326")
    entries = listing.to_list()
    answered = listing.database
    previous = pyproj.datadir.get_data_dir()
    pyproj.datadir.set_data_dir(f"{previous}{os.pathsep}{tmp_path}")
    # The export would pass for an answer of, and resolve definitions against,
    # another database.
    with pytest.raises(CatalogError, match="database changed"):
        listing.to_json_dict()
    with pytest.raises(CatalogError, match="database changed"):
        listing.to_json(include_definitions=True)
    with pytest.raises(CatalogError, match="database changed"):
        _ = listing.database
    assert listing.to_list() == entries
    assert len(listing.to_dataframe()) == 1
    pyproj.datadir.set_data_dir(previous)
    assert listing.to_json_dict()["count"] == 1
    assert listing.database == answered


_LONGITUDES = st.floats(-180, 180, allow_nan=False)
_LATITUDES = st.floats(-90, 90, allow_nan=False)


@settings(max_examples=25)
@given(
    west=_LONGITUDES,
    east=_LONGITUDES,
    south=_LATITUDES,
    north=_LATITUDES,
    whole=st.booleans(),
)
def test_the_area_predicate_every_listing_uses_is_projs(
    west: float, east: float, south: float, north: float, whole: bool
) -> None:
    south, north = min(south, north), max(south, north)
    bounds = (west, south, east, north)
    expected = {
        (info.auth_name, info.code)
        for info in query_crs_info(
            auth_name="EPSG",
            area_of_interest=AreaOfInterest(*bounds),
            contains=whole,
            allow_deprecated=True,
        )
    }
    found = {
        (entry.auth_name, entry.code)
        for entry in _crs.entries(_crs._registry.identity())
        if entry.auth_name == "EPSG"
        and _filters.located(entry.areas_of_use, bounds, whole)
    }
    assert found == expected
    # A listing first leaves out the entries nowhere near, then tests the rest.
    listed = catalog.crs(
        authority="EPSG", area_of_interest=bounds, contains=whole, deprecated=None
    )
    assert {(entry.auth_name, entry.code) for entry in listed} == expected


_AREA = (10.0, 59.0, 11.0, 60.0)


@pytest.mark.parametrize(
    ("kind", "filters"),
    [
        ("crs", {}),
        ("crs", {"authority": ["EPSG", "ESRI"], "kind": ["projected", "vertical"]}),
        ("crs", {"deprecated": True, "bound": False, "limit": 50, "offset": 7}),
        ("crs", {"code": ["EPSG:25832", 4326, "ESRI:102100"], "deprecated": None}),
        ("crs", {"name": "etrs89-tm32"}),
        ("crs", {"authority": "EPSG", "name": re.compile(r"UTM zone 3[12]N$")}),
        ("crs", {"kind": "projected", "name": "utm", "area_of_interest": _AREA}),
        ("operations", {"kind": "transformation", "grid_based": True}),
        ("operations", {"superseded": True, "deprecated": None}),
        ("operations", {"code": 1612, "deprecated": None}),
        ("operations", {"name": "ED50 to WGS 84", "grids_available": True}),
        ("datums", {"kind": "geodetic", "ensemble": True, "dynamic": False}),
        ("datums", {"name": "etrs89", "area_of_interest": _AREA}),
        ("grids", {}),
        ("grids", {"kind": "vertical", "area_of_interest": _AREA}),
    ],
)
def test_a_listing_is_what_its_own_test_admits_of_every_entry(
    kind: str, filters: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A listing reads off what it can for a whole database at once, and puts
    # only the entries left to its own test. Here every entry is put to it.
    found = getattr(catalog, kind)(**filters).to_list()
    assert found
    monkeypatch.setattr(
        _filters,
        "passing",
        lambda entries, databases, admits, filters, **_: filter(
            admits, entries(databases)
        ),
    )
    assert getattr(catalog, kind)(**filters).to_list() == found


_EVERY_FILTER: dict[str, dict[str, Any]] = {
    "crs": {
        "authority": "EPSG",
        "name": "x",
        "code": 4326,
        "kind": "projected",
        "datum": "EPSG:6258",
        "base_crs": "EPSG:4258",
        "hub_crs": "EPSG:4326",
        "unit": "metre",
        "horizontal_unit": "metre",
        "vertical_unit": "metre",
        "coordinate_system_kind": "Cartesian",
        "projection_method": "x",
        "area_of_interest": _AREA,
        "contains": True,
        "area_name": "x",
        "bound": False,
        "based_on_wgs84": True,
        "deprecated": None,
        "limit": 1,
        "offset": 1,
    },
    "operations": {
        "authority": "EPSG",
        "name": "x",
        "code": 1612,
        "kind": "transformation",
        "vertical": False,
        "source_crs": "EPSG:4230",
        "target_crs": "EPSG:4326",
        "either_direction": True,
        "method": "EPSG:9606",
        "max_accuracy": 1.0,
        "grid_based": False,
        "grids_available": True,
        "superseded": False,
        "area_of_interest": _AREA,
        "contains": True,
        "area_name": "x",
        "deprecated": None,
        "limit": 1,
        "offset": 1,
    },
    "datums": {
        "authority": "EPSG",
        "name": "x",
        "code": 6258,
        "kind": "geodetic",
        "ensemble": True,
        "dynamic": False,
        "ellipsoid": "EPSG:7019",
        "prime_meridian": "EPSG:8901",
        "frame_reference_epoch": 2010.0,
        "member_of": "EPSG:6258",
        "area_of_interest": _AREA,
        "contains": True,
        "area_name": "x",
        "deprecated": None,
        "limit": 1,
        "offset": 1,
    },
    "grids": {
        "authority": "EPSG",
        "name": "x",
        "kind": "vertical",
        "installed": True,
        "check_remote": True,
        "remote_available": True,
        "format": "GTiff",
        "direct_download": True,
        "open_license": True,
        "used": True,
        "operation": "EPSG:15851",
        "area_of_interest": _AREA,
        "contains": True,
        "area_name": "x",
        "limit": 1,
        "offset": 1,
    },
}


@pytest.mark.parametrize("kind", sorted(_EVERY_FILTER))
def test_every_filter_given_is_echoed(kind: str) -> None:
    # A listing skips its own test when the filters it echoes are all ones it
    # has decided for the whole database, so a filter it did not echo would
    # be ignored. A new filter needs a value above.
    make = getattr(catalog, kind)
    given = _EVERY_FILTER[kind]
    assert set(given) == set(inspect.signature(make).parameters)
    assert set(make(**given).filters) == set(given)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("x", "number or"),
        ((1, 2, 3), "number or"),
        ((2, 1), "wrong way round"),
        ((None, "a"), "no number"),
        (float("nan"), "not a number"),
    ],
)
def test_malformed_ranges_are_refused(value: object, message: str) -> None:
    with pytest.raises(InvalidFilterError, match=message):
        catalog.units(conversion_factor=value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [1, "yes"])
def test_flags_must_be_booleans(value: object) -> None:
    with pytest.raises(InvalidFilterError, match="deprecated"):
        catalog.units(deprecated=value)  # type: ignore[arg-type]


def test_an_empty_text_filter_is_refused() -> None:
    with pytest.raises(InvalidFilterError, match="name"):
        catalog.crs(name="  ")
