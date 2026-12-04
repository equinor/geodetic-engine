"""Grid north local: the offsets turned and scaled onto the grid at the wellhead.

The survey's offsets are distances referenced to true north. Turning them by
the grid convergence gamma and stretching them by the point scale factor k,
both taken at the wellhead, puts them on the grid:

    E_grid = k (E cos gamma - N sin gamma)
    N_grid = k (E sin gamma + N cos gamma)

Holding gamma and k constant over the whole well is the approximation.
The projection must preserve angles locally, so that one scale factor applies
in every direction. Native axis order, directions and units are respected.
"""

from __future__ import annotations

import numpy as np

from geodetic_engine.geodesy import CoordinateReferenceSystem, UnsupportedCRSError
from geodetic_engine.welltrajectory.methods.base import (
    FloatArray,
    LocalFrame,
    Placement,
    fixed,
)


def place(offsets: FloatArray, frame: LocalFrame) -> Placement:
    """Turn by the wellhead's grid convergence and scale by its scale factor."""
    if not frame.factors.projected:
        raise UnsupportedCRSError(
            f"grid north local needs a projected CRS, and {frame.crs.name} "
            "is geographic"
        )
    if not frame.factors.conformal:
        raise UnsupportedCRSError(
            f"grid north local needs a conformal projection, and "
            f"{frame.horizontal_crs.name} does not preserve angles at the wellhead"
        )
    gamma = np.radians(frame.factors.grid_convergence[0])
    scale = float(frame.factors.scale_factor[0])
    cosine, sine = np.cos(gamma), np.sin(gamma)
    rotation = np.array([[cosine, sine], [-sine, cosine]])
    grid = scale * offsets[:, :2] @ rotation @ _grid_axes(frame.horizontal_crs)
    units = np.array(
        [
            frame.horizontal_crs.axes[index].unit_conversion_factor
            for index in frame.horizontal_crs.value_axis_order[:2]
        ]
    )
    return Placement(
        xy=frame.wellhead + grid / units,
        operations=(
            f"turned offsets onto grid north by {fixed(np.degrees(gamma), 6)} deg "
            f"and scaled by {scale:.9f}, both taken at the wellhead",
        ),
    )


def _grid_axes(crs: CoordinateReferenceSystem) -> FloatArray:
    """Map native horizontal axis directions onto grid east and north."""
    axes = [crs.axes[index] for index in crs.value_axis_order[:2]]
    east = next(
        (
            index
            for index, axis in enumerate(axes)
            if axis.direction in ("east", "west")
        ),
        None,
    )
    north = next(
        (
            index
            for index, axis in enumerate(axes)
            if axis.direction in ("north", "south")
        ),
        None,
    )
    if east is not None and north is not None and east != north:
        result = np.zeros((2, 2))
        result[0, east] = 1 if axes[east].direction == "east" else -1
        result[1, north] = 1 if axes[north].direction == "north" else -1
        return result
    if [axis.abbrev.upper() for axis in axes] == ["E", "N"]:
        return np.eye(2)
    raise UnsupportedCRSError(
        f"{crs.name} has no identifiable grid east and north axes"
    )
