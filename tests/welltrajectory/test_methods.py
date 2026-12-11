"""The four placement methods, against the geometry each one claims.

Each method is a different model of the same survey, so they are expected to
disagree, and by amounts that can be predicted: a flat tangent plane rises
above a curving ellipsoid, a step drilled deep sweeps a larger angle, a line of
constant azimuth is not a geodesic. The tests pin those amounts, which is what
distinguishes a model from a mistake.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, get_args

import numpy as np
import pytest
from pyproj import CRS, Transformer

from geodetic_engine.geodesy import (
    CoordinateOutOfRangeError,
    CoordinateReferenceSystem,
    Transformation,
    TransformationFailedError,
    UnsupportedCRSError,
    projection_factors,
)
from geodetic_engine.welltrajectory import (
    LocalFrame,
    Method,
    Survey,
    compute_trajectory,
    length_factor,
)
from geodetic_engine.welltrajectory.methods import (
    PLACEMENTS,
    MethodName,
    azimuthal_equidistant,
)

UTM31N = "EPSG:32631"
ON_CENTRAL_MERIDIAN = (500000.0, 6650000.0)  # 3 E, about 60 N
OFF_CENTRAL_MERIDIAN = (666000.0, 6660000.0)
EARTH_RADIUS = 6.39e6  # prime vertical radius near 60 N, good to 0.5 %


def _wgs84_in(unit: str) -> str:
    """WGS 84 with its angles in another unit, given as a WKT ``ANGLEUNIT``."""
    return (
        CRS("EPSG:4326")
        .to_wkt()
        .replace('ANGLEUNIT["degree",0.0174532925199433]', unit)
    )


IN_RADIANS = _wgs84_in('ANGLEUNIT["radian",1]')
IN_ARC_SECONDS = _wgs84_in('ANGLEUNIT["arc-second",4.84813681109536E-06]')


def test_the_names_editors_offer_are_the_methods() -> None:
    assert get_args(MethodName.__value__) == tuple(method.value for method in Method)
    assert set(PLACEMENTS) == set(Method)


def _xy(
    survey: Survey,
    wellhead: tuple[float, float],
    method: Method,
    *,
    crs: str = UTM31N,
    north: str = "TN",
) -> np.ndarray:
    trajectory = compute_trajectory(survey, wellhead, crs, north=north, method=method)
    return np.column_stack([trajectory.x, trajectory.y])


def test_the_frame_sits_at_the_wellhead() -> None:
    frame = LocalFrame.at(UTM31N, *ON_CENTRAL_MERIDIAN, height=25.0)

    assert frame.longitude == pytest.approx(3.0, abs=1e-12)
    assert frame.latitude == pytest.approx(59.987, abs=0.001)
    assert frame.height == 25.0
    assert frame.geographic_crs.name == "WGS 84"
    assert frame.to_crs([frame.longitude], [frame.latitude]) == pytest.approx(
        np.array([ON_CENTRAL_MERIDIAN])
    )


@pytest.mark.parametrize("method", list(Method))
@pytest.mark.parametrize(
    ("crs", "wellhead"),
    [
        (UTM31N, (500000.0, 6600000.0)),
        ("EPSG:23032", (500000.0, 6600000.0)),  # ED50 / UTM 32N
        ("EPSG:27572", (600000.0, 2200000.0)),  # NTF (Paris), grads from Paris
        ("EPSG:4230", (9.0, 60.0)),  # ED50 geographic
    ],
    ids=["wgs84", "ed50-utm", "ntf-paris", "ed50"],
)
def test_a_vertical_well_stays_under_its_wellhead(
    method: Method, crs: str, wellhead: tuple[float, float]
) -> None:
    """A datum shift, or a lost prime meridian, would move it by metres or more."""
    if method is Method.GRID_NORTH_LOCAL and crs == "EPSG:4230":
        pytest.skip("grid north local needs a projected CRS")
    survey = Survey([0, 1500, 3000], [0, 0, 0], [0, 0, 0])

    xy = _xy(survey, wellhead, method, crs=crs)

    assert xy == pytest.approx(np.array([wellhead] * 3), abs=1e-6)


def test_grid_north_local_scales_by_k_and_agrees_with_the_projection() -> None:
    """Grid distance is k times ground distance. Dividing by k, as the legacy
    service did, lands 2 (1 - k) of the reach away: 1.6 m here."""
    survey = Survey([0, 3000], [90, 90], [45, 45])
    local = _xy(survey, ON_CENTRAL_MERIDIAN, Method.GRID_NORTH_LOCAL, north="GN")
    projected = _xy(
        survey, ON_CENTRAL_MERIDIAN, Method.AZIMUTHAL_EQUIDISTANT, north="GN"
    )
    k = projection_factors(UTM31N, ON_CENTRAL_MERIDIAN).scale_factor[0]

    assert local == pytest.approx(projected, abs=1e-3)
    reach = local[-1] - np.array(ON_CENTRAL_MERIDIAN)
    divided = np.array(ON_CENTRAL_MERIDIAN) + reach / k**2
    assert np.linalg.norm(divided - projected[-1]) > 1.0


def test_grid_north_local_drifts_only_as_k_and_gamma_change_across_the_reach() -> None:
    survey = Survey([0, 500, 1500, 2500], [0, 20, 60, 70], [0, 30, 45, 50])

    local = _xy(survey, OFF_CENTRAL_MERIDIAN, Method.GRID_NORTH_LOCAL, north="GN")
    projected = _xy(
        survey, OFF_CENTRAL_MERIDIAN, Method.AZIMUTHAL_EQUIDISTANT, north="GN"
    )

    assert 1e-4 < np.abs(local - projected).max() < 0.01


def test_grid_north_local_needs_a_grid() -> None:
    frame = LocalFrame.at("EPSG:4326", 3.0, 60.0, 0.0)

    with pytest.raises(UnsupportedCRSError, match="projected"):
        PLACEMENTS[Method.GRID_NORTH_LOCAL](np.zeros((1, 3)), frame)


def test_at_the_surface_the_tangent_plane_matches_the_projection() -> None:
    """The plane leaves the ellipsoid by d^3 / 3R^2 along it, 0.2 mm at 3 km."""
    survey = Survey([0, 3000], [90, 90], [90, 90])

    enu = _xy(survey, ON_CENTRAL_MERIDIAN, Method.ENU, north="TN")
    projected = _xy(
        survey, ON_CENTRAL_MERIDIAN, Method.AZIMUTHAL_EQUIDISTANT, north="TN"
    )

    assert enu == pytest.approx(projected, abs=1e-3)


@pytest.mark.parametrize("method", [Method.ENU, Method.LMP])
def test_a_step_drilled_deep_lands_further_out(method: Method) -> None:
    """3 km north at 3 km TVD: outward by reach * TVD / R, 1.41 m."""
    survey = Survey([0, 3000, 3000.001, 6000], [0, 0, 90, 90], [0, 0, 0, 0])

    shifted = _xy(survey, ON_CENTRAL_MERIDIAN, method, north="TN")
    projected = _xy(
        survey, ON_CENTRAL_MERIDIAN, Method.AZIMUTHAL_EQUIDISTANT, north="TN"
    )

    east, north = shifted[-1] - projected[-1]
    assert east == pytest.approx(0.0, abs=1e-3)
    assert north == pytest.approx(3000 * 3000 / EARTH_RADIUS, rel=0.01)


def test_lmp_holds_each_steps_azimuth_against_its_own_meridian() -> None:
    """Due east at 60 N, LMP follows the parallel while the projection follows
    the geodesic, which bends south of it by d^2 tan(phi) / 2N."""
    survey = Survey([0, 3000], [90, 90], [90, 90])
    latitude = LocalFrame.at(UTM31N, *ON_CENTRAL_MERIDIAN, 0.0).latitude

    lmp = _xy(survey, ON_CENTRAL_MERIDIAN, Method.LMP, north="TN")
    projected = _xy(
        survey, ON_CENTRAL_MERIDIAN, Method.AZIMUTHAL_EQUIDISTANT, north="TN"
    )

    expected = 3000**2 * np.tan(np.radians(latitude)) / (2 * EARTH_RADIUS)
    assert (lmp - projected)[-1, 1] == pytest.approx(expected, rel=0.01)


def test_the_methods_agree_closely_on_a_short_well() -> None:
    survey = Survey([0, 500, 1500, 2500], [0, 20, 60, 70], [0, 30, 45, 50])
    reference = _xy(survey, ON_CENTRAL_MERIDIAN, Method.AZIMUTHAL_EQUIDISTANT)

    for method in Method:
        assert np.abs(_xy(survey, ON_CENTRAL_MERIDIAN, method) - reference).max() < 0.5


def test_a_geographic_crs_gets_degrees_not_metres() -> None:
    """The legacy service added metre offsets to a longitude in degrees."""
    survey = Survey([0, 1000], [90, 90], [0, 0])

    for method in (Method.AZIMUTHAL_EQUIDISTANT, Method.ENU, Method.LMP):
        longitude, latitude = _xy(
            survey, (4.0, 58.0), method, crs="EPSG:4326", north="TN"
        )[-1]
        assert longitude == pytest.approx(4.0, abs=1e-9)
        assert latitude - 58.0 == pytest.approx(np.degrees(1000 / 6.36e6), rel=0.01)


@pytest.mark.parametrize(
    "method", [Method.AZIMUTHAL_EQUIDISTANT, Method.ENU, Method.LMP]
)
def test_a_geographic_crs_in_radians_gets_radians(method: Method) -> None:
    survey = Survey([0, 1000, 2000], [0, 30, 60], [45, 45, 45])

    degrees = _xy(survey, (2.0, 60.0), method, crs="EPSG:4326")
    radians = _xy(survey, tuple(np.radians([2.0, 60.0])), method, crs=IN_RADIANS)

    assert np.degrees(radians) == pytest.approx(degrees, abs=1e-11)


def test_a_station_past_a_pole_is_refused_in_a_geographic_crs() -> None:
    """No conversion to the CRS runs there to hold the values to its range, so
    they are held to it anyway; no points at all are none past it."""
    due_north = Survey([0, 1000], [90, 90], [0, 0])

    with pytest.raises(CoordinateOutOfRangeError, match=r"latitude 90\.00795"):
        compute_trajectory(
            due_north, (0.0, 89.999), "EPSG:4326", north="TN", method="LMP"
        )

    short_of_it = compute_trajectory(
        due_north, (0.0, 89.99), "EPSG:4326", north="TN", method="LMP"
    )
    assert len(short_of_it.interpolate([])) == 0


@pytest.mark.parametrize("value", [(float("nan"), 58.0), (4.0, float("nan"))])
def test_a_value_that_is_not_finite_is_refused_in_a_geographic_crs(
    value: tuple[float, float],
) -> None:
    """As the conversion to the CRS refused it, where one runs."""
    for crs, wellhead in (("EPSG:4326", (4.0, 58.0)), (UTM31N, (500000.0, 6600000.0))):
        frame = LocalFrame.at(crs, *wellhead, height=0.0)

        with pytest.raises(TransformationFailedError, match="finite"):
            frame.to_crs([value[0]], [value[1]])


def test_the_azimuthal_projection_is_reported_as_the_local_crs() -> None:
    survey = Survey([0, 1000], [0, 30], [0, 0])

    trajectory = compute_trajectory(
        survey, ON_CENTRAL_MERIDIAN, "EPSG:23032", north="TN"
    )

    assert trajectory.local_crs is not None
    assert trajectory.local_crs.crs.datum == trajectory.frame.geographic_crs.crs.datum
    assert "Azimuthal Equidistant" in trajectory.local_crs.name


def test_the_azimuthal_projection_is_not_looked_for_in_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is made for the wellhead, so no database defines it, and to identify
    it PROJ compares it with every projected CRS it knows."""
    identified = []
    to_authority = CRS.to_authority

    def recorded(crs: CRS, *args: Any, **options: Any) -> Any:
        identified.append(crs.name)
        return to_authority(crs, *args, **options)

    monkeypatch.setattr(CRS, "to_authority", recorded)
    # A wellhead no other test places, so that its projection is made here.
    trajectory = compute_trajectory(
        Survey([0, 1000], [0, 30], [0, 0]), (512345.0, 6612345.0), UTM31N, north="TN"
    )

    assert trajectory.local_crs is not None
    assert trajectory.local_crs.name not in identified


def test_the_azimuthal_projection_names_no_ensemble_member_without_its_id() -> None:
    """PROJ searches the database by name for each member of a datum ensemble
    that states no id, every time it reads the projection: see
    docs/workarounds.md. Where PROJ reads the datum as no ensemble, there is
    no member to state one."""
    frame = LocalFrame.at(UTM31N, *ON_CENTRAL_MERIDIAN, 0.0)

    stated = json.loads(azimuthal_equidistant.local_crs(frame).srs)["base_crs"]

    members = stated.get("datum_ensemble", {}).get("members", [])
    assert all("id" in member for member in members)


def test_another_survey_from_a_wellhead_is_placed_by_the_same_conversion() -> None:
    """The projection at a wellhead, and its conversion to the CRS, are
    resolved once for the wellhead, not once for each trajectory from it."""
    survey = Survey([0, 1000, 2000], [0, 30, 60], [0, 45, 90])
    trajectory = compute_trajectory(survey, OFF_CENTRAL_MERIDIAN, UTM31N, north="TN")

    sidetrack = compute_trajectory(
        Survey([0, 500], [0, 10], [270, 270]), OFF_CENTRAL_MERIDIAN, UTM31N, north="TN"
    )
    elsewhere = compute_trajectory(survey, ON_CENTRAL_MERIDIAN, UTM31N, north="TN")

    assert sidetrack.local_crs is trajectory.local_crs
    assert trajectory.resample(100.0).local_crs is trajectory.local_crs
    assert elsewhere.local_crs is not trajectory.local_crs


def test_a_conversion_kept_for_a_wellhead_is_kept_for_its_crs() -> None:
    """Two frames at one latitude and longitude, on one datum, are placed each
    in its own CRS, whichever was placed first."""
    offsets = np.array([[0.0, 0.0, 0.0], [300.0, 400.0, 1000.0]])
    zone_31 = LocalFrame.at(UTM31N, *OFF_CENTRAL_MERIDIAN, 0.0)
    zone_32 = replace(
        zone_31,
        horizontal_crs=CoordinateReferenceSystem.from_user_input("EPSG:32632"),
    )

    in_31 = azimuthal_equidistant.place(offsets, zone_31)
    in_32 = azimuthal_equidistant.place(offsets, zone_32)

    between = Transformer.from_crs(UTM31N, "EPSG:32632", always_xy=True)
    assert in_32.xy == pytest.approx(
        np.column_stack(between.transform(*in_31.xy.T)), abs=1e-6
    )
    assert in_32.xy[0] != pytest.approx(in_31.xy[0], abs=1.0)


@pytest.mark.parametrize("method", list(Method))
def test_points_asked_of_a_trajectory_resolve_no_conversion_again(
    method: Method, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolving a conversion takes PROJ longer than running it over a well."""
    survey = Survey([0, 1000, 2000], [0, 30, 60], [0, 45, 90])
    trajectory = compute_trajectory(
        survey, OFF_CENTRAL_MERIDIAN, UTM31N, north="TN", method=method
    )
    resolved = []
    resolve = Transformation.__init__

    def recorded(transformation: Transformation, *args: Any, **options: Any) -> None:
        resolved.append(args)
        resolve(transformation, *args, **options)

    monkeypatch.setattr(Transformation, "__init__", recorded)

    between = trajectory.interpolate([500.0, 1500.0])
    every = trajectory.resample(100.0)

    assert not resolved
    assert len(between) == 2
    assert len(every) > len(trajectory)


@pytest.mark.parametrize(
    ("crs", "wellhead", "projected"),
    [
        (UTM31N, OFF_CENTRAL_MERIDIAN, True),
        ("EPSG:27572", (600000.0, 2200000.0), True),  # NTF (Paris), in grads
        ("EPSG:4230", (9.0, 60.0), False),
        (IN_ARC_SECONDS, (9.0 * 3600, 60.0 * 3600), False),
        (IN_RADIANS, tuple(np.radians([9.0, 60.0])), False),
    ],
    ids=["projected", "grads", "geographic", "arc-seconds", "radians"],
)
@pytest.mark.parametrize("method", list(Method))
def test_the_pipelines_replay_the_placement(
    method: Method, crs: str, wellhead: tuple[float, float], projected: bool
) -> None:
    """Each pipeline reads what the one before it wrote, the first the offsets
    in metres and the last writing the CRS's own unit, whatever the
    trajectory's z_unit; a geographic CRS needs no conversion from itself, so
    states none. In radians they replay with ``radians=True``, as no end of
    any is in degrees."""
    if method is Method.GRID_NORTH_LOCAL and not projected:
        pytest.skip("grid north local needs a projected CRS")
    survey = Survey([0, 1000, 3000], [0, 40, 80], [0, 60, 90])
    trajectory = compute_trajectory(
        survey, wellhead, crs, north="TN", method=method, z_unit="ft"
    )
    runs = [Transformer.from_pipeline(text) for text in trajectory.pipelines]
    radians = crs is IN_RADIANS
    xy = np.column_stack([trajectory.x, trajectory.y])
    east, north, down = np.array(
        [trajectory.east, trajectory.north, trajectory.tvd]
    ) * length_factor(trajectory.z_unit)

    if method is Method.AZIMUTHAL_EQUIDISTANT:
        assert len(runs) == 1
        replayed = np.column_stack(runs[0].transform(east, north, radians=radians))
    elif method is Method.ENU:
        assert len(runs) == 1 + projected
        replayed = np.column_stack(
            runs[0].transform(east, north, -down, radians=radians)[:2]
        )
        if projected:
            replayed = np.column_stack(runs[1].transform(*replayed.T))
    else:
        assert len(runs) == int(projected and method is Method.LMP)
        replayed = xy
    assert replayed == pytest.approx(xy, abs=1e-9)
    assert "converted from ED50 to ED50" not in trajectory.operations


@pytest.mark.parametrize(
    ("crs", "longitude", "latitude"),
    [
        ("EPSG:2046", 15.2, -30.0),
        ("EPSG:5513", 15.0, 50.0),
        ("EPSG:32661", 20.0, 85.0),
    ],
)
@pytest.mark.parametrize("azimuth", [0.0, 45.0, 90.0])
def test_grid_north_local_respects_native_axes(
    crs: str, longitude: float, latitude: float, azimuth: float
) -> None:
    from pyproj import CRS, Transformer

    projected = CRS(crs)
    conversion = Transformer.from_crs(projected.geodetic_crs, projected, always_xy=True)
    wellhead = conversion.transform(longitude, latitude)
    finish = projected.get_geod().fwd(longitude, latitude, azimuth, 1.0)
    expected = conversion.transform(*finish[:2])
    survey = Survey([0, 1], [90, 90], [azimuth, azimuth])

    trajectory = compute_trajectory(
        survey, wellhead, projected, north="TN", method="GridNorthLocal"
    )

    assert np.array([trajectory.x[-1], trajectory.y[-1]]) == pytest.approx(
        expected, abs=1e-6
    )


@pytest.mark.parametrize("crs", ["EPSG:6933", "EPSG:3857", "EPSG:3035"])
def test_grid_north_local_refuses_angular_distortion(crs: str) -> None:
    from pyproj import CRS, Transformer

    projected = CRS(crs)
    wellhead = Transformer.from_crs(
        projected.geodetic_crs, projected, always_xy=True
    ).transform(20.0, 60.0)
    frame = LocalFrame.at(projected, *wellhead, 0.0)

    with pytest.raises(UnsupportedCRSError, match="conformal"):
        PLACEMENTS[Method.GRID_NORTH_LOCAL](np.zeros((2, 3)), frame)


@pytest.mark.parametrize(
    "method", [Method.AZIMUTHAL_EQUIDISTANT, Method.ENU, Method.LMP]
)
def test_true_azimuths_are_placed_where_the_projection_distorts_angles(
    method: Method,
) -> None:
    """The CRS changes how the positions are written, not where they are."""
    from pyproj import CRS, Transformer

    laea = CRS("EPSG:3035")
    to_laea = Transformer.from_crs(laea.geodetic_crs, laea, always_xy=True)
    survey = Survey([0, 1000, 3000], [0, 30, 60], [45, 45, 90])

    projected = compute_trajectory(
        survey, to_laea.transform(20.0, 60.0), laea, north="TN", method=method
    )
    geographic = compute_trajectory(
        survey, (20.0, 60.0), laea.geodetic_crs, north="TN", method=method
    )

    expected = np.column_stack(to_laea.transform(geographic.x, geographic.y))
    assert np.column_stack([projected.x, projected.y]) == pytest.approx(
        expected, abs=1e-6
    )
    assert projected.azimuth_true == pytest.approx(geographic.azimuth_true)
    assert np.isnan(projected.azimuth_grid).all()
    assert any("does not preserve angles" in step for step in projected.operations)


@pytest.mark.parametrize(
    ("method", "north"),
    [(Method.GRID_NORTH_LOCAL, "TN"), (Method.AZIMUTHAL_EQUIDISTANT, "GN")],
    ids=["grid-north-local", "grid-azimuths"],
)
def test_what_needs_grid_north_is_refused_where_angles_are_distorted(
    method: Method, north: str
) -> None:
    from pyproj import CRS, Transformer

    projected = CRS("EPSG:3035")
    wellhead = Transformer.from_crs(
        projected.geodetic_crs, projected, always_xy=True
    ).transform(20.0, 60.0)
    survey = Survey([0, 1000], [0, 30], [45, 45])

    with pytest.raises(UnsupportedCRSError, match="preserve angles"):
        compute_trajectory(survey, wellhead, projected, north=north, method=method)
