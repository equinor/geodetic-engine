"""What every placement method is given, and what it gives back."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from numpy.typing import ArrayLike, NDArray

from geodetic_engine.geodesy import (
    ArrayTransformationResult,
    CoordinateOutOfRangeError,
    CoordinateReferenceSystem,
    ProjectionFactors,
    TransformationFailedError,
    TransformationResult,
    projection_factors,
)
from geodetic_engine.geodesy._shared import shared_transformation

type FloatArray = NDArray[np.float64]


@dataclass(frozen=True, slots=True, eq=False)
class LocalFrame:
    """The wellhead, and the CRS and datum a trajectory is placed in.

    Built once per trajectory so that no method re-derives it.

    Attributes:
        crs: The trajectory CRS, as given.
        horizontal_crs: Its horizontal part in 2D, unwrapped from any binding;
            its coordinate values are :attr:`crs`'s horizontal ones.
        geographic_crs: The CRS's own geodetic CRS. Every method stays on this
            datum, so no datum transformation is ever applied.
        wellhead: The wellhead's ``(x, y)`` in :attr:`crs`.
        longitude: Wellhead longitude in degrees from the datum's own prime
            meridian.
        latitude: Wellhead latitude in degrees.
        height: Wellhead elevation in metres.
        factors: Grid convergence and scale factor at the wellhead.
    """

    crs: CoordinateReferenceSystem
    horizontal_crs: CoordinateReferenceSystem
    geographic_crs: CoordinateReferenceSystem
    wellhead: FloatArray
    longitude: float
    latitude: float
    height: float
    factors: ProjectionFactors

    @classmethod
    def at(cls, crs: object, x: float, y: float, height: float) -> LocalFrame:
        """Build the frame for a wellhead at ``(x, y)`` in ``crs``, ``height`` m up."""
        factors = projection_factors(crs, (x, y))
        to_degrees = _degrees_per_unit(factors.geographic_crs)
        return cls(
            crs=factors.crs,
            horizontal_crs=factors.horizontal_crs,
            geographic_crs=factors.geographic_crs,
            wellhead=np.array([x, y], dtype=np.float64),
            longitude=float(factors.longitude[0] * to_degrees[0]),
            latitude=float(factors.latitude[0] * to_degrees[1]),
            height=height,
            factors=factors,
        )

    @property
    def semi_axes(self) -> tuple[float, float]:
        """The datum ellipsoid's semi-major and semi-minor axes, in metres."""
        ellipsoid = self.geographic_crs.crs.ellipsoid
        if ellipsoid is None:
            raise ValueError(f"{self.geographic_crs.name} states no ellipsoid")
        return ellipsoid.semi_major_metre, ellipsoid.semi_minor_metre

    @property
    def horizontal_unit(self) -> float:
        """Metres, or radians if geographic, per unit of the first horizontal axis."""
        axes = self.horizontal_crs.axes
        return axes[self.horizontal_crs.value_axis_order[0]].unit_conversion_factor

    def to_crs(self, longitude: ArrayLike, latitude: ArrayLike) -> FloatArray:
        """Geographic degrees on the frame's datum, as ``(n, 2)`` CRS values."""
        return from_geographic(self.geographic(longitude, latitude), self).xy

    def geographic(self, longitude: ArrayLike, latitude: ArrayLike) -> FloatArray:
        """Degrees on the frame's datum, as ``(n, 2)`` values of its geographic CRS."""
        to_degrees = _degrees_per_unit(self.geographic_crs)
        return np.column_stack(
            [
                np.asarray(longitude, dtype=np.float64) / to_degrees[0],
                np.asarray(latitude, dtype=np.float64) / to_degrees[1],
            ]
        )


@dataclass(frozen=True, slots=True, eq=False)
class Placement:
    """Where a method put the stations.

    Attributes:
        xy: ``(n, 2)`` horizontal position of each station, in ``xy`` order
            and the trajectory CRS's own units.
        operations: What was done, in order, for provenance.
        local_crs: The local CRS the offsets were read in, if the method used
            one.
        pipelines: The PROJ pipeline of each coordinate operation run, in
            order, as :attr:`~geodetic_engine.geodesy.TransformationResult.pipeline`
            writes them; empty for a method that runs none.
    """

    xy: FloatArray
    operations: tuple[str, ...]
    local_crs: CoordinateReferenceSystem | None = None
    pipelines: tuple[str, ...] = ()


def from_geographic(
    values: FloatArray,
    frame: LocalFrame,
    *,
    operations: tuple[str, ...] = (),
    pipelines: tuple[str, ...] = (),
) -> Placement:
    """Stations at ``(n, 2)`` values of the frame's geographic CRS, in its CRS.

    The conversion to the CRS follows ``operations`` and ``pipelines``, unless
    the CRS is that geographic CRS, which leaves nothing to convert. The values
    are then held to the range that conversion would hold them to.

    Raises:
        TransformationFailedError: If a value is not finite.
        CoordinateOutOfRangeError: If a station is past a pole, or more than a
            full turn of longitude from the prime meridian.
    """
    if not frame.factors.projected:
        _require_in_range(values, frame.geographic_crs)
        return Placement(xy=values, operations=operations, pipelines=pipelines)
    # One conversion serves every well in the CRS, and every point asked of a
    # trajectory afterwards: resolving it takes longer than running it.
    conversion = shared_transformation(frame.geographic_crs, frame.horizontal_crs)
    result = conversion.transform_arrays(values)
    return Placement(
        xy=result.to_numpy(),
        operations=(
            *operations,
            f"converted from {frame.geographic_crs.name} to "
            f"{frame.horizontal_crs.name}",
        ),
        pipelines=(*pipelines, *pipelines_of(result)),
    )


def pipelines_of(
    result: TransformationResult | ArrayTransformationResult,
) -> tuple[str, ...]:
    """The pipeline a transformation ran, if PROJ can write it as one."""
    return () if result.pipeline is None else (result.pipeline,)


def _require_in_range(values: FloatArray, crs: CoordinateReferenceSystem) -> None:
    """Refuse values of a geographic CRS that are no position on the globe.

    As :class:`~geodetic_engine.geodesy.Transformation` refuses them: a value
    that is not finite, and one beyond a quarter turn of latitude or a full
    turn of longitude, in each axis's own unit.
    """
    finite = np.isfinite(values).all(axis=1)
    if not finite.all():
        point = int(np.argmin(finite))
        raise TransformationFailedError(
            f"has no finite representation in {crs.name}: "
            f"{tuple(values[point].tolist())}",
            point=point,
        )
    longitude, latitude = (crs.axes[index] for index in crs.value_axis_order[:2])
    for column, axis, turn in ((1, latitude, math.pi / 2), (0, longitude, 2 * math.pi)):
        limit = turn / axis.unit_conversion_factor
        beyond = np.abs(values[:, column]) > limit
        if np.any(beyond):
            point = int(np.argmax(beyond))
            raise CoordinateOutOfRangeError(
                f"is at {axis.name.lower()} {values[point, column]:.9g} "
                f"{axis.unit_name}, outside the valid range [-{limit:g}, "
                f"{limit:g}] for {crs.name}",
                point=point,
            )


def fixed(value: float, digits: int) -> str:
    """``value`` to ``digits`` decimals, unsigned where it rounds to zero."""
    text = f"{value:.{digits}f}"
    return text.removeprefix("-") if float(text) == 0 else text


type Place = Callable[[FloatArray, LocalFrame], Placement]
"""A placement method: ``(offsets, frame) -> Placement``.

``offsets`` is ``(n, 3)``: east, north and true vertical depth of each station
below the wellhead, in metres, referenced to true north.
"""


def _degrees_per_unit(crs: CoordinateReferenceSystem) -> tuple[float, float]:
    """Degrees per unit of a geographic CRS's longitude and latitude values."""
    order = crs.value_axis_order
    return (
        float(np.degrees(crs.axes[order[0]].unit_conversion_factor)),
        float(np.degrees(crs.axes[order[1]].unit_conversion_factor)),
    )
