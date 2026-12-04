"""Converting, squaring and placing a bin grid with real CRSs.

The cases are the OSDU acceptance tests' grid: 100 inlines by 1000 crosslines of
1000 x 100 m bins in WGS 84 / UTM zone 15N, and the same grid converted to
NAD27 / BLM 14N (ftUS) bound to WGS 84 by NAD27 to WGS 84 (79). The grid lies
six degrees east of that zone's central meridian, which bends it enough to
measure: 0.38 of a crossline at the worst corner.
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pytest
from pyproj import CRS, Geod, Proj, Transformer
from pyproj.crs import BoundCRS, CoordinateOperation, ProjectedCRS
from pyproj.crs.coordinate_operation import UTMConversion

from geodetic_engine import geodesy
from geodetic_engine.bingrid import (
    BinGridCorners,
    BinGridError,
    BinGridResult,
    Handedness,
    InvalidCornersError,
    P6Parameters,
    UnsupportedCRSError,
    convert_bin_grid,
    corners_from_p6,
)
from geodetic_engine.bingrid.conversion import map_grid_crs, same_map_grid
from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    MissingCoordinateEpochError,
    OperationRoute,
)
from tests.bingrid.conftest import corner_tuples, load, osdu_outcome, signed_area

ACCEPTANCE = corner_tuples(
    next(
        c
        for c in load("sdu_spreadsheet_cases.json")["cases"]
        if c["case_id"] == "sdu_test1a"
    )
)
BLM_14N = BoundCRS(
    CRS.from_epsg(32064),
    CRS.from_epsg(4326),
    CoordinateOperation.from_authority("EPSG", 15851),
)


def _expected(case_id: str) -> tuple[dict[str, Any], dict[str, float]]:
    outcome = osdu_outcome(case_id)
    return outcome["expected"], outcome["tolerances"]


def test_without_a_target_the_grid_is_squared_where_it_is() -> None:
    expected, tolerance = _expected("without_to_crs")

    result = convert_bin_grid(ACCEPTANCE, "EPSG:32615")

    assert result.crs is result.source_crs
    assert not result.converted
    assert result.converted_corners is None
    assert result.conversion is None
    assert result.linear_unit == "metre"
    p = result.parameters
    assert (p.method_code, p.bearing_j) == (9666, 0.0)
    assert (p.grid_step_i, p.grid_step_j) == pytest.approx((1000.0, 100.0), rel=1e-12)
    assert (result.max_mislocation.di, result.max_mislocation.dj) == pytest.approx(
        (0.0, 0.0), abs=1e-9
    )
    np.testing.assert_allclose(
        result.wgs84_corners, expected["wgs84"], rtol=0, atol=tolerance["wgs84"]
    )
    assert result.wgs84_outline is not None
    assert result.wgs84_outline.labels == ("A", "C", "D", "B", "A")
    assert result.outline.labels == ("A", "C", "D", "B", "A")


def test_wgs84_corners_are_those_pyproj_gives_directly() -> None:
    result = convert_bin_grid(ACCEPTANCE, "EPSG:32615")

    direct = Transformer.from_crs(32615, 4326, always_xy=True)
    expected = [direct.transform(e, n) for _, _, e, n in ACCEPTANCE]
    np.testing.assert_allclose(result.wgs84_corners, expected, rtol=0, atol=1e-12)


def test_conversion_to_a_bound_crs_squares_the_grid_up_there() -> None:
    expected, tolerance = _expected("with_to_crs")

    result = convert_bin_grid(ACCEPTANCE, "EPSG:32615", target_crs=BLM_14N)

    assert result.converted
    assert result.linear_unit == "US survey foot"
    assert result.conversion is not None
    assert result.conversion.operation.route is OperationRoute.BOUND
    assert (
        result.conversion.operation.authority_code == expected["conversion_operation"]
    )
    assert result.converted_corners is not None
    np.testing.assert_allclose(
        result.converted_corners.coordinates,
        [c[3:] for c in expected["converted_corners"]],
        rtol=0,
        atol=expected["converted_corners_tolerance"],
    )
    p, reference = result.parameters, expected["p6"]
    assert p.method_code == reference["method_code"]
    assert (p.origin_i, p.origin_j) == (reference["origin_i"], reference["origin_j"])
    assert p.origin_easting == pytest.approx(
        reference["origin_easting"], abs=tolerance["origin"]
    )
    assert p.origin_northing == pytest.approx(
        reference["origin_northing"], abs=tolerance["origin"]
    )
    # Java states k = 1, so its bin widths are the map grid spacing.
    assert p.grid_step_i == pytest.approx(
        reference["bin_width_i"], abs=tolerance["bin_width"]
    )
    assert p.grid_step_j == pytest.approx(
        reference["bin_width_j"], abs=tolerance["bin_width"]
    )
    assert p.bearing_j == pytest.approx(
        reference["bearing_j"], abs=tolerance["bearing"]
    )
    mislocation = result.max_mislocation
    assert mislocation.di == pytest.approx(
        expected["max_mislocation"]["di"], abs=tolerance["mislocation"]
    )
    assert mislocation.dj == pytest.approx(
        expected["max_mislocation"]["dj"], abs=tolerance["mislocation"]
    )
    assert (round(mislocation.di, 2), round(mislocation.dj, 2)) == (0.0, 0.38)
    np.testing.assert_allclose(
        result.squared_corners.coordinates,
        [c[3:] for c in expected["corners"]],
        rtol=0,
        atol=tolerance["map"],
    )
    np.testing.assert_allclose(
        result.wgs84_corners, expected["wgs84"], rtol=0, atol=tolerance["wgs84"]
    )


SQUARED_IN = [
    pytest.param({}, CRS.from_epsg(32615), id="utm-15n"),
    pytest.param({"target_crs": BLM_14N}, CRS.from_epsg(32064), id="blm-14n-ftus"),
]


def _ground_spacing_at_centre(result: BinGridResult, crs: CRS) -> tuple[float, float]:
    """Ellipsoidal length of one inline and one crossline step at the centre, in m."""
    to_lonlat = Transformer.from_crs(crs, crs.geodetic_crs, always_xy=True)
    geod = Geod(a=crs.ellipsoid.semi_major_metre, b=crs.ellipsoid.semi_minor_metre)
    i = sum(result.squared_corners.inline_range) / 2
    j = sum(result.squared_corners.crossline_range) / 2
    ends = result.parameters.to_map(
        [(i - 0.5, j), (i + 0.5, j), (i, j - 0.5), (i, j + 0.5)]
    )
    a, b, c, d = (to_lonlat.transform(*point) for point in ends)
    return geod.inv(*a, *b)[2], geod.inv(*c, *d)[2]


@pytest.mark.parametrize(("keywords", "crs"), SQUARED_IN)
def test_the_bin_widths_are_the_ground_spacing_of_the_bins_at_the_centre(
    keywords: dict[str, Any], crs: CRS
) -> None:
    result = convert_bin_grid(ACCEPTANCE, "EPSG:32615", wgs84=False, **keywords)

    metre = crs.axis_info[0].unit_conversion_factor
    p = result.parameters
    assert (p.bin_width_i * metre, p.bin_width_j * metre) == pytest.approx(
        _ground_spacing_at_centre(result, crs), rel=1e-8
    )


@pytest.mark.parametrize(("keywords", "crs"), SQUARED_IN)
def test_the_scale_factor_is_the_projections_scale_at_the_grid(
    keywords: dict[str, Any], crs: CRS
) -> None:
    """EPSG's bin grid scale factor: the point scale factor at the grid centre.

    A consistency check against PROJ's own factors, which the implementation
    also reads; the independent check of the derived widths is the geodesic one
    above.
    """
    result = convert_bin_grid(ACCEPTANCE, "EPSG:32615", wgs84=False, **keywords)

    to_lonlat = Transformer.from_crs(crs, crs.geodetic_crs, always_xy=True)
    centre = to_lonlat.transform(*result.squared_corners.coordinates.mean(axis=0))
    point_scale = Proj(crs).get_factors(*centre).meridional_scale
    assert result.parameters.scale_factor == pytest.approx(point_scale, rel=1e-9)


@pytest.mark.parametrize(
    ("crs", "origin", "k0"),
    [
        pytest.param("EPSG:27572", (600000.0, 2200000.0), 0.99987742, id="grads-paris"),
        pytest.param("EPSG:20790", (200000.0, 300000.0), 1.0, id="lisbon-meridian"),
    ],
)
def test_the_scale_factor_holds_whatever_the_geographic_crs_states(
    crs: str, origin: tuple[float, float], k0: float
) -> None:
    """A grid centred on the projection's origin, where the scale factor is k0."""
    grid = P6Parameters(
        origin_i=1, origin_j=1,
        origin_easting=origin[0] - 5000.0, origin_northing=origin[1] - 5000.0,
        bin_width_i=25.0, bin_width_j=25.0, bearing_j=0.0, handedness=Handedness.RIGHT,
    )  # fmt: skip
    corners = corners_from_p6(grid, inline_range=(1, 401), crossline_range=(1, 401))

    result = convert_bin_grid(corners, crs, wgs84=False)

    assert result.parameters.scale_factor == pytest.approx(k0, rel=1e-9)


@pytest.mark.parametrize(
    ("crs", "centre"),
    [
        pytest.param("EPSG:5070", (-96.0, 37.5), id="albers-equal-area"),
        pytest.param("EPSG:30200", (-61.0, 10.4), id="cassini-36-km-off-meridian"),
    ],
)
def test_a_projection_not_conformal_at_the_grid_needs_a_stated_scale_factor(
    crs: str, centre: tuple[float, float]
) -> None:
    """Its scale depends on direction, so no one k makes both widths ground ones."""
    projected = CRS.from_user_input(crs)
    to_map = Transformer.from_crs(projected.geodetic_crs, projected, always_xy=True)
    easting, northing = to_map.transform(*centre)
    grid = P6Parameters(
        origin_i=1, origin_j=1, origin_easting=easting, origin_northing=northing,
        bin_width_i=25.0, bin_width_j=25.0, bearing_j=30.0, handedness=Handedness.RIGHT,
    )  # fmt: skip
    corners = corners_from_p6(grid, inline_range=(1, 401), crossline_range=(1, 401))

    with pytest.raises(UnsupportedCRSError, match="not conformal"):
        convert_bin_grid(corners, crs, wgs84=False)

    stated = convert_bin_grid(corners, crs, scale_factor=1.0, wgs84=False)
    assert stated.parameters.scale_factor == 1.0


def test_an_explicit_scale_factor_is_used_and_moves_nothing() -> None:
    derived = convert_bin_grid(
        ACCEPTANCE, "EPSG:32615", target_crs=BLM_14N, wgs84=False
    )
    stated = convert_bin_grid(
        ACCEPTANCE, "EPSG:32615", target_crs=BLM_14N, scale_factor=1.0, wgs84=False
    )

    assert stated.parameters.scale_factor == 1.0
    assert stated.parameters.bin_width_i == pytest.approx(
        derived.parameters.grid_step_i, rel=1e-12
    )
    np.testing.assert_allclose(
        stated.squared_corners.coordinates,
        derived.squared_corners.coordinates,
        rtol=0,
        atol=1e-6,
    )
    assert stated.max_mislocation.dj == pytest.approx(
        derived.max_mislocation.dj, abs=1e-9
    )


def test_applied_operations_name_both_crss_and_every_operation() -> None:
    result = convert_bin_grid(ACCEPTANCE, "EPSG:32615", target_crs=BLM_14N)

    steps = result.applied_operations()

    assert len(steps) == 3
    assert "WGS 84 / UTM zone 15N" in steps[0]
    assert "NAD27 / BLM 14N (ftUS)" in steps[0]
    assert "EPSG:15851" in steps[0]
    assert "dI=0.00 inline numbers, dJ=0.38 crossline numbers" in steps[1]
    assert "WGS 84" in steps[2]
    assert "EPSG:15851" in steps[2]


def test_a_datum_change_needs_an_operation_unless_a_crs_is_bound() -> None:
    with pytest.raises(AmbiguousOperationError):
        convert_bin_grid(ACCEPTANCE, "EPSG:32615", target_crs="EPSG:26715", wgs84=False)

    result = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:32615",
        target_crs="EPSG:26715",
        operation="EPSG:15851",
        wgs84_operation="EPSG:15851",
    )

    assert result.conversion is not None
    assert result.conversion.operation.authority_code == "EPSG:15851"
    assert result.wgs84_conversion is not None
    assert result.wgs84_conversion.operation.authority_code == "EPSG:15851"


def test_an_unbound_crs_of_another_datum_has_no_wgs84_corners() -> None:
    """The OSDU acceptance test's 'invalid CRS': WGS 72 / UTM zone 21N."""
    with pytest.raises(AmbiguousOperationError, match="datum change"):
        convert_bin_grid(ACCEPTANCE, "EPSG:32221")

    result = convert_bin_grid(ACCEPTANCE, "EPSG:32221", wgs84=False)

    assert result.wgs84_corners is None
    assert result.wgs84_outline is None
    assert result.wgs84_conversion is None
    assert (result.max_mislocation.di, result.max_mislocation.dj) == pytest.approx(
        (0.0, 0.0), abs=1e-9
    )


def test_a_grid_across_the_antimeridian_has_a_wgs84_outline_round_itself() -> None:
    """WGS 84 / UTM zone 60N at 60 degrees north: 180 degrees east is some 167 km
    east of the zone's meridian, and this 40 km grid straddles it.
    """
    grid = P6Parameters(
        origin_i=1, origin_j=1, origin_easting=650000.0, origin_northing=6650000.0,
        bin_width_i=25.0, bin_width_j=25.0, bearing_j=0.0, handedness=Handedness.RIGHT,
    )  # fmt: skip
    corners = corners_from_p6(grid, inline_range=(1, 1601), crossline_range=(1, 1601))

    result = convert_bin_grid(corners, "EPSG:32660")

    assert result.wgs84_corners is not None
    assert result.wgs84_outline is not None
    a, b, c, d = result.wgs84_corners
    assert a[0] > 179.0
    assert c[0] < -179.0  # as PROJ gives it
    assert result.wgs84_outline.labels == ("A", "C", "D", "B", "A")
    assert result.wgs84_outline.coordinates == tuple(
        (lon % 360.0, lat) for lon, lat in (a, c, d, b, a)
    )


@pytest.mark.parametrize(
    ("crs", "pole"),
    [
        pytest.param("EPSG:32661", 90.0, id="ups-north"),
        pytest.param("EPSG:32761", -90.0, id="ups-south"),
    ],
)
def test_a_grid_round_a_pole_has_a_wgs84_outline_closed_through_it(
    crs: str, pole: float
) -> None:
    """A square centred on the pole: its corners share one latitude."""
    grid = P6Parameters(
        origin_i=1, origin_j=1, origin_easting=1950000.0, origin_northing=1950000.0,
        bin_width_i=25.0, bin_width_j=25.0, bearing_j=0.0, handedness=Handedness.RIGHT,
    )  # fmt: skip
    corners = corners_from_p6(grid, inline_range=(1, 4001), crossline_range=(1, 4001))

    result = convert_bin_grid(corners, crs)

    ring = result.wgs84_outline
    assert ring is not None
    assert ring.labels == (*result.outline.labels, "pole", "pole", "A")
    assert ring.coordinates[0] == ring.coordinates[-1]
    assert abs(ring.coordinates[4][0] - ring.coordinates[0][0]) == pytest.approx(360)
    assert [lat for _, lat in ring.coordinates[5:7]] == [pole, pole]
    assert signed_area(ring.coordinates) > 0


def test_an_operation_without_a_target_is_a_mistake() -> None:
    with pytest.raises(ValueError, match="target_crs"):
        convert_bin_grid(ACCEPTANCE, "EPSG:32615", operation="EPSG:15851")


def test_a_wgs84_operation_without_wgs84_coordinates_is_a_mistake() -> None:
    with pytest.raises(ValueError, match="wgs84=False"):
        convert_bin_grid(
            ACCEPTANCE, "EPSG:32615", wgs84=False, wgs84_operation="EPSG:15851"
        )


NAD27_UTM_15N_BOUND = BoundCRS(
    CRS.from_epsg(26715),
    CRS.from_epsg(4326),
    CoordinateOperation.from_authority("EPSG", 15851),
)


def test_the_bound_form_of_the_grids_crs_is_the_same_map_grid() -> None:
    """A BoundProjected target of the grid's own projected CRS converts nothing;
    its binding is what the WGS 84 step then applies.
    """
    with pytest.raises(AmbiguousOperationError):
        convert_bin_grid(ACCEPTANCE, "EPSG:26715")

    result = convert_bin_grid(ACCEPTANCE, "EPSG:26715", target_crs=NAD27_UTM_15N_BOUND)

    assert not result.converted
    assert result.conversion is None
    assert result.converted_corners is None
    assert result.crs.crs.is_bound
    assert result.wgs84_conversion is not None
    assert result.wgs84_conversion.operation.route is OperationRoute.BOUND
    assert result.wgs84_conversion.operation.authority_code == "EPSG:15851"
    assert (
        result.squaring
        == convert_bin_grid(ACCEPTANCE, "EPSG:26715", wgs84=False).squaring
    )
    with pytest.raises(ValueError, match="target_crs"):
        convert_bin_grid(
            ACCEPTANCE,
            "EPSG:26715",
            target_crs=NAD27_UTM_15N_BOUND,
            operation="EPSG:15851",
        )


def test_a_grid_in_a_bound_crs_needs_no_conversion_to_the_unbound_one() -> None:
    result = convert_bin_grid(ACCEPTANCE, NAD27_UTM_15N_BOUND, target_crs="EPSG:26715")

    assert not result.converted
    assert result.crs is result.source_crs
    assert result.crs.crs.is_bound
    assert result.wgs84_conversion is not None
    assert result.wgs84_conversion.operation.authority_code == "EPSG:15851"


def _esri_wkt(code: int) -> str:
    """The CRS as an OSDU persistableReference carries it: easting first."""
    return CRS.from_epsg(code).to_wkt("WKT1_ESRI")


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        pytest.param("EPSG:3034", _esri_wkt(3034), True, id="lcc-europe-n-e-vs-esri"),
        pytest.param("EPSG:2193", _esri_wkt(2193), True, id="nztm-n-e-vs-esri"),
        pytest.param("EPSG:32065", _esri_wkt(32065), True, id="blm-ftus-vs-esri"),
        pytest.param("EPSG:26715", NAD27_UTM_15N_BOUND, True, id="bound"),
        pytest.param("EPSG:32615", "EPSG:32616", False, id="another-zone"),
        pytest.param("EPSG:26715", "EPSG:32065", False, id="metre-vs-ftus"),
        pytest.param("EPSG:26715", "EPSG:32615", False, id="another-datum"),
    ],
)
def test_a_map_grid_is_its_datum_projection_and_unit_whatever_the_axis_order(
    first: Any, second: Any, same: bool
) -> None:
    """PROJ's own equality, even ignoring axis order, tells an EPSG CRS that
    declares northing first from its ESRI WKT; their xy values are the same.
    """
    a, b = map_grid_crs(first, ""), map_grid_crs(second, "")

    assert same_map_grid(a, b) is same
    assert same_map_grid(b, a) is same


def test_the_esri_wkt_of_a_northing_first_crs_needs_no_conversion() -> None:
    """EPSG:3034 declares northing first, its ESRI WKT easting first."""
    easting, northing = Transformer.from_crs(4258, 3034, always_xy=True).transform(
        10.0, 52.0
    )
    grid = P6Parameters(
        origin_i=1, origin_j=1, origin_easting=easting, origin_northing=northing,
        bin_width_i=25.0, bin_width_j=25.0, bearing_j=10.0, handedness=Handedness.RIGHT,
    )  # fmt: skip
    corners = corners_from_p6(grid, inline_range=(1, 401), crossline_range=(1, 401))

    result = convert_bin_grid(
        corners, "EPSG:3034", target_crs=_esri_wkt(3034), wgs84=False
    )

    assert not result.converted
    assert result.crs is result.source_crs
    assert (
        result.squaring == convert_bin_grid(corners, "EPSG:3034", wgs84=False).squaring
    )


def test_node_increments_pass_through_to_the_squared_grid() -> None:
    """Numbered every 2 inlines and 5 crosslines: widths per node, misfit unchanged."""
    single = convert_bin_grid(ACCEPTANCE, "EPSG:32615", target_crs=BLM_14N, wgs84=False)

    stepped = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:32615",
        target_crs=BLM_14N,
        increment_i=2,
        increment_j=5,
        wgs84=False,
    )

    p, q = stepped.parameters, single.parameters
    assert (p.increment_i, p.increment_j) == (2, 5)
    assert p.bin_width_i == pytest.approx(2 * q.bin_width_i, rel=1e-12)
    assert p.bin_width_j == pytest.approx(5 * q.bin_width_j, rel=1e-12)
    assert (p.grid_step_i, p.grid_step_j) == pytest.approx(
        (q.grid_step_i, q.grid_step_j), rel=1e-12
    )
    assert stepped.max_mislocation.dj == pytest.approx(
        single.max_mislocation.dj, abs=1e-9
    )
    assert stepped.max_mislocation.dj_bins == pytest.approx(
        single.max_mislocation.dj / 5, abs=1e-9
    )
    assert (
        stepped.max_mislocation.increment_i,
        stepped.max_mislocation.increment_j,
    ) == (2, 5)
    with pytest.raises(InvalidCornersError, match=r"100 apart.*increment 3"):
        convert_bin_grid(ACCEPTANCE, "EPSG:32615", increment_i=3, wgs84=False)


def test_a_northing_first_crs_is_handled_in_xy_order_throughout() -> None:
    """ETRS89-extended / LCC Europe declares northing before easting."""
    lcc = CRS.from_epsg(3034)
    assert [axis.direction for axis in lcc.axis_info] == ["north", "east"]
    easting, northing = Transformer.from_crs(4258, 3034, always_xy=True).transform(
        10.0, 52.0
    )
    grid = P6Parameters(
        origin_i=1, origin_j=1, origin_easting=easting, origin_northing=northing,
        bin_width_i=25.0, bin_width_j=25.0, bearing_j=10.0, handedness=Handedness.RIGHT,
    )  # fmt: skip
    corners = corners_from_p6(grid, inline_range=(1, 401), crossline_range=(1, 401))

    squared = convert_bin_grid(corners, "EPSG:3034", wgs84=False)
    converted = convert_bin_grid(
        corners, "EPSG:3034", target_crs="EPSG:25832", wgs84=False
    )

    centre = Transformer.from_crs(3034, 4258, always_xy=True).transform(
        *corners.coordinates.mean(axis=0)
    )
    assert squared.parameters.scale_factor == pytest.approx(
        Proj(lcc).get_factors(*centre).meridional_scale, rel=1e-9
    )
    assert (squared.max_mislocation.di, squared.max_mislocation.dj) == pytest.approx(
        (0.0, 0.0), abs=1e-8
    )
    assert converted.converted_corners is not None
    np.testing.assert_allclose(
        converted.converted_corners.coordinates,
        [
            Transformer.from_crs(3034, 25832, always_xy=True).transform(e, n)
            for e, n in corners.coordinates.tolist()
        ],
        rtol=0,
        atol=1e-6,
    )
    # The same ground spacing in both CRSs: the 25 m map grid bins of a
    # projection at scale k are 25 / k on the ground, to the 2e-7 a 10 km
    # grid's scale varies by.
    assert converted.parameters.bin_width_i == pytest.approx(
        squared.parameters.bin_width_i, rel=1e-6
    )
    assert squared.parameters.bin_width_i == pytest.approx(
        25.0 / squared.parameters.scale_factor, rel=1e-9
    )


def test_a_left_handed_grid_across_the_antimeridian_keeps_its_ring_order() -> None:
    """The ring is A, B, D, C for a left-handed grid; across 180 it continues east.

    Left-handed and north-up, the I-axis points west: C and D lie west of A
    and B, so the origin is placed beyond 180 for the grid to straddle it.
    """
    grid = P6Parameters(
        origin_i=1, origin_j=1, origin_easting=690000.0, origin_northing=6650000.0,
        bin_width_i=25.0, bin_width_j=25.0, bearing_j=0.0, handedness=Handedness.LEFT,
    )  # fmt: skip
    corners = corners_from_p6(grid, inline_range=(1, 1601), crossline_range=(1, 1601))

    result = convert_bin_grid(corners, "EPSG:32660")

    assert result.outline.labels == ("A", "B", "D", "C", "A")
    assert result.wgs84_corners is not None
    a, b, c, d = result.wgs84_corners
    assert a[0] < -179.0 and b[0] < -179.0  # as PROJ gives it
    assert c[0] > 179.0 and d[0] > 179.0
    ring = result.wgs84_outline
    assert ring is not None
    assert ring.labels == ("A", "B", "D", "C", "A")
    assert ring.coordinates == tuple((lon % 360.0, lat) for lon, lat in (a, b, d, c, a))
    assert signed_area(ring.coordinates) > 0


def test_the_coordinate_epoch_reaches_both_conversions() -> None:
    result = convert_bin_grid(
        ACCEPTANCE, "EPSG:32615", target_crs=BLM_14N, coordinate_epoch=2015.5
    )

    assert result.conversion is not None
    assert result.conversion.coordinate_epoch == 2015.5
    assert result.wgs84_conversion is not None
    assert result.wgs84_conversion.coordinate_epoch == 2015.5


def test_a_time_dependent_conversion_needs_the_coordinate_epoch() -> None:
    """ITRF2014 to ETRF2014 (1), EPSG:8366, carries rates: the epoch enters."""
    itrf = ProjectedCRS(
        name="ITRF2014 / UTM zone 32N",
        conversion=UTMConversion(32),
        geodetic_crs=CRS.from_epsg(9000),
    )
    etrf = ProjectedCRS(
        name="ETRF2014 / UTM zone 32N",
        conversion=UTMConversion(32),
        geodetic_crs=CRS.from_epsg(9069),
    )
    grid = P6Parameters(
        origin_i=1, origin_j=1, origin_easting=500000.0, origin_northing=6650000.0,
        bin_width_i=25.0, bin_width_j=25.0, bearing_j=20.0, handedness=Handedness.RIGHT,
    )  # fmt: skip
    corners = corners_from_p6(grid, inline_range=(1, 401), crossline_range=(1, 401))

    with pytest.raises(MissingCoordinateEpochError):
        convert_bin_grid(
            corners, itrf, target_crs=etrf, operation="EPSG:8366", wgs84=False
        )

    early = convert_bin_grid(
        corners, itrf, target_crs=etrf, operation="EPSG:8366", wgs84=False,
        coordinate_epoch=2000.0,
    )  # fmt: skip
    late = convert_bin_grid(
        corners, itrf, target_crs=etrf, operation="EPSG:8366", wgs84=False,
        coordinate_epoch=2020.0,
    )  # fmt: skip

    assert early.conversion is not None and early.conversion.coordinate_epoch == 2000.0
    shift = np.abs(
        late.squared_corners.coordinates - early.squared_corners.coordinates
    ).max()
    assert 0.1 < shift < 1.0  # a few cm per year of plate motion


def test_applied_operations_names_the_coordinate_epoch_only_when_used() -> None:
    static = convert_bin_grid(
        ACCEPTANCE, "EPSG:32615", target_crs=BLM_14N, coordinate_epoch=2015.5
    )
    assert all("coordinate epoch" not in step for step in static.applied_operations())

    itrf = ProjectedCRS(
        name="ITRF2014 / UTM zone 32N",
        conversion=UTMConversion(32),
        geodetic_crs=CRS.from_epsg(9000),
    )
    etrf = ProjectedCRS(
        name="ETRF2014 / UTM zone 32N",
        conversion=UTMConversion(32),
        geodetic_crs=CRS.from_epsg(9069),
    )
    grid = P6Parameters(
        origin_i=1, origin_j=1, origin_easting=500000.0, origin_northing=6650000.0,
        bin_width_i=25.0, bin_width_j=25.0, bearing_j=20.0, handedness=Handedness.RIGHT,
    )  # fmt: skip
    corners = corners_from_p6(grid, inline_range=(1, 401), crossline_range=(1, 401))

    conversion_only = convert_bin_grid(
        corners,
        itrf,
        target_crs=etrf,
        transformation="EPSG:8366",
        wgs84=False,
        coordinate_epoch=2020.0,
    )
    assert conversion_only.applied_operations()[0].endswith(
        "[EPSG:8366] at coordinate epoch 2020.0"
    )
    assert conversion_only.to_json_dict()["applied_operations"] == list(
        conversion_only.applied_operations()
    )

    wgs84_only = convert_bin_grid(
        corners,
        etrf,
        transformation=["EPSG:8871", "ESRI:108280"],
        coordinate_epoch=2020.5,
    )
    wgs84_steps = wgs84_only.applied_operations()
    assert len(wgs84_steps) == 2
    assert "coordinate epoch" not in wgs84_steps[0]
    assert wgs84_steps[1].endswith("at coordinate epoch 2020.5")

    both = convert_bin_grid(
        corners,
        itrf,
        target_crs=etrf,
        operation="EPSG:8366",
        wgs84_operation=["EPSG:8871", "ESRI:108280"],
        coordinate_epoch=2020.5,
    )
    both_steps = both.applied_operations()
    assert both_steps[0].endswith("[EPSG:8366] at coordinate epoch 2020.5")
    assert "coordinate epoch" not in both_steps[1]
    assert both_steps[2].endswith("at coordinate epoch 2020.5")

    mixed = convert_bin_grid(
        corners,
        itrf,
        target_crs="EPSG:25832",
        operation="EPSG:8366",
        wgs84_operation="EPSG:1149",
        coordinate_epoch=2020.5,
    )
    mixed_steps = mixed.applied_operations()
    assert mixed_steps[0].endswith("[EPSG:8366] at coordinate epoch 2020.5")
    assert "coordinate epoch" not in mixed_steps[2]


def _north_sea_grid() -> BinGridCorners:
    grid = P6Parameters(
        origin_i=1, origin_j=1, origin_easting=500000.0, origin_northing=6650000.0,
        bin_width_i=25.0, bin_width_j=25.0, bearing_j=0.0, handedness=Handedness.RIGHT,
    )  # fmt: skip
    return corners_from_p6(grid, inline_range=(1, 401), crossline_range=(1, 401))


def test_transformation_cannot_be_combined_with_operation_parameters() -> None:
    with pytest.raises(ValueError, match="not both"):
        convert_bin_grid(
            ACCEPTANCE,
            "EPSG:32615",
            target_crs="EPSG:26715",
            transformation="EPSG:15851",
            operation="EPSG:15851",
        )
    with pytest.raises(ValueError, match="not both"):
        convert_bin_grid(
            ACCEPTANCE,
            "EPSG:26715",
            transformation="EPSG:15851",
            wgs84_operation="EPSG:15851",
        )


def test_transformation_routes_to_wgs84_for_same_non_wgs84_datum() -> None:
    in_place = convert_bin_grid(ACCEPTANCE, "EPSG:26715", transformation="EPSG:15851")
    explicit_in_place = convert_bin_grid(
        ACCEPTANCE, "EPSG:26715", wgs84_operation="EPSG:15851"
    )
    assert not in_place.converted
    assert in_place.wgs84_conversion is not None
    assert in_place.wgs84_conversion.operation.authority_code == "EPSG:15851"
    assert in_place.wgs84_corners == explicit_in_place.wgs84_corners

    overridden_same_grid = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:26715",
        target_crs=NAD27_UTM_15N_BOUND,
        transformation="EPSG:1173",
    )
    assert not overridden_same_grid.converted
    assert overridden_same_grid.wgs84_conversion is not None
    assert overridden_same_grid.wgs84_conversion.operation.authority_code == "EPSG:1173"

    across_grids = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:26715",
        target_crs="EPSG:32064",
        transformation="EPSG:15851",
    )
    explicit_across = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:26715",
        target_crs="EPSG:32064",
        wgs84_operation="EPSG:15851",
    )
    assert across_grids.converted
    assert across_grids.wgs84_conversion is not None
    assert across_grids.wgs84_conversion.operation.authority_code == "EPSG:15851"
    assert across_grids.wgs84_corners == explicit_across.wgs84_corners
    np.testing.assert_allclose(
        across_grids.squared_corners.coordinates,
        explicit_across.squared_corners.coordinates,
        rtol=0,
        atol=0,
    )


def test_transformation_routes_across_wgs84_and_another_datum() -> None:
    to_nad27 = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:32615",
        target_crs="EPSG:32064",
        transformation="EPSG:15851",
    )
    explicit_to_nad27 = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:32615",
        target_crs="EPSG:32064",
        operation="EPSG:15851",
        wgs84_operation="EPSG:15851",
    )
    assert to_nad27.conversion is not None
    assert to_nad27.conversion.operation.authority_code == "EPSG:15851"
    assert to_nad27.wgs84_conversion is not None
    assert to_nad27.wgs84_conversion.operation.authority_code == "EPSG:15851"
    assert to_nad27.wgs84_corners == explicit_to_nad27.wgs84_corners

    # Both steps apply the one transformation, so a one-shot iterable must work.
    from_iterator = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:32615",
        target_crs="EPSG:32064",
        transformation=iter(["EPSG:15851"]),
    )
    assert from_iterator.wgs84_conversion is not None
    assert from_iterator.wgs84_conversion.operation.authority_code == "EPSG:15851"
    assert from_iterator.wgs84_corners == to_nad27.wgs84_corners

    no_wgs84 = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:32615",
        target_crs="EPSG:32064",
        transformation="EPSG:15851",
        wgs84=False,
    )
    assert no_wgs84.conversion is not None
    assert no_wgs84.conversion.operation.authority_code == "EPSG:15851"
    assert no_wgs84.wgs84_conversion is None

    # Explicit transformation overrides a bound target consistently in both steps.
    override_bound = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:32615",
        target_crs=BLM_14N,
        transformation="EPSG:1173",
    )
    assert override_bound.conversion is not None
    assert override_bound.conversion.operation.authority_code == "EPSG:1173"
    assert override_bound.wgs84_conversion is not None
    assert override_bound.wgs84_conversion.operation.authority_code == "EPSG:1173"

    to_wgs84 = convert_bin_grid(
        ACCEPTANCE,
        "EPSG:26715",
        target_crs="EPSG:32615",
        transformation="EPSG:15851",
    )
    assert to_wgs84.conversion is not None
    assert to_wgs84.conversion.operation.authority_code == "EPSG:15851"
    assert to_wgs84.wgs84_conversion is not None
    assert to_wgs84.wgs84_conversion.operation.route is OperationRoute.PROJ_DEFAULT


def test_transformation_between_two_non_wgs84_datums() -> None:
    corners = _north_sea_grid()
    etrs89_bound = BoundCRS(
        CRS.from_epsg(25831),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", 1149),
    )

    with_bound_target = convert_bin_grid(
        corners,
        "EPSG:23031",
        target_crs=etrs89_bound,
        transformation="EPSG:1588",
    )
    assert with_bound_target.conversion is not None
    assert with_bound_target.conversion.operation.authority_code == "EPSG:1588"
    assert with_bound_target.wgs84_conversion is not None
    assert with_bound_target.wgs84_conversion.operation.route is OperationRoute.BOUND
    assert with_bound_target.wgs84_conversion.operation.authority_code == "EPSG:1149"

    without_wgs84 = convert_bin_grid(
        corners,
        "EPSG:23031",
        target_crs="EPSG:25831",
        transformation="EPSG:1588",
        wgs84=False,
    )
    assert without_wgs84.conversion is not None
    assert without_wgs84.conversion.operation.authority_code == "EPSG:1588"
    assert without_wgs84.wgs84_conversion is None

    with pytest.raises(ValueError, match="two datum changes"):
        convert_bin_grid(
            corners,
            "EPSG:23031",
            target_crs="EPSG:25831",
            transformation="EPSG:1588",
        )

    # A target bound to another non-WGS 84 datum still cannot state the WGS 84 step.
    etrs89_bound_to_ed50 = BoundCRS(
        CRS.from_epsg(25831),
        CRS.from_epsg(4230),
        CoordinateOperation.from_authority("EPSG", 1588),
    )
    with pytest.raises(ValueError, match="two datum changes"):
        convert_bin_grid(
            corners,
            "EPSG:23031",
            target_crs=etrs89_bound_to_ed50,
            transformation="EPSG:1588",
        )


@pytest.mark.parametrize(
    ("crs", "kwargs", "pattern"),
    [
        pytest.param("EPSG:32615", {}, "already on WGS 84", id="wgs84-in-place"),
        pytest.param("EPSG:26715", {"wgs84": False}, "wgs84=False", id="no-steps"),
        pytest.param(
            "EPSG:32615",
            {"target_crs": "EPSG:32616"},
            "both on WGS 84",
            id="wgs84-across-zones",
        ),
        pytest.param(
            "EPSG:32615",
            {"target_crs": "EPSG:32616", "wgs84": False},
            "wgs84=False",
            id="wgs84-across-zones-no-wgs84",
        ),
        pytest.param(
            "EPSG:23031",
            {"target_crs": "EPSG:23032", "wgs84": False},
            "does not change datum",
            id="same-non-wgs84-datum-no-wgs84",
        ),
    ],
)
def test_transformation_without_a_datum_change_is_a_mistake(
    crs: str, kwargs: dict[str, Any], pattern: str
) -> None:
    with pytest.raises(ValueError, match=pattern):
        convert_bin_grid(ACCEPTANCE, crs, transformation="EPSG:15851", **kwargs)


@pytest.mark.parametrize("crs", ["EPSG:2065"], ids=["krovak-south-west"])
def test_a_projected_crs_without_easting_and_northing_axes_is_refused(crs: str) -> None:
    with pytest.raises(UnsupportedCRSError, match="east"):
        convert_bin_grid(ACCEPTANCE, crs, wgs84=False)


def test_a_refused_crs_is_a_bin_grid_and_a_geodesy_error() -> None:
    with pytest.raises(geodesy.UnsupportedCRSError) as refused:
        convert_bin_grid(ACCEPTANCE, "EPSG:4326", wgs84=False)

    assert isinstance(refused.value, BinGridError)


def _utm_15n_with_second_axis_in(unit: dict[str, Any], *, of_base: bool = False) -> CRS:
    """WGS 84 / UTM zone 15N, the second axis of it or of its base CRS in ``unit``."""
    definition = CRS.from_epsg(32615).to_json_dict()
    stated = definition["base_crs"] if of_base else definition
    stated["coordinate_system"]["axis"][1]["unit"] = unit
    definition.pop("id", None)
    definition["base_crs"].pop("id", None)
    return CRS.from_json_dict(definition)


def test_a_crs_with_easting_and_northing_in_different_units_is_refused() -> None:
    crs = _utm_15n_with_second_axis_in(
        {
            "type": "LinearUnit",
            "name": "US survey foot",
            "conversion_factor": 0.304800609601219,
        }
    )

    with pytest.raises(UnsupportedCRSError, match="US survey foot"):
        convert_bin_grid(ACCEPTANCE, crs, wgs84=False)


def test_a_geographic_crs_with_axes_in_different_units_gives_no_scale_factor() -> None:
    crs = _utm_15n_with_second_axis_in(
        {"type": "AngularUnit", "name": "grad", "conversion_factor": 0.015707963267949},
        of_base=True,
    )

    with pytest.raises(UnsupportedCRSError, match="grad"):
        convert_bin_grid(ACCEPTANCE, crs, wgs84=False)

    stated = convert_bin_grid(ACCEPTANCE, crs, scale_factor=1.0, wgs84=False)
    assert stated.parameters.scale_factor == 1.0


def test_corners_may_be_given_in_any_order_or_already_labelled() -> None:
    labelled = BinGridCorners.from_corners(ACCEPTANCE)

    shuffled = convert_bin_grid(list(reversed(ACCEPTANCE)), "EPSG:32615", wgs84=False)
    given = convert_bin_grid(labelled, "EPSG:32615", wgs84=False)

    assert shuffled.squaring == given.squaring
    assert given.input_corners is labelled


def test_result_renders_as_json() -> None:
    result = convert_bin_grid(ACCEPTANCE, "EPSG:32615", target_crs=BLM_14N)

    rendered = json.loads(json.dumps(result.to_json_dict()))

    assert rendered["converted"] is True
    assert rendered["linear_unit"] == "US survey foot"
    assert rendered["parameters"]["method_code"] == 9666
    assert len(rendered["input_corners"]) == 4
    assert len(rendered["converted_corners"]) == 4
    assert len(rendered["squared_corners"]) == 4
    assert rendered["outline"]["labels"] == ["A", "C", "D", "B", "A"]
    assert rendered["conversion"]["operation"]["applied"] == "EPSG:15851"
    assert rendered["applied_operations"] == list(result.applied_operations())


def test_result_without_conversions_renders_as_json_too() -> None:
    result = convert_bin_grid(ACCEPTANCE, "EPSG:32221", wgs84=False)

    rendered = json.loads(json.dumps(result.to_json_dict()))

    assert rendered["converted"] is False
    assert rendered["converted_corners"] is None
    assert rendered["conversion"] is None
    assert rendered["wgs84_corners"] is None
    assert rendered["wgs84_outline"] is None
    assert rendered["wgs84_conversion"] is None
    assert len(rendered["applied_operations"]) == 1
