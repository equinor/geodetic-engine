"""Extent-aware AreaOfUse checks, operation filtering, and within_area_of_use."""

from __future__ import annotations

import json
import math

import numpy as np
import pytest

from geodetic_engine.geodesy import (
    AreaOfUse,
    CoordinateReferenceSystem,
    Transformation,
    available_operations,
)


def _codes(candidates: tuple[object, ...]) -> set[str]:
    """Every authority code referenced across candidates (single or chained)."""
    found: set[str] = set()
    for candidate in candidates:
        code = getattr(candidate, "authority_code", None)
        if code is not None:
            found.add(code)
        for ref in getattr(candidate, "references", ()):
            found.add(ref)
    return found


# -- AreaOfUse.contains and AreaOfUse.contains_points -------------------------


def test_area_of_use_contains_scalar_and_vectorized() -> None:
    norway = AreaOfUse(1.37, 56.08, 10.81, 62.01, "Norway south of 62N")
    assert norway.contains(2.5, 59.0) is True
    assert norway.contains(1.37, 56.08) is True  # boundary inclusive
    assert norway.contains(10.81, 62.01) is True
    assert norway.contains(2.5, 62.02) is False
    assert norway.contains(float("nan"), 59.0) is False

    lons = np.array([2.0, 5.0, 12.0])
    lats = np.array([58.0, 61.0, 59.0])
    mask = norway.contains_points(lons, lats)
    assert mask.dtype == np.bool_
    assert mask.tolist() == [True, True, False]
    assert norway.contains(lons, lats) is False
    assert norway.contains(lons[:2], lats[:2]) is True

    # 2D grids (such as BasinGrid node arrays) and scalar broadcasts
    grid_lon, grid_lat = np.meshgrid([2.0, 4.0], [58.0, 60.0])
    assert norway.contains_points(grid_lon, grid_lat).shape == (2, 2)
    assert norway.contains(grid_lon, grid_lat) is True
    assert norway.contains_points(np.array([2.0, 12.0]), 59.0).tolist() == [True, False]
    assert norway.contains([], []) is True
    assert norway.contains_points([], []).shape == (0,)

    with pytest.raises(ValueError, match="shapes must match"):
        norway.contains([1.0, 2.0], [59.0])


def test_area_of_use_contains_antimeridian_bounds() -> None:
    fiji = AreaOfUse(170.0, -25.0, -170.0, 15.0, "Across antimeridian")
    for lon in (170.0, 175.0, 180.0, -180.0, -175.0, -170.0):
        assert fiji.contains(lon, 0.0) is True
    for lon in (
        0.0,
        169.99,
        -169.99,
        200.0,
        -200.0,
        float("inf"),
        float("-inf"),
        float("nan"),
    ):
        assert fiji.contains(lon, 0.0) is False

    lons = np.array([175.0, -175.0, 0.0, 200.0, np.inf, np.nan])
    lats = np.zeros_like(lons)
    assert fiji.contains_points(lons, lats).tolist() == [
        True,
        True,
        False,
        False,
        False,
        False,
    ]


# -- available_operations(..., extent=...) ------------------------------------


def test_available_operations_extent_filters_projected_and_geographic() -> None:
    # North Sea offshore Norway south of 62°N in ED50 / UTM zone 31N.
    ops = available_operations(
        "EPSG:23031",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(450000.0, 6500000.0, 460000.0, 6510000.0),
    )
    codes = _codes(ops)
    assert "EPSG:1613" in codes
    assert "EPSG:1612" not in codes

    # Same region in geographic ED50.
    geog_ops = available_operations(
        "EPSG:4230",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(2.0, 58.5, 3.0, 59.5),
    )
    geog_codes = {c.authority_code for c in geog_ops}
    assert "EPSG:1613" in geog_codes
    assert "EPSG:1612" not in geog_codes

    # Extent outside every ED50 regional operation yields no non-ballpark ops.
    outside = available_operations(
        "EPSG:4230",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(-120.0, -40.0, -100.0, -20.0),
    )
    assert outside == ()


def test_available_operations_extent_catches_projected_parallel_curvature() -> None:
    """All 4 corners are south of 62.01°N while x=500000 curves north of 62.01°N."""
    ops = available_operations(
        "EPSG:23031",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(450000.0, 6874456.76, 550000.0, 6875600.0),
    )
    codes = _codes(ops)
    assert "EPSG:1613" not in codes
    assert "EPSG:1612" not in codes
    assert "EPSG:1311" in codes


def test_available_operations_extent_normalizes_grads_radians_and_prime_meridian() -> (
    None
):
    # ED50 geographic WKT in grads (~2..3°E, 59..59.5°N = ~65.5..66.1 grad).
    ed50_grad_wkt = (
        'GEOGCS["ED50_grad",DATUM["European_Datum_1950",'
        'SPHEROID["International 1924",6378388,297]],PRIMEM["Greenwich",0],'
        'UNIT["grad",0.015707963267948967]]'
    )
    grad_ops = available_operations(
        ed50_grad_wkt,
        "EPSG:4326",
        allow_ballpark=False,
        extent=(2.0 / 0.9, 59.0 / 0.9, 3.0 / 0.9, 59.5 / 0.9),
    )
    grad_codes = _codes(grad_ops)
    assert "EPSG:1613" in grad_codes
    assert "EPSG:1612" not in grad_codes

    # Projected CRS whose base geographic CRS is in grads.
    ed50_proj_grad_wkt = (
        'PROJCS["ED50_TM_gradbase",GEOGCS["ED50_grad",DATUM["European_Datum_1950",'
        'SPHEROID["International 1924",6378388,297]],PRIMEM["Greenwich",0],'
        'UNIT["grad",0.015707963267948967]],PROJECTION["Transverse_Mercator"],'
        'PARAMETER["latitude_of_origin",0],PARAMETER["central_meridian",3],'
        'PARAMETER["scale_factor",0.9996],PARAMETER["false_easting",500000],'
        'PARAMETER["false_northing",0],UNIT["metre",1]]'
    )
    proj_grad_ops = available_operations(
        ed50_proj_grad_wkt,
        "EPSG:4326",
        allow_ballpark=False,
        extent=(500000.0, 6500000.0, 520000.0, 6520000.0),
    )
    assert "EPSG:1613" in _codes(proj_grad_ops)

    # ED50 geographic WKT in radians (~2..3°E, 59..59.5°N).
    ed50_rad_wkt = (
        'GEOGCS["ED50_rad",DATUM["European_Datum_1950",'
        'SPHEROID["International 1924",6378388,297]],PRIMEM["Greenwich",0],'
        'UNIT["radian",1]]'
    )
    rad_ops = available_operations(
        ed50_rad_wkt,
        "EPSG:4326",
        allow_ballpark=False,
        extent=(
            math.radians(2.0),
            math.radians(59.0),
            math.radians(3.0),
            math.radians(59.5),
        ),
    )
    rad_codes = _codes(rad_ops)
    assert "EPSG:1613" in rad_codes
    assert "EPSG:1612" not in rad_codes

    # NTF (Paris) in grads (EPSG:4807): 0..1 grad E of Paris, 55..56 grad N
    # (= ~2.34..3.24°E Greenwich, 49.5..50.4°N -> inside EPSG:8094).
    paris_ops = available_operations(
        "EPSG:4807",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(0.0, 55.0, 1.0, 56.0),
    )
    assert "EPSG:8094" in _codes(paris_ops)

    # Projected NTF (Paris) / Lambert zone II (EPSG:27572) in France:
    # PROJ decomposes into Inverse Lambert (18082) + Paris->Greenwich (1763) + NTF->WGS84 (1193).
    lambert_ops = available_operations(
        "EPSG:27572",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(590000.0, 2390000.0, 610000.0, 2410000.0),
    )
    assert {"EPSG:1763", "EPSG:1193"} <= _codes(lambert_ops)
    # Far outside France -> excluded.
    assert (
        available_operations(
            "EPSG:27572",
            "EPSG:4326",
            allow_ballpark=False,
            extent=(590000.0, 100000.0, 610000.0, 120000.0),
        )
        == ()
    )


def test_available_operations_extent_antimeridian_and_validation() -> None:
    # Fiji 1986 (EPSG:4720 -> EPSG:4326) has real antimeridian-crossing areas of use:
    # EPSG:15876 covers (176.81, -20.81, -178.15, -12.42);
    # EPSG:15877 covers (176.81, -19.22, -179.77, -16.10).
    tight = available_operations(
        "EPSG:4720",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(177.5, -18.5, -179.8, -16.5),
    )
    assert {"EPSG:15876", "EPSG:15877"} <= _codes(tight)

    wider = available_operations(
        "EPSG:4720",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(177.5, -20.0, -178.5, -14.0),
    )
    assert "EPSG:15876" in _codes(wider)
    assert "EPSG:15877" not in _codes(wider)

    # Whole-world equatorial band must NOT falsely match Fiji's antimeridian box
    # even though both -180° and +180° corners lie inside [176.81, -178.15].
    world_band = available_operations(
        "EPSG:4720",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(-180.0, -18.0, 180.0, -17.0),
    )
    assert world_band == ()

    # Invalid extents raise ValueError.
    with pytest.raises(ValueError, match="4-tuple"):
        available_operations("EPSG:4230", "EPSG:4326", extent=(1.0, 2.0, 3.0))
    with pytest.raises(ValueError, match="finite"):
        available_operations(
            "EPSG:4230", "EPSG:4326", extent=(1.0, 2.0, float("nan"), 4.0)
        )
    with pytest.raises(ValueError, match="ymin"):
        available_operations("EPSG:4230", "EPSG:4326", extent=(1.0, 60.0, 2.0, 59.0))
    with pytest.raises(ValueError, match="xmin"):
        available_operations(
            "EPSG:23031", "EPSG:4326", extent=(500000.0, 6500000.0, 450000.0, 6510000.0)
        )
    with pytest.raises(ValueError, match="geographic or projected"):
        available_operations("EPSG:3855", "EPSG:4979", extent=(0.0, 0.0, 1.0, 1.0))


@pytest.mark.parametrize(
    "source,extent",
    [
        (4230, (60, 120, 61, 121)),
        (4807, (0, 99, 1, 101)),
        (4326, (360, 0, 361, 1)),
        (32631, (20000000, 450000, 20010000, 460000)),
    ],
)
def test_unconvertible_extent_raises(
    source: int, extent: tuple[int, int, int, int]
) -> None:
    with pytest.raises(ValueError, match="extent"):
        available_operations(source, 4326, extent=extent)


# -- Transformation & Result area_of_use / within_area_of_use -----------------


def test_transformation_and_results_within_area_of_use() -> None:
    tfm = Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1613")
    assert tfm.area_of_use is not None
    assert tfm.area_of_use == tfm.operation.area_of_use
    assert tfm.area_of_use.bounds == pytest.approx((1.37, 56.08, 10.81, 62.01))

    # Pre-transform source checks (points and curved extent)
    assert tfm.within_area_of_use([450000.0, 460000.0], [6500000.0, 6510000.0]) is True
    assert tfm.within_area_of_use([500000.0], [7000000.0]) is False
    assert (
        tfm.within_area_of_use(extent=(450000.0, 6500000.0, 460000.0, 6510000.0))
        is True
    )
    # Curved top edge exceeds 62.01°N at x=500000 -> False!
    assert (
        tfm.within_area_of_use(extent=(450000.0, 6874456.76, 550000.0, 6875600.0))
        is False
    )

    # Post-transform checks on ArrayTransformationResult & TransformationResult
    arr_in = tfm.transform_arrays([450000.0, 460000.0], [6500000.0, 6510000.0])
    assert arr_in.within_area_of_use is True
    assert arr_in.to_result().within_area_of_use is True
    assert arr_in.metadata_json_dict()["operation"]["area_of_use"] == {
        "name": tfm.area_of_use.name,
        "west": tfm.area_of_use.west,
        "south": tfm.area_of_use.south,
        "east": tfm.area_of_use.east,
        "north": tfm.area_of_use.north,
    }

    arr_out = tfm.transform_arrays([500000.0], [7000000.0])
    assert arr_out.within_area_of_use is False
    assert arr_out.to_result().within_area_of_use is False

    arr_empty = tfm.transform_arrays([], [])
    assert arr_empty.within_area_of_use is None
    assert arr_empty.to_result().within_area_of_use is None

    with pytest.raises(ValueError, match="either source coordinates"):
        tfm.within_area_of_use()
    with pytest.raises(ValueError, match="either source coordinates"):
        tfm.within_area_of_use(
            [450000.0], [6500000.0], extent=(450000.0, 6500000.0, 460000.0, 6510000.0)
        )


def test_within_area_of_use_for_projected_grad_geocentric_and_vertical_targets() -> (
    None
):
    # Projected target (EPSG:32631) normalizes back to Greenwich degrees cleanly.
    to_utm = Transformation("EPSG:4230", "EPSG:32631", operation="EPSG:1612")
    assert to_utm.transform_arrays([4.0], [63.5]).within_area_of_use is True
    assert to_utm.transform_arrays([4.0], [58.0]).within_area_of_use is False

    # Non-Greenwich grad target (EPSG:4807 NTF Paris grads).
    to_paris = Transformation("EPSG:4326", "EPSG:4807", operation="EPSG:8094")
    assert to_paris.transform_arrays([2.5], [48.8]).within_area_of_use is True
    assert to_paris.transform_arrays([20.0], [60.0]).within_area_of_use is False

    # Geocentric target (EPSG:4978, 3D Cartesian).
    to_ecef = Transformation("EPSG:4230", "EPSG:4978", operation="EPSG:1613")
    assert to_ecef.transform_arrays([3.0], [59.0], [100.0]).within_area_of_use is True
    assert to_ecef.transform_arrays([3.0], [65.0], [100.0]).within_area_of_use is False

    # Vertical-only target (no horizontal position) returns None.
    to_vert = Transformation("EPSG:4979", "EPSG:3855", operation="EPSG:3858")
    assert (
        to_vert.transform_arrays([-144.0], [72.0], [548.4]).within_area_of_use is None
    )

    # Unambiguous WGS 84 projected CRS with an antimeridian-crossing Pacific
    # area of use (EPSG:3832) transforms out-of-zone points cleanly and reports
    # within_area_of_use=False.
    pdc = Transformation("EPSG:3832", "EPSG:4326")
    assert pdc.area_of_use is not None and pdc.area_of_use.west > pdc.area_of_use.east
    assert pdc.within_area_of_use([-16700000.0], [-1950000.0]) is False
    assert pdc.transform_arrays([-16700000.0], [-1950000.0]).within_area_of_use is False


def test_esri_batch_bounds_feeds_extent_operation_selection() -> None:
    """Selected-feature EsriBatch.bounds filters operations without full layer extent."""
    from geodetic_engine.geodesy.geometry import read_esri_batch

    # Full extent spans far south of Europe -> no covering non-ballpark op.
    assert (
        available_operations(
            "EPSG:23031",
            "EPSG:4326",
            allow_ballpark=False,
            extent=(450000.0, -4000000.0, 460000.0, 7410000.0),
        )
        == ()
    )

    # Selected North Sea subset -> batch.bounds selects EPSG:1613 and transforms.
    subset = read_esri_batch(
        [{"paths": [[[450000.0, 6500000.0], [460000.0, 6510000.0]]]}],
        crs="EPSG:23031",
    )
    assert subset.bounds == (450000.0, 6500000.0, 460000.0, 6510000.0)
    ops = available_operations(
        "EPSG:23031", "EPSG:4326", allow_ballpark=False, extent=subset.bounds
    )
    assert "EPSG:1613" in _codes(ops)
    moved = subset.transform(
        Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1613")
    )
    assert moved.within_area_of_use is True


def test_analytic_geographic_extent_0_360_3d_projected_and_numpy_scalars() -> None:
    import pyproj

    from geodetic_engine.geodesy import CoordinateReferenceSystem
    from geodetic_engine.geodesy._extent import extent_predicate

    # Analytic geographic longitude interval catches uncovered gaps between samples:
    # AreaOfUse(10, -10, 0, 10) omits (0°, 10°), which 17 evenly spaced samples skip!
    wgs84 = CoordinateReferenceSystem.from_user_input("EPSG:4326")
    gap_area = AreaOfUse(10.0, -10.0, 0.0, 10.0, "Missing 0..10E")
    assert extent_predicate(wgs84, (-180.0, -1.0, 180.0, 1.0))(gap_area) is False
    assert extent_predicate(wgs84, (15.0, -1.0, 355.0, 1.0))(gap_area) is True
    assert (
        extent_predicate(wgs84, (-180.0, -1.0, 180.0, 1.0))(
            AreaOfUse(-180.0, -90.0, 180.0, 90.0, "World")
        )
        is True
    )

    # 0..360° longitudes (181° == -179°, 355..359° == -5..-1°) normalize cleanly.
    fiji_ops = available_operations(
        "EPSG:4720",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(181.0, -18.0, 181.5, -17.0),
    )
    assert "EPSG:15876" in _codes(fiji_ops)
    fiji_straddle = available_operations(
        "EPSG:4720",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(179.0, -20.0, 181.0, -16.0),
    )
    assert "EPSG:15876" in _codes(fiji_straddle)
    ed50_360 = available_operations(
        "EPSG:4230",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(355.0, 56.0, 359.0, 62.0),
    )
    assert "EPSG:1311" in _codes(ed50_360)
    fiji_tfm = Transformation("EPSG:4720", "EPSG:4326", operation="EPSG:15876")
    assert fiji_tfm.within_area_of_use([181.0], [-18.0]) is True
    assert fiji_tfm.within_area_of_use(extent=(181.0, -18.0, 181.5, -17.0)) is True
    # An unconverted degree endpoint is exact, even for a circular interval.
    assert not extent_predicate(wgs84, (10.0 - 1e-14, -1.0, 20.0, 1.0))(gap_area)
    assert extent_predicate(wgs84, (-350.0 - 1e-13, -1.0, -340.0, 1.0))(gap_area)

    # 3D projected CRSs demote to 2D for horizontal extent and coverage checks.
    ed50_utm31_3d = pyproj.CRS.from_epsg(23031).to_3d()
    ops_3d = available_operations(
        ed50_utm31_3d,
        "EPSG:4979",
        allow_ballpark=False,
        extent=(450000.0, 6500000.0, 460000.0, 6510000.0),
    )
    assert "EPSG:1613" in _codes(ops_3d)
    tfm_3d = Transformation(ed50_utm31_3d, "EPSG:4979", operation="EPSG:1613")
    assert (
        tfm_3d.within_area_of_use(extent=(450000.0, 6500000.0, 460000.0, 6510000.0))
        is True
    )
    assert tfm_3d.within_area_of_use([450000.0], [6500000.0], [100.0]) is True
    assert (
        tfm_3d.transform_arrays([450000.0], [6500000.0], [100.0]).within_area_of_use
        is True
    )
    # 3D WGS 84 UTM also evaluates without raising a width-validation error.
    utm31_3d = pyproj.CRS.from_epsg(32631).to_3d()
    available_operations(
        utm31_3d, "EPSG:4979", extent=(450000.0, 6500000.0, 460000.0, 6510000.0)
    )
    assert (
        Transformation("EPSG:4230", utm31_3d, operation="EPSG:1613")
        .transform_arrays([2.5], [59.0], [100.0])
        .within_area_of_use
        is True
    )

    # NumPy integer and float32 scalars are accepted in extent; np.bool_ is refused.
    int_bounds = np.array([450000, 6500000, 460000, 6510000], dtype=np.int64)
    f32_bounds = np.array([450000.0, 6500000.0, 460000.0, 6510000.0], dtype=np.float32)
    for bounds in (int_bounds, f32_bounds):
        ops_np = available_operations(
            "EPSG:23031", "EPSG:4326", allow_ballpark=False, extent=bounds
        )
        assert "EPSG:1613" in _codes(ops_np)
    with pytest.raises(ValueError, match="finite numbers"):
        available_operations(
            "EPSG:4230",
            "EPSG:4326",
            extent=(np.bool_(True), 58.0, 3.0, 59.0),  # type: ignore[arg-type]
        )


def test_area_of_use_antimeridian_seam_equivalence() -> None:
    """±180° is equivalent on areas whose west or east boundary lies on the seam."""
    east_seam = AreaOfUse(170.0, -10.0, 180.0, 10.0, "east seam")
    assert east_seam.contains(-180.0, 0.0) is True
    assert east_seam.contains(180.0, 0.0) is True
    assert east_seam.contains_points(
        [-180.0, 180.0, 169.0], [0.0, 0.0, 0.0]
    ).tolist() == [
        True,
        True,
        False,
    ]
    west_seam = AreaOfUse(-180.0, -10.0, -170.0, 10.0, "west seam")
    assert west_seam.contains(180.0, 0.0) is True
    assert west_seam.contains(-180.0, 0.0) is True
    assert west_seam.contains_points(
        [180.0, -180.0, -169.0], [0.0, 0.0, 0.0]
    ).tolist() == [
        True,
        True,
        False,
    ]
    interior = AreaOfUse(170.0, -10.0, 179.0, 10.0, "not on seam")
    assert interior.contains(-180.0, 0.0) is False


def test_projected_extent_detects_narrow_longitude_gap_between_samples() -> None:
    """Continuous projected grid edges catch uncovered gaps narrower than sample step."""
    from geodetic_engine.geodesy._extent import extent_predicate

    merc = CoordinateReferenceSystem.from_user_input("EPSG:3857")
    covers = extent_predicate(
        merc, (-20037508.342789244, -100000.0, 20037508.342789244, 100000.0)
    )
    # 0..10°E gap falls strictly between the 22.5° columns of a 17x17 grid.
    assert covers(AreaOfUse(10.0, -10.0, 0.0, 10.0, "narrow gap")) is False
    assert covers(AreaOfUse(-180.0, -10.0, 180.0, 10.0, "full band")) is True


def test_within_area_of_use_unconvertible_coords_and_missing_x() -> None:
    """Unconvertible projected/geocentric points return False; missing x raises ValueError."""
    tfm_proj = Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1613")
    assert (
        tfm_proj.within_area_of_use(extent=(20000000, 450000, 20010000, 460000))
        is False
    )
    assert tfm_proj.within_area_of_use(x=[np.nan], y=[6500000.0]) is False
    assert (
        tfm_proj.within_area_of_use(x=[450000.0, np.nan], y=[6500000.0, 6500000.0])
        is False
    )

    tfm_geoc = Transformation("EPSG:4978", "EPSG:4230", operation="EPSG:1613")
    assert tfm_geoc.within_area_of_use(x=[np.nan], y=[0.0], z=[0.0]) is False

    tfm_geog = Transformation("EPSG:4230", "EPSG:4326", operation="EPSG:1613")
    with pytest.raises(ValueError, match="x must be provided"):
        tfm_geog.within_area_of_use(y=[59.0])


def test_geographic_extent_exact_inclusive_boundary_and_lat_north_lon_west() -> None:
    """Inclusive AreaOfUse bounds are not rejected by modulo drift; (N, W) axes work."""
    from geodetic_engine.geodesy._extent import (
        columns_to_greenwich_degrees,
        extent_predicate,
    )

    # Exact AreaOfUse(1.37, 56.08, 10.81, 62.01) must match without 10.81 drift.
    north_sea = AreaOfUse(1.37, 56.08, 10.81, 62.01, "North Sea")
    ed50 = CoordinateReferenceSystem.from_user_input("EPSG:4230")
    assert extent_predicate(ed50, (1.37, 56.08, 10.81, 62.01))(north_sea) is True
    ops = available_operations(
        "EPSG:4230",
        "EPSG:4326",
        allow_ballpark=False,
        extent=(1.37, 56.08, 10.81, 62.01),
    )
    assert "EPSG:1613" in _codes(ops)

    # Latitude-north, longitude-west geographic CRS (value_axis_order == (0, 1)).
    nw_projjson = {
        "type": "GeographicCRS",
        "name": "WGS 84 (Lat N, Lon W)",
        "datum": {
            "type": "GeodeticReferenceFrame",
            "name": "World Geodetic System 1984",
            "ellipsoid": {
                "name": "WGS 84",
                "semi_major_axis": 6378137,
                "inverse_flattening": 298.257223563,
            },
        },
        "coordinate_system": {
            "subtype": "ellipsoidal",
            "axis": [
                {
                    "name": "Geodetic latitude",
                    "abbreviation": "Lat",
                    "direction": "north",
                    "unit": "degree",
                },
                {
                    "name": "Geodetic longitude",
                    "abbreviation": "Lon",
                    "direction": "west",
                    "unit": "degree",
                },
            ],
        },
    }
    nw_crs = CoordinateReferenceSystem.from_user_input(json.dumps(nw_projjson))
    converted = columns_to_greenwich_degrees(
        nw_crs,
        (np.array([50.0], dtype=np.float64), np.array([5.0], dtype=np.float64)),
    )
    assert converted is not None
    assert converted[0].tolist() == pytest.approx([-5.0])
    assert converted[1].tolist() == pytest.approx([50.0])

    # Extent (lat_min=49, lon_w_min=4, lat_max=51, lon_w_max=6) -> [-6°E..-4°E, 49..51°N].
    covers_nw = extent_predicate(nw_crs, (49.0, 4.0, 51.0, 6.0))
    assert covers_nw(AreaOfUse(-7.0, 48.0, -3.0, 52.0, "UK west")) is True
    assert covers_nw(AreaOfUse(3.0, 48.0, 7.0, 52.0, "wrong hemisphere")) is False


@pytest.mark.parametrize(
    ("unit", "scale"),
    [("grad", 0.9), ("radian", 180.0 / math.pi), ("degree", 1.0)],
)
@pytest.mark.parametrize("meridian", [0.0, 2.25])
@pytest.mark.parametrize(
    "bounds",
    [
        (1.37, 62.01, 10.81, 65.33),
        (-10.81, -65.33, -1.37, -62.01),
        (170.17, -62.01, -170.17, 62.01),
        (-180.0, -90.0, -170.17, 90.0),
    ],
)
def test_normalized_inclusive_bounds(
    unit: str, scale: float, meridian: float, bounds: tuple[float, float, float, float]
) -> None:
    from geodetic_engine.geodesy._extent import (
        check_columns_within_area,
        extent_predicate,
    )
    from geodetic_engine.geodesy.operation import AppliedOperation, OperationRoute

    crs = CoordinateReferenceSystem.from_user_input(
        'GEOGCS["Test",DATUM["European_Datum_1950",'
        'SPHEROID["International 1924",6378388,297]],'
        f'PRIMEM["Origin",{meridian / scale}],UNIT["{unit}",{math.radians(scale)}]]'
    )
    area = AreaOfUse(*bounds, "Test")
    operation = AppliedOperation(
        None,
        None,
        None,
        "Test",
        None,
        None,
        OperationRoute.PROJ_DEFAULT,
        area_of_use=area,
    )
    west, south, east, north = bounds
    xs = [(x - meridian) / scale for x in (west, east)]
    ys = [y / scale for y in (south, north)]
    assert extent_predicate(crs, (xs[0], ys[0], xs[1], ys[1]))(area)
    assert check_columns_within_area(
        crs=crs, operation=operation, columns=(np.repeat(xs, 2), np.tile(ys, 2))
    )
    for x in xs:
        for y in ys:
            assert extent_predicate(crs, (x, y, x, y))(area)

    if unit == "degree" and meridian == 0.0:
        below = math.nextafter(south, -math.inf)
        assert not extent_predicate(crs, (west, below, east, north))(area)
        assert (
            check_columns_within_area(
                operation, crs, (np.array([west]), np.array([below]))
            )
            is False
        )

    for lon, lat in (
        (west - 1e-9, (south + north) / 2),
        (east + 1e-9, (south + north) / 2),
        (west, south - 1e-9),
        (east, north + 1e-9),
    ):
        x, y = (lon - meridian) / scale, lat / scale
        assert not extent_predicate(crs, (x, y, x, y))(area)
        assert (
            check_columns_within_area(operation, crs, (np.array([x]), np.array([y])))
            is False
        )


@pytest.mark.parametrize("reverse", [False, True])
def test_wrapped_neighbour_does_not_relax_canonical_longitudes(reverse: bool) -> None:
    transform = Transformation(4230, 32631, operation="EPSG:1612")
    area = transform.area_of_use
    assert area is not None
    for boundary, direction in ((area.east, math.inf), (area.west, -math.inf)):
        outside = math.nextafter(boundary, direction)
        for x in (boundary, outside):
            rows = [[x, 70], [357, 70]]
            if reverse:
                rows.reverse()
            assert transform.within_area_of_use(rows) == all(
                transform.within_area_of_use([row]) for row in rows
            )
            assert transform.within_area_of_use(rows) is (x == boundary)


@pytest.mark.parametrize("pole", [90.0, -90.0])
def test_only_pole_positions_ignore_longitude(pole: float) -> None:
    from dataclasses import replace

    from geodetic_engine.geodesy._extent import (
        check_columns_within_area,
        extent_predicate,
    )

    transform = Transformation(4326, 3857)
    crs = transform.source_crs
    near = math.nextafter(pole, 0)
    south, north = sorted((pole, pole * 0.9))
    area = AreaOfUse(10, south, 100, north, "polar sector")
    op = replace(transform.operation, area_of_use=area)
    assert extent_predicate(crs, (-180, pole, 180, pole))(area)
    assert not extent_predicate(crs, (0, min(pole, near), 0, max(pole, near)))(area)
    for x in (0, 357, 400):
        for y in (pole, near):
            columns = (np.array([20.0, x]), np.array([near, y]))
            assert check_columns_within_area(op, crs, columns) is (
                x != 400 and y == pole
            )
    assert not extent_predicate(crs, (0, -pole, 0, -pole))(area)


def test_crossing_extent_keeps_canonical_endpoints_exact() -> None:
    from geodetic_engine.geodesy._extent import extent_predicate

    crs = CoordinateReferenceSystem.from_user_input(4326)
    area = AreaOfUse(170, -10, -170, 10, "crossing")
    west = math.nextafter(170, -math.inf)
    east = math.nextafter(-170, math.inf)
    for w, e in ((west, -170), (170, east), (west, 190), (-190, east)):
        assert not extent_predicate(crs, (w, -1, e, 1))(area)
    assert extent_predicate(crs, (170, -1, -170, 1))(area)


def test_wrapping_one_extent_endpoint_keeps_the_other_exact() -> None:
    transform = Transformation(4230, 32631, operation="EPSG:1612")
    area = transform.area_of_use
    assert area is not None
    for west in (-3.0, 357.0):
        assert transform.within_area_of_use(extent=(west, 70, area.east, 71))
        east = math.nextafter(area.east, math.inf)
        assert not transform.within_area_of_use(extent=(west, 70, east, 71))


def test_raw_area_does_not_allow_roundoff() -> None:
    area = AreaOfUse(1.37, 62.01, 10.81, 65.33, "Test")
    below = math.nextafter(area.south, -math.inf)
    assert not area.contains(area.west, below)
    assert not area.contains_points([area.west], [below]).any()


def test_wrapped_inclusive_longitude_and_full_circle() -> None:
    from geodetic_engine.geodesy._extent import extent_predicate

    crs = CoordinateReferenceSystem.from_user_input("EPSG:4326")
    area = AreaOfUse(-10.81, -1.0, -1.37, 1.0, "Test")
    assert extent_predicate(crs, (349.19, -1.0, 358.63, 1.0))(area)
    world = extent_predicate(crs, (0.0, -1.0, 360.0, 1.0))
    assert world(AreaOfUse(-180.0, -1.0, 180.0, 1.0, "World"))
    assert not world(AreaOfUse(180.0, -1.0, -180.0, 1.0, "Seam"))


def test_projected_extent_catches_subgrid_latitude_peak_between_columns() -> None:
    """Boundary extremum refinement catches EPSG:23031 central-meridian latitude bulge."""
    from geodetic_engine.geodesy._extent import extent_predicate

    utm31 = CoordinateReferenceSystem.from_user_input("EPSG:23031")
    north_sea = AreaOfUse(1.37, 56.08, 10.81, 62.01, "North Sea")
    # At x=500000, y=6875460.527 reaches ~62.01001°N > 62.01°N between coarse columns.
    bulging = (430000.0, 6874460.527, 560000.0, 6875460.527)
    assert extent_predicate(utm31, bulging)(north_sea) is False
    ops_out = available_operations(
        "EPSG:23031", "EPSG:4326", allow_ballpark=False, extent=bulging
    )
    assert "EPSG:1613" not in _codes(ops_out)

    # Shifting 10 m south keeps even the x=500000 peak strictly inside <= 62.01°N.
    inside = (430000.0, 6874450.0, 560000.0, 6875450.0)
    assert extent_predicate(utm31, inside)(north_sea) is True
    ops_in = available_operations(
        "EPSG:23031", "EPSG:4326", allow_ballpark=False, extent=inside
    )
    assert "EPSG:1613" in _codes(ops_in)


def test_projected_extent_boundary_vs_interior_pole() -> None:
    """Boundary poles do not require 360° longitude; strictly interior poles do."""
    from geodetic_engine.geodesy._extent import extent_predicate

    polar = CoordinateReferenceSystem.from_user_input("EPSG:3413")
    # Single point at the North Pole (0, 0) lies inside any area reaching 90°N.
    pole_pt = extent_predicate(polar, (0.0, 0.0, 0.0, 0.0))
    assert pole_pt(AreaOfUse(-90.0, 80.0, 180.0, 90.0, "270 deg polar")) is True
    assert pole_pt(AreaOfUse(10.0, 80.0, 100.0, 90.0, "90 deg polar")) is True
    assert pole_pt(AreaOfUse(-180.0, 0.0, 180.0, 85.0, "misses pole")) is False

    # Quadrant touching the North Pole at its corner spans 90° (45°E..135°E in 3413).
    quad = extent_predicate(polar, (0.0, 0.0, 100000.0, 100000.0))
    assert quad(AreaOfUse(40.0, 85.0, 140.0, 90.0, "quadrant")) is True
    assert quad(AreaOfUse(-180.0, 85.0, 0.0, 90.0, "wrong hemisphere")) is False

    # Extent strictly enclosing the North Pole requires all 360° of longitude.
    enclosed = extent_predicate(polar, (-100000.0, -100000.0, 100000.0, 100000.0))
    assert enclosed(AreaOfUse(-90.0, 80.0, 180.0, 90.0, "270 deg polar")) is False
    assert enclosed(AreaOfUse(-180.0, 80.0, 180.0, 90.0, "full polar")) is True


def test_intersect_areas_supports_antimeridian_crossing_boxes() -> None:
    """intersect_areas returns a single box for circular intersections when representable."""
    from geodetic_engine.geodesy._extent import intersect_areas

    fiji = AreaOfUse(177.0, -21.0, -177.0, -15.0, "Fiji")
    world = AreaOfUse(-180.0, -90.0, 180.0, 90.0, "World")
    wider = AreaOfUse(175.0, -25.0, -175.0, -10.0, "SW Pacific")
    west_side = AreaOfUse(170.0, -30.0, 180.0, 0.0, "West of seam")
    east_side = AreaOfUse(-180.0, -30.0, -170.0, 0.0, "East of seam")

    inter_world = intersect_areas([fiji, world])
    assert inter_world is not None
    assert (
        inter_world.west,
        inter_world.south,
        inter_world.east,
        inter_world.north,
    ) == (
        177.0,
        -21.0,
        -177.0,
        -15.0,
    )
    inter_self = intersect_areas([fiji, fiji])
    assert inter_self is not None and inter_self.bounds == fiji.bounds
    inter_wider = intersect_areas([fiji, wider])
    assert inter_wider is not None and inter_wider.bounds == fiji.bounds
    inter_west = intersect_areas([fiji, west_side])
    assert inter_west is not None and inter_west.bounds == (177.0, -21.0, 180.0, -15.0)
    inter_east = intersect_areas([fiji, east_side])
    assert inter_east is not None and inter_east.bounds == (
        -180.0,
        -21.0,
        -177.0,
        -15.0,
    )

    # Disconnected two-piece intersection cannot be represented as one AreaOfUse.
    assert (
        intersect_areas(
            [
                AreaOfUse(100.0, -10.0, -100.0, 10.0, "crossing"),
                AreaOfUse(-120.0, -10.0, 120.0, 10.0, "wide"),
            ]
        )
        is None
    )

    # [-180, 10] ∩ [0, 180] shares both [0, 10] and the ±180° seam (disconnected).
    assert (
        intersect_areas(
            [
                AreaOfUse(-180.0, -10.0, 10.0, 10.0, "west"),
                AreaOfUse(0.0, -10.0, 180.0, 10.0, "east"),
            ]
        )
        is None
    )
    # Shared seam connected to the interval stays a single AreaOfUse.
    connected = intersect_areas(
        [
            AreaOfUse(-180.0, -10.0, 10.0, 10.0, "a"),
            AreaOfUse(-180.0, -10.0, 20.0, 10.0, "b"),
        ]
    )
    assert connected is not None and connected.bounds == (-180.0, -10.0, 10.0, 10.0)

    # Identical inclusive bounds preserve exact floats with zero shift rounding.
    ns = AreaOfUse(1.37, 56.08, 10.81, 62.01, "North Sea")
    ns_inter = intersect_areas([ns, ns])
    assert ns_inter is not None
    assert ns_inter.west == 1.37 and ns_inter.east == 10.81
    assert ns_inter.contains(1.37, 56.08) and ns_inter.contains(10.81, 62.01)
