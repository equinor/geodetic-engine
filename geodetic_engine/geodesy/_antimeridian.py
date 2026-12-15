"""Cut geometries at the antimeridian, or carry their longitudes on past it.

Private to the package, shared by :mod:`geodetic_engine.geodesy.geometry` and
:mod:`geodetic_engine.geojson`.

PROJ gives longitudes within half a turn of the prime meridian. Where the true
path of a segment crosses the antimeridian, its two ends come out at the two
ends of that range, and the segment between them, read as straight in
longitude and latitude as Simple Features, RFC 7946 and Esri read it, goes the
long way round instead. :func:`crossings` tells it from a segment that does go
the long way round by where the middle of its source segment goes, which
:func:`middles` transforms: between its ends, or past the antimeridian.

:func:`cut` then cuts a part that crosses into parts of a multipart geometry,
as RFC 7946 (3.1.9) and ``ogr2ogr -wrapdateline`` do, or unwraps it, carrying
its longitudes on past the antimeridian so that it stays one part. A ring that
winds round a pole, as one round it in a polar projection does, is closed
along the antimeridian through the pole. No position is moved by cutting: a
part gains a vertex on the antimeridian, where a straight line between the
positions either side crosses it, which densifying first keeps on the path.

Shapely is imported only to cut, so that converting GeoJSON loads it only for
a document that crosses the antimeridian.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Final, Literal

import numpy as np
from numpy.typing import NDArray

from geodetic_engine.geodesy._crs_tools import half_turn
from geodetic_engine.geodesy._extent import _geographic_horizontal_axes
from geodetic_engine.geodesy._failures import failing_rows
from geodetic_engine.geodesy._segments import VERTEX_CHUNK, interpolate
from geodetic_engine.geodesy.errors import GeodesyError, GeometryError

if TYPE_CHECKING:
    import shapely

    from geodetic_engine.geodesy._segments import Refinement
    from geodetic_engine.geodesy.transformation import Transformation

type FloatArray = NDArray[np.float64]
type IndexArray = NDArray[np.intp]
type Antimeridian = Literal["split", "unwrap"]
type Line = tuple[FloatArray, IndexArray]

ANTIMERIDIANS: Final = ("split", "unwrap")


def crossings(
    lon: FloatArray,
    parts: IndexArray,
    half: float,
    middle: Callable[[IndexArray], FloatArray],
) -> NDArray[np.bool_]:
    """For each position, whether the segment to the next one crosses the antimeridian.

    Args:
        lon: The longitude of each position, within half a turn of the prime
            meridian.
        parts: The line or ring each position is on; a part's are consecutive.
        half: Half a turn, in the longitude's unit.
        middle: For the given positions, the longitude the middle of the
            source segment from each to the next goes to, NaN if unknown,
            which counts as crossing; :func:`middles` gives it.
    """
    crossing = np.zeros(len(lon), dtype=np.bool_)
    if len(lon) < 2:
        return crossing
    candidates = np.flatnonzero(
        (parts[1:] == parts[:-1]) & (np.abs(np.diff(lon)) > half)
    )
    crossing[crossing_edges(lon, candidates, middle)] = True
    return crossing


def crossing_edges(
    lon: FloatArray,
    candidates: IndexArray,
    middle: Callable[[IndexArray], FloatArray],
) -> IndexArray:
    """Return only jumps whose source midpoint confirms a seam crossing."""
    if not len(candidates):
        return candidates
    if len(candidates) > VERTEX_CHUNK:
        return np.concatenate(
            [
                crossing_edges(lon, candidates[i : i + VERTEX_CHUNK], middle)
                for i in range(0, len(candidates), VERTEX_CHUNK)
            ]
        )
    mid = middle(candidates)
    low = np.minimum(lon[candidates], lon[candidates + 1])
    high = np.maximum(lon[candidates], lon[candidates + 1])
    # The long way round passes between the ends; the short way, past them.
    return candidates[~((mid >= low) & (mid <= high))]


def middles(
    transformation: Transformation,
    rows: FloatArray,
    at: IndexArray,
    epoch: float | None,
    *,
    longitude_column: int = 0,
    continuous: NDArray[np.bool_] | None = None,
) -> FloatArray:
    """The longitude the middle of each source segment from ``at`` goes to, or NaN.

    Args:
        transformation: The transformation the positions went through.
        rows: The source positions as given to it, in value order; a third
            value of NaN stands for a position without a height.
        at: The rows each segment starts at; it ends at the next.
        epoch: The coordinate epoch they were transformed at.
        longitude_column: The target longitude axis in value order.
        continuous: Optional mask of rows on validated multi-turn geographic parts.
    """
    middle = 0.5 * rows[at] + 0.5 * rows[at + 1]
    if continuous is not None and len(at):
        src_axes = _geographic_horizontal_axes(transformation.source_crs)
        if src_axes is not None:
            scol, saxis, _, _ = src_axes
            sfull = 2 * half_turn(saxis)
            lon_mid = middle[:, scol]
            outside = continuous[at] & (np.abs(lon_mid) > sfull)
            if outside.any():
                middle[outside, scol] -= np.rint(lon_mid[outside] / sfull) * sfull
    lon = np.full(len(at), np.nan)
    flat = (
        np.isnan(middle[:, 2])
        if middle.shape[1] > 2
        else np.ones(len(at), dtype=np.bool_)
    )
    for mask, width in ((flat, 2), (~flat, 3)):
        if not mask.any():
            continue
        try:
            columns, _ = failing_rows(
                transformation, np.ascontiguousarray(middle[mask, :width]), epoch
            )
        except (GeodesyError, ValueError):
            continue
        lon[mask] = columns[longitude_column]
    return lon


def unwrapped_ring_is_polar(
    xs: FloatArray,
    ys: FloatArray | None,
    raw_diffs: FloatArray,
    single_turn: NDArray[np.bool_],
    *,
    half: float,
) -> bool:
    """Whether an already-unwrapped ring's ``±2*half`` jump is a polar seam return.

    Distinguishes degenerate/self-crossing ``0..2*half`` polar rings (such as
    ``[(0,70),(90,70),(180,70),(270,70),(360,70),(0,70)]``) from valid planar
    unwrapped polygons with a full-turn base edge (such as
    ``[(0,0),(180,10),(360,0),(0,0)]``).
    """
    if not bool(single_turn.any()):
        return False
    unwrapped_deltas = np.where(single_turn, 0.0, raw_diffs)
    if abs(float(np.sum(unwrapped_deltas))) <= half:
        return False
    if ys is None:
        return True
    full = 2.0 * half
    dx = xs - xs[0]
    dy = ys - ys[0]
    area2 = float(np.sum(dx[:-1] * dy[1:] - dx[1:] * dy[:-1]))
    if abs(area2) <= 1e-9 * full:
        return True
    # GEOS uses indexed segment intersection, avoiding a quadratic seam scan.
    import shapely

    return not bool(shapely.is_simple(shapely.LineString(np.column_stack((xs, ys)))))


def direct_crossings(
    lon: FloatArray,
    parts: IndexArray,
    closed: NDArray[np.bool_],
    half: float,
    *,
    lat: FloatArray | None = None,
) -> NDArray[np.bool_]:
    """Identify antimeridian crossings directly from geographic longitudes.

    Used when no source transformation is available (for example, geometries
    already in WGS 84):

    * Parts that already contain longitudes outside ``[-half, half]`` are
      already unwrapped and keep their supplied sheet displacement (marking
      only polar single-turn seam returns, not valid planar base edges).
    * Wrapped parts mark segments jumping more than ``half`` a turn, except
      full-turn (``±2 * half``) jumps on open lines and on planar full-world
      bands (closed rings with zero net wrapped longitude winding).
    * Pole-winding closed rings are recognized rotation-invariantly by net
      wrapped longitude winding ``|Σ Δlon| > half``, so cyclic rotations that
      move a ``±2 * half`` seam off the closing edge remain polar.
    """
    crossing = np.zeros(len(lon), dtype=np.bool_)
    if len(lon) < 2:
        return crossing
    full = 2.0 * half
    full_thresh = full - 1e-9
    n_parts = len(closed)
    bounds = np.searchsorted(parts, np.arange(n_parts + 1))

    for part_id in range(n_parts):
        start = int(bounds[part_id])
        end = int(bounds[part_id + 1])
        if end - start < 2:
            continue
        part_lon = lon[start:end]
        raw_diffs = np.diff(part_lon)
        abs_diff = np.abs(raw_diffs)
        jumps = np.flatnonzero(abs_diff > half)
        if not len(jumps):
            continue
        full_tol = full - full_thresh
        single_turn = np.abs(abs_diff - full) <= full_tol
        single_turn_jumps = jumps[single_turn[jumps]]
        already_unwrapped = (
            float(part_lon.min()) < -half
            or float(part_lon.max()) > half
            or (
                bool(len(single_turn_jumps))
                and not bool((abs_diff[~single_turn] > half).any())
            )
        )
        if already_unwrapped:
            if closed[part_id] and len(single_turn_jumps):
                part_lat = None if lat is None else lat[start:end]
                if unwrapped_ring_is_polar(
                    part_lon, part_lat, raw_diffs, single_turn, half=half
                ):
                    crossing[start + single_turn_jumps] = True
            continue
        is_polar = False
        if closed[part_id]:
            deltas = (raw_diffs + half) % full - half
            deltas = np.where(raw_diffs == half, half, deltas)
            is_polar = abs(float(np.sum(deltas))) > half
        crossing[start + jumps] = True
        if not is_polar and len(single_turn_jumps):
            crossing[start + single_turn_jumps] = False
    return crossing


def turns(
    lon: FloatArray, parts: IndexArray, crossing: NDArray[np.bool_]
) -> IndexArray:
    """How many turns each position is carried past the antimeridian on its part.

    The first position of each part is carried none.
    """
    offsets = np.r_[0, np.flatnonzero(parts[1:] != parts[:-1]) + 1, len(lon)]
    return edge_turns(lon, offsets, np.flatnonzero(crossing[:-1]))


def edge_turns(lon: FloatArray, offsets: IndexArray, edges: IndexArray) -> IndexArray:
    """Accumulate sheet changes, resetting at each line or ring."""
    shift = np.zeros(len(lon), dtype=np.intp)
    if len(edges):
        # Eastwards over the antimeridian the longitude falls, and is carried on.
        shift[edges + 1] = np.where(lon[edges + 1] < lon[edges], 1, -1)
        np.cumsum(shift, out=shift)
        initial = shift[offsets[:-1]]
        if initial.any():
            shift -= np.repeat(initial, np.diff(offsets))
    return shift


def _require_unmeasured(geometry: shapely.Geometry, location: str) -> None:
    import shapely

    if shapely.has_m(geometry):
        raise GeometryError(
            f"{location} crosses the antimeridian and has M values, which "
            "cutting or unwrapping it would lose; give antimeridian=None "
            "when transforming to keep it intact"
        )


def cut(
    geometry: shapely.Geometry | None,
    lines: Iterator[Line],
    mode: Antimeridian,
    half: float,
    pole: float,
    *,
    location: str = "geometry",
    budget: Refinement | None = None,
) -> shapely.Geometry | None:
    """``geometry`` cut at the antimeridian, or unwrapped there.

    Args:
        geometry: In a geographic CRS, longitude first.
        lines: For each of its lines and rings in order, empty ones left out:
            its positions, x, y and any z, and the turns from :func:`turns`.
        mode: ``"split"`` or ``"unwrap"``.
        half: Half a turn of longitude, in its unit.
        pole: The latitude of the poles, in its unit.
        location: Original geometry label for a measured part that needs cutting.
        budget: Optional vertex budget checked while splitting lines.
    """
    import shapely
    from shapely.geometry.base import BaseMultipartGeometry

    if geometry is None or shapely.is_empty(geometry):
        return geometry
    if isinstance(geometry, shapely.LineString):
        rows, turned = next(lines)
        outside = mode == "split" and bool(
            (rows[:, 0].min() < -half) or (rows[:, 0].max() > half)
        )
        if not turned.any() and not outside:
            return geometry
        _require_unmeasured(geometry, location)
        if mode == "unwrap":
            return type(geometry)(_unwrapped(rows, turned, half))
        if outside:
            rows, turned = _fold_to_sheets(rows, turned, half)
        pieces = [
            shapely.LineString(piece)
            for piece in _cut_line(
                rows, turned, half, budget=budget, reserved=len(rows)
            )
        ]
        if not pieces:
            return shapely.LineString()
        return pieces[0] if len(pieces) == 1 else shapely.MultiLineString(pieces)
    if isinstance(geometry, shapely.Polygon):
        rings = [next(lines) for _ in range(1 + len(geometry.interiors))]
        outside = mode == "split" and any(
            bool((r[:, 0].min() < -half) or (r[:, 0].max() > half)) for r, _ in rings
        )
        if not outside and not any(turned.any() for _, turned in rings):
            return geometry
        _require_unmeasured(geometry, location)
        return _cut_polygon(rings, mode, half, pole)
    if isinstance(geometry, BaseMultipartGeometry) and not isinstance(
        geometry, shapely.MultiPoint
    ):
        parts = [
            cut(
                part,
                lines,
                mode,
                half,
                pole,
                location=f"{location}, part {i}",
                budget=budget,
            )
            for i, part in enumerate(geometry.geoms)
        ]
        if isinstance(geometry, shapely.MultiLineString | shapely.MultiPolygon):
            flat = [
                piece
                for part in parts
                for piece in shapely.get_parts(part)
                if not piece.is_empty
            ]
            return type(geometry)(flat)
        return shapely.GeometryCollection(parts)
    return geometry


_MAX_SHEETS: Final = 64


def _require_bounded_span(low: float, high: float, full: float) -> None:
    """Reject non-finite or wildly multi-turn longitudes before sheet tiling."""
    if not (math.isfinite(low) and math.isfinite(high)):
        raise GeometryError("antimeridian cutting requires finite longitudes")
    if high - low > _MAX_SHEETS * full:
        turns_spanned = math.ceil((high - low) / full)
        raise GeometryError(
            f"longitude span covers {turns_spanned} full turns, exceeding the "
            f"limit of {_MAX_SHEETS}; check that coordinates are geographic, "
            "not projected"
        )


def _fold_to_sheets(
    rows: FloatArray, turned: IndexArray | None, half: float
) -> tuple[FloatArray, IndexArray]:
    """Fold into sheets. Validated Esri paths need only the per-edge cut limit."""
    full = 2.0 * half
    unwrapped = rows[:, 0] if turned is None else rows[:, 0] + full * turned
    if not bool(np.isfinite(unwrapped).all()):
        raise GeometryError("antimeridian cutting requires finite longitudes")
    if turned is not None and len(unwrapped):
        _require_bounded_span(float(unwrapped.min()), float(unwrapped.max()), full)
    # Shift relative to the first sheet so large constant offsets never overflow intp.
    base_sheet = (
        math.floor((float(unwrapped[0]) + half) / full) if len(unwrapped) else 0
    )
    if abs(base_sheet) > 1_000_000:
        raise GeometryError(
            f"longitude magnitude {float(unwrapped[0]):.3g} is far outside a "
            "geographic range; check that coordinates are geographic, not projected"
        )
    sheet = np.where(unwrapped == half, 0, np.floor((unwrapped + half) / full)).astype(
        np.intp
    )
    folded = rows.copy()
    folded[:, 0] = unwrapped - full * sheet
    seam = np.flatnonzero((folded[:, 0] == -half) | (folded[:, 0] == half))
    if len(seam):
        breaks = (
            np.flatnonzero(
                (np.diff(seam) != 1) | (unwrapped[seam[1:]] != unwrapped[seam[:-1]])
            )
            + 1
        )
        starts = np.r_[0, breaks]
        ends = np.r_[breaks, len(seam)]
        n = len(unwrapped)
        for a, b in zip(starts.tolist(), ends.tolist(), strict=True):
            s = int(seam[a])
            e = int(seam[b - 1]) + 1
            x_seam = float(unwrapped[s])
            cur_sheet = int(sheet[s])
            if folded[s, 0] == half:
                low_sheet, high_sheet = cur_sheet, cur_sheet + 1
            else:
                low_sheet, high_sheet = cur_sheet - 1, cur_sheet
            left_gt = bool(unwrapped[s - 1] > x_seam) if s > 0 else None
            right_gt = bool(unwrapped[e] > x_seam) if e < n else None
            if left_gt is None and right_gt is None:
                continue
            if left_gt is None:
                assert right_gt is not None
                go_high = right_gt
            elif right_gt is None or left_gt == right_gt:
                go_high = left_gt
            else:
                continue
            target_sheet = high_sheet if go_high else low_sheet
            if target_sheet != cur_sheet:
                sheet[s:e] = target_sheet
                folded[s:e, 0] = -half if go_high else half
    return folded, sheet


def _unwrapped(rows: FloatArray, turned: IndexArray, half: float) -> FloatArray:
    out = rows.copy()
    out[:, 0] = rows[:, 0] + 2 * half * turned
    return out


def _cut_line(
    rows: FloatArray,
    turned: IndexArray,
    half: float,
    *,
    budget: Refinement | None = None,
    reserved: int = 0,
) -> list[FloatArray]:
    """The pieces of a line between the places it crosses the antimeridian."""
    full = 2.0 * half
    if budget is not None and budget.max_vertices is not None and len(rows) > 1:
        step_turns = np.abs(np.diff(turned))
        worst = int(step_turns.max())
        if worst > _MAX_SHEETS:
            raise GeometryError(
                f"segment crosses {worst} antimeridian turns, "
                f"exceeding the limit of {_MAX_SHEETS}; check that "
                "coordinates are geographic, not projected"
            )
        seam_count = int(np.sum(np.abs(rows[:, 0]) == half))
        lower_bound = len(rows) + 2 * int(step_turns.sum()) - 3 * seam_count
        if lower_bound > 0:
            budget.check_work(budget.used + lower_bound - reserved)
    pieces: list[FloatArray] = []
    emitted = 0
    current = [rows[0]]
    for index in range(1, len(rows)):
        delta_turn = int(turned[index] - turned[index - 1])
        if delta_turn:
            if abs(delta_turn) > _MAX_SHEETS:
                raise GeometryError(
                    f"segment crosses {abs(delta_turn)} antimeridian turns, "
                    f"exceeding the limit of {_MAX_SHEETS}; check that "
                    "coordinates are geographic, not projected"
                )
            step_sign = 1 if delta_turn > 0 else -1
            before = rows[index - 1].copy()
            after = rows[index].copy()
            after[0] += full * delta_turn
            edge = half * step_sign
            for step in range(abs(delta_turn)):
                cut_x = edge + full * step * step_sign
                share = (cut_x - before[0]) / (after[0] - before[0])
                exit_ = interpolate(before, after, float(share))
                exit_[0] = edge
                if not np.array_equal(exit_, current[-1]):
                    current.append(exit_)
                if len(current) > 1:
                    emitted += len(current)
                    if budget is not None:
                        budget.check_work(budget.used + emitted - reserved)
                    pieces.append(np.array(current))
                entry = exit_.copy()
                entry[0] = -edge
                current = [entry]
        if not delta_turn or not np.array_equal(rows[index], current[-1]):
            current.append(rows[index])
    if budget is not None:
        budget.reserve(emitted + (len(current) if len(current) > 1 else 0) - reserved)
    if len(current) > 1:
        pieces.append(np.array(current))
    return pieces


def polar_pole_latitude(unwrapped: FloatArray, pole: float) -> float:
    """Close through the pole enclosing less spherical area, north for a tie.

    The integral of sin(latitude) d(longitude) along a straight lon/lat
    edge is its longitude step times the mean sine over the edge. Closing
    at either pole contributes opposite full turns. Normalize by winding
    so reversal and the longitude unit do not affect the comparison.
    """
    # A single-hemisphere ring needs no trigonometry. For backtracking
    # spirals this also avoids counting overlapping turns as extra area.
    latitude = unwrapped[:, 1]
    if latitude.min() >= 0:
        return pole
    if latitude.max() < 0:
        return -pole

    lon = unwrapped[:, 0]
    winding = lon[-1] - lon[0]
    lat = np.clip(latitude, -pole, pole) * (math.pi / (2 * pole))
    mean_sine = np.sin(0.5 * (lat[:-1] + lat[1:]))
    mean_sine *= np.sinc(np.diff(lat) / (2 * math.pi))
    integral = float(np.sum(np.diff(lon) * mean_sine))
    if abs(integral) <= 8 * np.finfo(float).eps * abs(winding):
        return pole
    return pole if (integral > 0) == (winding > 0) else -pole


def _polar_is_ccw(unwrapped: FloatArray, pole: float) -> bool:
    """Exact winding of a once-winding unwrapped polar ring (rotation-invariant)."""
    winding = float(unwrapped[-1, 0] - unwrapped[0, 0])
    pole_lat = polar_pole_latitude(unwrapped, pole)
    return (winding > 0.0) == (pole_lat > 0.0)


_SPARSE_TILE_THRESHOLD: Final = 8


def _clip_polar_sparse(
    period: FloatArray,
    x_lo: float,
    x_hi: float,
    pole: float,
    pole_lat: float,
    y_sign: float,
    full: float,
    window: shapely.Polygon,
    *,
    allow_approx_overlap: bool,
) -> shapely.Geometry | None:
    """O(N) sparse per-edge shift clipping for multi-turn polar rings.

    Records only the shifts ``k`` where each edge overlaps ``(x_lo, x_hi)``
    (at most 2 per wrapped edge), avoiding ``O(N * turns)`` dense tiling.
    Returns ``None`` when seam crossings do not strictly alternate and the
    caller should fall back to dense GEOS tiling (for moderate turn counts).
    """
    import shapely

    m = len(period)
    pts: list[tuple[float, float]] = []
    for i in range(m):
        pt = (float(period[i, 0]), float(period[i, 1]) * y_sign)
        if not pts or pts[-1] != pt:
            pts.append(pt)
    m = len(pts)
    if m < 3:
        return shapely.Polygon()

    eps = 1e-12 * (full / 360.0)

    def _snap(x: float) -> float:
        if abs(x - x_lo) <= eps:
            return x_lo
        if abs(x - x_hi) <= eps:
            return x_hi
        return x

    hits_by_k: dict[int, list[int]] = {}
    for i in range(m):
        xa = pts[i][0]
        xb = pts[0][0] + full if i + 1 == m else pts[i + 1][0]
        e_lo = xa if xa <= xb else xb
        e_hi = xb if xa <= xb else xa
        k_start = math.floor((x_lo - eps - e_hi) / full) + 1
        k_end = math.ceil((x_hi + eps - e_lo) / full) - 1
        if k_end - k_start > _MAX_SHEETS:
            raise GeometryError(
                f"polar ring edge spans {k_end - k_start + 1} longitude sheets, "
                f"exceeding the limit of {_MAX_SHEETS}"
            )
        for k in range(k_start, k_end + 1):
            hits_by_k.setdefault(k, []).append(i)

    arcs: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] | None = None
    for k in sorted(hits_by_k):
        shift = full * k
        for i in hits_by_k[k]:
            xa_raw, ya = pts[i]
            if i + 1 == m:
                xb_raw, yb = pts[0][0] + full, pts[0][1]
            else:
                xb_raw, yb = pts[i + 1]
            xa = _snap(xa_raw + shift)
            xb = _snap(xb_raw + shift)
            if xa == xb:
                if x_lo < xa < x_hi and cur is not None and cur[-1] != (xb, yb):
                    cur.append((xb, yb))
                continue
            t_lo = (x_lo - xa) / (xb - xa)
            t_hi = (x_hi - xa) / (xb - xa)
            t0 = max(0.0, min(t_lo, t_hi))
            t1 = min(1.0, max(t_lo, t_hi))
            if t1 <= t0:
                continue
            if t0 == 0.0:
                p0 = (xa, ya)
            else:
                x0_raw = xa + t0 * (xb - xa)
                x0 = x_lo if abs(x0_raw - x_lo) <= abs(x0_raw - x_hi) else x_hi
                p0 = (x0, ya + t0 * (yb - ya))
            if t1 == 1.0:
                p1 = (xb, yb)
            else:
                x1_raw = xa + t1 * (xb - xa)
                x1 = x_lo if abs(x1_raw - x_lo) <= abs(x1_raw - x_hi) else x_hi
                p1 = (x1, ya + t1 * (yb - ya))
            if cur is None:
                cur = [p0, p1]
            elif cur[-1] != p1:
                cur.append(p1)
            if p1[0] == x_lo or p1[0] == x_hi:
                arcs.append(cur)
                cur = None

    if not arcs:
        return shapely.Polygon()

    # Exact O(N log N) seam stitching when arcs do not self-overlap across turns.
    events: list[tuple[tuple[int, float, float, int], bool, int]] = []
    for idx, arc in enumerate(arcs):
        ex, ey = arc[0]
        nx, ny = arc[1]
        if ex == x_hi:
            dx_e = x_hi - nx
            e_key = (0, ey, (ny - ey) / dx_e if dx_e != 0.0 else 0.0, 1)
        else:
            dx_e = nx - x_lo
            e_key = (1, -ey, -(ny - ey) / dx_e if dx_e != 0.0 else 0.0, 1)
        events.append((e_key, True, idx))

        fx, fy = arc[-1]
        px, py = arc[-2]
        if fx == x_hi:
            dx_f = x_hi - px
            f_key = (0, fy, (py - fy) / dx_f if dx_f != 0.0 else 0.0, 0)
        else:
            dx_f = px - x_lo
            f_key = (1, -fy, -(py - fy) / dx_f if dx_f != 0.0 else 0.0, 0)
        events.append((f_key, False, idx))

    events.sort(key=lambda item: item[0])
    alternates = len(events) % 2 == 0
    next_arc: dict[int, tuple[int, bool]] = {}
    if alternates:
        for pos in range(0, len(events), 2):
            f_key, f_is_entry, f_idx = events[pos]
            e_key, e_is_entry, e_idx = events[pos + 1]
            if f_is_entry or not e_is_entry:
                alternates = False
                break
            next_arc[f_idx] = (e_idx, f_key[0] == 0 and e_key[0] == 1)

    if alternates:
        visited = [False] * len(arcs)
        pieces: list[shapely.Geometry] = []
        for start in range(len(arcs)):
            if visited[start]:
                continue
            ring_out: list[tuple[float, float]] = []
            cur_idx = start
            while not visited[cur_idx]:
                visited[cur_idx] = True
                for pt in arcs[cur_idx]:
                    if not ring_out or ring_out[-1] != pt:
                        ring_out.append(pt)
                nxt_idx, crosses_top = next_arc[cur_idx]
                if crosses_top:
                    for corner in ((x_hi, pole), (x_lo, pole)):
                        if not ring_out or ring_out[-1] != corner:
                            ring_out.append(corner)
                cur_idx = nxt_idx
            if len(ring_out) >= 3:
                unmirrored = [(x, y * y_sign) for x, y in ring_out]
                unmirrored.append(unmirrored[0])
                poly = shapely.Polygon(unmirrored)
                if not poly.is_empty:
                    pieces.append(poly)
        if not pieces:
            return shapely.Polygon()
        merged = (
            pieces[0]
            if len(pieces) == 1
            else shapely.union_all(np.array(pieces, dtype=object))
        )
        return _overlay(shapely.intersection, merged, window)

    if not allow_approx_overlap:
        return None

    # Self-overlapping multi-turn spiral: union per-arc strips/lobes via GEOS
    # CascadedPolygonUnion in O(N log N) instead of quadratic tiling.
    strips: list[shapely.Geometry] = []
    for arc in arcs:
        real_arc = [(x, y * y_sign) for x, y in arc]
        sx, ex = real_arc[0][0], real_arc[-1][0]
        strip: shapely.Geometry
        if sx == x_lo and ex == x_hi:
            strip = shapely.Polygon(
                [*real_arc, (x_hi, pole_lat), (x_lo, pole_lat), real_arc[0]]
            )
        elif sx == x_hi and ex == x_lo:
            strip = shapely.Polygon(
                [*real_arc, (x_lo, pole_lat), (x_hi, pole_lat), real_arc[0]]
            )
        else:
            strip = shapely.Polygon([*real_arc, real_arc[0]])
        if not strip.is_empty:
            if not strip.is_valid:
                strip = shapely.make_valid(strip)
            strips.append(strip)
    if not strips:
        return shapely.Polygon()
    merged = (
        strips[0]
        if len(strips) == 1
        else shapely.union_all(np.array(strips, dtype=object))
    )
    return _overlay(shapely.intersection, merged, window)


def clip_polar_ring(
    unwrapped: FloatArray,
    x_lo: float,
    x_hi: float,
    pole: float,
    *,
    full: float,
) -> shapely.Geometry:
    """Clip a pole-winding unwrapped ring to ``[x_lo, x_hi]`` through ``±pole``.

    For normal polar rings, tiles the open period from its global
    ``(min_x, pole-closest y)`` vertex to its global ``(max_x, pole-closest y)``
    vertex and clips via GEOS. For multi-turn backtracking polar rings spanning
    many sheets, uses O(N) sparse per-edge shift clipping so time and memory
    stay linear in vertex count rather than quadratic in turn count.
    """
    import shapely

    span = float(unwrapped[-1, 0] - unwrapped[0, 0])
    ordered = unwrapped[::-1] if span < 0.0 else unwrapped
    open_pts = ordered[:-1]
    if len(open_pts) < 2:
        return shapely.Polygon()
    if not bool(np.isfinite(open_pts[:, :2]).all()):
        raise GeometryError("polar ring contains non-finite coordinates")
    pole_lat = polar_pole_latitude(ordered, pole)
    window = shapely.box(x_lo, -2.0 * pole, x_hi, 2.0 * pole)

    # Multi-winding ring fallback (unusual; once-winding is |span| == full).
    if abs(abs(span) - full) > 1e-6 * full:
        right_top = ordered[-1].copy()
        right_top[1] = pole_lat
        left_top = ordered[0].copy()
        left_top[1] = pole_lat
        closed = np.vstack([ordered, right_top, left_top, ordered[0]])
        return _overlay(shapely.intersection, shapely.Polygon(closed), window)

    y_sign = 1.0 if pole_lat >= 0.0 else -1.0
    xs = open_pts[:, 0]
    ys_pole = open_pts[:, 1] * y_sign
    min_x = float(xs.min())
    min_candidates = np.flatnonzero(xs == min_x)
    i_min = int(min_candidates[int(np.argmax(ys_pole[min_candidates]))])
    if i_min > 0:
        prefix = open_pts[:i_min].copy()
        prefix[:, 0] += full
        period = np.vstack([open_pts[i_min:], prefix])
    else:
        period = open_pts.copy()

    p_xs = period[:, 0]
    p_ys_pole = period[:, 1] * y_sign
    max_x = float(p_xs.max())
    max_candidates = np.flatnonzero(p_xs == max_x)
    i_max = int(max_candidates[int(np.argmax(p_ys_pole[max_candidates]))])

    p_min = float(period[0, 0])
    p_max = float(period[i_max, 0])
    k_lo = math.floor((x_lo - p_max) / full)
    k_hi = math.ceil((x_hi - p_min) / full)
    # Sparse polar clipping is 2D; keep XYZ rings on the height-preserving dense
    # path when bounded (and reject huge multi-turn XYZ rings rather than
    # silently dropping Z values).
    if period.shape[1] == 2 and k_hi - k_lo > _SPARSE_TILE_THRESHOLD:
        sparse = _clip_polar_sparse(
            period,
            x_lo,
            x_hi,
            pole,
            pole_lat,
            y_sign,
            full,
            window,
            allow_approx_overlap=(k_hi - k_lo) > _MAX_SHEETS,
        )
        if sparse is not None:
            return sparse
    _require_bounded_span(p_min, p_max, full)
    if k_hi - k_lo > _MAX_SHEETS:
        raise GeometryError(
            f"polar ring requires {k_hi - k_lo + 1} longitude sheets, "
            f"exceeding the limit of {_MAX_SHEETS}"
        )
    chunks: list[FloatArray] = []
    for k in range(k_lo, k_hi + 1):
        shifted = period.copy()
        shifted[:, 0] += full * k
        chunks.append(shifted)
    tail = period[: i_max + 1].copy()
    tail[:, 0] += full * (k_hi + 1)
    chunks.append(tail)
    tiled = np.vstack(chunks)

    right_top = tiled[-1].copy()
    right_top[1] = pole_lat
    left_top = tiled[0].copy()
    left_top[1] = pole_lat
    closed = np.vstack([tiled, right_top, left_top, tiled[0]])
    return _overlay(shapely.intersection, shapely.Polygon(closed), window)


def _cut_polygon(
    rings: list[Line], mode: Antimeridian, half: float, pole: float
) -> shapely.Geometry:
    """A polygon cut at the antimeridian, closed through any pole it winds round."""
    import shapely

    full = 2 * half
    shell_rows, shell_turns = rings[0]
    shell_polar = int(shell_turns[-1] - shell_turns[0]) != 0
    if shell_polar:
        shell_unw = _unwrapped(shell_rows, shell_turns, half)
        ccw = _polar_is_ccw(shell_unw, pole)
    else:
        unwrapped = _ring(shell_rows, shell_turns, 0, full, pole)
        ccw = bool(shapely.is_ccw(shapely.LinearRing(unwrapped[:, :2])))
    if mode == "unwrap":
        if shell_polar:
            s_low = float(shell_unw[:, 0].min())
            s_high = s_low + full
            shell_geom: shapely.Geometry = clip_polar_ring(
                shell_unw, s_low, s_high, pole, full=full
            )
        else:
            shell_geom = shapely.Polygon(unwrapped)
            s_low, s_high = float(unwrapped[:, 0].min()), float(unwrapped[:, 0].max())
        holes: list[shapely.Geometry] = []
        for rows, turned in rings[1:]:
            if int(turned[-1] - turned[0]) != 0:
                hole_unw = _unwrapped(rows, turned, half)
                holes.append(clip_polar_ring(hole_unw, s_low, s_high, pole, full=full))
            else:
                h_base = _ring(rows, turned, 0, full, pole)
                h_low, h_high = float(h_base[:, 0].min()), float(h_base[:, 0].max())
                _require_bounded_span(h_low, h_high, full)
                _require_bounded_span(s_low, s_high, full)
                lo = int(np.floor((s_low - h_high) / full))
                hi = int(np.ceil((s_high - h_low) / full))
                if hi - lo > _MAX_SHEETS:
                    raise GeometryError(
                        f"hole subtraction requires {hi - lo + 1} longitude "
                        f"sheets, exceeding the limit of {_MAX_SHEETS}"
                    )
                for shift in range(lo, hi + 1):
                    if shift == 0:
                        holes.append(shapely.Polygon(h_base))
                    else:
                        holes.append(
                            shapely.Polygon(_ring(rows, turned + shift, 0, full, pole))
                        )
        area = _difference(shell_geom, holes)
    else:
        window = shapely.box(-half, -2 * pole, half, 2 * pole)
        shell_in_window = _ring_in_window(shell_rows, shell_turns, half, pole, window)
        if shell_in_window is None:
            return shapely.Polygon()
        hole_geoms = [
            geom
            for rows, turned in rings[1:]
            if (geom := _ring_in_window(rows, turned, half, pole, window)) is not None
        ]
        area = _difference(shell_in_window, hole_geoms)

    polygons = [
        part
        for part in shapely.get_parts(area)
        if isinstance(part, shapely.Polygon) and not part.is_empty
    ]
    if not polygons:
        return shapely.Polygon()
    oriented = shapely.orient_polygons(
        np.array(polygons, dtype=object), exterior_cw=not ccw
    )
    return oriented[0] if len(oriented) == 1 else shapely.MultiPolygon(list(oriented))


def _ring_in_window(
    rows: FloatArray,
    turned: IndexArray,
    half: float,
    pole: float,
    window: shapely.Polygon,
) -> shapely.Geometry | None:
    """Clip a ring across every sheet overlapping ``[-half, half]`` and union."""
    import shapely

    full = 2 * half
    if int(turned[-1] - turned[0]) != 0:
        clipped = clip_polar_ring(
            _unwrapped(rows, turned, half), -half, half, pole, full=full
        )
        polar_pieces = [
            part
            for part in shapely.get_parts(clipped)
            if isinstance(part, shapely.Polygon) and not part.is_empty
        ]
        if not polar_pieces:
            return None
        return (
            polar_pieces[0]
            if len(polar_pieces) == 1
            else shapely.MultiPolygon(polar_pieces)
        )

    base = _ring(rows, turned, 0, full, pole)
    low, high = float(base[:, 0].min()), float(base[:, 0].max())
    _require_bounded_span(low, high, full)
    lo_sheet = math.floor((low + half) / full)
    hi_sheet = math.floor((high + half) / full)
    if hi_sheet - lo_sheet > _MAX_SHEETS:
        raise GeometryError(
            f"polygon ring spans {hi_sheet - lo_sheet + 1} longitude sheets, "
            f"exceeding the limit of {_MAX_SHEETS}"
        )
    sheets = range(lo_sheet, hi_sheet + 1)
    pieces: list[shapely.Polygon] = []
    for sheet in sheets:
        ring_k = base if sheet == 0 else _ring(rows, turned, sheet, full, pole)
        clipped = _overlay(shapely.intersection, shapely.Polygon(ring_k), window)
        pieces.extend(
            part
            for part in shapely.get_parts(clipped)
            if isinstance(part, shapely.Polygon) and not part.is_empty
        )
    if not pieces:
        return None
    if len(pieces) == 1:
        return pieces[0]
    return shapely.union_all(np.array(pieces, dtype=object))


def _ring(
    rows: FloatArray, turned: IndexArray, sheet: int, full: float, pole: float
) -> FloatArray:
    """A ring's positions on a sheet of longitude, through a pole it winds round.

    A position on the sheet keeps its value, bit for bit; the others are
    carried the turns they are off it.
    """
    out = rows.copy()
    off = turned != sheet
    out[off, 0] = rows[off, 0] + full * (turned[off] - sheet)
    winding = int(turned[-1] - turned[0])
    if winding:
        latitude = polar_pole_latitude(out, pole)
        last, first = out[-1].copy(), out[0].copy()
        last[1] = first[1] = latitude
        out = np.vstack([out, last, first, out[0]])
    return out


def _difference(
    shell: shapely.Geometry, holes: list[shapely.Geometry]
) -> shapely.Geometry:
    import shapely
    from shapely.errors import GEOSException

    if not holes:
        return shell
    if len(holes) > 1:
        try:
            merged = shapely.union_all(np.array(holes, dtype=object))
            return _overlay(shapely.difference, shell, merged)
        except GEOSException:
            pass
    area: shapely.Geometry = shell
    for hole in holes:
        area = _overlay(shapely.difference, area, hole)
    return area


def _overlay(
    operation: Callable[[shapely.Geometry, shapely.Geometry], shapely.Geometry],
    first: shapely.Geometry,
    second: shapely.Geometry,
) -> shapely.Geometry:
    import shapely
    from shapely.errors import GEOSException

    try:
        return operation(first, second)
    except GEOSException:
        return operation(shapely.make_valid(first), second)
