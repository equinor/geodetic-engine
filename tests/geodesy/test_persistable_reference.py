"""A persistableReference works anywhere a CRS does.

The payload is a CRS definition like any other as far as a caller is concerned:
it goes into :func:`~geodetic_engine.geodesy.transform` and comes out as
coordinates. What makes it worth its own tests is that a bound payload settles
the datum shift, so a pair of CRSs this package would otherwise refuse as
ambiguous transforms without the caller choosing an operation.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

import pytest
from pyproj import CRS

from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    CoordinateReferenceSystem,
    Transformation,
    UnresolvableCRSError,
    transform,
)
from geodetic_engine.persistablereference import to_persistable_reference
from tests.persistablereference.utils.legacy_vectors import (
    Conversion,
    conversions,
    current_of,
    decoded,
    encoded,
    reference,
)

_PAYLOADS = Path(__file__).parents[1] / "persistablereference" / "payloads.jsonl"


@pytest.fixture(scope="module")
def payloads() -> dict[str, str]:
    """The same committed payloads the reference tests read."""
    with _PAYLOADS.open(encoding="utf-8") as stream:
        return {
            entry["case"]: entry["payload"]
            for entry in (json.loads(line) for line in stream if line.strip())
        }


def test_a_payload_resolves_as_a_crs(payloads: dict[str, str]) -> None:
    """from_user_input recognises one without being told what it is."""
    crs = CoordinateReferenceSystem.from_user_input(
        payloads["ebc_projected_position_vector"]
    )
    assert crs.name == "ED50 / UTM zone 32N"
    assert crs.axis_abbreviations == ("E", "N")


def test_resolving_a_payload_is_cached(payloads: dict[str, str]) -> None:
    """Reading one is expensive, and callers pass the same string repeatedly."""
    payload = payloads["lbc_projected"]
    assert CoordinateReferenceSystem.from_user_input(
        payload
    ) is CoordinateReferenceSystem.from_persistable_reference(payload)


def test_a_bound_payload_settles_the_datum_shift(payloads: dict[str, str]) -> None:
    """The same CRS named by its code leaves a choice this package will not make."""
    with pytest.raises(AmbiguousOperationError):
        transform("EPSG:23032", "EPSG:4326", [(500000.0, 6600000.0)])

    result = transform(
        payloads["ebc_projected_position_vector"],
        "EPSG:4326",
        [(500000.0, 6600000.0)],
    )
    assert result.operation.name == "ED_1950_To_WGS_1984_23"
    assert result.coordinates[0] == pytest.approx(
        (8.998592586917425, 59.53649895928227)
    )


def test_a_bound_geographic_payload_settles_it_too(payloads: dict[str, str]) -> None:
    """A geographic base binds as readily as a projected one.

    Worth its own test: ESRI states no axis order inside a ``GEOGTRAN``, so the
    frames it goes between used to come back differing from the identically
    defined base CRS beside them. PROJ reconciled that with a null offset, and
    an undeclared operation in the chain made every bound geographic payload
    look like an ambiguous datum change.
    """
    result = transform(payloads["ebc_geographic_via_1133"], "EPSG:4326", [(9.0, 59.5)])
    assert result.operation.name == "ED_1950_To_WGS_1984_1"
    assert result.coordinates[0] == pytest.approx(
        (8.998531385165236, 59.49951341965447)
    )


def test_both_ends_may_be_stated_by_reference(payloads: dict[str, str]) -> None:
    """Neither CRS has to be named by code for the transformation to resolve."""
    result = transform(
        payloads["ebc_projected_via_1133"],
        payloads["lbc_wgs84_geographic"],
        [(500000.0, 6600000.0)],
    )
    assert result.operation.name == "ED_1950_To_WGS_1984_1"
    assert result.coordinates[0] == pytest.approx(
        (8.998529777000586, 59.536487235139475)
    )


def test_coordinate_values_stay_in_xy_order(payloads: dict[str, str]) -> None:
    """The contract does not change because the CRS arrived as a payload."""
    result = transform(
        payloads["ebc_projected_position_vector"],
        "EPSG:4326",
        [(500000.0, 6600000.0)],
    )
    assert result.target_axes == ("Lat", "Lon")
    assert result.coordinate_order == "xy"
    longitude, latitude = result.coordinates[0]
    assert 8.0 < longitude < 10.0
    assert 59.0 < latitude < 60.0


def test_a_payload_stating_a_transformation_is_not_a_crs(
    payloads: dict[str, str],
) -> None:
    """The error says what was given rather than that PROJ did not like it."""
    with pytest.raises(UnresolvableCRSError, match="not a CRS"):
        CoordinateReferenceSystem.from_user_input(payloads["st_position_vector"])


def test_an_unreadable_payload_fails_as_a_crs_would(payloads: dict[str, str]) -> None:
    """However a payload is broken, resolving it raises the CRS failure."""
    with pytest.raises(UnresolvableCRSError):
        CoordinateReferenceSystem.from_user_input('{"type":"LBC"}')


def test_ordinary_definitions_still_resolve() -> None:
    """Recognising payloads must not change what everything else does."""
    assert CoordinateReferenceSystem.from_user_input("EPSG:4326").authority_code == (
        "EPSG:4326"
    )


@pytest.mark.parametrize("rounds", [0, 1, 2])
def test_encoded_payloads_resolve_through_both_constructors(
    rounds: int, payloads: dict[str, str]
) -> None:
    definition = payloads["lbc_wgs84_geographic"]
    for _ in range(rounds):
        definition = quote(definition)
    assert CoordinateReferenceSystem.from_user_input(definition) is (
        CoordinateReferenceSystem.from_persistable_reference(definition)
    )


@pytest.mark.parametrize(
    "definition", ["EPSG:4326", "4326", "+proj=longlat +datum=WGS84"]
)
def test_reference_constructor_rejects_ordinary_definitions(definition: str) -> None:
    CoordinateReferenceSystem.from_user_input(definition)
    with pytest.raises(UnresolvableCRSError):
        CoordinateReferenceSystem.from_persistable_reference(definition)


def test_projjson_named_like_a_reference_key_still_resolves() -> None:
    from pyproj import CRS

    definition = CRS.from_epsg(4326).to_json_dict()
    definition["name"] = "wkt"
    assert (
        CoordinateReferenceSystem.from_user_input(json.dumps(definition)).name == "wkt"
    )
    with pytest.raises(UnresolvableCRSError):
        CoordinateReferenceSystem.from_persistable_reference(json.dumps(definition))


def test_a_pyproj_crs_still_resolves() -> None:
    """A CRS object reaches this package as PROJJSON, which also opens with a brace.

    Claiming it as a payload would refuse every pyproj CRS handed in, including
    the bound ones ``transform()`` builds internally from its own cache key.
    """
    from pyproj import CRS
    from pyproj.crs import BoundCRS, CoordinateOperation

    bound = BoundCRS(
        CRS.from_epsg(23032),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", "1133"),
    )
    assert CoordinateReferenceSystem.from_user_input(bound).crs.is_bound
    assert CoordinateReferenceSystem.from_user_input(CRS.from_epsg(4326).to_json())
    assert transform(bound, "EPSG:4326", [(500000.0, 6600000.0)]).coordinates


# Legacy (v1) payloads, as the OSDU CRS conversion service's own tests state
# them beside their current-format twins: see legacy_vectors.json.


@pytest.mark.parametrize(
    "name", ["LB_DGN95_UTM48N", "LB_DGN95", "EB_PSAD56_1209", "EB_TRINIDAD_10085"]
)
def test_a_legacy_payload_resolves_as_the_crs_its_twin_states(name: str) -> None:
    """Both constructors read the legacy format, and read it as the current one."""
    twin = reference(name)
    legacy = CoordinateReferenceSystem.from_user_input(twin.legacy)
    assert legacy is CoordinateReferenceSystem.from_persistable_reference(twin.legacy)
    assert legacy.definition == twin.legacy
    current = CoordinateReferenceSystem.from_persistable_reference(twin.current)
    assert legacy.crs == current.crs
    assert legacy.crs.is_bound is current.crs.is_bound
    assert legacy.name == current.name


@pytest.mark.parametrize("case", conversions(), ids=lambda case: case.info)
def test_the_service_acceptance_points_convert_as_from_current_payloads(
    case: Conversion,
) -> None:
    """Legacy payloads at both ends put every point where their twins put it.

    And where the service's acceptance tests expect it: a conversion within
    one datum, and a datum change through the transformation each bound CRS
    carries.
    """
    points = list(case.points)
    legacy = transform(case.source, case.target, points)
    current = transform(current_of(case.source), current_of(case.target), points)
    assert legacy.coordinates == current.coordinates
    assert legacy.operation.name == current.operation.name
    assert legacy.operation.route == current.operation.route
    # A tenth of a millimetre, in degrees and in Clarke's links.
    tolerance = 1e-9 if legacy.target_crs.is_geographic else 5e-4
    assert len(legacy.coordinates) == len(case.expected)
    for converted, expected in zip(legacy.coordinates, case.expected, strict=True):
        assert converted == pytest.approx(expected, abs=tolerance)


def test_every_argument_of_a_transformation_may_be_a_legacy_payload() -> None:
    """The CRSs and the operation between them, as three separate payloads."""
    bound = reference("EB_PSAD56_1209")
    source, target = reference("LB_PSAD56_4248"), reference("LB_WGS84")
    point = (-62.08836183531027, 9.833132824482965)
    legacy = Transformation(
        source.legacy,
        target.legacy,
        operation=encoded(decoded(bound.legacy)["TRF"]),
    ).transform(point)
    current = Transformation(
        source.current,
        target.current,
        operation=json.dumps(json.loads(bound.current)["singleCT"]),
    ).transform(point)
    assert legacy.coordinates == current.coordinates
    assert legacy.operation.name == "PSAD_1956_To_WGS_1984_9"
    # The bound CRS states the same operation in one payload.
    carried = transform(bound.legacy, target.legacy, point)
    assert carried.coordinates[0] == pytest.approx(legacy.coordinates[0], abs=1e-12)


def test_a_legacy_transformation_is_not_a_crs() -> None:
    with pytest.raises(UnresolvableCRSError, match="not a CRS"):
        CoordinateReferenceSystem.from_user_input(reference("STRF_Egy_WGS84").legacy)


def test_a_broken_legacy_payload_fails_as_a_crs_would() -> None:
    """Claimed as a payload, so the failure says what is wrong with it."""
    data = decoded(reference("EB_PSAD56_1209").legacy)
    data["LB_CRS"]["Type"] = "NOPE"
    with pytest.raises(UnresolvableCRSError, match="states Type 'NOPE'"):
        CoordinateReferenceSystem.from_user_input(encoded(data))
    data["LB_CRS"] = "%7Bnot%20json"
    with pytest.raises(UnresolvableCRSError, match="states LB_CRS as text"):
        transform(encoded(data), "EPSG:4326", (-62.0, 9.8))


def test_a_reference_states_its_auth_code_and_is_given_none_it_does_not_state() -> None:
    """PROJ identifies the ESRI definition as a CRS with the other axis order."""
    registered = CRS.from_epsg(27398)  # NGO 1948 (Oslo) / NGO zone VIII
    # Its ESRI WKT read back states no ID, so the payload states no code at all.
    payload = to_persistable_reference(CRS.from_wkt(registered.to_wkt("WKT1_ESRI")))
    unstated = CoordinateReferenceSystem.from_persistable_reference(payload)
    assert unstated.authority_code == "EPSG:27398"
    assert not unstated.crs.equals(registered)
    assert unstated.stated_authority_code is None
    stating = json.dumps(
        json.loads(payload) | {"authCode": {"auth": "EPSG", "code": "27398"}}
    )
    for stated in (
        CoordinateReferenceSystem.from_persistable_reference(stating),
        CoordinateReferenceSystem.from_user_input(stating),
    ):
        assert stated.stated_authority_code == "EPSG:27398"
