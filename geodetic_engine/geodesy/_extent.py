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
from geodetic_engine.geodesy._crs_tools import label
from geodetic_engine.geodesy.crs import AxisSpec, CoordinateReferenceSystem
from geodetic_engine.geodesy.operation import AppliedOperation, AreaOfUse

if TYPE_CHECKING:
    from geodetic_engine.geodesy.transformation import Transformation

type FloatArray = NDArray[np.float64]

_EXTENT_SAMPLES: Final = 17
# Absolute degrees, matching the circular span checks. Unit conversion, prime
# meridian shifts and wrapping can each move an inclusive endpoint by a few ulps.
_NORMALIZATION_TOL: Final = 1e-12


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


def _geographic_horizontal_axes(
    geog: CoordinateReferenceSystem,
) -> tuple[int, AxisSpec, int, AxisSpec] | None:
    """Locate ``(lon_col, lon_axis, lat_col, lat_axis)`` in value order.

    ``value_axis_order`` only swaps literal ``(north, east)`` pairs, leaving
    combinations such as ``(north, west)`` in declared order; inspecting the
    first two value-order axes by direction handles every horizontal axis
    orientation consistently.
    """
    if not geog.is_geographic or geog.dimension < 2:
        return None
    v0, v1 = geog.value_axis_order[:2]
    ax0, ax1 = geog.axes[v0], geog.axes[v1]
    d0, d1 = ax0.direction.lower(), ax1.direction.lower()
    if d0 in ("east", "west") and d1 in ("north", "south"):
        return (0, ax0, 1, ax1)
    if d0 in ("north", "south") and d1 in ("east", "west"):
        return (1, ax1, 0, ax0)
    return None


def _wrap_scalar_180(lon: float) -> float:
    if -180.0 <= lon <= 180.0:
        return lon
    wrapped = (lon + 180.0) % 360.0 - 180.0
    return 180.0 if wrapped == -180.0 and lon > 0.0 else wrapped


def _comparison_area(
    area: AreaOfUse, *, normalized_lon: bool, normalized_lat: bool
) -> AreaOfUse:
    """Allow conversion roundoff only on normalized axes, not in AreaOfUse itself."""
    if not normalized_lon and not normalized_lat:
        return area
    west, south, east, north = area.bounds
    if normalized_lon:
        # Expand on the circle: crossing the seam is valid, closing the last
        # uncovered gap means the entire circle rather than a zero-width arc.
        span = east - west if west <= east else 360.0 - (west - east)
        if span >= 360.0 - 2 * _NORMALIZATION_TOL:
            west, east = -180.0, 180.0
        else:
            west = _wrap_scalar_180(west - _NORMALIZATION_TOL)
            east = _wrap_scalar_180(east + _NORMALIZATION_TOL)
    if normalized_lat:
        south -= _NORMALIZATION_TOL
        north += _NORMALIZATION_TOL
    return AreaOfUse(west, south, east, north, area.name)


def _geog_to_greenwich_degrees(
    geog: CoordinateReferenceSystem,
    col0: FloatArray,
    col1: FloatArray,
) -> tuple[FloatArray, FloatArray] | None:
    """Convert geographic value-order horizontal arrays to Greenwich degrees.

    Identifies longitude and latitude by axis direction (handling non-standard
    pairs such as latitude-north / longitude-west), preserves a zero-copy fast
    path when values are already canonical Greenwich degrees in ``[-180, 180]``,
    and wraps only out-of-range ``[-360, 360]`` longitudes (or non-Greenwich
    prime meridians) so canonical endpoints are never perturbed by modulo math.
    """
    axes = _geographic_horizontal_axes(geog)
    if axes is None:
        return None
    lon_pos, lon_axis, _, lat_axis = axes
    lons = col0 if lon_pos == 0 else col1
    lats = col1 if lon_pos == 0 else col0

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
    lon_limit = 360.0 if abs(lon_scale) == 1.0 else 360.0 + _NORMALIZATION_TOL

    if pm_deg != 0.0:
        shifted = out_lon + pm_deg
        need_wrap = ((shifted < -180.0) | (shifted > 180.0)) & (
            (out_lon >= -lon_limit) & (out_lon <= lon_limit)
        )
        out_lon = (
            cast(
                "FloatArray", np.where(need_wrap, wrap_longitudes_180(shifted), shifted)
            )
            if need_wrap.any()
            else shifted
        )
    elif len(out_lon):
        need_wrap = ((out_lon < -180.0) | (out_lon > 180.0)) & (
            (out_lon >= -lon_limit) & (out_lon <= lon_limit)
        )
        if need_wrap.any():
            out_lon = cast(
                "FloatArray",
                np.where(need_wrap, wrap_longitudes_180(out_lon), out_lon),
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


def _inverse_projection(raw: CRS) -> Transformation:
    """Remove only the map projection, leaving the selected datum unchanged."""
    proj_2d = raw if len(raw.axis_info) == 2 else raw.to_2d()
    geodetic = proj_2d.geodetic_crs or raw.geodetic_crs
    assert geodetic is not None
    return _same_datum_to_geog(
        proj_2d.to_json(), geodetic.to_2d().to_json(), database_identity()
    )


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
        tfm = _inverse_projection(raw)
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
    return xmin, ymin, xmax, ymax


def _unconvertible_extent(
    crs: CoordinateReferenceSystem, require_conversion: bool
) -> Callable[[AreaOfUse], bool]:
    if require_conversion:
        raise ValueError(
            f"cannot convert extent from {label(crs)} to geographic coordinates; "
            "check source units and xy order"
        )
    return lambda _area: False


def _geographic_extent_predicate(
    geog: CoordinateReferenceSystem,
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
    *,
    require_conversion: bool,
) -> Callable[[AreaOfUse], bool]:
    """Exact analytic coverage test for a geographic extent against ``AreaOfUse``."""
    axes = _geographic_horizontal_axes(geog)
    if axes is None:
        raise ValueError(
            f"extent requires a geographic or projected CRS, not {label(geog)}"
        )
    lon_pos, lon_axis, _, lat_axis = axes
    if lon_pos == 0:
        lon_min, lon_max = xmin, xmax
        lat_min, lat_max = ymin, ymax
        if lat_min > lat_max:
            raise ValueError(f"extent ymin ({ymin}) must not exceed ymax ({ymax})")
    else:
        lat_min, lat_max = xmin, xmax
        lon_min, lon_max = ymin, ymax
        if lat_min > lat_max:
            raise ValueError(f"extent xmin ({xmin}) must not exceed xmax ({xmax})")

    lon_scale = math.degrees(lon_axis.unit_conversion_factor)
    west_positive = lon_axis.direction.lower() == "west"
    if west_positive:
        lon_scale = -lon_scale
    lat_scale = math.degrees(lat_axis.unit_conversion_factor)
    if lat_axis.direction.lower() == "south":
        lat_scale = -lat_scale
    pm_deg = _prime_meridian_degrees(geog.crs)

    unit_lon = math.isclose(abs(lon_scale), 1.0, rel_tol=0.0, abs_tol=1e-12)
    unit_lat = math.isclose(abs(lat_scale), 1.0, rel_tol=0.0, abs_tol=1e-12)
    lat_sign = -1.0 if lat_axis.direction.lower() == "south" else 1.0
    lat0 = lat_min * lat_sign if unit_lat else lat_min * lat_scale
    lat1 = lat_max * lat_sign if unit_lat else lat_max * lat_scale
    s_lat, n_lat = (lat0, lat1) if lat0 <= lat1 else (lat1, lat0)

    if west_positive:
        # West-positive increases westward, so [lon_min, lon_max] runs eastwards
        # from lon_max (western edge) to lon_min (eastern edge).
        w_deg = -lon_max if unit_lon else lon_max * lon_scale
        e_deg = -lon_min if unit_lon else lon_min * lon_scale
    else:
        w_deg = lon_min if unit_lon else lon_min * lon_scale
        e_deg = lon_max if unit_lon else lon_max * lon_scale

    lon_limit = 360.0 if unit_lon else 360.0 + _NORMALIZATION_TOL
    lat_limit = 90.0 if unit_lat else 90.0 + _NORMALIZATION_TOL
    if (
        max(abs(w_deg), abs(e_deg)) > lon_limit
        or max(abs(s_lat), abs(n_lat)) > lat_limit
    ):
        return _unconvertible_extent(geog, require_conversion)

    if w_deg <= e_deg:
        b_span = e_deg - w_deg
    else:
        # Antimeridian-crossing geographic extent (lon_min > lon_max in east-positive).
        b_span = (e_deg - w_deg) % 360.0
        if b_span == 0.0:
            b_span = 360.0

    # Normalize the original endpoints directly without adding/subtracting 180°
    # on canonical [-180, 180] longitudes so inclusive bounds (e.g. 10.81°) are
    # never pushed past area.east by floating-point modulo rounding.
    w_raw = w_deg if pm_deg == 0.0 else w_deg + pm_deg
    e_raw = e_deg if pm_deg == 0.0 else e_deg + pm_deg
    w_greenwich = _wrap_scalar_180(w_raw)
    e_greenwich = _wrap_scalar_180(e_raw)
    converted_lon = not unit_lon or pm_deg != 0.0
    normalized_lon = converted_lon or w_raw != w_greenwich or e_raw != e_greenwich

    def _covers(area: AreaOfUse) -> bool:
        original = area
        area = _comparison_area(
            area, normalized_lon=normalized_lon, normalized_lat=not unit_lat
        )
        if not (area.south <= s_lat and n_lat <= area.north):
            return False
        if s_lat == n_lat and abs(abs(s_lat) - 90) <= (
            0 if unit_lat else _NORMALIZATION_TOL
        ):
            return True
        # Only converted or wrapped endpoints can incur normalization error.
        if not converted_lon and (normalized_lon or original.west > original.east):
            if w_raw == w_greenwich and not original.contains(w_raw, original.south):
                return False
            if e_raw == e_greenwich and not original.contains(e_raw, original.south):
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


def _edge_extremum_indices(vals: FloatArray) -> tuple[list[int], list[int]]:
    """Indices of discrete global and interior local maxima/minima along an edge."""
    n = len(vals)
    if n <= 1:
        return [], []
    max_idx: set[int] = {int(np.argmax(vals))}
    min_idx: set[int] = {int(np.argmin(vals))}
    if n >= 3:
        mid = vals[1:-1]
        max_idx.update(
            int(i + 1)
            for i in np.flatnonzero((mid >= vals[:-2]) & (mid >= vals[2:])).tolist()
        )
        min_idx.update(
            int(i + 1)
            for i in np.flatnonzero((mid <= vals[:-2]) & (mid <= vals[2:])).tolist()
        )
    return sorted(max_idx), sorted(min_idx)


def _projected_interior_poles(
    crs: CoordinateReferenceSystem,
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
) -> tuple[list[float], list[float], bool]:
    """Whether ``[xmin, xmax] x [ymin, ymax]`` encloses the North or South Pole."""
    raw = _horizontal_raw(crs)
    if not raw.is_projected or raw.geodetic_crs is None:
        return [], [], False
    proj_2d = raw if len(raw.axis_info) == 2 else raw.to_2d()
    geog_raw = (
        proj_2d.geodetic_crs.to_2d()
        if proj_2d.geodetic_crs is not None
        else raw.geodetic_crs.to_2d()
    )
    geog_crs = CoordinateReferenceSystem(geog_raw, geog_raw.name)
    axes = _geographic_horizontal_axes(geog_crs)
    if axes is None:
        return [], [], False
    lon_pos, _, _, lat_axis = axes
    pole_mag = (math.pi / 2.0) / lat_axis.unit_conversion_factor
    pole_rows = np.zeros((2, 2), dtype=np.float64)
    lat_col = 1 - lon_pos
    pole_rows[0, lat_col] = pole_mag
    pole_rows[1, lat_col] = -pole_mag

    fwd = _same_datum_to_geog(
        geog_raw.to_json(), proj_2d.to_json(), database_identity()
    )
    out_cols, failed = fwd._transform_marking_failures(pole_rows, None)
    extra_lons: list[float] = []
    extra_lats: list[float] = []
    covers_pole = False
    for idx in range(2):
        if failed[idx]:
            continue
        px, py = float(out_cols[0][idx]), float(out_cols[1][idx])
        if not (
            math.isfinite(px)
            and math.isfinite(py)
            and xmin <= px <= xmax
            and ymin <= py <= ymax
        ):
            continue
        back = columns_to_greenwich_degrees(
            crs,
            (
                np.array([px], dtype=np.float64),
                np.array([py], dtype=np.float64),
            ),
        )
        if back is None:
            continue
        b_lon, b_lat = float(back[0][0]), float(back[1][0])
        if math.isfinite(b_lat) and abs(b_lat) >= 89.9999:
            extra_lons.append(b_lon if math.isfinite(b_lon) else 0.0)
            extra_lats.append(90.0 if b_lat > 0.0 else -90.0)
            if xmin < px < xmax and ymin < py < ymax:
                covers_pole = True
    return extra_lons, extra_lats, covers_pole


def _refine_projected_extrema(
    crs: CoordinateReferenceSystem,
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
    gx: FloatArray,
    gy: FloatArray,
    lons_2d: FloatArray,
    lats_2d: FloatArray,
) -> tuple[FloatArray, FloatArray, bool, bool]:
    """Refine latitude and longitude extrema along all 4 projected boundary edges.

    Returns ``(extra_lons, extra_lats, covers_pole, all_finite)`` using 5 passes
    of vectorized 17-point sub-grid zoom around every discrete local/global
    extremum (shrinking each bracket by 8^5 = 32,768x, to sub-meter accuracy).
    """
    pole_lons, pole_lats, covers_pole = _projected_interior_poles(
        crs, xmin, ymin, xmax, ymax
    )

    # (is_horizontal, fixed_coord, lo, hi, find_max, track_lon)
    brackets: list[tuple[bool, float, float, float, bool, bool]] = []
    seen: set[tuple[bool, float, float, float, bool, bool]] = set()

    def _add_edge(
        is_horiz: bool,
        fixed: float,
        axis_vals: FloatArray,
        edge_lons: FloatArray,
        edge_lats: FloatArray,
    ) -> None:
        n = len(axis_vals)
        if n <= 1:
            return
        lat_max_i, lat_min_i = _edge_extremum_indices(edge_lats)
        for idx in lat_max_i:
            lo = float(axis_vals[max(0, idx - 1)])
            hi = float(axis_vals[min(n - 1, idx + 1)])
            if hi > lo:
                key = (is_horiz, fixed, lo, hi, True, False)
                if key not in seen:
                    seen.add(key)
                    brackets.append(key)
        for idx in lat_min_i:
            lo = float(axis_vals[max(0, idx - 1)])
            hi = float(axis_vals[min(n - 1, idx + 1)])
            if hi > lo:
                key = (is_horiz, fixed, lo, hi, False, False)
                if key not in seen:
                    seen.add(key)
                    brackets.append(key)
        deltas = (np.diff(edge_lons) + 180.0) % 360.0 - 180.0
        unw_lons = edge_lons[0] + np.concatenate(
            (np.zeros(1, dtype=np.float64), np.cumsum(deltas))
        )
        lon_max_i, lon_min_i = _edge_extremum_indices(unw_lons)
        for idx in lon_max_i:
            lo = float(axis_vals[max(0, idx - 1)])
            hi = float(axis_vals[min(n - 1, idx + 1)])
            if hi > lo:
                key = (is_horiz, fixed, lo, hi, True, True)
                if key not in seen:
                    seen.add(key)
                    brackets.append(key)
        for idx in lon_min_i:
            lo = float(axis_vals[max(0, idx - 1)])
            hi = float(axis_vals[min(n - 1, idx + 1)])
            if hi > lo:
                key = (is_horiz, fixed, lo, hi, False, True)
                if key not in seen:
                    seen.add(key)
                    brackets.append(key)

    _add_edge(True, ymax, gx, lons_2d[-1, :], lats_2d[-1, :])
    if ymax > ymin:
        _add_edge(True, ymin, gx, lons_2d[0, :], lats_2d[0, :])
    _add_edge(False, xmin, gy, lons_2d[:, 0], lats_2d[:, 0])
    if xmax > xmin:
        _add_edge(False, xmax, gy, lons_2d[:, -1], lats_2d[:, -1])

    extra_lons = list(pole_lons)
    extra_lats = list(pole_lats)
    if not brackets:
        return (
            np.array(extra_lons, dtype=np.float64),
            np.array(extra_lats, dtype=np.float64),
            covers_pole,
            True,
        )

    sub_n = 17
    frac = np.linspace(0.0, 1.0, sub_n, dtype=np.float64)
    b_horiz = [b[0] for b in brackets]
    b_fixed = [b[1] for b in brackets]
    b_lo = [b[2] for b in brackets]
    b_hi = [b[3] for b in brackets]
    b_max = [b[4] for b in brackets]
    b_lon = [b[5] for b in brackets]
    n_b = len(brackets)
    for _ in range(5):
        ts = np.empty((n_b, sub_n), dtype=np.float64)
        xs = np.empty((n_b, sub_n), dtype=np.float64)
        ys = np.empty((n_b, sub_n), dtype=np.float64)
        for i in range(n_b):
            row_t = b_lo[i] + (b_hi[i] - b_lo[i]) * frac
            ts[i] = row_t
            if b_horiz[i]:
                xs[i] = row_t
                ys[i] = b_fixed[i]
            else:
                xs[i] = b_fixed[i]
                ys[i] = row_t
        conv = columns_to_greenwich_degrees(
            crs,
            (
                np.ascontiguousarray(xs.ravel(), dtype=np.float64),
                np.ascontiguousarray(ys.ravel(), dtype=np.float64),
            ),
        )
        if conv is None:
            return (
                np.empty(0, dtype=np.float64),
                np.empty(0, dtype=np.float64),
                covers_pole,
                False,
            )
        r_lons, r_lats = conv
        if not (bool(np.isfinite(r_lons).all()) and bool(np.isfinite(r_lats).all())):
            return (
                np.empty(0, dtype=np.float64),
                np.empty(0, dtype=np.float64),
                covers_pole,
                False,
            )
        r_lons_2d = r_lons.reshape(n_b, sub_n)
        r_lats_2d = r_lats.reshape(n_b, sub_n)
        for i in range(n_b):
            if b_lon[i]:
                dl = (np.diff(r_lons_2d[i]) + 180.0) % 360.0 - 180.0
                vals = r_lons_2d[i, 0] + np.concatenate(
                    (np.zeros(1, dtype=np.float64), np.cumsum(dl))
                )
            else:
                vals = r_lats_2d[i]
            k = int(np.argmax(vals)) if b_max[i] else int(np.argmin(vals))
            extra_lons.append(float(r_lons_2d[i, k]))
            extra_lats.append(float(r_lats_2d[i, k]))
            b_lo[i] = float(ts[i, max(0, k - 1)])
            b_hi[i] = float(ts[i, min(sub_n - 1, k + 1)])

    return (
        np.array(extra_lons, dtype=np.float64),
        np.array(extra_lats, dtype=np.float64),
        covers_pole,
        True,
    )


def extent_predicate(
    crs: CoordinateReferenceSystem,
    extent: Sequence[float],
    *,
    samples: int = _EXTENT_SAMPLES,
    require_conversion: bool = False,
) -> Callable[[AreaOfUse], bool]:
    """Return a predicate testing whether an :class:`AreaOfUse` covers ``extent``.

    Geographic CRSs are checked analytically over exact longitude and latitude
    intervals (handling antimeridian and full-turn extents, ``0..360°``
    longitudes, non-degree angular units, non-Greenwich prime meridians, and
    non-standard horizontal axis orientations). Projected CRSs are sampled
    across a ``samples``-by-``samples`` grid, refined along all boundary edges
    to capture sub-grid latitude/longitude extrema, checked for enclosed poles,
    and verified along continuous adjacent grid-edge longitude arcs.

    Unconvertible positions fail coverage checks. Operation searches set
    ``require_conversion`` to distinguish these from a valid extent with no match.

    Raises:
        ValueError: If ``extent`` is malformed, required conversion fails,
            ``samples < 2``, or ``crs`` is not a geographic or projected CRS
            (or compound CRS with one).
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
        if _geographic_horizontal_axes(geog) is None:
            raise ValueError(
                f"extent requires a geographic or projected CRS, not {label(crs)}"
            )
        return _geographic_extent_predicate(
            geog, xmin, ymin, xmax, ymax, require_conversion=require_conversion
        )

    if xmin > xmax:
        raise ValueError(f"extent xmin ({xmin}) must not exceed xmax ({xmax})")
    if ymin > ymax:
        raise ValueError(f"extent ymin ({ymin}) must not exceed ymax ({ymax})")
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
        return _unconvertible_extent(crs, require_conversion)

    lons_2d = lons.reshape(len(gy), len(gx))
    lats_2d = lats.reshape(len(gy), len(gx))
    extra_lons, extra_lats, covers_interior_pole, refined_ok = (
        _refine_projected_extrema(crs, xmin, ymin, xmax, ymax, gx, gy, lons_2d, lats_2d)
    )
    if not refined_ok:
        return _unconvertible_extent(crs, require_conversion)
    all_lons = np.concatenate((lons, extra_lons)) if len(extra_lons) else lons
    all_lats = np.concatenate((lats, extra_lats)) if len(extra_lats) else lats

    # Longitude is degenerate at ±90°: check pole samples by latitude only, and
    # skip grid edges touching a pole (meridians into a pole span 0° longitude).
    pole_tol = 90.0 - 1e-9
    pole_mask = np.abs(all_lats) >= pole_tol
    non_pole_lons = all_lons[~pole_mask]
    non_pole_lats = all_lats[~pole_mask]
    pole_lats = all_lats[pole_mask]

    # Build continuous longitude intervals across every adjacent non-pole row
    # and column edge of the projected grid so narrow uncovered longitude gaps
    # between sample points (e.g. AreaOfUse(10, -10, 0, 10) vs. global
    # EPSG:3857) are never missed.
    pole_2d = np.abs(lats_2d) >= pole_tol
    e0_parts: list[FloatArray] = []
    e1_parts: list[FloatArray] = []
    if len(gx) > 1:
        keep_h = ~(pole_2d[:, :-1] | pole_2d[:, 1:])
        if keep_h.any():
            e0_parts.append(lons_2d[:, :-1][keep_h])
            e1_parts.append(lons_2d[:, 1:][keep_h])
    if len(gy) > 1:
        keep_v = ~(pole_2d[:-1, :] | pole_2d[1:, :])
        if keep_v.any():
            e0_parts.append(lons_2d[:-1, :][keep_v])
            e1_parts.append(lons_2d[1:, :][keep_v])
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
        area = _comparison_area(area, normalized_lon=True, normalized_lat=True)
        if len(pole_lats) and not bool(
            np.all((area.south <= pole_lats) & (pole_lats <= area.north))
        ):
            return False
        if len(non_pole_lons) and not area.contains(non_pole_lons, non_pole_lats):
            return False
        a_span = (
            area.east - area.west
            if area.west <= area.east
            else 360.0 - (area.west - area.east)
        )
        if covers_interior_pole and a_span < 360.0 - 1e-12:
            return False
        if a_span >= 360.0 - 1e-12 or len(edge_start) == 0:
            return True
        offsets = (edge_start - area.west) % 360.0
        offsets = np.where(360.0 - offsets <= 1e-12, 0.0, offsets)
        return bool(np.all(offsets + edge_span <= a_span + 1e-12))

    return _covers_projected


def _area_lon_segments(area: AreaOfUse) -> list[tuple[float, float]]:
    """Longitude intervals of ``area`` directly in ``[-180, 180]`` (no shift drift)."""
    if area.west <= area.east:
        return [(area.west, area.east)]
    return [(-180.0, area.east), (area.west, 180.0)]


def _merge_lon_segments(
    segments: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    if len(segments) <= 1:
        return segments
    segments.sort()
    merged: list[tuple[float, float]] = [segments[0]]
    for lo, hi in segments[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi:
            if hi > prev_hi:
                merged[-1] = (prev_lo, hi)
        else:
            merged.append((lo, hi))
    return merged


def intersect_areas(areas: Sequence[AreaOfUse]) -> AreaOfUse | None:
    """Common :class:`AreaOfUse` box across ``areas``, or ``None`` if disjoint/split.

    Handles antimeridian-crossing areas (``west > east``) and ``±180°`` seam
    equivalence directly in original float coordinates (avoiding shift rounding
    on inclusive bounds), returning an :class:`AreaOfUse` whenever the
    intersection is representable as a single bounding box and ``None`` when
    empty or disconnected (such as ``[-180, 10] ∩ [0, 180]`` which shares both
    ``[0, 10]`` and the ``±180°`` seam).
    """
    if not areas:
        return None
    if len(areas) == 1:
        return areas[0]
    south = max(area.south for area in areas)
    north = min(area.north for area in areas)
    if south > north:
        return None

    all_contain_seam = all(
        (a.west > a.east) or (a.west == -180.0) or (a.east == 180.0) for a in areas
    )

    segments = _area_lon_segments(areas[0])
    for area in areas[1:]:
        next_segs = _area_lon_segments(area)
        inter: list[tuple[float, float]] = []
        for a0, a1 in segments:
            for b0, b1 in next_segs:
                lo = max(a0, b0)
                hi = min(a1, b1)
                if lo <= hi:
                    inter.append((lo, hi))
        segments = _merge_lon_segments(inter)
        if not segments:
            if all_contain_seam:
                names = tuple(dict.fromkeys(a.name for a in areas if a.name))
                return AreaOfUse(
                    west=-180.0,
                    south=south,
                    east=-180.0,
                    north=north,
                    name=" ∩ ".join(names),
                )
            return None

    if len(segments) == 1:
        west, east = segments[0]
        # If every area also contains ±180° while the single segment touches
        # neither -180° nor +180°, the true circular intersection is
        # disconnected ([west, east] plus the ±180° seam) and cannot be one box.
        if all_contain_seam and west > -180.0 and east < 180.0:
            return None
    elif len(segments) == 2 and segments[0][0] == -180.0 and segments[1][1] == 180.0:
        b = segments[0][1]
        a = segments[1][0]
        if b == -180.0 and a == 180.0:
            west, east = -180.0, -180.0
        elif b == -180.0:
            west, east = a, 180.0
        elif a == 180.0:
            west, east = -180.0, b
        else:
            west, east = a, b
    else:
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
    # The geographic fast path passes canonical columns through unchanged,
    # including when their order is reversed.
    normalized_lon = all(lon is not col for col in columns[:2])
    normalized_lat = all(lat is not col for col in columns[:2])

    def covered(area: AreaOfUse) -> NDArray[np.bool_]:
        inside = area.contains_points(lon, lat)
        if (area.north >= 90 or area.south <= -90) and not inside.all():
            tolerance = _NORMALIZATION_TOL if normalized_lat else 0.0
            poles = np.abs(np.abs(lat) - 90) <= tolerance
            inside |= (
                poles & (np.abs(lon) <= 180) & (area.south <= lat) & (lat <= area.north)
            )
        return inside

    if normalized_lon and crs.is_geographic:
        axes = _geographic_horizontal_axes(crs)
        if (
            axes is not None
            and math.isclose(
                math.degrees(axes[1].unit_conversion_factor),
                1.0,
                rel_tol=0.0,
                abs_tol=1e-12,
            )
            and _prime_meridian_degrees(_horizontal_raw(crs)) == 0.0
        ):
            # Wrapping one longitude copies the entire column. Only the
            # wrapped rows can have acquired roundoff, not their neighbours.
            wrapped = np.abs(columns[axes[0]]) > 180.0
            for area in areas:
                exact = _comparison_area(
                    area, normalized_lon=False, normalized_lat=normalized_lat
                )
                inside = covered(exact)
                if inside.all():
                    continue
                if not np.all(inside | wrapped):
                    return False
                tolerant = _comparison_area(
                    area, normalized_lon=True, normalized_lat=normalized_lat
                )
                if not tolerant.contains(lon[~inside], lat[~inside]):
                    return False
            return True
    return all(
        covered(
            _comparison_area(
                area, normalized_lon=normalized_lon, normalized_lat=normalized_lat
            )
        ).all()
        for area in areas
    )
