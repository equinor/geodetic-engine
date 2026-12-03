"""A bound CRS carries its own transformation, so it is not an ambiguous pair.

The rule this package enforces is that a datum change needs a named operation.
A bound CRS satisfies that rule rather than escaping it: whoever defined the CRS
named the operation, and PROJ is left with exactly one candidate. These tests
pin that distinction down, because relaxing it by accident would turn the
ambiguity guard off for ordinary CRSs too.
"""

from __future__ import annotations

import pytest
from pyproj import CRS
from pyproj.crs import BoundCRS, CoordinateOperation

from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    OperationRoute,
    Transformation,
)
from geodetic_engine.geodesy.utils import collapse_concatenated

OSLO_XY = (10.7522, 59.9139)

ED50 = ("EPSG", 4230)
WGS84 = ("EPSG", 4326)
ED50_UTM32 = ("EPSG", 23032)  # ED50 / UTM zone 32N, a projected base
WGS84_UTM32 = "EPSG:32632"
ED50_TO_WGS84 = ("EPSG", 1133)  # ED50 to WGS 84 (1), a single Helmert
ED50_TO_WGS84_CHAIN = ("EPSG", 8047)  # ED50 to WGS 84 (15), two Helmerts


def _bound(operation: CoordinateOperation) -> CRS:
    return BoundCRS(CRS.from_epsg(ED50[1]), CRS.from_epsg(WGS84[1]), operation)


def _bound_projected(operation: CoordinateOperation) -> CRS:
    """A bound CRS whose base is projected, which is the common real case."""
    return BoundCRS(CRS.from_epsg(ED50_UTM32[1]), CRS.from_epsg(WGS84[1]), operation)


def test_unbound_datum_change_is_still_refused() -> None:
    """The guard must stay on for a CRS that names no operation."""
    with pytest.raises(AmbiguousOperationError, match="must be named"):
        Transformation("EPSG:4230", "EPSG:4326")


def test_bound_crs_supplies_its_own_operation() -> None:
    """The embedded transformation is applied, and reported as what was used."""
    transformation = Transformation(
        _bound(CoordinateOperation.from_authority(*ED50_TO_WGS84)), "EPSG:4326"
    )

    assert transformation.operation.route is OperationRoute.BOUND
    assert transformation.operation.authority_code == "EPSG:1133"


def test_bound_crs_agrees_with_naming_the_same_operation() -> None:
    """Early binding must not quietly mean a different answer."""
    through_bound = Transformation(
        _bound(CoordinateOperation.from_authority(*ED50_TO_WGS84)), "EPSG:4326"
    ).transform([OSLO_XY])
    through_name = Transformation(
        "EPSG:4230", "EPSG:4326", operation="EPSG:1133"
    ).transform([OSLO_XY])

    assert through_bound.coordinates == through_name.coordinates


def test_bound_crs_over_a_collapsed_chain() -> None:
    """A chain that had to be collapsed still transforms once embedded."""
    chain = CoordinateOperation.from_authority(*ED50_TO_WGS84_CHAIN)
    transformation = Transformation(_bound(collapse_concatenated(chain)), "EPSG:4326")

    result = transformation.transform([OSLO_XY])

    assert transformation.operation.route is OperationRoute.BOUND
    assert result.count == 1
    # ED50 and WGS 84 differ by roughly 100 m in Norway; a result that did not
    # move at all would mean the embedded transformation was never applied.
    assert result.coordinates[0][0] != pytest.approx(OSLO_XY[0], abs=1e-6)


def test_bound_result_still_carries_provenance() -> None:
    """A bound route must be as auditable as a named one."""
    transformation = Transformation(
        _bound(CoordinateOperation.from_authority(*ED50_TO_WGS84)), "EPSG:4326"
    )

    rendered = transformation.transform([OSLO_XY]).to_json_dict()

    assert rendered["operation"]["applied"] == "EPSG:1133"
    assert rendered["operation"]["route"] == "bound"
    assert rendered["coordinate_order"] == "xy"


@pytest.mark.parametrize("target", ["EPSG:4326", WGS84_UTM32])
def test_projected_bound_crs_still_names_its_operation(target: str) -> None:
    """A projected base needs the map projection wrapped around the shift.

    Letting the bound CRS build its own transformer loses the identity of the
    embedded operation for a projected base: the pipeline's substantive step
    becomes the map projection, and the applied operation comes back unnamed.
    Resolving through the transformer group keeps it identifiable.
    """
    transformation = Transformation(
        _bound_projected(CoordinateOperation.from_authority(*ED50_TO_WGS84)), target
    )

    assert transformation.operation.route is OperationRoute.BOUND
    assert transformation.operation.authority_code == "EPSG:1133"


@pytest.mark.parametrize("target", ["EPSG:4326", WGS84_UTM32])
def test_bound_crs_is_not_reported_as_requested_by_the_caller(target: str) -> None:
    """The operation was named by the CRS, not asked for; provenance must say so."""
    transformation = Transformation(
        _bound_projected(CoordinateOperation.from_authority(*ED50_TO_WGS84)), target
    )

    assert transformation.operation.requested is None


def test_projected_bound_crs_agrees_with_naming_the_operation() -> None:
    """Going through the group must not change where the coordinates land."""
    point = (600000.0, 6643000.0)  # ED50 / UTM zone 32N, offshore Norway

    through_bound = Transformation(
        _bound_projected(CoordinateOperation.from_authority(*ED50_TO_WGS84)),
        WGS84_UTM32,
    ).transform([point])
    through_name = Transformation(
        "EPSG:23032", WGS84_UTM32, operation="EPSG:1133"
    ).transform([point])

    assert through_bound.coordinates == through_name.coordinates


def test_bound_crs_as_target_resolves_its_own_operation() -> None:
    """The embedded operation must be found on either side of the pair.

    PROJ reports the authority of an inverted operation as INVERSE(EPSG), not
    EPSG: a bound CRS used as the target builds the inverse of its embedded
    operation, and that wrapper has to be stripped the same way the
    axis-order-normalisation wrapper already is, or the requested code is never
    found among the candidates.
    """
    bound = _bound(CoordinateOperation.from_authority(*ED50_TO_WGS84))
    forward = Transformation(bound, "EPSG:4326")
    reverse = Transformation("EPSG:4326", bound)

    assert reverse.operation.route is OperationRoute.BOUND
    assert reverse.operation.authority_code == "EPSG:1133"

    there = forward.transform([OSLO_XY])
    back = reverse.transform(there.coordinates[0])
    assert back.coordinates[0] == pytest.approx(OSLO_XY, abs=1e-6)


def test_projected_bound_crs_as_target_resolves_its_own_operation() -> None:
    """The same, with a projected base: the common real case in a register."""
    point = (600000.0, 6643000.0)  # ED50 / UTM zone 32N, offshore Norway
    bound = _bound_projected(CoordinateOperation.from_authority(*ED50_TO_WGS84))

    forward = Transformation(bound, WGS84_UTM32)
    reverse = Transformation(WGS84_UTM32, bound)

    assert reverse.operation.route is OperationRoute.BOUND
    assert reverse.operation.authority_code == "EPSG:1133"

    there = forward.transform([point])
    back = reverse.transform(there.coordinates[0])
    # A Helmert's inverse is computed rather than exact, so the roundtrip is
    # only precise to sub-millimetre, not bit-identical.
    assert back.coordinates[0] == pytest.approx(point, abs=1e-3)


@pytest.mark.parametrize("crs84_first", [True, False])
def test_crs84_and_a_bound_geographic_crs_apply_only_its_operation(
    crs84_first: bool,
) -> None:
    """PROJ adds a null offset from ED50 to ED50 there, which changes nothing (#53)."""
    bound = _bound(CoordinateOperation.from_authority(*ED50_TO_WGS84))
    pair = ("OGC:CRS84", bound) if crs84_first else (bound, "OGC:CRS84")
    named = ("OGC:CRS84", "EPSG:4230") if crs84_first else ("EPSG:4230", "OGC:CRS84")

    transformation = Transformation(*pair)

    assert transformation.operation.route is OperationRoute.BOUND
    assert transformation.operation.authority_code == "EPSG:1133"
    expected = Transformation(*named, operation="EPSG:1133").transform([OSLO_XY])
    assert transformation.transform([OSLO_XY]).coordinates == expected.coordinates


def test_a_single_bound_crs_lists_its_operation_as_bound() -> None:
    """The one declared operation is both the applied code and the bound one."""
    transformation = Transformation(
        _bound(CoordinateOperation.from_authority(*ED50_TO_WGS84)), "EPSG:4326"
    )
    assert transformation.operation.bound_operations == ("EPSG:1133",)
    assert transformation.operation.requested is None


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_two_bound_crss_name_both_operations() -> None:
    """Both declared operations are reported, source end first.

    Neither was requested by the caller and no single code names the chain,
    so ``requested`` and ``authority_code`` stay None -- but a consumer
    logging the result must still be able to see which two operations the
    CRSs declared, without parsing step names.
    """
    wgs84 = CRS.from_epsg(4326)
    nad83 = BoundCRS(
        CRS.from_epsg(4269), wgs84, CoordinateOperation.from_authority("EPSG", 1188)
    )
    nad27 = BoundCRS(
        CRS.from_epsg(4267), wgs84, CoordinateOperation.from_authority("EPSG", 15851)
    )

    operation = Transformation(nad27, nad83).operation

    assert operation.route is OperationRoute.BOUND
    assert operation.requested is None
    assert operation.authority_code is None
    assert operation.bound_operations == ("EPSG:15851", "EPSG:1188")
    assert Transformation(nad83, nad27).operation.bound_operations == (
        "EPSG:1188",
        "EPSG:15851",
    )
    rendered = Transformation(nad27, nad83).transform([(-95.0, 30.0)]).to_json_dict()
    assert rendered["operation"]["bound_operations"] == ["EPSG:15851", "EPSG:1188"]


def test_a_named_operation_lists_no_bound_operations() -> None:
    """The field is about what the CRSs declared, not what the caller named."""
    transformation = Transformation("EPSG:4230", "EPSG:4326", operation="EPSG:1133")
    assert transformation.operation.bound_operations == ()


def test_a_compound_crs_with_a_bound_horizontal_part_uses_its_operation() -> None:
    """Early binding survives when a vertical CRS is compounded onto the bound CRS."""
    from pyproj import CRS
    from pyproj.crs import BoundCRS, CoordinateOperation

    from geodetic_engine.geodesy import CoordinateReferenceSystem, OperationRoute
    from geodetic_engine.geodesy._crs_tools import compound

    bound = CoordinateReferenceSystem.from_user_input(
        BoundCRS(
            CRS.from_epsg(23031),
            CRS.from_epsg(4326),
            CoordinateOperation.from_epsg(1612),
        )
    )
    msl = CoordinateReferenceSystem.from_user_input("EPSG:5714")
    source = compound(bound, msl)
    target = compound(CoordinateReferenceSystem.from_user_input("EPSG:32631"), msl)

    transformation = Transformation(source, target)
    assert transformation.operation.route is OperationRoute.BOUND
    assert transformation.operation.bound_operations == ("EPSG:1612",)
    coords = transformation.transform((500000.0, 6650000.0, 100.0)).coordinates[0]
    expected = Transformation(
        "EPSG:23031", "EPSG:32631", operation="EPSG:1612"
    ).transform((500000.0, 6650000.0, 100.0))
    assert coords == pytest.approx(expected.coordinates[0], abs=1e-6)
    assert coords[2] == pytest.approx(100.0)
