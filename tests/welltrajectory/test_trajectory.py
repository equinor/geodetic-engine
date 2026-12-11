"""Trajectories end to end: azimuth reference, units, provenance and datums."""

from __future__ import annotations

import re

import numpy as np
import pytest
from pyproj import CRS
from pyproj.crs import BoundCRS, CompoundCRS, CoordinateOperation

from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    MissingCoordinateEpochError,
    TransformationFailedError,
    UnsupportedCRSError,
)
from geodetic_engine.persistablereference import to_persistable_reference
from geodetic_engine.welltrajectory import (
    InvalidInputError,
    Method,
    MinimumCurvature,
    NorthReference,
    Survey,
    TrajectoryInput,
    Wellhead,
    compute_trajectory,
)

from .conftest import VOLVE_F1, legacy, volve_f1

UTM31N = "EPSG:32631"
OFF_CENTRAL_MERIDIAN = (666000.0, 6660000.0, 30.0)
AZIMUTH = np.array([10.0, 30.0, 45.0, 50.0])
SURVEY = Survey([0, 500, 1500, 2500], [0, 20, 60, 70], AZIMUTH)


def test_grid_azimuths_are_true_azimuths_turned_by_the_convergence() -> None:
    by_grid = compute_trajectory(SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N, north="GN")
    gamma = float(by_grid.factors.grid_convergence[0])
    turned = Survey(SURVEY.md, SURVEY.inclination, AZIMUTH + gamma)

    by_true = compute_trajectory(turned, OFF_CENTRAL_MERIDIAN, UTM31N, north="TN")

    assert gamma > 1.0
    assert by_grid.x == pytest.approx(by_true.x, abs=1e-9)
    assert by_grid.y == pytest.approx(by_true.y, abs=1e-9)
    assert by_grid.azimuth_grid == pytest.approx(AZIMUTH)
    assert by_grid.azimuth_true == pytest.approx(AZIMUTH + gamma)


def test_grid_azimuths_in_a_geographic_crs_are_refused() -> None:
    with pytest.raises(UnsupportedCRSError, match="grid north"):
        compute_trajectory(SURVEY, (4.0, 58.0), "EPSG:4326", north="GN")


@pytest.mark.parametrize(
    "method", [Method.AZIMUTHAL_EQUIDISTANT, Method.ENU, Method.LMP]
)
def test_an_out_of_range_geographic_wellhead_is_refused(method: Method) -> None:
    well = TrajectoryInput.from_arrays(
        [0, 100],
        [90, 90],
        [0, 0],
        wellhead=(6, 95),
        crs="EPSG:4326",
        north_reference="TN",
        method=method,
    )

    with pytest.raises(TransformationFailedError, match="range"):
        well.compute()


def test_depths_are_reported_below_the_wellhead_elevation() -> None:
    trajectory = compute_trajectory(SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N)

    assert trajectory.z == pytest.approx(30.0 - trajectory.tvd)
    assert trajectory.east[0] == trajectory.north[0] == trajectory.tvd[0] == 0.0


@pytest.mark.parametrize("method", list(Method))
def test_feet_and_metres_describe_the_same_hole(method: Method) -> None:
    in_feet = Survey(SURVEY.md / 0.3048, SURVEY.inclination, AZIMUTH, md_unit="ft")
    wellhead = Wellhead(666000.0, 6660000.0, 30.0 / 0.3048)

    feet = compute_trajectory(in_feet, wellhead, UTM31N, z_unit="ft", method=method)
    metres = compute_trajectory(SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N, method=method)

    assert feet.x == pytest.approx(metres.x, abs=1e-6)
    assert feet.y == pytest.approx(metres.y, abs=1e-6)
    assert feet.tvd * 0.3048 == pytest.approx(metres.tvd, abs=1e-9)
    assert feet.z * 0.3048 == pytest.approx(metres.z, abs=1e-9)
    assert feet.dls_length == 100.0
    assert metres.dls_length == 30.0
    assert feet.dls() == pytest.approx(metres.dls() * 100 * 0.3048 / 30)


def test_md_in_metres_can_report_depths_in_feet() -> None:
    feet = compute_trajectory(SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N, z_unit="ft")
    metres = compute_trajectory(SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N)

    assert feet.md == pytest.approx(metres.md)
    assert feet.tvd == pytest.approx(metres.tvd / 0.3048)
    assert feet.z[0] == pytest.approx(30.0)


@pytest.mark.parametrize("method", list(Method))
def test_resampling_and_interpolating_stay_on_the_trajectory(method: Method) -> None:
    trajectory = compute_trajectory(
        SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N, method=method, md_step=100
    )
    survey_only = compute_trajectory(
        SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N, method=method
    )

    assert len(trajectory) == 26
    kept = trajectory.is_survey_station
    assert trajectory.x[kept] == pytest.approx(survey_only.x, abs=1e-9)
    assert trajectory.y[kept] == pytest.approx(survey_only.y, abs=1e-9)

    points = survey_only.interpolate([1500, 700])
    assert points.x[0] == pytest.approx(survey_only.x[2], abs=1e-9)
    assert points.x[1] == pytest.approx(trajectory.x[trajectory.md == 700][0], abs=1e-9)
    assert "interpolated 2 points on the minimum curvature arcs" in points.operations

    listed = compute_trajectory(
        SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N, method=method, md_points=[700]
    )
    assert listed.x[listed.is_survey_station] == pytest.approx(survey_only.x, abs=1e-9)
    assert listed.y[listed.is_survey_station] == pytest.approx(survey_only.y, abs=1e-9)
    assert listed.x[~listed.is_survey_station] == pytest.approx(points.x[1], abs=1e-9)


@pytest.mark.parametrize("method", list(Method))
@pytest.mark.parametrize("depths", [[2500.0], [2500.0, 0.0, 1500.0, 2500.0], []])
def test_interpolation_preserves_query_order_and_shape(
    method: Method, depths: list[float]
) -> None:
    trajectory = compute_trajectory(SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N, method=method)

    queried = trajectory.interpolate(depths)

    indices = np.searchsorted(trajectory.md, depths)
    assert queried.md.tolist() == depths
    assert queried.x == pytest.approx(trajectory.x[indices], abs=1e-9)
    assert queried.y == pytest.approx(trajectory.y[indices], abs=1e-9)
    assert queried.z == pytest.approx(trajectory.z[indices], abs=1e-9)
    assert len(queried.to_dataframe()) == len(depths)


def test_the_provenance_says_what_was_done() -> None:
    trajectory = compute_trajectory(SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N, north="GN")

    text = " | ".join(trajectory.operations)
    assert "EPSG:32631" in text
    assert "grid convergence" in text
    assert "turned onto true north" in text
    assert "minimum curvature over 4 survey stations" in text
    assert "Azimuthal Equidistant" in text


def test_a_derived_trajectory_keeps_how_its_model_was_made() -> None:
    no_azimuth = Survey(SURVEY.md, SURVEY.inclination)
    trajectory = compute_trajectory(
        no_azimuth, OFF_CENTRAL_MERIDIAN, UTM31N, north="TN", md_step=100
    )

    twice = trajectory.resample(50).interpolate([700.0])

    steps = twice.operations
    assert (
        "the survey states no azimuth: placed below the wellhead, at the TVD of a "
        "hole held at one azimuth"
    ) in steps
    assert "minimum curvature over 4 survey stations" in steps
    assert "interpolated 1 points on the minimum curvature arcs" in steps
    assert not any(step.startswith("resampled") for step in steps)
    assert twice.horizontal_uncertainty == trajectory.horizontal_uncertainty


@pytest.mark.parametrize("method", list(Method))
def test_an_inclination_only_survey_is_placed_below_the_wellhead(
    method: Method,
) -> None:
    held = compute_trajectory(
        Survey(SURVEY.md, SURVEY.inclination, np.zeros(4)),
        OFF_CENTRAL_MERIDIAN,
        UTM31N,
        north="TN",
    )

    trajectory = compute_trajectory(
        Survey(SURVEY.md, SURVEY.inclination),
        OFF_CENTRAL_MERIDIAN,
        UTM31N,
        north="GN",
        method=method,
        md_step=500,
    )

    surveyed = trajectory.is_survey_station
    assert trajectory.x == pytest.approx(666000.0, abs=1e-6)
    assert trajectory.y == pytest.approx(6660000.0, abs=1e-6)
    assert np.all(trajectory.east == 0.0) and np.all(trajectory.north == 0.0)
    assert trajectory.tvd[surveyed] == pytest.approx(held.tvd, abs=1e-9)
    assert np.isnan(trajectory.azimuth_true).all()
    assert np.isnan(trajectory.azimuth_grid).all()
    assert held.horizontal_uncertainty is None
    uncertainty = trajectory.horizontal_uncertainty
    assert uncertainty is not None
    assert uncertainty.radius == pytest.approx(np.hypot(held.east[-1], held.north[-1]))
    assert uncertainty.tvd_correction == pytest.approx(2500.0 - held.tvd[-1])
    queried = trajectory.interpolate([700.0])
    assert (queried.x[0], queried.y[0]) == pytest.approx((666000.0, 6660000.0))


def test_no_azimuths_take_the_hole_further_than_one_held_throughout() -> None:
    """The radius bounds every station, and with inclinations at or below
    horizontal the depth is the least any azimuths give."""
    md, inclination = SURVEY.md, np.radians(SURVEY.inclination)
    placed = compute_trajectory(
        Survey(SURVEY.md, SURVEY.inclination), OFF_CENTRAL_MERIDIAN, UTM31N
    )
    in_feet = compute_trajectory(
        Survey(SURVEY.md, SURVEY.inclination), OFF_CENTRAL_MERIDIAN, UTM31N, z_unit="ft"
    )
    bound = placed.horizontal_uncertainty
    in_feet_bound = in_feet.horizontal_uncertainty
    assert bound is not None and in_feet_bound is not None
    assert in_feet_bound.radius == pytest.approx(bound.radius / 0.3048)
    assert in_feet_bound.tvd_correction == pytest.approx(bound.tvd_correction / 0.3048)

    rng = np.random.default_rng(59)
    for _ in range(500):
        turned = MinimumCurvature(md, inclination, rng.uniform(0, 2 * np.pi, 4))
        stations = turned.stations
        assert np.hypot(stations.east, stations.north).max() <= bound.radius + 1e-9
        assert stations.tvd[-1] >= placed.tvd[-1] - 1e-9


def test_an_inclination_only_survey_needs_no_grid() -> None:
    trajectory = compute_trajectory(
        Survey(SURVEY.md, SURVEY.inclination), (4.0, 58.0), "EPSG:4326", north="GN"
    )

    assert trajectory.x == pytest.approx(4.0, abs=1e-12)
    assert not any("azimuths against" in step for step in trajectory.operations)


@pytest.mark.parametrize("method", list(Method))
def test_nothing_on_a_central_meridian_reads_minus_zero(method: Method) -> None:
    trajectory = compute_trajectory(
        SURVEY, (500000.0, 6600000.0), UTM31N, north="GN", method=method
    )

    text = " | ".join(trajectory.operations)
    assert "grid convergence 0.000000000 deg" in text
    assert re.search(r"-0\.0+(?!\d)", text) is None


def test_a_vertical_inclination_only_survey_takes_nothing_off_the_depth() -> None:
    """Its TVD sums to a rounding error more than its length, never shown."""
    vertical = Survey([4.2, 254.16, 490.5, 563.08, 826.14, 844.66], [0] * 6)

    trajectory = compute_trajectory(vertical, (500000.0, 6600000.0), UTM31N)

    assert trajectory.horizontal_uncertainty is not None
    assert trajectory.horizontal_uncertainty.tvd_correction == 0.0
    assert "TVD correction 0.000 m" in " | ".join(trajectory.operations)


def test_method_and_north_reference_names_are_read_in_any_case() -> None:
    lower = compute_trajectory(
        SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N, north="gn", method="lmp"
    )

    assert lower.method is Method.LMP
    assert lower.north_reference is NorthReference.GRID


def test_a_wellhead_that_is_not_finite_is_refused() -> None:
    with pytest.raises(InvalidInputError, match="finite"):
        compute_trajectory(SURVEY, (666000.0, 6660000.0, float("nan")), UTM31N)


def test_a_survey_tied_in_below_md_0_starts_at_the_wellhead() -> None:
    tied_in = Survey([100, 200, 300], [0, 0, 10], [0, 0, 0])

    trajectory = compute_trajectory(tied_in, OFF_CENTRAL_MERIDIAN, UTM31N)

    assert trajectory.md[0] == 100.0
    assert trajectory.tvd[:2] == pytest.approx([0.0, 100.0])
    assert trajectory.z[0] == 30.0
    note = "the first station, at MD 100 m, is the wellhead"
    assert any(step.startswith(note) for step in trajectory.operations)
    assert any(
        step.startswith(note) for step in trajectory.interpolate([150]).operations
    )
    from_zero = compute_trajectory(SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N)
    assert not any("tie-in" in step for step in from_zero.operations)


def test_a_table_and_the_factors_at_every_point() -> None:
    trajectory = compute_trajectory(SURVEY, OFF_CENTRAL_MERIDIAN, UTM31N)

    table = trajectory.to_dataframe()
    factors = trajectory.projection_factors()

    assert list(table.columns[:4]) == [
        "md",
        "inclination",
        "azimuth_true",
        "azimuth_grid",
    ]
    assert len(table) == len(factors.scale_factor) == 4
    assert factors.grid_convergence[0] == pytest.approx(
        trajectory.factors.grid_convergence[0]
    )


def test_moving_to_wgs84_needs_the_datum_shift_named() -> None:
    trajectory = compute_trajectory(SURVEY, (500000.0, 6600000.0), "EPSG:23032")

    with pytest.raises(AmbiguousOperationError):
        trajectory.to_geographic()

    result = trajectory.to_geographic(operation="EPSG:1133")
    assert result.operation.authority_code == "EPSG:1133"
    assert result.count == 4


def test_the_depth_counts_in_a_datum_shift_that_rotates() -> None:
    """EPSG:1612 rotates and scales: 3 km down that moves a station by
    centimetres, which the elevation, in metres, as its height accounts for."""
    vertical = Survey([0, 3000], [0, 0], [0, 0])
    trajectory = compute_trajectory(vertical, (500000.0, 6600000.0, 30.0), "EPSG:23031")
    in_feet = compute_trajectory(
        vertical, (500000.0, 6600000.0, 30.0 / 0.3048), "EPSG:23031", z_unit="ft"
    )

    with_heights = trajectory.to_geographic(operation="EPSG:1612")
    flat = trajectory.to_geographic(operation="EPSG:1612", heights=False)

    lonlat = with_heights.coordinates.to_numpy()
    assert lonlat.shape == (2, 3)
    assert lonlat[:, 2] == pytest.approx([30.0, -2970.0])
    assert flat.coordinates.to_numpy().shape == (2, 2)
    metres = np.radians(lonlat[:, :2] - flat.coordinates.to_numpy()) * 6.39e6
    metres[:, 0] *= np.cos(np.radians(lonlat[:, 1]))
    moved = np.hypot(metres[:, 0], metres[:, 1])
    assert moved[0] < 1e-3
    assert 0.01 < moved[1] < 0.1
    assert in_feet.to_geographic(operation="EPSG:1612").coordinates.to_numpy() == (
        pytest.approx(lonlat, abs=1e-9)
    )
    none = trajectory.interpolate([]).to_geographic(operation="EPSG:1612")
    assert none.coordinates.to_numpy().shape == (0, 3)


@pytest.mark.parametrize("heights", [True, False])
def test_positions_move_as_arrays_as_they_do_as_tuples(heights: bool) -> None:
    """One array per value, without a tuple per point: the same values, in the
    same order, with the same provenance."""
    trajectory = compute_trajectory(
        SURVEY, (500000.0, 6600000.0, 30.0), "EPSG:23031", z_unit="ft"
    ).resample(250.0)

    arrays = trajectory.to_geographic_arrays(operation="EPSG:1612", heights=heights)
    tuples = trajectory.to_geographic(operation="EPSG:1612", heights=heights)

    assert len(arrays.columns) == 2 + heights
    assert arrays.count == len(trajectory)
    assert np.array_equal(arrays.to_numpy(), tuples.coordinates.to_numpy())
    provenance = tuples.to_json_dict()
    del provenance["coordinates"]
    assert arrays.metadata_json_dict() == provenance
    none = trajectory.interpolate([]).to_geographic_arrays(
        operation="EPSG:1612", heights=heights
    )
    assert none.to_numpy().shape == (0, 2 + heights)
    with pytest.raises(AmbiguousOperationError):
        trajectory.to_geographic_arrays(heights=heights)


def test_to_geographic_arrays_reuses_a_2d_source_crs_without_reidentifying_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 2D trajectory CRS was already resolved; to_2d() would rebuild it via
    WKT and trigger another database lookup on custom or ensemble CRSs."""
    custom_wkt = (
        'PROJCS["Custom_TM",GEOGCS["ED50",DATUM["European_Datum_1950",'
        'SPHEROID["International 1924",6378388,297]],PRIMEM["Greenwich",0],'
        'UNIT["degree",0.017453292519948967]],PROJECTION["Transverse_Mercator"],'
        'PARAMETER["latitude_of_origin",0],PARAMETER["central_meridian",4.5],'
        'PARAMETER["scale_factor",0.9996],PARAMETER["false_easting",500000],'
        'PARAMETER["false_northing",0],UNIT["metre",1]]'
    )
    trajectory = compute_trajectory(
        SURVEY, (500000.0, 6650000.0, 25.0), custom_wkt, north="TN"
    )
    identified: list[str] = []
    to_authority = CRS.to_authority

    def recorded(crs: CRS, *args: object, **options: object) -> object:
        identified.append(crs.name)
        return to_authority(crs, *args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(CRS, "to_authority", recorded)
    result = trajectory.to_geographic_arrays(operation="EPSG:1613")

    assert result.count == len(trajectory)
    assert "Custom_TM" not in identified


def test_a_time_dependent_datum_shift_needs_the_coordinate_epoch() -> None:
    trajectory = compute_trajectory(SURVEY, (500000.0, 7000000.0), "EPSG:7852")

    with pytest.raises(MissingCoordinateEpochError):
        trajectory.to_geographic("EPSG:9000", operation="EPSG:8049")

    early = trajectory.to_geographic(
        "EPSG:9000", operation="EPSG:8049", coordinate_epoch=2000.0
    )
    late = trajectory.to_geographic(
        "EPSG:9000", operation="EPSG:8049", coordinate_epoch=2024.5
    )
    assert early.coordinate_epoch == 2000.0
    # Australia moves about 7 cm a year: 1.7 m, some 1.5e-5 degrees, in 24.5 years.
    drift = late.coordinates.to_numpy()[:, :2] - early.coordinates.to_numpy()[:, :2]
    assert np.hypot(drift[:, 0], drift[:, 1]) == pytest.approx(1.5e-5, rel=0.2)


@pytest.mark.parametrize("compound", [False, True])
def test_a_bound_crs_names_its_own_datum_shift(compound: bool) -> None:
    bound = BoundCRS(
        CRS("EPSG:23032"), CRS("EPSG:4326"), CoordinateOperation.from_epsg(1133)
    )
    source = (
        CompoundCRS("Bound ED50 + height", [bound, CRS("EPSG:5776")])
        if compound
        else bound
    )
    representations = [source, source.to_wkt()]
    if not compound:
        representations.append(to_persistable_reference(source))
    for crs in representations:
        trajectory = compute_trajectory(SURVEY, (500000.0, 6600000.0), crs)

        named = compute_trajectory(SURVEY, (500000.0, 6600000.0), "EPSG:23032")
        assert trajectory.x == pytest.approx(named.x, abs=1e-9)
        wgs84 = trajectory.to_geographic().coordinates.to_numpy()
        expected = named.to_geographic(operation="EPSG:1133").coordinates.to_numpy()
        assert wgs84 == pytest.approx(expected, abs=1e-12)


def test_the_legacy_horizontal_well_runs_due_east_on_the_grid() -> None:
    """Horizontal from the surface, grid azimuth 90: on the grid that is a
    straight line east, stretched by the scale factor."""
    data = legacy("horizontal_well_test_data")
    rows = np.asarray(data["rows"], dtype=float)
    survey = Survey(rows[:, 0], rows[:, 2], rows[:, 1])

    for method in Method:
        trajectory = compute_trajectory(
            survey, data["reference_point"], data["crs"], north="GN", method=method
        )
        assert np.all(np.diff(trajectory.x) > 0)
        assert trajectory.tvd == pytest.approx(0.0, abs=1e-9)

    local = compute_trajectory(
        survey,
        data["reference_point"],
        data["crs"],
        north="GN",
        method="GridNorthLocal",
    )
    k = local.factors.scale_factor[0]
    assert local.y == pytest.approx(6500000.0, abs=1e-6)
    assert local.x == pytest.approx(400000.0 + k * rows[:, 0], abs=1e-6)


@pytest.mark.parametrize("method", list(Method))
def test_the_legacy_vertical_well_stays_at_its_reference(method: Method) -> None:
    data = legacy("lmp_trajectory_data_vertical_well")
    rows = np.asarray(data["rows"], dtype=float)
    survey = Survey(rows[:, 0], rows[:, 4], rows[:, 5])

    trajectory = compute_trajectory(
        survey, data["reference_point"], data["crs"], north="GN", method=method
    )

    assert trajectory.x == pytest.approx(rows[:, 1], abs=1e-6)
    assert trajectory.y == pytest.approx(rows[:, 2], abs=1e-6)
    assert trajectory.z == pytest.approx(rows[:, 3], abs=1e-9)


def test_the_legacy_lmp_table_contradicts_its_own_angles() -> None:
    """TVD over a 30 m step whose inclination never exceeds 2.5 degrees is at
    least 30 cos(2.5) = 29.97 m; TRJ_E has it drop 29.92 m. So its positions
    cannot come from the inclinations and azimuths beside them."""
    rows = np.asarray(legacy("lmp_trajectory_data_utm31n")["rows"], dtype=float)
    step = rows[21, 3] - rows[20, 3]

    assert -step < 30 * np.cos(np.radians(rows[21, 4]))


@pytest.mark.xfail(
    strict=True,
    reason=(
        "legacy defect: TRJ_E's positions are not those of its stated angles by "
        "any placement method, with either north reference"
    ),
)
@pytest.mark.parametrize("north", list(NorthReference))
def test_the_legacy_lmp_table_is_reproduced(north: NorthReference) -> None:
    data = legacy("lmp_trajectory_data_utm31n")
    rows = np.asarray(data["rows"], dtype=float)
    survey = Survey(rows[:, 0], rows[:, 4], rows[:, 5])

    trajectory = compute_trajectory(
        survey, data["reference_point"], data["crs"], north=north, method="LMP"
    )

    assert trajectory.x == pytest.approx(rows[:, 1], abs=0.02)
    assert trajectory.y == pytest.approx(rows[:, 2], abs=0.02)


@pytest.mark.parametrize(
    "method", [Method.AZIMUTHAL_EQUIDISTANT, Method.GRID_NORTH_LOCAL]
)
def test_volve_f1_reproduces_its_survey_report(method: Method) -> None:
    """A real well, to the report's rounding: MD and TVD to the centimetre,
    angles and DLS to 0.01 degree, coordinates to the millimetre."""
    report = volve_f1()
    # The survey starts at the wellhead on the seabed, 91 m below sea level.
    well = TrajectoryInput.from_csv(
        VOLVE_F1,
        wellhead=(435046.488, 6478566.687, -91.0),
        crs="EPSG:23031",
        method=method,
    )
    trajectory = well.compute()

    assert (well.name, well.north_reference) == ("F-1", NorthReference.GRID)
    assert len(trajectory) == len(report) == 100
    # The report's TVD is below the rotary table, 54.90 m above sea level.
    assert 54.90 - trajectory.z == pytest.approx(report.tvd, abs=0.005)
    assert trajectory.x == pytest.approx(report.easting, abs=0.002)
    assert trajectory.y == pytest.approx(report.northing, abs=0.002)
    assert trajectory.dls() == pytest.approx(report.dls, abs=0.005)
