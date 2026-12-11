"""Normalize CRS coordinates and extents to Greenwich degrees without changing datum.

Private to :mod:`geodetic_engine.geodesy`, shared by
:func:`~geodetic_engine.geodesy.available_operations`,
:class:`~geodetic_engine.geodesy.Transformation`, and result
``within_area_of_use`` checks.

Operation and CRS :class:`~geodetic_engine.geodesy.AreaOfUse` boxes are always
stated in Greenwich decimal degrees. Checking an extent or coordinate batch in
an arbitrary source or target CRS requires:

* unwrapping compound CRSs to their horizontal part and bound CRSs to their
  underlying datum (never triggering the bound datum shift);
* undoing any map projection onto the CRS's own geographic CRS (same datum);
* converting non-degree angular units (grads, radians, etc.) and axis
  directions (west-positive / south-positive) to east/north degrees; and
* shifting non-Greenwich prime meridians (Paris, Rome, Ferro, ...) to Greenwich
  and wrapping into ``[-180, 180]``.
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import TYPE_CHECKING, Final, cast

import numpy as np
from numpy.typing import NDArray
from pyproj import CRS
from pyproj.exceptions import CRSError

from geodetic_engine._referencing.database import DatabaseIdentity, database_identity
from geodetic_engine.geodesy._crs_tools import label, longitude
from geodetic_engine.geodesy.crs import CoordinateReferenceSystem
from geodetic_engine.geodesy.operation import AppliedOperation, AreaOfUse

if TYPE_CHECKING:
    from geodetic_engine.geodesy.transformation import Transformation

type FloatArray = NDArray[np.float64]

_EXTENT_SAMPLES: Final = 17


def wrap_longitudes_180(lons: FloatArray) -> FloatArray:
    """Wrap finite longitudes into ``[-180, 180]``, keeping ``+180`` positive."""
    wrapped = (lons + 180.0) % 360.0 - 180.0
    return cast(
        "FloatArray",
        np.where((wrapped == -180.0) & (lons > 0.0), 180.0, wrapped),
    )


def _prime_meridian_degrees(crs: CRS) -> float:
    meridian = crs.prime_meridian
    if meridian is None:
        return 0.0
    return math.degrees(
        float(meridian.longitude) * float(meridian.unit_conversion_factor)
    )


def _horizontal_raw(crs: CoordinateReferenceSystem) -> CRS:
    """Horizontal CRS on its own datum, unwrapping compound and bound wrappers."""
    raw = crs.crs.sub_crs_list[0] if crs.crs.is_compound else crs.crs
    while raw.is_bound and raw.source_crs is not None:
        raw = raw.source_crs
    return raw


@lru_cache(maxsize=64)
def _same_datum_to_geog(
    raw_json: str, geog_json: str, identity: DatabaseIdentity
) -> Transformation:
    """Cached same-datum inverse projection / geocentric-to-geographic converter."""
    del identity
    from geodetic_engine.geodesy.transformation import Transformation

    src = CoordinateReferenceSystem(CRS.from_json(raw_json), raw_json)
    dst = CoordinateReferenceSystem(CRS.from_json(geog_json), geog_json)
    return Transformation(src, dst)


def _wrap_scalar_180(lon: float) -> float:
    wrapped = (lon + 180.0) % 360.0 - 180.0
    return 180.0 if wrapped == -180.0 and lon > 0.0 else wrapped


def _geog_to_greenwich_degrees(
    geog: CoordinateReferenceSystem,
    lons: FloatArray,
    lats: FloatArray,
) -> tuple[FloatArray, FloatArray]:
    """Convert geographic value-order ``(lon, lat)`` arrays to Greenwich degrees.

    Preserves a zero-copy fast path when values are already in Greenwich
    degrees within ``[-180, 180]``, while wrapping valid ``[-360, 360]``
    longitudes (such as ``0..360°`` conventions) and non-Greenwich prime
    meridians into ``[-180, 180]``.
    """
    lon_axis, lat_axis = (geog.axes[idx] for idx in geog.value_axis_order[:2])
    lon_scale = math.degrees(lon_axis.unit_conversion_factor)
    if lon_axis.direction.lower() == "west":
        lon_scale = -lon_scale
    lat_scale = math.degrees(lat_axis.unit_conversion_factor)
    if lat_axis.direction.lower() == "south":
        lat_scale = -lat_scale
    pm_deg = _prime_meridian_degrees(geog.crs)

    unit_lon = math.isclose(lon_scale, 1.0, rel_tol=0.0, abs_tol=1e-12)
    unit_lat = math.isclose(lat_scale, 1.0, rel_tol=0.0, abs_tol=1e-12)
    out_lon = lons if unit_lon else lons * lon_scale
    out_lat = lats if unit_lat else lats * lat_scale

    if pm_deg != 0.0:
        shifted = out_lon + pm_deg
        in_turn = (out_lon >= -360.0) & (out_lon <= 360.0)
        out_lon = cast(
            "FloatArray", np.where(in_turn, wrap_longitudes_180(shifted), shifted)
        )
    elif len(out_lon) and bool(np.any((out_lon < -180.0) | (out_lon > 180.0))):
        in_turn = (out_lon >= -360.0) & (out_lon <= 360.0)
        if in_turn.any():
            out_lon = cast(
                "FloatArray",
                np.where(in_turn, wrap_longitudes_180(out_lon), out_lon),
            )
    return out_lon, out_lat


def _geocentric_to_geographic_3d(raw: CRS) -> CRS | None:
    """Build the 3D geographic CRS on the same datum and prime meridian as ``raw``."""
    data = raw.to_json_dict()
    for drop in ("id", "ids", "bbox", "area", "scope", "usages"):
        data.pop(drop, None)
    data["type"] = "GeographicCRS"
    data["coordinate_system"] = {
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
                "direction": "east",
                "unit": "degree",
            },
            {
                "name": "Ellipsoidal height",
                "abbreviation": "h",
                "direction": "up",
                "unit": "metre",
            },
        ],
    }
    try:
        return CRS.from_json_dict(data)
    except CRSError:
        return None


def columns_to_greenwich_degrees(
    crs: CoordinateReferenceSystem,
    columns: tuple[FloatArray, ...],
) -> tuple[FloatArray, FloatArray] | None:
    """Convert value-order coordinate columns in ``crs`` to Greenwich degrees.

    Returns ``None`` when ``crs`` has no geographic horizontal position (for
    example, a vertical-only or engineering CRS). Never changes datum.
    """
    raw = _horizontal_raw(crs)
    if raw.is_geographic:
        if len(columns) < 2:
            return None
        geog = crs if raw is crs.crs else CoordinateReferenceSystem(raw, raw.name)
        return _geog_to_greenwich_degrees(geog, columns[0], columns[1])
    if raw.is_projected:
        if len(columns) < 2 or raw.geodetic_crs is None:
            return None
        proj_2d = raw if len(raw.axis_info) == 2 else raw.to_2d()
        geog_raw = (
            proj_2d.geodetic_crs.to_2d()
            if proj_2d.geodetic_crs is not None
            else raw.geodetic_crs.to_2d()
        )
        tfm = _same_datum_to_geog(
            proj_2d.to_json(), geog_raw.to_json(), database_identity()
        )
        rows = np.column_stack((columns[0], columns[1]))
        out_cols, _ = tfm._transform_marking_failures(rows, None)
        return _geog_to_greenwich_degrees(tfm.target_crs, out_cols[0], out_cols[1])
    if raw.is_geocentric:
        if len(columns) < 3:
            return None
        geog_3d = _geocentric_to_geographic_3d(raw)
        if geog_3d is None:
            return None
        tfm = _same_datum_to_geog(raw.to_json(), geog_3d.to_json(), database_identity())
        rows = np.column_stack((columns[0], columns[1], columns[2]))
        out_cols, _ = tfm._transform_marking_failures(rows, None)
        return _geog_to_greenwich_degrees(tfm.target_crs, out_cols[0], out_cols[1])
    return None


def _validate_extent(extent: Sequence[float]) -> tuple[float, float, float, float]:
    if isinstance(extent, str | bytes) or len(extent) != 4:
        raise ValueError(
            "extent must be a 4-tuple (xmin, ymin, xmax, ymax) in source CRS "
            "xy coordinates"
        )
    values: list[float] = []
    for item in extent:
        if isinstance(item, bool | np.bool_) or not isinstance(item, numbers.Real):
            raise ValueError(f"extent values must be finite numbers, not {item!r}")
        num = float(item)
        if not math.isfinite(num):
            raise ValueError(f"extent values must be finite numbers, not {item!r}")
        values.append(num)
    xmin, ymin, xmax, ymax = values
    if ymin > ymax:
        raise ValueError(f"extent ymin ({ymin}) must not exceed ymax ({ymax})")
    return xmin, ymin, xmax, ymax


def _geographic_extent_predicate(
    geog: CoordinateReferenceSystem,
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
) -> Callable[[AreaOfUse], bool]:
    """Exact analytic coverage test for a geographic extent against ``AreaOfUse``."""
    lon_axis, lat_axis = (geog.axes[idx] for idx in geog.value_axis_order[:2])
    lon_scale = math.degrees(lon_axis.unit_conversion_factor)
    west_positive = lon_axis.direction.lower() == "west"
    if west_positive:
        lon_scale = -lon_scale
    lat_scale = math.degrees(lat_axis.unit_conversion_factor)
    if lat_axis.direction.lower() == "south":
        lat_scale = -lat_scale
    pm_deg = _prime_meridian_degrees(geog.crs)

    lat0 = ymin * lat_scale
    lat1 = ymax * lat_scale
    s_lat, n_lat = (lat0, lat1) if lat0 <= lat1 else (lat1, lat0)

    if west_positive:
        # West-positive increases westward, so [xmin, xmax] runs eastwards from
        # xmax (western edge) to xmin (eastern edge).
        w_deg = xmax * lon_scale
        e_deg = xmin * lon_scale
    else:
        w_deg = xmin * lon_scale
        e_deg = xmax * lon_scale

    if abs(w_deg) > 360.0 or abs(e_deg) > 360.0:
        return lambda _area: False

    if w_deg <= e_deg:
        b_span = e_deg - w_deg
    else:
        # Antimeridian-crossing geographic extent (xmin > xmax in east-positive).
        b_span = (e_deg - w_deg) % 360.0
        if b_span == 0.0:
            b_span = 360.0

    w_greenwich = _wrap_scalar_180(w_deg + pm_deg)
    e_greenwich = _wrap_scalar_180(w_deg + pm_deg + b_span)

    def _covers(area: AreaOfUse) -> bool:
        if not (area.south <= s_lat and n_lat <= area.north):
            return False
        a_span = (
            area.east - area.west
            if area.west <= area.east
            else 360.0 - (area.west - area.east)
        )
        if b_span == 0.0:
            return area.contains(w_greenwich, s_lat)
        if a_span >= 360.0 - 1e-12:
            return True
        if b_span >= 360.0 - 1e-12:
            return False
        if (
            area.west <= area.east
            and w_greenwich <= e_greenwich
            and b_span < 360.0
            and math.isclose(
                e_greenwich - w_greenwich, b_span, rel_tol=0.0, abs_tol=1e-9
            )
        ):
            return area.west <= w_greenwich and e_greenwich <= area.east
        offset = (w_greenwich - area.west) % 360.0
        if 360.0 - offset <= 1e-12:
            offset = 0.0
        return offset + b_span <= a_span + 1e-12

    return _covers


def extent_predicate(
    crs: CoordinateReferenceSystem,
    extent: Sequence[float],
    *,
    samples: int = _EXTENT_SAMPLES,
) -> Callable[[AreaOfUse], bool]:
    """Return a predicate testing whether an :class:`AreaOfUse` covers ``extent``.

    Geographic CRSs are checked analytically over exact longitude and latitude
    intervals (handling antimeridian and full-turn extents, ``0..360°``
    longitudes, non-degree angular units, and non-Greenwich prime meridians).
    Projected CRSs are densified across a ``samples``-by-``samples`` grid and
    inverse-projected without changing datum so curved parallel extrema and
    polar interiors are captured.

    Raises:
        ValueError: If ``extent`` is malformed, ``samples < 2``, or ``crs`` is
            not a geographic or projected CRS (or compound CRS with one).
    """
    if samples < 2:
        raise ValueError(f"samples must be at least 2, not {samples!r}")
    xmin, ymin, xmax, ymax = _validate_extent(extent)
    raw = _horizontal_raw(crs)
    if not (raw.is_geographic or raw.is_projected):
        raise ValueError(
            f"extent requires a geographic or projected CRS, not {label(crs)}"
        )
    if raw.is_geographic:
        geog = crs if raw is crs.crs else CoordinateReferenceSystem(raw, raw.name)
        if longitude(geog) is None:
            raise ValueError(
                f"extent requires a geographic or projected CRS, not {label(crs)}"
            )
        return _geographic_extent_predicate(geog, xmin, ymin, xmax, ymax)

    if xmin > xmax:
        raise ValueError(f"extent xmin ({xmin}) must not exceed xmax ({xmax})")
    gx = (
        np.linspace(xmin, xmax, samples, dtype=np.float64)
        if xmax > xmin
        else np.array([xmin], dtype=np.float64)
    )
    gy = (
        np.linspace(ymin, ymax, samples, dtype=np.float64)
        if ymax > ymin
        else np.array([ymin], dtype=np.float64)
    )
    xx, yy = np.meshgrid(gx, gy)
    xs = np.ascontiguousarray(xx.ravel(), dtype=np.float64)
    ys = np.ascontiguousarray(yy.ravel(), dtype=np.float64)
    converted = columns_to_greenwich_degrees(crs, (xs, ys))
    if converted is None:
        raise ValueError(
            f"extent requires a geographic or projected CRS, not {label(crs)}"
        )
    lons, lats = converted
    if not (bool(np.isfinite(lons).all()) and bool(np.isfinite(lats).all())):
        return lambda _area: False

    # Build continuous longitude intervals across every adjacent row and column
    # edge of the projected grid so narrow uncovered longitude gaps between
    # sample points (e.g. AreaOfUse(10, -10, 0, 10) vs. global EPSG:3857) are
    # never missed.
    lons_2d = lons.reshape(len(gy), len(gx))
    e0_parts: list[FloatArray] = []
    e1_parts: list[FloatArray] = []
    if len(gx) > 1:
        e0_parts.append(lons_2d[:, :-1].ravel())
        e1_parts.append(lons_2d[:, 1:].ravel())
    if len(gy) > 1:
        e0_parts.append(lons_2d[:-1, :].ravel())
        e1_parts.append(lons_2d[1:, :].ravel())
    if e0_parts:
        e0 = np.concatenate(e0_parts)
        e1 = np.concatenate(e1_parts)
        delta = (e1 - e0 + 180.0) % 360.0 - 180.0
        edge_start = np.where(delta >= 0.0, e0, e1)
        edge_span = np.abs(delta)
    else:
        edge_start = np.empty(0, dtype=np.float64)
        edge_span = np.empty(0, dtype=np.float64)

    def _covers_projected(area: AreaOfUse) -> bool:
        if not area.contains(lons, lats):
            return False
        a_span = (
            area.east - area.west
            if area.west <= area.east
            else 360.0 - (area.west - area.east)
        )
        if a_span >= 360.0 - 1e-12 or len(edge_start) == 0:
            return True
        offsets = (edge_start - area.west) % 360.0
        offsets = np.where(360.0 - offsets <= 1e-12, 0.0, offsets)
        return bool(np.all(offsets + edge_span <= a_span + 1e-12))

    return _covers_projected


def sample_extent_greenwich(
    crs: CoordinateReferenceSystem,
    extent: Sequence[float],
    *,
    samples: int = _EXTENT_SAMPLES,
) -> tuple[FloatArray, FloatArray]:
    """Sample ``(xmin, ymin, xmax, ymax)`` in ``crs`` as Greenwich degrees.

    For projected CRSs, samples a ``samples``-by-``samples`` grid over the
    extent boundary and interior so curved parallel extrema and polar interiors
    are captured without changing datum. For geographic CRSs, normalizes angular
    units and prime meridian and supports antimeridian-crossing extents
    (``xmin > xmax``).

    Raises:
        ValueError: If ``extent`` is malformed, ``samples < 2``, or ``crs`` is
            not a geographic or projected CRS (or compound CRS with one).
    """
    if samples < 2:
        raise ValueError(f"samples must be at least 2, not {samples!r}")
    xmin, ymin, xmax, ymax = _validate_extent(extent)

    raw = _horizontal_raw(crs)
    if not (raw.is_geographic or raw.is_projected):
        raise ValueError(
            f"extent requires a geographic or projected CRS, not {label(crs)}"
        )

    if raw.is_projected:
        if xmin > xmax:
            raise ValueError(f"extent xmin ({xmin}) must not exceed xmax ({xmax})")
        gx = (
            np.linspace(xmin, xmax, samples, dtype=np.float64)
            if xmax > xmin
            else np.array([xmin], dtype=np.float64)
        )
        gy = (
            np.linspace(ymin, ymax, samples, dtype=np.float64)
            if ymax > ymin
            else np.array([ymin], dtype=np.float64)
        )
    else:
        geog = crs if raw is crs.crs else CoordinateReferenceSystem(raw, raw.name)
        if xmin <= xmax:
            gx = (
                np.linspace(xmin, xmax, samples, dtype=np.float64)
                if xmax > xmin
                else np.array([xmin], dtype=np.float64)
            )
        else:
            bounds = longitude(geog)
            if bounds is None:
                raise ValueError(f"extent xmin ({xmin}) must not exceed xmax ({xmax})")
            half = bounds[0]
            full = 2.0 * half
            unwrapped = np.linspace(xmin, xmax + full, samples, dtype=np.float64)
            wrapped = (unwrapped + half) % full - half
            gx = np.where((wrapped == -half) & (unwrapped > 0.0), half, wrapped)
        gy = (
            np.array([ymin, ymax], dtype=np.float64)
            if ymax > ymin
            else np.array([ymin], dtype=np.float64)
        )

    xx, yy = np.meshgrid(gx, gy)
    xs = np.ascontiguousarray(xx.ravel(), dtype=np.float64)
    ys = np.ascontiguousarray(yy.ravel(), dtype=np.float64)
    converted = columns_to_greenwich_degrees(crs, (xs, ys))
    if converted is None:
        raise ValueError(
            f"extent requires a geographic or projected CRS, not {label(crs)}"
        )
    return converted


def intersect_areas(areas: Sequence[AreaOfUse]) -> AreaOfUse | None:
    """Intersection of non-antimeridian areas, or ``None`` if disjoint/ambiguous."""
    if not areas:
        return None
    if len(areas) == 1:
        return areas[0]
    if any(area.west > area.east for area in areas):
        return None
    west = max(area.west for area in areas)
    south = max(area.south for area in areas)
    east = min(area.east for area in areas)
    north = min(area.north for area in areas)
    if west > east or south > north:
        return None
    names = tuple(dict.fromkeys(area.name for area in areas if area.name))
    return AreaOfUse(
        west=west,
        south=south,
        east=east,
        north=north,
        name=" ∩ ".join(names),
    )


def operation_areas(operation: AppliedOperation) -> tuple[AreaOfUse, ...]:
    """Effective :class:`AreaOfUse` boxes governing ``operation``."""
    if operation.area_of_use is not None:
        return (operation.area_of_use,)
    return tuple(
        part.area_of_use for part in operation.parts if part.area_of_use is not None
    )


def check_columns_within_area(
    operation: AppliedOperation,
    crs: CoordinateReferenceSystem,
    columns: tuple[FloatArray, ...],
) -> bool | None:
    """Whether every point in ``columns`` (in ``crs``) lies in ``operation``'s area.

    Returns ``None`` if ``operation`` has no area of use, ``columns`` is empty,
    or ``crs`` has no geographic horizontal position.
    """
    areas = operation_areas(operation)
    if not areas or not columns or len(columns[0]) == 0:
        return None
    converted = columns_to_greenwich_degrees(crs, columns)
    if converted is None:
        return None
    lon, lat = converted
    return all(area.contains(lon, lat) for area in areas)
