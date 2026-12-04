"""East-north-up: the offsets as a local tangent plane at the wellhead.

The offsets are taken as coordinates in the topocentric frame at the wellhead:
east and north in the plane tangent to the ellipsoid there, up along its
normal, so a station ``TVD`` below the wellhead is at ``up = -TVD``. PROJ turns
that frame into geocentric coordinates and those into latitude and longitude,
all on the CRS's own ellipsoid, and the result is converted to the CRS.

Unlike the projection methods this keeps the frame flat as it leaves the
wellhead, so up stays the wellhead's up: a station at depth ``T`` and reach
``d`` lands ``d T / R`` further out than on the projection. The wellhead's
elevation is used as its ellipsoidal height, which it is not; an error ``dh``
in it moves a station by ``d dh / R``, 3 cm for 40 m at 5 km. The reported
elevation stays ``wellhead z - TVD`` like every other method.
"""

from __future__ import annotations

import math

import numpy as np
from pyproj import Transformer

from geodetic_engine.welltrajectory.methods.base import (
    FloatArray,
    LocalFrame,
    Placement,
    from_geographic,
)

# The angular units PROJ's unitconvert writes by name, by radians per unit. Any
# other is written as its size in radians, as PROJ writes it: pyproj turns a
# pipeline ending in "rad" back into degrees, but leaves a number alone. See
# docs/workarounds.md.
_NAMED_UNITS = {"deg": math.pi / 180, "grad": math.pi / 200}


def place(offsets: FloatArray, frame: LocalFrame) -> Placement:
    """Read the offsets in the wellhead's topocentric frame."""
    semi_major, semi_minor = frame.semi_axes
    ellipsoid = f"+a={semi_major!r} +b={semi_minor!r}"
    # Written in the geographic CRS's own unit, the pipeline gives what the
    # conversion to the CRS reads, so each recorded pipeline replays the next.
    pipeline = Transformer.from_pipeline(
        "+proj=pipeline "
        f"+step +inv +proj=topocentric +lat_0={frame.latitude!r} "
        f"+lon_0={frame.longitude!r} +h_0={frame.height!r} {ellipsoid} "
        f"+step +inv +proj=cart {ellipsoid} "
        f"+step +proj=unitconvert +xy_in=rad +xy_out={_unit(frame)}"
    )
    longitude, latitude, _ = pipeline.transform(
        offsets[:, 0], offsets[:, 1], -offsets[:, 2], errcheck=True
    )
    return from_geographic(
        np.column_stack([longitude, latitude]),
        frame,
        operations=(
            "read offsets in the topocentric frame at the wellhead, on "
            f"{frame.geographic_crs.name}'s ellipsoid, through geocentric "
            "coordinates",
        ),
        pipelines=(pipeline.definition,),
    )


def _unit(frame: LocalFrame) -> str:
    """The angular unit of the frame's geographic CRS, as unitconvert reads it.

    The unit of its first axis, as for
    :attr:`~.base.LocalFrame.horizontal_unit`: PROJ converts both horizontal
    values alike.
    """
    crs = frame.geographic_crs
    radians = crs.axes[crs.value_axis_order[0]].unit_conversion_factor
    return next(
        (
            name
            for name, size in _NAMED_UNITS.items()
            if math.isclose(radians, size, rel_tol=1e-12)
        ),
        repr(radians),
    )
