"""Where a document's positions are, and where they are to go."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from pyproj import CRS
from pyproj.crs import BoundCRS, CoordinateOperation

from geodetic_engine.geodesy import CoordinateReferenceSystem, UnresolvableCRSError
from geodetic_engine.geodesy._crs_tools import same_crs
from geodetic_engine.geojson import (
    GeoJsonCrsError,
    InvalidGeoJsonError,
    UnsupportedGeoJsonError,
)
from geodetic_engine.geojson._model import Document, Flavour, read_document
from geodetic_engine.geojson._scope import (
    METRE,
    Source,
    is_wgs84_lonlat,
    read_source,
    read_target,
)
from geodetic_engine.persistablereference import (
    CrsReference,
    parse_persistable_reference,
    to_persistable_reference,
)
from geodetic_engine.units import Unit, UnitError
from tests.persistablereference.utils.legacy_vectors import reference as legacy_crs
from tests.persistablereference.utils.legacy_vectors import units as legacy_units

ED50_UTM31 = to_persistable_reference(CRS.from_epsg(23031))
WGS84 = to_persistable_reference(CRS.from_epsg(4326))
# SWEREF99 TM declares northing first; its ESRI WKT, easting first.
SWEREF99_TM = to_persistable_reference(CRS.from_epsg(3006))
# The service's own payload for metres, CRSConverter.METER.
SERVICE_METRE = (
    '{"scaleOffset":{"scale":1.0,"offset":0.0},"symbol":"m",'
    '"baseMeasurement":{"ancestry":"Length","type":"UM"},"type":"USO"}'
)
FEET_ID = "osdu:reference-data--UnitOfMeasure:ft:"
MISSING_ID = "osdu:reference-data--CoordinateReferenceSystem:Projected:EPSG::99999:"
ED50_UTM31_ID = "osdu:reference-data--CoordinateReferenceSystem:Projected:EPSG::23031:"


def _crs(value: Any) -> CoordinateReferenceSystem:
    return CoordinateReferenceSystem.from_user_input(value)


def _wgs84_axes(*axes: tuple[str, str, str]) -> str:
    """A WGS 84 geographic CRS declaring ``(name, direction, unit)`` axes."""
    units = {
        "degree": 'ANGLEUNIT["degree",0.0174532925199433]',
        "metre": 'LENGTHUNIT["metre",1]',
        "foot": 'LENGTHUNIT["foot",0.3048]',
    }
    declared = ",".join(
        f'AXIS["{name}",{direction},{units[unit]}]' for name, direction, unit in axes
    )
    return (
        'GEOGCRS["WGS 84, custom axes",DATUM["World Geodetic System 1984",'
        'ELLIPSOID["WGS 84",6378137,298.257223563]],'
        f"CS[ellipsoidal,{len(axes)}],{declared}]"
    )


LONGITUDE_WEST = _wgs84_axes(("Lat", "north", "degree"), ("Lon", "west", "degree"))
LATITUDE_SOUTH = _wgs84_axes(("Lon", "east", "degree"), ("Lat", "south", "degree"))


def _declared_easting_first(code: int) -> CRS:
    """An EPSG CRS declared northing first, declared easting first instead."""
    definition = CRS.from_epsg(code).to_json_dict()
    axes = definition["coordinate_system"]["axis"]
    definition["coordinate_system"]["axis"] = axes[::-1]
    definition.pop("id")
    return CRS.from_json_dict(definition)


def _bound(code: int, operation: int) -> BoundCRS:
    return BoundCRS(
        CRS.from_epsg(code),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", operation),
    )


def _unit(
    symbol: str, scale: float, offset: float = 0.0, ancestry: str = "Length"
) -> str:
    return json.dumps(
        {
            "scaleOffset": {"scale": scale, "offset": offset},
            "symbol": symbol,
            "baseMeasurement": {"ancestry": ancestry, "type": "UM"},
            "type": "USO",
        }
    )


def _document(
    *positions: list[float], anycrs: bool = False, **members: Any
) -> Document:
    prefix = "AnyCrs" if anycrs else ""
    features = [
        {
            "type": f"{prefix}Feature",
            "properties": {},
            "geometry": {"type": f"{prefix}Point", "coordinates": position},
        }
        for position in positions
    ]
    return read_document(
        {"type": f"{prefix}FeatureCollection", "features": features, **members}
    )


def test_plain_geojson_is_crs84_and_its_heights_crs84h() -> None:
    source = read_source(_document([3.0, 60.0], [3.0, 60.0, 10.0]))
    assert source.crs is None
    assert source.crs_for(2) == _crs("OGC:CRS84")
    assert source.crs_for(3) == _crs("OGC:CRS84h")
    assert source.z_unit == METRE
    assert source.stated_by == "RFC 7946"


def test_source_crs_is_a_prior_arrangement_for_plain_geojson() -> None:
    source = read_source(_document([500000.0, 6600000.0]), "EPSG:25832")
    assert source.crs_for(2) == source.crs_for(3) == _crs("EPSG:25832")
    assert source.stated_by == "source_crs"


@pytest.mark.parametrize("given", ["OGC:CRS84", "EPSG:4326", "OGC:CRS84h", "EPSG:4979"])
def test_source_crs_repeating_rfc_7946_changes_nothing(given: str) -> None:
    """Heights stay CRS84h heights when source_crs only confirms CRS84."""
    source = read_source(_document([3.0, 60.0], [3.0, 60.0, 10.0]), given)
    assert source.crs is None
    assert source.crs_for(2) == _crs("OGC:CRS84")
    assert source.crs_for(3) == _crs("OGC:CRS84h")
    assert source.stated_by == "source_crs"


@pytest.mark.parametrize(
    "name",
    ["urn:ogc:def:crs:OGC:1.3:CRS84", "http://www.opengis.net/def/crs/OGC/1.3/CRS84"],
)
def test_a_legacy_crs_member_naming_crs84_is_read(name: str) -> None:
    member = {"type": "name", "properties": {"name": name}}
    document = _document([3.0, 60.0], [3.0, 60.0, 10.0], crs=member)
    # Declared latitude first, EPSG:4326 still holds CRS84's values: longitude first.
    for given in (None, "OGC:CRS84", "EPSG:4326", "OGC:CRS84h"):
        source = read_source(document, given)
        assert source.crs is None
        assert source.crs_for(2) == _crs("OGC:CRS84")
        assert source.crs_for(3) == _crs("OGC:CRS84h")
        assert source.stated_by == "$.crs"
    with pytest.raises(GeoJsonCrsError, match="names CRS84") as raised:
        read_source(document, "EPSG:25832")
    assert raised.value.path == "$.crs"
    with pytest.raises(GeoJsonCrsError, match="names CRS84"):
        read_source(document, LONGITUDE_WEST)


def test_a_legacy_crs_member_naming_another_crs_is_read_xy() -> None:
    member = {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::25832"}}
    source = read_source(_document([500000.0, 6600000.0], crs=member))
    assert source.crs == _crs("EPSG:25832")
    assert source.axis_order == "xy"
    assert source.z_unit is None
    assert source.stated_by == "$.crs"
    with pytest.raises(GeoJsonCrsError, match="names EPSG:25832"):
        read_source(_document([500000.0, 6600000.0], crs=member), "EPSG:25833")


def test_a_legacy_crs_member_linking_to_a_crs_is_refused() -> None:
    member = {"type": "link", "properties": {"href": "http://example.com/crs"}}
    with pytest.raises(UnsupportedGeoJsonError, match="GeoJSON 2008") as raised:
        read_source(_document([500000.0, 6600000.0], crs=member))
    assert raised.value.path == "$.crs"


def test_plain_geojson_cannot_state_an_anycrs_crs() -> None:
    with pytest.raises(InvalidGeoJsonError, match="AnyCrs types") as raised:
        read_source(_document([3.0, 60.0], persistableReferenceCrs=ED50_UTM31))
    assert raised.value.path == "$.persistableReferenceCrs"
    nulls = _document([3.0, 60.0], persistableReferenceCrs=None, VerticalUnitID="")
    assert read_source(nulls).crs is None


def test_anycrs_geojson_states_its_crs() -> None:
    document = _document(
        [500000.0, 6600000.0], anycrs=True, persistableReferenceCrs=ED50_UTM31
    )
    source = read_source(document)
    assert source.crs == _crs("EPSG:23031")
    assert source.crs_for(3) is source.crs
    assert source.stated_by == "$.persistableReferenceCrs"
    assert source.z_unit is None


def test_anycrs_geojson_may_state_its_crs_and_unit_in_the_legacy_format() -> None:
    """As OSDU data from before the current persistableReference format does."""
    crs = legacy_crs("LB_DGN95_UTM48N")
    (foot,) = (unit for unit in legacy_units() if unit.name == "UNIT_FT")
    document = _document(
        [500000.0, 383543.9653706045, 10.0],
        anycrs=True,
        persistableReferenceCrs=crs.legacy,
        persistableReferenceUnitZ=foot.legacy,
    )
    source = read_source(document)
    assert source.crs == _crs(crs.current) == _crs("EPSG:23868")
    assert source.stated_by == "$.persistableReferenceCrs"
    assert source.z_unit == Unit("ft", "length", 0.3048)


def test_a_record_id_that_does_not_resolve_gives_way_to_the_payload() -> None:
    """As with a proj.db that records no OSDU ids."""
    document = _document(
        [500000.0, 6600000.0],
        anycrs=True,
        CoordinateReferenceSystemID=MISSING_ID,
        persistableReferenceCrs=ED50_UTM31,
    )
    source = read_source(document)
    assert source.crs == _crs("EPSG:23031")
    assert source.stated_by == "$.persistableReferenceCrs"


@pytest.mark.parametrize("vertical", [False, True], ids=["horizontal", "vertical"])
def test_a_record_id_that_cannot_be_read_gives_way_to_the_payload(
    vertical: bool,
) -> None:
    """A bare data.ID is no record id or code, but the payload beside it is read."""
    members: dict[str, Any] = {
        "CoordinateReferenceSystemID": "Projected:EPSG::23031",
        "persistableReferenceCrs": ED50_UTM31,
    }
    if vertical:
        members["VerticalCoordinateReferenceSystemID"] = "Vertical:EPSG::5714"
        members["persistableReferenceVerticalCrs"] = to_persistable_reference(
            CRS.from_epsg(5714)
        )
    source = read_source(_document([500000.0, 6600000.0, 1.0], anycrs=True, **members))
    assert source.crs == _crs("EPSG:23031")
    assert source.stated_by == "$.persistableReferenceCrs"
    if vertical:
        assert source.vertical is not None
        assert same_crs(source.vertical, _crs("EPSG:5714"))


def test_a_record_id_alone_must_resolve() -> None:
    document = _document(
        [500000.0, 6600000.0], anycrs=True, CoordinateReferenceSystemID=MISSING_ID
    )
    with pytest.raises(UnresolvableCRSError) as raised:
        read_source(document)
    assert str(raised.value).startswith("$.CoordinateReferenceSystemID: ")


def test_when_neither_member_resolves_both_are_named() -> None:
    document = _document(
        [500000.0, 6600000.0],
        anycrs=True,
        CoordinateReferenceSystemID=MISSING_ID,
        persistableReferenceCrs='{"type": "LBC", "wkt": "nonsense"}',
    )
    with pytest.raises(UnresolvableCRSError) as raised:
        read_source(document)
    assert str(raised.value).startswith("$.CoordinateReferenceSystemID: ")
    assert "; $.persistableReferenceCrs: " in str(raised.value)


@pytest.mark.parametrize("record", [MISSING_ID, "Projected:EPSG::23031"])
def test_a_malformed_payload_beside_a_record_id_is_named_by_its_path(
    record: str,
) -> None:
    """As when the payload stands alone."""
    document = _document(
        [500000.0, 6600000.0],
        anycrs=True,
        CoordinateReferenceSystemID=record,
        persistableReferenceCrs="+proj=longlat",
    )
    with pytest.raises(InvalidGeoJsonError) as raised:
        read_source(document)
    assert raised.value.path == "$.persistableReferenceCrs"


def test_the_record_id_takes_precedence_over_the_payload() -> None:
    """Even over a payload stating another CRS, as in the OSDU service."""
    document = _document(
        [500000.0, 6600000.0],
        anycrs=True,
        CoordinateReferenceSystemID=ED50_UTM31_ID,
        persistableReferenceCrs=to_persistable_reference(CRS.from_epsg(32631)),
    )
    source = _resolving_osdu_ids(document)
    assert source.crs == _crs("EPSG:23031")
    assert source.stated_by == "$.CoordinateReferenceSystemID"


def _resolving_osdu_ids(document: Document) -> Source:
    """read_source, skipping the test where the proj.db records no OSDU ids."""
    try:
        _crs(ED50_UTM31_ID)
    except UnresolvableCRSError:
        pytest.skip("the proj.db in use records no OSDU ids")
    return read_source(document)


@pytest.mark.parametrize(
    ("stated", "given"),
    [
        (ED50_UTM31, "EPSG:23031"),
        (WGS84, "EPSG:4326"),
        (WGS84, "OGC:CRS84"),
        (SWEREF99_TM, "EPSG:3006"),
    ],
)
def test_source_crs_may_repeat_the_stated_crs(stated: str, given: str) -> None:
    document = _document([3.0, 60.0], anycrs=True, persistableReferenceCrs=stated)
    assert read_source(document, given).stated_by == "$.persistableReferenceCrs"


def test_source_crs_cannot_contradict_the_stated_crs() -> None:
    document = _document(
        [500000.0, 6600000.0], anycrs=True, persistableReferenceCrs=ED50_UTM31
    )
    with pytest.raises(GeoJsonCrsError, match="EPSG:32631") as raised:
        read_source(document, "EPSG:32631")
    assert raised.value.path == "$.persistableReferenceCrs"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("OGC:CRS84", "EPSG:4326"),
        ("OGC:CRS84h", "EPSG:4979"),
        (WGS84, "OGC:CRS84"),
        ("EPSG:2193", _declared_easting_first(2193)),
        ("EPSG:3006", SWEREF99_TM),
        ("EPSG:23031", ED50_UTM31),
        (_bound(2193, 1565), to_persistable_reference(_bound(2193, 1565))),
        ("EPSG:25832+5941", "EPSG:25832+5941"),
        ("EPSG:32661", "EPSG:32661"),
    ],
)
def test_a_crs_repeats_another_whatever_axis_order_it_declares(
    first: Any, second: Any
) -> None:
    assert same_crs(_crs(first), _crs(second))
    assert same_crs(_crs(second), _crs(first))


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("OGC:CRS84", "EPSG:4979"),
        ("OGC:CRS84", LONGITUDE_WEST),
        ("OGC:CRS84", LATITUDE_SOUTH),
        ("EPSG:23031", "EPSG:32631"),
        ("EPSG:2065", "EPSG:5514"),
        (_bound(23031, 1133), "EPSG:23031"),
        ("EPSG:25832+5941", "EPSG:25832"),
    ],
)
def test_a_crs_does_not_repeat_one_with_other_values(first: Any, second: Any) -> None:
    assert not same_crs(_crs(first), _crs(second))
    assert not same_crs(_crs(second), _crs(first))


def test_anycrs_geojson_without_a_crs_needs_source_crs() -> None:
    document = _document([500000.0, 6600000.0], anycrs=True)
    with pytest.raises(GeoJsonCrsError, match="states neither") as raised:
        read_source(document)
    assert raised.value.path == "$"
    source = read_source(document, "EPSG:23031")
    assert (source.crs, source.stated_by) == (_crs("EPSG:23031"), "source_crs")


def test_the_vertical_unit_id_takes_precedence_over_the_payload() -> None:
    document = _document(
        [500000.0, 6600000.0, 10.0],
        anycrs=True,
        persistableReferenceCrs=ED50_UTM31,
        VerticalUnitID=FEET_ID,
        persistableReferenceUnitZ=SERVICE_METRE,
    )
    assert read_source(document).z_unit == Unit("ft", "length", 0.3048)


def test_a_unit_payload_is_kept() -> None:
    payload = _unit("odd", 2.0)
    document = _document(
        [1.0, 2.0, 3.0], anycrs=True, persistableReferenceCrs=ED50_UTM31,
        persistableReferenceUnitZ=payload,
    )  # fmt: skip
    unit = read_source(document).z_unit
    assert unit is not None
    assert (unit.symbol, unit.scale, unit.payload) == ("odd", 2.0, payload)
    assert unit.to_si(3.0) == 6.0
    assert unit.from_si(6.0) == 3.0
    assert unit.reference() == payload


@pytest.mark.parametrize(
    ("member", "value", "reason"),
    [
        ("persistableReferenceUnitZ", _unit("degC", 1.0, 273.15, "Temperature"), "not a length"),
        ("VerticalUnitID", "osdu:reference-data--UnitOfMeasure:furlong:", "furlong"),
        ("VerticalUnitID", 12, "must be a string"),
        ("persistableReferenceCrs", 23031, "must be a string"),
    ],
)  # fmt: skip
def test_unreadable_members_are_named(member: str, value: Any, reason: str) -> None:
    members = {"persistableReferenceCrs": ED50_UTM31, member: value}
    with pytest.raises(InvalidGeoJsonError, match=reason) as raised:
        read_source(_document([1.0, 2.0, 3.0], anycrs=True, **members))
    assert raised.value.path == f"$.{member}"


@pytest.mark.skipif(
    not sys.get_int_max_str_digits(), reason="Python writes out integers of any length"
)
def test_a_member_too_long_to_read_is_refused() -> None:
    too_long = 10 ** (2 * sys.get_int_max_str_digits())
    with pytest.raises(InvalidGeoJsonError, match="integer of more than") as raised:
        _document([1.0, 2.0], anycrs=True, persistableReferenceCrs=too_long)
    assert raised.value.path == "$.persistableReferenceCrs"


@pytest.mark.skipif(
    not sys.get_int_max_str_digits(), reason="Python writes out integers of any length"
)
def test_a_crs_given_as_an_integer_too_long_to_write_out_is_unresolvable() -> None:
    too_long = 10 ** (2 * sys.get_int_max_str_digits())
    with pytest.raises(UnresolvableCRSError, match="too long"):
        read_source(_document([3.0, 60.0]), too_long)
    with pytest.raises(UnresolvableCRSError, match="too long"):
        read_target(too_long, source=Flavour.GEOJSON)


@pytest.mark.parametrize(
    "member", ["VerticalCoordinateReferenceSystemID", "persistableReferenceVerticalCrs"]
)
def test_a_vertical_crs_makes_heights_compound(member: str) -> None:
    members = {"persistableReferenceCrs": ED50_UTM31, member: "EPSG:5941"}
    source = read_source(_document([1.0, 2.0, 3.0], anycrs=True, **members))
    assert source.vertical == _crs("EPSG:5941")
    assert source.crs_for(2) is source.crs
    compound = source.crs_for(3)
    assert compound.crs.is_compound
    assert compound.dimension == 3


def test_a_vertical_crs_member_must_name_a_vertical_crs() -> None:
    members = {"persistableReferenceCrs": ED50_UTM31, "VerticalCoordinateReferenceSystemID": "EPSG:4326"}  # fmt: skip
    with pytest.raises(InvalidGeoJsonError, match="not a vertical CRS") as raised:
        read_source(_document([1.0, 2.0, 3.0], anycrs=True, **members))
    assert raised.value.path == "$.VerticalCoordinateReferenceSystemID"


def test_anycrs_geojson_cannot_state_a_legacy_crs_member() -> None:
    member = {"type": "name", "properties": {"name": "urn:ogc:def:crs:OGC:1.3:CRS84"}}
    document = _document(
        [1.0, 2.0], anycrs=True, persistableReferenceCrs=ED50_UTM31, crs=member
    )
    with pytest.raises(
        UnsupportedGeoJsonError, match="not in a GeoJSON 2008"
    ) as raised:
        read_source(document)
    assert raised.value.path == "$.crs"


@pytest.mark.parametrize(
    "target", ["EPSG:4326", "OGC:CRS84", "OGC:CRS84h", "EPSG:4979"]
)
def test_auto_keeps_plain_geojson_for_wgs84_longitude_and_latitude(target: str) -> None:
    resolved = read_target(target, source=Flavour.GEOJSON)
    assert resolved.flavour is Flavour.GEOJSON
    assert resolved.z_unit == METRE
    assert resolved.record_id is None


def test_auto_writes_plain_geojson_in_another_crs_as_json_fg() -> None:
    resolved = read_target("EPSG:23031", source=Flavour.GEOJSON)
    assert resolved.flavour is Flavour.JSONFG
    assert resolved.coord_ref_sys(None) == "http://www.opengis.net/def/crs/EPSG/0/23031"
    resolved = read_target("EPSG:23031", source=Flavour.GEOJSON, output="anycrs")
    assert resolved.flavour is Flavour.ANYCRS
    assert resolved.z_unit is None


def test_json_fg_needs_a_crs_with_an_ogc_uri() -> None:
    with pytest.raises(ValueError, match="output='anycrs'"):
        read_target(LONGITUDE_WEST, source=Flavour.GEOJSON, output="jsonfg")
    plus = read_target("EPSG:23031", source=Flavour.ANYCRS, output="jsonfg-plus")
    assert plus.flavour is Flavour.JSONFG
    assert plus.plus
    with pytest.raises(ValueError, match="target_unit_z"):
        read_target("EPSG:23031", source=Flavour.JSONFG, target_unit_z="ft")


def test_auto_keeps_anycrs_geojson_anycrs() -> None:
    assert read_target("EPSG:4326", source=Flavour.ANYCRS).flavour is Flavour.ANYCRS
    assert (
        read_target("EPSG:4326", source=Flavour.ANYCRS, output="geojson").flavour
        is Flavour.GEOJSON
    )


def test_outputs_are_checked() -> None:
    with pytest.raises(ValueError, match="RFC 7946"):
        read_target("EPSG:23031", source=Flavour.ANYCRS, output="geojson")
    with pytest.raises(ValueError, match="output must be one of"):
        read_target("EPSG:4326", source=Flavour.GEOJSON, output="kml")  # type: ignore[arg-type]


@pytest.mark.parametrize("target", [LONGITUDE_WEST, LATITUDE_SOUTH])
def test_plain_geojson_is_never_written_with_west_or_south_values(
    target: str,
) -> None:
    with pytest.raises(ValueError, match="RFC 7946"):
        read_target(target, source=Flavour.ANYCRS, output="geojson")
    with pytest.raises(ValueError, match="JSON-FG"):
        read_target(target, source=Flavour.GEOJSON)
    anycrs = read_target(target, source=Flavour.GEOJSON, output="anycrs")
    assert anycrs.flavour is Flavour.ANYCRS


def test_target_heights_are_in_the_unit_asked_for() -> None:
    feet = read_target("EPSG:23031", source=Flavour.ANYCRS, target_unit_z="ft")
    assert feet.z_unit == Unit("ft", "length", 0.3048)
    metres = read_target(
        "EPSG:4326", source=Flavour.GEOJSON, target_unit_z=SERVICE_METRE
    )
    assert metres.z_unit == METRE
    with pytest.raises(ValueError, match="in metres"):
        read_target("EPSG:4326", source=Flavour.GEOJSON, target_unit_z="ft")
    with pytest.raises(UnitError, match=r"^target_unit_z: "):
        read_target("EPSG:23031", source=Flavour.ANYCRS, target_unit_z="parsec")


def test_the_target_reference_is_the_payload_given() -> None:
    target = read_target(ED50_UTM31, source=Flavour.ANYCRS)
    assert target.crs_reference() == ED50_UTM31


@pytest.mark.parametrize("target", ["EPSG:23031", "OGC:CRS84"])
def test_the_target_reference_states_the_target(target: str) -> None:
    reference = read_target(target, source=Flavour.ANYCRS).crs_reference()
    stated = parse_persistable_reference(reference)
    assert isinstance(stated, CrsReference)
    assert stated.to_crs().equals(_crs(target).crs, ignore_axis_order=True)


def test_a_target_named_by_record_id_keeps_it() -> None:
    record = "osdu:reference-data--CoordinateReferenceSystem:Projected:EPSG::23031:"
    try:
        target = read_target(record, source=Flavour.ANYCRS)
    except UnresolvableCRSError:
        pytest.skip("the proj.db in use records no OSDU ids")
    assert target.record_id == record
    assert target.crs == _crs("EPSG:23031")


@pytest.mark.parametrize("target", ["EPSG:23031", "23031", ED50_UTM31])
def test_a_target_named_otherwise_has_no_record_id(target: str) -> None:
    assert read_target(target, source=Flavour.ANYCRS).record_id is None


@pytest.mark.parametrize(
    ("crs", "expected"),
    [
        ("OGC:CRS84", True),
        ("OGC:CRS84h", True),
        ("EPSG:4326", True),
        ("EPSG:4979", True),
        (WGS84, True),
        ("EPSG:9057", True),
        ("EPSG:4230", False),
        ("EPSG:32631", False),
        ("EPSG:4978", False),
        ("EPSG:9705", False),
        ("+proj=longlat +ellps=intl +towgs84=-87,-98,-121 +no_defs +type=crs", False),
        ("+proj=longlat +datum=WGS84 +pm=paris +no_defs +type=crs", False),
        (
            'GEOGCRS["WGS 84 in grads",DATUM["World Geodetic System 1984",'
            'ELLIPSOID["WGS 84",6378137,298.257223563]],CS[ellipsoidal,2],'
            'AXIS["lat",north,ANGLEUNIT["grad",0.015707963267949]],'
            'AXIS["lon",east,ANGLEUNIT["grad",0.015707963267949]]]',
            False,
        ),
        (_wgs84_axes(("Lon", "east", "degree"), ("Lat", "north", "degree")), True),
        (LONGITUDE_WEST, False),
        (LATITUDE_SOUTH, False),
        (
            _wgs84_axes(
                ("Lat", "north", "degree"),
                ("Lon", "east", "degree"),
                ("h", "up", "foot"),
            ),
            False,
        ),
    ],
)
def test_what_rfc_7946_calls_wgs_84(crs: str, expected: bool) -> None:
    assert is_wgs84_lonlat(_crs(crs)) is expected


def test_metres_are_written_as_the_service_writes_them() -> None:
    assert METRE.reference() == SERVICE_METRE


@pytest.mark.parametrize(
    "reference",
    [
        "urn:ogc:def:crs:EPSG::4230 +proj=longlat +ellps=intl +nadgrids={fifo} +type=crs",
        "http://www.opengis.net/def/crs/EPSG/0/4230 +proj=longlat +ellps=intl +nadgrids=@x +type=crs",
    ],
    ids=["urn", "uri"],
)
def test_trailing_text_in_legacy_crs_is_refused_without_touching_files(
    reference: str, tmp_path: Path
) -> None:
    """A PROJ string appended to a URN/URI never reaches PROJ or opens a FIFO."""
    fifo = tmp_path / "blocker"
    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo)
    member = {"type": "name", "properties": {"name": reference.format(fifo=fifo)}}
    with pytest.raises(InvalidGeoJsonError) as raised:
        read_source(_document([2.5, 60.0], crs=member))
    assert raised.value.path == "$.crs"


@pytest.mark.parametrize(
    "member",
    [
        "CoordinateReferenceSystemID",
        "persistableReferenceCrs",
        "VerticalCoordinateReferenceSystemID",
        "persistableReferenceVerticalCrs",
    ],
)
@pytest.mark.parametrize(
    "value",
    [
        "+proj=longlat +ellps=intl +nadgrids={fifo} +type=crs",
        "EPSG:4230 +proj=longlat +ellps=intl +nadgrids={fifo} +type=crs",
    ],
    ids=["proj-string", "code-plus-proj"],
)
def test_anycrs_crs_members_refuse_proj_strings(
    member: str, value: str, tmp_path: Path
) -> None:
    """Document CRS members never fall through to from_user_input or open a FIFO."""
    fifo = tmp_path / "blocker"
    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo)
    members: dict[str, Any] = {member: value.format(fifo=fifo)}
    if member.startswith(("Vertical", "persistableReferenceVertical")):
        members["CoordinateReferenceSystemID"] = "EPSG:32631"
    with pytest.raises(InvalidGeoJsonError) as raised:
        read_source(_document([2.5, 60.0, 10.0], anycrs=True, **members))
    assert raised.value.path == f"$.{member}"
