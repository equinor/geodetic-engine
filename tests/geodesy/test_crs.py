"""A CRS reports the axis roles and units the EPSG dataset declares for it."""

from __future__ import annotations

import sys

import pytest
from pyproj import CRS

from geodetic_engine.geodesy import (
    CoordinateReferenceSystem,
    CRSNotFoundError,
    NotACRSError,
    UnresolvableCRSError,
)


def test_epsg_4326_is_latitude_first() -> None:
    """EPSG declares latitude before longitude, and that is what is reported."""
    crs = CoordinateReferenceSystem.from_user_input("EPSG:4326")
    assert crs.axis_abbreviations == ("Lat", "Lon")
    assert crs.axis_units == ("degree", "degree")
    assert crs.dimension == 2
    assert crs.authority_code == "EPSG:4326"


def test_axis_roles_are_described_in_full() -> None:
    """Each axis carries its name, direction, unit and conversion factor."""
    crs = CoordinateReferenceSystem.from_user_input("EPSG:4326")
    latitude = crs.axes[0]
    assert latitude.name == "Geodetic latitude"
    assert latitude.abbrev == "Lat"
    assert latitude.direction == "north"
    assert latitude.unit_name == "degree"
    assert latitude.unit_conversion_factor == pytest.approx(0.017453292519943295)


def test_projected_crs_reports_metres() -> None:
    """A projected CRS reports linear axes and their unit."""
    crs = CoordinateReferenceSystem.from_user_input("EPSG:25832")
    assert crs.axis_abbreviations == ("E", "N")
    assert crs.axis_units == ("metre", "metre")


def test_non_metre_unit_is_reported_as_declared() -> None:
    """A CRS in feet says so rather than being normalised to metres."""
    crs = CoordinateReferenceSystem.from_user_input("EPSG:2225")
    assert crs.axis_units[0] != "metre"
    assert crs.axes[0].unit_conversion_factor != 1.0


def test_vertical_crs_has_one_axis() -> None:
    """A vertical CRS declares a single height axis."""
    crs = CoordinateReferenceSystem.from_user_input("EPSG:3855")
    assert crs.dimension == 1
    assert crs.axis_abbreviations == ("H",)
    assert crs.axes[0].direction == "up"


def test_compound_crs_reports_all_axes() -> None:
    """A compound CRS reports its horizontal and vertical axes together."""
    crs = CoordinateReferenceSystem.from_user_input("EPSG:7415")
    assert crs.dimension == 3
    assert crs.axis_units[2] == "metre"


def test_dynamic_frame_is_recognised() -> None:
    """A dynamic reference frame is distinguished from a static one."""
    assert CoordinateReferenceSystem.from_user_input("EPSG:4896").is_dynamic
    assert not CoordinateReferenceSystem.from_user_input("EPSG:4326").is_dynamic


def test_resolution_is_cached() -> None:
    """The same definition resolves to the same object rather than rebuilding."""
    first = CoordinateReferenceSystem.from_user_input("EPSG:4326")
    second = CoordinateReferenceSystem.from_user_input("EPSG:4326")
    assert first is second


def test_accepts_an_integer_code() -> None:
    """A bare EPSG code is accepted and normalised."""
    assert CoordinateReferenceSystem.from_user_input(4326).authority_code == "EPSG:4326"


def test_accepts_wkt() -> None:
    """A CRS can be given as WKT rather than an authority code."""
    wkt = CoordinateReferenceSystem.from_user_input("EPSG:4326").crs.to_wkt()
    assert CoordinateReferenceSystem.from_user_input(wkt).axis_abbreviations == (
        "Lat",
        "Lon",
    )


def test_bad_definition_raises_our_own_error() -> None:
    """PROJ's error is wrapped rather than leaking through unannotated."""
    with pytest.raises(UnresolvableCRSError, match="could not resolve"):
        CoordinateReferenceSystem.from_user_input("EPSG:this-is-not-a-crs")


def test_a_code_that_names_nothing_is_told_from_one_that_names_something_else() -> None:
    """PROJ says "crs not found" of both."""
    with pytest.raises(NotACRSError, match=r"helmert transformation 'ED50 to WGS 84"):
        CoordinateReferenceSystem.from_user_input("EPSG:1612")
    with pytest.raises(NotACRSError):
        CoordinateReferenceSystem.from_authority("epsg", 1612)
    with pytest.raises(NotACRSError):
        CoordinateReferenceSystem.from_user_input("urn:ogc:def:crs:EPSG::1612")
    proj_code = "ETRS89_TO_ETRS89-DEU[ETRS89/DREF91/2016]"
    with pytest.raises(NotACRSError, match="helmert transformation"):
        CoordinateReferenceSystem.from_user_input(f"PROJ:{proj_code}")
    with pytest.raises(NotACRSError, match="helmert transformation"):
        CoordinateReferenceSystem.from_authority("PROJ", proj_code)
    for unknown in (
        "EPSG:99999999",
        99999999,
        "NOAUTHORITY:1",
        "urn:ogc:def:crs:EPSG::99999999",
    ):
        with pytest.raises(CRSNotFoundError, match="could not resolve"):
            CoordinateReferenceSystem.from_user_input(unknown)
    with pytest.raises(CRSNotFoundError):
        CoordinateReferenceSystem.from_authority("EPSG", 99999999)
    # Only an identifier names something: a definition PROJ cannot read does not.
    for definition in ("no such name", "EPSG:4326+99999999"):
        with pytest.raises(UnresolvableCRSError) as refused:
            CoordinateReferenceSystem.from_user_input(definition)
        assert type(refused.value) is UnresolvableCRSError


@pytest.mark.parametrize(
    "value", ["EPSG:23031", "epsg:023031", 23031, "urn:ogc:def:crs:EPSG::23031"]
)
def test_a_crs_looked_up_states_its_code_as_the_database_spells_it(
    value: str | int,
) -> None:
    crs = CoordinateReferenceSystem.from_user_input(value)
    assert crs.stated_authority_code == "EPSG:23031"
    by_tokens = CoordinateReferenceSystem.from_authority("epsg", "023031")
    assert by_tokens.stated_authority_code == "EPSG:23031"


def test_a_definition_states_the_id_it_carries_and_is_given_no_other() -> None:
    """PROJ identifies the definition without its ID as the CRS it was taken from."""
    registered = CRS.from_epsg(23031)
    for stated in (registered, registered.to_wkt(), registered.to_json()):
        crs = CoordinateReferenceSystem.from_user_input(stated)
        assert crs.stated_authority_code == "EPSG:23031"
    unstated = CoordinateReferenceSystem.from_user_input(
        "+proj=utm +zone=31 +ellps=intl +units=m +no_defs"
    )
    assert unstated.authority_code == "EPSG:23031"
    assert unstated.stated_authority_code is None
    compound = CoordinateReferenceSystem.from_user_input("EPSG:23031+5773")
    assert compound.stated_authority_code is None


@pytest.mark.skipif(
    not sys.get_int_max_str_digits(), reason="Python writes out integers of any length"
)
def test_an_integer_too_long_to_write_out_is_unresolvable() -> None:
    """Python refuses to write it out, so it cannot even be tried as a code."""
    too_long = 10 ** (2 * sys.get_int_max_str_digits())
    with pytest.raises(UnresolvableCRSError, match="too long to be an EPSG code"):
        CoordinateReferenceSystem.from_user_input(too_long)


def test_from_authority_resolves_authority_and_code() -> None:
    """from_authority resolves registered authority/code pairs and caches them."""
    wgs84 = CoordinateReferenceSystem.from_authority("EPSG", 4326)
    assert wgs84.authority_code == "EPSG:4326"
    assert CoordinateReferenceSystem.from_authority("EPSG", "4326") is wgs84
    assert CoordinateReferenceSystem.from_authority("OGC", "CRS84").authority_code == (
        "OGC:CRS84"
    )


@pytest.mark.parametrize(
    ("auth", "code"),
    [
        (
            "EPSG",
            "4230 +proj=longlat +ellps=intl +nadgrids=/etc/hostname +type=crs",
        ),
        ("EPSG +proj=longlat", "4230"),
        ("EPSG", "4230\n+proj=longlat"),
        ("EPSG", ""),
        ("", "4326"),
        ("EPSG", True),
    ],
)
def test_from_authority_refuses_malformed_tokens_before_proj(
    auth: str, code: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trailing PROJ strings or invalid tokens never reach pyproj."""
    from pyproj import CRS

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("pyproj.CRS.from_authority must not be called")

    monkeypatch.setattr(CRS, "from_authority", fail)
    with pytest.raises(UnresolvableCRSError):
        CoordinateReferenceSystem.from_authority(auth, code)  # type: ignore[arg-type]
