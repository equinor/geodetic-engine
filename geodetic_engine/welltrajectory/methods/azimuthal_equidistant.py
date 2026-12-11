"""Azimuthal equidistant: the offsets as coordinates of a projection at the wellhead.

An azimuthal equidistant projection centred on the wellhead keeps every
distance and azimuth *from the wellhead* true. The minimum curvature offsets
are exactly that, ground distances east and north of the wellhead measured
against true north, so they are read as its easting and northing and converted
to the trajectory CRS. The projection is built on the CRS's own datum, so the
conversion is a change of projection only.

This is the default. It carries the scale factor and convergence of the
target projection implicitly and exactly, at every station rather than only
at the wellhead, and needs nothing but PROJ. Depth is ignored: the offsets
are placed on the ellipsoid, as every conventional method places them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from pyproj import CRS
from pyproj.crs import CoordinateOperation, ProjectedCRS

from geodetic_engine._referencing.database import DatabaseIdentity, database_identity
from geodetic_engine.geodesy import CoordinateReferenceSystem, Transformation
from geodetic_engine.welltrajectory.methods.base import (
    FloatArray,
    LocalFrame,
    Placement,
    fixed,
    pipelines_of,
)


def place(offsets: FloatArray, frame: LocalFrame) -> Placement:
    """Read the offsets as a wellhead-centred azimuthal equidistant projection."""
    conversion = _conversion(frame)
    local = conversion.source_crs
    result = conversion.transform_arrays(offsets[:, :2])
    return Placement(
        xy=result.to_numpy(),
        operations=(
            f"read offsets as {local.name}",
            f"converted from {local.name} to {frame.horizontal_crs.name}",
        ),
        local_crs=local,
        pipelines=pipelines_of(result),
    )


def _conversion(frame: LocalFrame) -> Transformation:
    """From the projection at the frame's wellhead to its CRS, resolved once in use.

    Making the projection and resolving its conversion takes PROJ tens of
    milliseconds, and running it microseconds. So the conversion is kept for
    the wellheads last worked at, and the points asked of a trajectory
    afterwards, or another survey from its wellhead, find it resolved.

    Shared by what it is resolved from: what the geographic and the horizontal
    CRS each are, their PROJJSON, the wellhead's latitude and longitude, and
    the active database. Not by the input either CRS was resolved from, as
    ``geodetic_engine.geodesy._shared.shared_transformation`` shares its own:
    nothing reported of the conversion states it.

    Raises:
        As :class:`~geodetic_engine.geodesy.Transformation`; a failure is not
        kept, so it is raised again the next time.
    """
    key = (
        frame.geographic_crs.crs.to_json(),
        frame.latitude,
        frame.longitude,
        frame.horizontal_crs.crs.to_json(),
        database_identity(),
    )
    return _resolved(_Origin(key, frame))


@dataclass(frozen=True, slots=True)
class _Origin:
    """The wellhead and CRSs of a conversion, equal by ``key`` alone."""

    key: tuple[Any, ...]
    frame: LocalFrame = field(compare=False)


@lru_cache(maxsize=128)
def _resolved(origin: _Origin) -> Transformation:
    crs = local_crs(origin.frame)
    # Wrapped as it is, not through from_user_input(): the projection was made
    # here, so the database defines no bound CRS for it to stand for, and
    # looking for one has PROJ compare it with every projected CRS it knows.
    return Transformation(
        CoordinateReferenceSystem(crs, crs.srs), origin.frame.horizontal_crs
    )


def local_crs(frame: LocalFrame) -> ProjectedCRS:
    """The azimuthal equidistant projection centred on the wellhead."""
    conversion = CoordinateOperation.from_json_dict(
        {
            "type": "Conversion",
            "name": "Azimuthal Equidistant at the wellhead",
            "method": {
                "name": "Azimuthal Equidistant",
                "id": {"authority": "EPSG", "code": 1125},
            },
            "parameters": [
                _parameter("Latitude of natural origin", frame.latitude, 8801),
                _parameter("Longitude of natural origin", frame.longitude, 8802),
                _parameter("False easting", 0.0, 8806, "metre"),
                _parameter("False northing", 0.0, 8807, "metre"),
            ],
        }
    )
    return ProjectedCRS(
        conversion=conversion,
        name=(
            f"{frame.geographic_crs.name} / Azimuthal Equidistant "
            f"Lat={fixed(frame.latitude, 8)} Lon={fixed(frame.longitude, 8)}"
        ),
        geodetic_crs=_base(frame.geographic_crs.crs.to_json(), database_identity()),
    )


@lru_cache(maxsize=32)
def _base(definition: str, identity: DatabaseIdentity) -> str:
    """A geographic CRS's PROJJSON as PROJ writes it once it has read it.

    PROJ workaround, see docs/workarounds.md: pyproj hands the frame a
    geographic CRS whose datum ensemble names its members without their ids,
    and PROJ then searches the database for each by name, every time it reads
    a projection on it or resolves a conversion from one. Written again by
    PROJ, the members state their ids, and the projection is the same CRS,
    read in a fraction of the time. Kept by geographic CRS and database, so
    that the search is made once for each; as text, which any thread reads
    without making it again.
    """
    return CRS.from_json(definition).to_json()


def _parameter(
    name: str, value: float, code: int, unit: str = "degree"
) -> dict[str, object]:
    return {
        "name": name,
        "value": value,
        "unit": unit,
        "id": {"authority": "EPSG", "code": code},
    }
