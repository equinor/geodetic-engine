"""The output: positions along a wellbore, with how they were arrived at."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

import numpy as np
import pandas as pd
from numpy.typing import ArrayLike, NDArray

from geodetic_engine.geodesy import (
    ArrayTransformationResult,
    CoordinateReferenceSystem,
    ProjectionFactors,
    Transformation,
    TransformationResult,
    projection_factors,
)
from geodetic_engine.welltrajectory.methods import PLACEMENTS, LocalFrame, Method, lmp
from geodetic_engine.welltrajectory.methods.base import fixed
from geodetic_engine.welltrajectory.minimum_curvature import (
    MinimumCurvature,
    Stations,
)
from geodetic_engine.welltrajectory.survey import NorthReference, length_factor

type FloatArray = NDArray[np.float64]

# Metres per foot, near enough to tell international and US survey feet apart
# from every metric unit when choosing a dogleg severity length.
_FOOT = 0.3048


@dataclass(frozen=True, slots=True)
class HorizontalUncertainty:
    """How far an inclination-only survey's offsets may be from those it is given.

    With no azimuths the stations are given offsets of zero east and north,
    so placed below the wellhead, and the true vertical depth of a hole held
    at one azimuth throughout. No hole with these inclinations reaches
    further from below the wellhead, whichever way it turns; and none that
    stays at or below horizontal ends shallower.

    Both bounds are on the offsets minimum curvature gives, in the flat frame
    at the wellhead, as the OSDU service's are. Placing offsets in the CRS
    then adds what the method adds to any survey's: up to ``d T / R`` further
    out at reach ``d`` and depth ``T`` with ``ENU`` or ``LMP``, so 1.4 m at
    3 km and 3 km.

    Attributes:
        radius: How far that hole reaches from below the wellhead by the last
            station, as ``hypot(east, north)``: the furthest any station's
            offsets east and north may be from zero.
        tvd_correction: Its length from the first station less its true
            vertical depth, at the last station: how much shorter the
            inclinations make the depth than the hole.

    Both are in the trajectory's :attr:`~WellTrajectory.z_unit`.
    """

    radius: float
    tvd_correction: float


@dataclass(frozen=True, slots=True, eq=False)
class WellTrajectory:
    """Positions along a wellbore, with how they were arrived at.

    One array entry per point, surveyed or interpolated.

    Attributes:
        crs: The trajectory CRS.
        method: How the offsets were georeferenced in it.
        north_reference: What the survey's azimuths were measured from.
        md_unit: Unit of :attr:`md`.
        z_unit: Unit of :attr:`z`, :attr:`tvd` and the offsets.
        md: Measured depth.
        inclination: Inclination from vertical, in degrees.
        azimuth_true: Azimuth from true north, in degrees; NaN for an
            inclination-only survey.
        azimuth_grid: Azimuth from grid north, in degrees: :attr:`azimuth_true`
            turned by the grid convergence at the wellhead, with every method,
            so that azimuths given against grid north come back as given.
            Equal to :attr:`azimuth_true` in a geographic CRS, and NaN in a
            projected one that does not preserve angles at the wellhead, where
            no one convergence turns azimuths onto the grid.
        east: Offset east of the wellhead, against true north.
        north: Offset north of the wellhead, against true north.
        tvd: True vertical depth below the wellhead.
        x: First coordinate value in :attr:`crs`, in its own unit.
        y: Second coordinate value in :attr:`crs`.
        z: Elevation, ``wellhead z - tvd``.
        curvature: Dogleg per metre of MD, in radians; see :meth:`dls`.
        is_survey_station: True for a surveyed station, False for a point
            interpolated between them.
        frame: The wellhead and datum the trajectory was georeferenced on.
        model: The minimum curvature model, in metres, for interpolating.
        local_crs: The local CRS the offsets were read in, if the method used
            one.
        operations: What was done, in order.
        name: The well's name, if the input gave one; plots use it as the
            label.
        pipelines: The PROJ pipeline of each coordinate operation the
            placement ran, in order, as
            :attr:`~geodetic_engine.geodesy.TransformationResult.pipeline`
            writes them: from the local CRS to :attr:`crs`, or from the
            datum's geographic CRS to it, after the topocentric frame's for
            ``ENU``. Empty where nothing was converted, as with
            ``GridNorthLocal``. Each reads what the one before it wrote. The
            first of ``AzimuthalEquidistant`` and of ``ENU`` reads the
            offsets in metres: :attr:`east`, :attr:`north` and, as ``ENU``'s
            up, ``-tvd``, each times ``length_factor(z_unit)``. ``LMP``'s
            reads the longitude and latitude its integration gives, in the
            geographic CRS's own unit, which the trajectory does not keep;
            run backwards on :attr:`x` and :attr:`y`, it gives them back. In
            a geographic CRS in radians, replay them with ``radians=True``:
            pyproj otherwise gives degrees where ``AzimuthalEquidistant``'s
            writes radians, as
            :attr:`~geodetic_engine.geodesy.TransformationResult.pipeline`
            explains. ``ENU``'s writes them as a number, which pyproj leaves
            alone either way.
        horizontal_uncertainty: For an inclination-only survey, placed below
            the wellhead, how far its offsets east and north may be from the
            zero it is given; None for a survey with azimuths.
    """

    crs: CoordinateReferenceSystem
    method: Method
    north_reference: NorthReference
    md_unit: str
    z_unit: str
    md: FloatArray
    inclination: FloatArray
    azimuth_true: FloatArray
    azimuth_grid: FloatArray
    east: FloatArray
    north: FloatArray
    tvd: FloatArray
    x: FloatArray
    y: FloatArray
    z: FloatArray
    curvature: FloatArray
    is_survey_station: NDArray[np.bool_]
    frame: LocalFrame
    model: MinimumCurvature
    local_crs: CoordinateReferenceSystem | None
    operations: tuple[str, ...]
    name: str | None = None
    pipelines: tuple[str, ...] = ()
    horizontal_uncertainty: HorizontalUncertainty | None = None

    @property
    def factors(self) -> ProjectionFactors:
        """Grid convergence and scale factor at the wellhead."""
        return self.frame.factors

    def __len__(self) -> int:
        return len(self.md)

    @property
    def dls_length(self) -> float:
        """Default MD length of a dogleg severity, 100 in feet and 30 otherwise."""
        return 100.0 if abs(length_factor(self.md_unit) - _FOOT) < 1e-5 else 30.0

    def dls(self, per_length: float | None = None) -> FloatArray:
        """Dogleg severity in degrees per ``per_length`` of MD, in :attr:`md_unit`.

        Defaults to :attr:`dls_length`, per 100 ft or per 30 m.
        """
        length = self.dls_length if per_length is None else per_length
        return np.degrees(self.curvature) * length_factor(self.md_unit) * length

    def interpolate(self, md: ArrayLike) -> WellTrajectory:
        """The trajectory at the given measured depths, on its arcs.

        Args:
            md: Depths in :attr:`md_unit`, within the surveyed interval.
                Their order and duplicates are preserved. LMP queries are
                anchored to the original survey, not to other query points.

        Raises:
            InvalidSurveyError: If a depth is outside the surveyed interval.
        """
        depths = np.asarray(md, dtype=np.float64) * length_factor(self.md_unit)
        stations = self.model.interpolate(depths)
        note = f"interpolated {len(stations)} points on the minimum curvature arcs"
        return self._replace(stations, note)

    def resample(self, step: float, *, include_survey: bool = True) -> WellTrajectory:
        """The trajectory every ``step`` of MD, in :attr:`md_unit`.

        Args:
            step: Spacing of the points.
            include_survey: Keep the surveyed stations as well.
        """
        stations = self.model.resample(
            step * length_factor(self.md_unit), include_survey=include_survey
        )
        note = f"resampled every {step:g} {self.md_unit}: {len(stations)} points"
        return self._replace(stations, note)

    def projection_factors(self) -> ProjectionFactors:
        """Grid convergence and scale factor at every point."""
        return projection_factors(self.crs, np.column_stack([self.x, self.y]))

    def to_geographic(
        self,
        target: Any = "EPSG:4326",
        operation: Any = None,
        *,
        coordinate_epoch: float | None = None,
        heights: bool = True,
    ) -> TransformationResult:
        """Positions in another CRS, usually a geographic one.

        A datum change needs ``operation`` named, or a bound trajectory CRS,
        exactly as for :class:`~geodetic_engine.geodesy.Transformation`.

        Args:
            target: The CRS to give the positions in, WGS 84 by default.
            operation: The coordinate operation to apply, named as
                :class:`~geodetic_engine.geodesy.Transformation` takes it.
            coordinate_epoch: Decimal year the positions were observed at,
                such as ``2024.5``. Required when the operation reads it, as a
                time-dependent datum transformation does.
            heights: Give the operation each point's elevation :attr:`z`, in
                metres, as its height. A datum transformation through
                geocentric coordinates moves a point by an amount that grows
                with its height: with EPSG:1612, which rotates, a station 3 km
                deep by centimetres more than one at the surface, which is
                left out without its height. The elevation is not the
                ellipsoidal height the operation takes it for: it leaves out
                the geoid height, tens of metres. How far that moves a point
                horizontally depends on the operation: for 40 m, 0.4 mm with
                EPSG:1612 and 0.7 mm with EPSG:1133, and more with a larger
                geoid height or shift. With False, only ``x`` and ``y`` are
                transformed.

        Returns:
            The positions and their provenance, one tuple per point; see
            :meth:`to_geographic_arrays` for one array per value instead.
            With ``heights``, each point has a third value: the elevation as
            the operation leaves it, which is no ellipsoidal height on the
            target datum. A datum shift between two 2D CRSs, such as
            EPSG:1612, carries it through unchanged; an operation that does
            change it, such as a time-dependent one, changes it as if it were
            an ellipsoidal height.

        Raises:
            AmbiguousOperationError: If the CRSs are on different datums and
                no operation is named or bound.
            MissingCoordinateEpochError: If the operation reads a coordinate
                epoch and none was given.
        """
        return self.to_geographic_arrays(
            target, operation, coordinate_epoch=coordinate_epoch, heights=heights
        ).to_result()

    def to_geographic_arrays(
        self,
        target: Any = "EPSG:4326",
        operation: Any = None,
        *,
        coordinate_epoch: float | None = None,
        heights: bool = True,
    ) -> ArrayTransformationResult:
        """Positions in another CRS, as one array per value.

        What :meth:`to_geographic` gives, to the last bit and with the same
        provenance, without a Python tuple for every point: several times
        faster for a trajectory of many points, such as a resampled one. The
        arguments, and what is raised, are :meth:`to_geographic`'s.

        Returns:
            The positions and their provenance. Its ``columns`` are the first
            values, the second and, with ``heights``, the elevations as the
            operation leaves them;
            :meth:`~geodetic_engine.geodesy.ArrayTransformationResult.to_numpy`
            gives them as one row per point.
        """
        source: Any = self.crs if self.crs.dimension == 2 else self.crs.crs.to_2d()
        transformation = Transformation(source, target, operation=operation)
        columns = [self.x, self.y]
        if heights:
            columns.append(self.z * length_factor(self.z_unit))
        return transformation.transform_arrays(
            *columns, coordinate_epoch=coordinate_epoch
        )

    def to_dataframe(self) -> pd.DataFrame:
        """One row per point, with the dogleg severity at its default length."""
        return pd.DataFrame(
            {
                "md": self.md,
                "inclination": self.inclination,
                "azimuth_true": self.azimuth_true,
                "azimuth_grid": self.azimuth_grid,
                "east": self.east,
                "north": self.north,
                "tvd": self.tvd,
                "x": self.x,
                "y": self.y,
                "z": self.z,
                "dls": self.dls(),
                "is_survey_station": self.is_survey_station,
            }
        )

    def plot(self, **options: Any) -> Any:
        """A 3D plotly figure.

        See :func:`~geodetic_engine.welltrajectory.plot_trajectory` for the options.
        """
        from geodetic_engine.welltrajectory.plot import plot_trajectory

        return plot_trajectory(self, **options)

    def _replace(self, stations: Stations, note: str) -> WellTrajectory:
        # Keep how the model was made; drop the resampling and placement steps.
        source = self.operations[: self.operations.index(_model_step(self.model)) + 1]
        return _georeferenced(
            stations,
            self.frame,
            self.model,
            method=self.method,
            north=self.north_reference,
            md_unit=self.md_unit,
            z_unit=self.z_unit,
            operations=(*source, note),
            name=self.name,
            horizontal_uncertainty=self.horizontal_uncertainty,
        )


def _georeferenced(
    stations: Stations,
    frame: LocalFrame,
    model: MinimumCurvature,
    *,
    method: Method,
    north: NorthReference,
    md_unit: str,
    z_unit: str,
    operations: tuple[str, ...],
    name: str | None,
    horizontal_uncertainty: HorizontalUncertainty | None = None,
) -> WellTrajectory:
    """Georeference stations with ``method`` and state them in the caller's units.

    With a ``horizontal_uncertainty``, the survey has no azimuths, and every
    station is placed below the wellhead.
    """
    survey = model.stations
    if horizontal_uncertainty is not None:
        stations, survey = _below_wellhead(stations), _below_wellhead(survey)
    placement = (
        lmp.interpolate(stations, survey, frame)
        if method is Method.LMP
        else PLACEMENTS[method](stations.offsets, frame)
    )
    z_factor = length_factor(z_unit)
    azimuth = np.degrees(stations.azimuth)
    factors = frame.factors
    if horizontal_uncertainty is not None or not factors.conformal:
        grid = np.full_like(azimuth, np.nan)
    else:
        grid = factors.to_grid_azimuth(azimuth)
    if horizontal_uncertainty is not None:
        azimuth = np.full_like(azimuth, np.nan)
    return WellTrajectory(
        crs=frame.crs,
        method=method,
        north_reference=north,
        md_unit=md_unit,
        z_unit=z_unit,
        md=stations.md / length_factor(md_unit),
        inclination=np.degrees(stations.inclination),
        azimuth_true=azimuth,
        azimuth_grid=grid,
        east=stations.east / z_factor,
        north=stations.north / z_factor,
        tvd=stations.tvd / z_factor,
        x=placement.xy[:, 0],
        y=placement.xy[:, 1],
        z=(frame.height - stations.tvd) / z_factor,
        curvature=stations.curvature,
        is_survey_station=stations.is_survey_station,
        frame=frame,
        model=model,
        local_crs=placement.local_crs,
        operations=(*operations, *placement.operations),
        name=name,
        pipelines=placement.pipelines,
        horizontal_uncertainty=horizontal_uncertainty,
    )


def _below_wellhead(stations: Stations) -> Stations:
    offsets = stations.offsets.copy()
    offsets[:, :2] = 0.0
    return replace(stations, offsets=offsets)


def _model_step(model: MinimumCurvature) -> str:
    return f"minimum curvature over {len(model.stations.md)} survey stations"


def _describe(
    frame: LocalFrame, north: NorthReference, z_unit: str, *, azimuths: bool = True
) -> tuple[str, ...]:
    """Provenance shared by a trajectory and everything interpolated from it."""
    x, y = frame.wellhead
    height = frame.height / length_factor(z_unit)
    described = [
        f"trajectory CRS {frame.crs.authority_code or frame.crs.name}; wellhead "
        f"at ({x:.12g}, {y:.12g}), elevation {height:g} {z_unit}"
    ]
    if frame.factors.projected and frame.factors.conformal:
        described.append(
            f"grid convergence {fixed(frame.factors.grid_convergence[0], 9)} deg "
            f"and scale factor {frame.factors.scale_factor[0]:.9f} at the wellhead"
        )
    elif frame.factors.projected:
        described.append(
            f"angular distortion {frame.factors.angular_distortion[0]:.6f} deg at "
            "the wellhead: the projection does not preserve angles, so no grid "
            "azimuths are given"
        )
    if azimuths:
        described.append(
            "azimuths against grid north, turned onto true north by the grid "
            "convergence"
            if north is NorthReference.GRID
            else "azimuths against true north"
        )
    return tuple(described)
