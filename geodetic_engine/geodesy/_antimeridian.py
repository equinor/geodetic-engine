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

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Final, Literal

import numpy as np
from numpy.typing import NDArray

from geodetic_engine.geodesy._failures import failing_rows
from geodetic_engine.geodesy.errors import GeodesyError

if TYPE_CHECKING:
    import shapely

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
    if not len(candidates):
        return crossing
    mid = middle(candidates)
    low = np.minimum(lon[candidates], lon[candidates + 1])
    high = np.maximum(lon[candidates], lon[candidates + 1])
    # The long way round passes between the ends; the short way, past them.
    crossing[candidates[~((mid >= low) & (mid <= high))]] = True
    return crossing


def middles(
    transformation: Transformation,
    rows: FloatArray,
    at: IndexArray,
    epoch: float | None,
) -> FloatArray:
    """The longitude the middle of each source segment from ``at`` goes to, or NaN.

    Args:
        transformation: The transformation the positions went through.
        rows: The source positions as given to it, in value order; a third
            value of NaN stands for a position without a height.
        at: The rows each segment starts at; it ends at the next.
        epoch: The coordinate epoch they were transformed at.
    """
    middle = (rows[at] + rows[at + 1]) / 2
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
        lon[mask] = columns[0]
    return lon


def direct_crossings(
    lon: FloatArray,
    parts: IndexArray,
    closed: NDArray[np.bool_],
    half: float,
) -> NDArray[np.bool_]:
    """Identify antimeridian crossings directly from geographic longitudes.

    Used when no source transformation is available (for example, geometries
    already in WGS 84):

    * Parts that already contain longitudes outside ``[-half, half]`` are
      already unwrapped and keep their supplied sheet displacement (no
      wrapped-jump heuristic is applied).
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
        # Already-unwrapped parts carry explicit sheet offsets; never reinterpret
        # wide steps (such as 0 -> 270) as wrapped jumps in the opposite direction.
        if float(part_lon.min()) < -half or float(part_lon.max()) > half:
            continue
        raw_diffs = np.diff(part_lon)
        abs_diff = np.abs(raw_diffs)
        jumps = np.flatnonzero(abs_diff > half)
        if not len(jumps):
            continue
        full_jumps = jumps[abs_diff[jumps] >= full_thresh]
        if not len(full_jumps):
            crossing[start + jumps] = True
            continue
        is_polar = False
        if closed[part_id]:
            deltas = (raw_diffs + half) % full - half
            deltas = np.where(raw_diffs == half, half, deltas)
            is_polar = abs(float(np.sum(deltas))) > half
        crossing[start + jumps] = True
        if not is_polar:
            crossing[start + full_jumps] = False
    return crossing


def turns(
    lon: FloatArray, parts: IndexArray, crossing: NDArray[np.bool_]
) -> IndexArray:
    """How many turns each position is carried past the antimeridian on its part.

    The first position of each part is carried none.
    """
    step = np.zeros(len(lon), dtype=np.intp)
    if len(lon) > 1:
        across = np.flatnonzero(crossing[:-1])
        # Eastwards over the antimeridian the longitude falls, and is carried on.
        step[across + 1] = np.where(lon[across + 1] < lon[across], 1, -1)
    total = np.cumsum(step)
    first = np.r_[True, parts[1:] != parts[:-1]]
    carried: IndexArray = total - total[np.flatnonzero(first)][np.cumsum(first) - 1]
    return carried


def cut(
    geometry: shapely.Geometry | None,
    lines: Iterator[Line],
    mode: Antimeridian,
    half: float,
    pole: float,
) -> shapely.Geometry | None:
    """``geometry`` cut at the antimeridian, or unwrapped there.

    Args:
        geometry: In a geographic CRS, longitude first, without M values.
        lines: For each of its lines and rings in order, empty ones left out:
            its positions, x, y and any z, and the turns from :func:`turns`.
        mode: ``"split"`` or ``"unwrap"``.
        half: Half a turn of longitude, in its unit.
        pole: The latitude of the poles, in its unit.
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
        if mode == "unwrap":
            return type(geometry)(_unwrapped(rows, turned, half))
        if outside:
            rows, turned = _fold_to_sheets(rows, turned, half)
        pieces = [shapely.LineString(piece) for piece in _cut_line(rows, turned, half)]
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
        return _cut_polygon(rings, mode, half, pole)
    if isinstance(geometry, BaseMultipartGeometry) and not isinstance(
        geometry, shapely.MultiPoint
    ):
        parts = [cut(part, lines, mode, half, pole) for part in geometry.geoms]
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


def _fold_to_sheets(
    rows: FloatArray, turned: IndexArray, half: float
) -> tuple[FloatArray, IndexArray]:
    """Fold already-unwrapped longitudes into ``[-half, half]`` + sheet turns."""
    full = 2.0 * half
    unwrapped = rows[:, 0] + full * turned
    sheet = np.where(unwrapped == half, 0, np.floor((unwrapped + half) / full)).astype(
        np.intp
    )
    folded = rows.copy()
    folded[:, 0] = unwrapped - full * sheet
    return folded, sheet


def _unwrapped(rows: FloatArray, turned: IndexArray, half: float) -> FloatArray:
    out = rows.copy()
    out[:, 0] = rows[:, 0] + 2 * half * turned
    return out


def _cut_line(rows: FloatArray, turned: IndexArray, half: float) -> list[FloatArray]:
    """The pieces of a line between the places it crosses the antimeridian."""
    full = 2.0 * half
    pieces: list[FloatArray] = []
    current = [rows[0]]
    for index in range(1, len(rows)):
        delta_turn = int(turned[index] - turned[index - 1])
        if delta_turn:
            step_sign = 1 if delta_turn > 0 else -1
            before = rows[index - 1].copy()
            after = rows[index].copy()
            after[0] += full * delta_turn
            edge = half * step_sign
            for step in range(abs(delta_turn)):
                cut_x = edge + full * step * step_sign
                share = (cut_x - before[0]) / (after[0] - before[0])
                exit_ = before + share * (after - before)
                exit_[0] = edge
                if not np.array_equal(exit_, current[-1]):
                    current.append(exit_)
                if len(current) > 1:
                    pieces.append(np.array(current))
                entry = exit_.copy()
                entry[0] = -edge
                current = [entry]
        if not np.array_equal(rows[index], current[-1]):
            current.append(rows[index])
    if len(current) > 1:
        pieces.append(np.array(current))
    return pieces


def _cut_polygon(
    rings: list[Line], mode: Antimeridian, half: float, pole: float
) -> shapely.Geometry:
    """A polygon cut at the antimeridian, closed through any pole it winds round."""
    import shapely

    full = 2 * half
    shell_rows, shell_turns = rings[0]
    unwrapped = _ring(shell_rows, shell_turns, 0, full, pole)
    ccw = bool(shapely.is_ccw(shapely.LinearRing(unwrapped[:, :2])))
    if mode == "unwrap":
        shell = shapely.Polygon(unwrapped)
        s_low, s_high = float(unwrapped[:, 0].min()), float(unwrapped[:, 0].max())
        holes: list[shapely.Geometry] = []
        for rows, turned in rings[1:]:
            h_base = _ring(rows, turned, 0, full, pole)
            h_low, h_high = float(h_base[:, 0].min()), float(h_base[:, 0].max())
            lo = int(np.floor((s_low - h_high) / full))
            hi = int(np.ceil((s_high - h_low) / full))
            for shift in range(lo, hi + 1):
                if shift == 0:
                    holes.append(shapely.Polygon(h_base))
                else:
                    holes.append(
                        shapely.Polygon(_ring(rows, turned + shift, 0, full, pole))
                    )
        area = _difference(shell, holes)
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
    base = _ring(rows, turned, 0, full, pole)
    low, high = float(base[:, 0].min()), float(base[:, 0].max())
    sheets = range(
        int(np.floor((low + half) / full)),
        int(np.floor((high + half) / full)) + 1,
    )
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
        latitude = pole if rows[:, 1].max() + rows[:, 1].min() > 0 else -pole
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
