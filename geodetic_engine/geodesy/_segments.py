"""What a segment between two positions is, and vertices along it.

Private to the package, shared by :mod:`geodetic_engine.geodesy.geometry` and
:mod:`geodetic_engine.geojson`.

A segment between two positions is ``"straight"`` in the CRS they are in, as
Simple Features, RFC 7946 and Esri read it, or a ``"geodesic"``: the shortest
line on the ellipsoid of that CRS, as boundaries on land and at sea are
commonly defined. Neither is straight in another CRS, so vertices are put
along it before transforming, so that no segment is longer than a length
asked for: in the CRS's own units for a straight segment, and in metres along
the ellipsoid for a geodesic.

Positions are rows in value order, ``xy`` then any height, and each line or
ring is a run of consecutive rows with the same part number. The rows given
come back unchanged, bit for bit, with the vertices inserted between them.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

import numpy as np
from numpy.typing import NDArray
from pyproj import CRS, Geod, Transformer

from geodetic_engine.geodesy._crs_tools import half_turn, label, longitude_scale
from geodetic_engine.geodesy._extent import (
    _geographic_horizontal_axes,
    _horizontal_raw,
    _prime_meridian_degrees,
)
from geodetic_engine.geodesy._failures import first_failure, relocated
from geodetic_engine.geodesy.crs import AxisSpec, CoordinateReferenceSystem
from geodetic_engine.geodesy.errors import GeometryError, TransformationFailedError

if TYPE_CHECKING:
    from geodetic_engine.geodesy.result import ArrayTransformationResult
    from geodetic_engine.geodesy.transformation import Transformation

type FloatArray = NDArray[np.float64]
type IndexArray = NDArray[np.intp]
type Segments = Literal["straight", "geodesic"]
type ErrorMetric = Literal["euclidean", "geographic"]

SEGMENTS: Final = ("straight", "geodesic")
VERTEX_CHUNK: Final = 1 << 14
_DEFAULT_EXTRA_VERTICES: Final = 1_000_000


def vertex_batches(
    transformation: Transformation,
    rows: FloatArray,
    epoch: float | None,
    locate: Callable[[int], str],
    *,
    continuous: NDArray[np.bool_] | None = None,
) -> Iterator[ArrayTransformationResult]:
    """Transform spatial columns in bounded blocks, including an empty width probe."""
    if continuous is not None and len(rows):
        yield from _continuous_batches(transformation, rows, epoch, locate, continuous)
        return
    start = 0
    try:
        for result in _blocks(transformation, rows, epoch):
            yield result
            start += result.count
    except TransformationFailedError as error:
        row, failed = error.point, error
        if row is None or not start <= row < len(rows):
            failure = first_failure(
                transformation, rows[start : start + VERTEX_CHUNK], epoch
            )
            if failure is None:
                raise
            row, failed = start + failure.index, failure.error
        raise relocated(failed, locate(row)) from error


def _continuous_batches(
    transformation: Transformation,
    rows: FloatArray,
    epoch: float | None,
    locate: Callable[[int], str],
    continuous: NDArray[np.bool_],
) -> Iterator[ArrayTransformationResult]:
    """Fold validated multi-turn coordinates only at the PROJ boundary."""
    source = transformation.source_crs
    axes = _geographic_horizontal_axes(source)
    assert axes is not None
    col, axis, _, _ = axes
    full = 2 * half_turn(axis)

    for start in range(0, len(rows), VERTEX_CHUNK):
        block = rows[start : start + VERTEX_CHUNK]
        selected = continuous[start : start + len(block)]
        lon = block[:, col]
        outside = selected & (np.abs(lon) > full)
        if outside.any():
            block = block.copy()
            block[outside, col] -= np.rint(lon[outside] / full) * full

        def location(index: int, start: int = start) -> str:
            return locate(start + index)

        yield from vertex_batches(transformation, block, epoch, location)


def longitude_lift(
    transformation: Transformation,
) -> Callable[[FloatArray, FloatArray, NDArray[np.bool_] | slice], FloatArray]:
    """Lift working coordinates and return the residual datum shift in turns."""
    source, target = transformation.source_crs, transformation.target_crs
    axes = _geographic_horizontal_axes(source)
    target_axes = _geographic_horizontal_axes(target)
    assert axes is not None and target_axes is not None
    col, axis, _, _ = axes
    dest, target_axis, _, _ = target_axes
    full = 2 * half_turn(axis)
    period = 2 * half_turn(target_axis)
    source_sign = -1 if axis.direction.lower() == "west" else 1
    target_sign = -1 if target_axis.direction.lower() == "west" else 1
    meridian = (
        _prime_meridian_degrees(_horizontal_raw(source))
        - _prime_meridian_degrees(_horizontal_raw(target))
    ) / 360

    def lift(
        rows: FloatArray, moved: FloatArray, selected: NDArray[np.bool_] | slice
    ) -> FloatArray:
        expected = (rows[selected, col] * source_sign / full + meridian) * target_sign
        lon = moved[selected, dest]
        difference = expected - lon / period
        turns = np.rint(difference)
        moved[selected, dest] = lon + turns * period
        return turns - difference

    return lift


def _projected_span_limit(
    source: CoordinateReferenceSystem, max_abs_lat: float
) -> tuple[int | None, float] | None:
    """Source span below which an edge cannot hide a half-turn of longitude.

    Returns ``(column, half-turn distance)`` for linear eastings,
    ``(None, limit)`` for a 2D chord check, or ``None`` without a scale bound.
    """
    raw = _horizontal_raw(source)
    projection = raw.coordinate_operation
    ellipsoid = raw.ellipsoid
    if projection is None or ellipsoid is None or source.dimension < 2:
        return None
    code = projection.method_code
    params = {p.code: p for p in projection.params}
    if code in (
        "1024",
        "1026",
        "9804",
        "9805",
        "1028",
        "1029",
        "9823",
        "9834",
        "9835",
        "9841",
        "9842",
    ):
        # Cylindrical projections: easting is linear in longitude.
        a, b = ellipsoid.semi_major_metre, ellipsoid.semi_minor_metre
        radius = b if code == "1026" else a
        scale = 1.0
        if code in ("9804", "9841") and "8805" in params:
            scale = float(params["8805"].value)
        elif (
            code in ("9805", "1028", "1029", "9823", "9834", "9835", "9841", "9842")
            and "8823" in params
        ):
            lat_ts = params["8823"]
            phi = float(lat_ts.value) * lat_ts.unit_conversion_factor
            scale = math.cos(phi)
            if code == "9834":
                if b != a:
                    # PROJ builds EPSG 9834 with +R_A (3-term authalic series).
                    e2 = 1.0 - (b * b) / (a * a)
                    radius = a * (1.0 - e2 * (1 / 6 + e2 * (17 / 360 + e2 * 67 / 3024)))
            else:
                scale /= math.hypot(scale, (b / a) * math.sin(phi))
        elif code == "9834" and b != a:
            e2 = 1.0 - (b * b) / (a * a)
            radius = a * (1.0 - e2 * (1 / 6 + e2 * (17 / 360 + e2 * 67 / 3024)))
        if not (
            math.isfinite(scale) and scale > 0 and math.isfinite(radius) and radius > 0
        ):
            return None
        for col, index in enumerate(source.value_axis_order[:2]):
            axis = source.axes[index]
            if axis.direction.lower() in ("east", "west"):
                return (
                    col,
                    math.pi * radius * scale / axis.unit_conversion_factor,
                )
        return None
    if code in ("9807", "9801", "9809", "9810", "9829"):
        # Conformal projections whose point scale never drops below k_min.
        if code == "9829":
            k_min = 0.5
        elif "8805" in params:
            k_min = float(params["8805"].value)
        else:
            k_min = 1.0
        if not (
            math.isfinite(k_min)
            and k_min > 0
            and math.isfinite(max_abs_lat)
            and max_abs_lat < math.pi / 2
        ):
            return None
        a, b = ellipsoid.semi_major_metre, ellipsoid.semi_minor_metre
        unit = max(
            source.axes[index].unit_conversion_factor
            for index in source.value_axis_order[:2]
        )
        if not (math.isfinite(unit) and unit > 0):
            return None
        # Any curve at |lat| <= phi spanning >= pi of longitude has length
        # at least 2 * (b^2 / a) * (pi/2 - phi).
        return None, 1.8 * k_min * (b * b / a) * (math.pi / 2 - max_abs_lat) / unit
    return None


def _blocks(
    transformation: Transformation, rows: FloatArray, epoch: float | None
) -> Iterator[ArrayTransformationResult]:
    batches: Iterable[ArrayTransformationResult]
    if len(rows) <= VERTEX_CHUNK:
        batches = (transformation.transform_arrays(rows, coordinate_epoch=epoch),)
    else:
        batches = transformation.transform_batches(
            (rows[i : i + VERTEX_CHUNK] for i in range(0, len(rows), VERTEX_CHUNK)),
            coordinate_epoch=epoch,
        )
    for result in batches:
        if len(result.columns) != rows.shape[1]:
            raise GeometryError(
                f"{label(transformation.target_crs)} gives {len(result.columns)} "
                f"values per position for {rows.shape[1]} given, "
                "which is not a geometry"
            )
        yield result


@dataclass(slots=True)
class Refinement:
    """One insertion budget shared by all line and ring groups in a call."""

    max_error: float | None
    max_vertices: int | None
    max_refinements: int
    used: int = 0
    replaceable: int = 0
    max_work: int | None = None
    _explicit_limit: bool = False
    wrap_longitude: bool = True
    follow_seam: Callable[[FloatArray, IndexArray, FloatArray], None] | None = None
    max_source_step: float | None = None
    max_target_step: float | None = None
    max_longitude_step: float | None = None
    max_latitude_step: float | None = None
    error_metric: ErrorMetric = "euclidean"

    def __post_init__(self) -> None:
        self._explicit_limit = self.max_vertices is not None
        for name, value in (
            ("max_error", self.max_error),
            ("max_source_step", self.max_source_step),
            ("max_target_step", self.max_target_step),
            ("max_longitude_step", self.max_longitude_step),
            ("max_latitude_step", self.max_latitude_step),
        ):
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a finite positive number")
        if self.error_metric not in ("euclidean", "geographic"):
            raise ValueError("error_metric must be 'euclidean' or 'geographic'")
        if self.max_vertices is not None and (
            type(self.max_vertices) is not int or self.max_vertices < 1
        ):
            raise ValueError("max_vertices must be a positive integer")
        if type(self.max_refinements) is not int or self.max_refinements < 0:
            raise ValueError("max_refinements must be a non-negative integer")

    @property
    def adaptive(self) -> bool:
        return self.max_error is not None or self.has_step_limits

    @property
    def has_step_limits(self) -> bool:
        return (
            self.max_target_step is not None
            or self.max_longitude_step is not None
            or self.max_latitude_step is not None
        )

    def validate_target(self, target: CoordinateReferenceSystem) -> None:
        if (
            self.error_metric == "geographic"
            or self.max_longitude_step is not None
            or self.max_latitude_step is not None
        ) and _geographic_horizontal_axes(target) is None:
            raise GeometryError("geographic refinement requires a geographic target")

    def reserve_input(self, count: int) -> None:
        """Set the default growth allowance once; explicit limits remain absolute."""
        if (
            self.adaptive or self.max_source_step is not None
        ) and self.max_vertices is None:
            self.max_vertices = count + _DEFAULT_EXTRA_VERTICES
        self.reserve(count)

    def set_replaceable(self, count: int) -> None:
        """Record duplicate rows a pending target overlay can drop."""
        self.replaceable = max(0, count)
        if self.max_vertices is None or not self.replaceable:
            self.max_work = None
        else:
            # Keep temporary work bounded separately from the output limit.
            extra = (
                min(self.replaceable, self.max_vertices)
                if self._explicit_limit
                else min(self.replaceable, _DEFAULT_EXTRA_VERTICES)
            )
            self.max_work = self.max_vertices + extra

    def check(self, count: int) -> None:
        if self.max_vertices is not None and count > self.max_vertices:
            raise GeometryError(f"geometry exceeds max_vertices={self.max_vertices}")

    def check_work(self, count: int) -> None:
        self.check(count - self.replaceable)
        if self.max_work is not None and count > self.max_work:
            raise GeometryError(f"geometry exceeds max_vertices={self.max_vertices}")

    def reserve(self, count: int) -> None:
        self.check_work(self.used + count)
        self.used += count

    def long_steps(self, delta: FloatArray, lon: int) -> NDArray[np.bool_]:
        failed = np.zeros(len(delta), dtype=bool)
        if self.max_target_step is not None:
            failed |= np.hypot(delta[:, 0], delta[:, 1]) > self.max_target_step
        if self.max_longitude_step is not None:
            failed |= np.abs(delta[:, lon]) > self.max_longitude_step
        if self.max_latitude_step is not None:
            failed |= np.abs(delta[:, 1 - lon]) > self.max_latitude_step
        return failed

    def exceeds_error(
        self,
        error: FloatArray,
        mid: FloatArray,
        axes: tuple[int, AxisSpec, int, AxisSpec] | None,
    ) -> NDArray[np.bool_]:
        assert self.max_error is not None
        if self.error_metric == "geographic":
            assert axes is not None
            lon, _, lat, latitude = axes
            scale = np.cos(mid[:, lat] * latitude.unit_conversion_factor)
            distance = np.maximum(np.abs(error[:, lon] * scale), np.abs(error[:, lat]))
        else:
            distance = np.hypot(error[:, 0], error[:, 1])
        return ~(distance <= self.max_error)

    def failing_target_steps(
        self, rows: FloatArray, offsets: IndexArray, lon: int
    ) -> IndexArray:
        """Indices of within-part chords exceeding the requested target step limits."""
        chunks: list[IndexArray] = []
        for start in range(0, len(rows) - 1, VERTEX_CHUNK):
            block = rows[start : start + VERTEX_CHUNK + 1, :2]
            failed = self.long_steps(np.diff(block, axis=0), lon)
            if failed.any():
                right = start + np.flatnonzero(failed) + 1
                within = offsets[np.searchsorted(offsets, right)] != right
                if within.any():
                    chunks.append(right[within] - 1)
        return np.concatenate(chunks) if chunks else np.empty(0, dtype=np.intp)

    def check_target_steps(
        self, rows: FloatArray, offsets: IndexArray, lon: int
    ) -> None:
        """Check final chords after longitude lifting and polar overlays."""
        if len(self.failing_target_steps(rows, offsets, lon)):
            raise GeometryError(
                "final geometry exceeds the requested target step limits"
            )

    def check_depth(self, depth: int) -> None:
        if depth >= self.max_refinements:
            raise GeometryError(
                "cannot meet step or midpoint error limits within "
                f"max_refinements={self.max_refinements}"
            )

    def refine_closure(
        self,
        rows: FloatArray,
        parts: IndexArray,
        lon: int,
        *,
        allowed: NDArray[np.bool_] | None = None,
    ) -> tuple[FloatArray, IndexArray]:
        """Bisect newly generated seam and pole edges, which have no source chord."""
        if len(rows) < 2:
            return rows, parts
        delta = np.diff(rows[:, :2], axis=0)
        mask = (parts[1:] == parts[:-1]) & self.long_steps(delta, lon)
        if allowed is not None:
            mask &= allowed
        edges = np.flatnonzero(mask)
        if not len(edges):
            return rows, parts
        span = delta[edges]
        del delta
        # Count each level with Python integers before expanding any edges.
        # Summing per-edge powers of two in intp can wrap past max_vertices.
        depth = np.zeros(len(edges), dtype=np.intp)
        active = np.arange(len(edges))
        total = level = 0
        while len(active):
            self.check_depth(level)
            total += len(active) << level
            self.check(self.used + total)
            if len(rows) + total > np.iinfo(np.intp).max // (
                rows.shape[1] * rows.itemsize
            ):
                raise GeometryError(
                    "refinement would exceed the addressable vertex count"
                )
            level += 1
            depth[active] = level
            span *= 0.5
            failed = self.long_steps(span, lon)
            active, span = active[failed], span[failed]

        # Work on the failing edges only. Keep their original endpoints
        # exact and test the emitted floats, not just the ideal step size.
        pieces = 1 << depth
        owners = np.repeat(np.arange(len(edges)), pieces + 1)
        starts = np.cumsum(pieces + 1) - (pieces + 1)
        fraction = (np.arange(len(owners)) - starts[owners]) / pieces[owners]
        at = edges[owners]
        work = interpolate(rows[at], rows[at + 1], fraction[:, None])
        work[starts] = rows[edges]
        work[starts + pieces] = rows[edges + 1]
        within = owners[1:] == owners[:-1]
        left = np.flatnonzero(
            within & self.long_steps(np.diff(work[:, :2], axis=0), lon)
        )
        levels = depth[owners[left]]
        while len(left):
            # Only rounding at a dyadic boundary normally needs another split.
            self.check_depth(int(levels.max()))
            total += len(left)
            self.check(self.used + total)
            mid = 0.5 * work[left] + 0.5 * work[left + 1]
            if any(
                np.all(mid[:, :2] == work[end, :2], axis=1).any()
                for end in (left, left + 1)
            ):
                raise GeometryError("closure step is smaller than coordinate precision")
            work = np.insert(work, left + 1, mid, axis=0)
            owners = np.insert(owners, left + 1, owners[left])
            left += np.arange(len(left))
            children = np.column_stack((left, left + 1)).ravel()
            failed = self.long_steps(work[children + 1, :2] - work[children, :2], lon)
            left = children[failed]
            levels = np.repeat(levels + 1, 2)[failed]
        self.reserve(total)
        within = owners[1:] == owners[:-1]
        interior = within[1:] & within[:-1]
        at = edges[owners[1:-1][interior]]
        return np.insert(rows, at + 1, work[1:-1][interior], axis=0), np.insert(
            parts, at + 1, parts[at]
        )

    def refine(
        self,
        rows: FloatArray,
        parts: IndexArray,
        transformation: Transformation,
        epoch: float | None,
        locate: Callable[[int, bool], str],
        part_has_z: NDArray[np.bool_] | None = None,
        *,
        has_m: bool = False,
        continuous: NDArray[np.bool_] | None = None,
    ) -> tuple[FloatArray, IndexArray, FloatArray, ArrayTransformationResult]:
        """Bisect only failing source edges, retaining accepted endpoint transforms."""
        target = transformation.target_crs
        axes = _geographic_horizontal_axes(target)
        if axes is None and not target.crs.is_projected:
            if self.max_error is not None:
                raise GeometryError(
                    "max_error requires a geographic or projected target"
                )
            raw = _horizontal_raw(target)
            if not (
                raw.is_engineering
                and raw.coordinate_system is not None
                and raw.coordinate_system.name == "cartesian"
            ):
                raise GeometryError("max_target_step requires a horizontal target")
        lift = (
            longitude_lift(transformation)
            if continuous is not None and axes is not None and self.wrap_longitude
            else None
        )
        chunk = VERTEX_CHUNK
        provenance: ArrayTransformationResult | None = None

        def project(points: FloatArray, edges: IndexArray | None = None) -> FloatArray:
            nonlocal provenance
            xy = np.empty_like(points)
            for start in range(0, len(points), chunk):
                block = points[start : start + chunk]
                span = slice(start, start + len(block))
                winding = None
                if continuous is not None:
                    winding = (
                        continuous[span] if edges is None else continuous[edges[span]]
                    )
                # Only declared XY members have padding. A NaN in an XYZ
                # member must reach the same validation as an ordinary vertex.
                groups: tuple[tuple[IndexArray | slice, int], ...]
                if part_has_z is not None:
                    owners = parts[span] if edges is None else parts[edges[span]]
                    flat = ~part_has_z[owners]
                    groups = ((np.flatnonzero(flat), 2), (np.flatnonzero(~flat), 3))
                else:
                    groups = ((slice(None), block.shape[1] - has_m),)
                for selection, width in groups:
                    values = block[selection, :width]
                    if not len(values):
                        continue

                    def location(
                        row: int,
                        selection: IndexArray | slice = selection,
                        start: int = start,
                    ) -> str:
                        if not isinstance(selection, slice):
                            row = int(selection[row])
                        row += start
                        if edges is not None:
                            return (
                                locate(int(edges[row]), True)
                                + ", midpoint on outgoing segment"
                            )
                        return locate(row, False)

                    block_result = next(
                        vertex_batches(
                            transformation,
                            values,
                            epoch,
                            location,
                            continuous=None if winding is None else winding[selection],
                        )
                    )
                    provenance = provenance or block_result
                    cols = block_result.columns
                    dest = xy[start : start + len(block)]
                    dest[selection, 0] = cols[0]
                    dest[selection, 1] = cols[1]
                    if xy.shape[1] - has_m == 3:
                        dest[selection, 2] = cols[2] if width == 3 else np.nan
                    if has_m:
                        dest[:, -1] = block[:, -1]
            return xy

        xy = project(rows)
        assert provenance is not None
        col = axes[0] if axes is not None else 0
        half = half_turn(axes[1]) if axes is not None else None
        probe = axes is not None and self.wrap_longitude
        span: tuple[int | None, float] | None = None
        linear_longitude = None
        if probe and axes is not None:
            source_crs = transformation.source_crs
            source_axes = _geographic_horizontal_axes(source_crs)
            if source_axes is not None:
                src_col, src_axis, _, _ = source_axes
                linear_longitude = (src_col, longitude_scale(src_axis, axes[1]))
            else:
                lat = xy[:, axes[2]]
                max_abs_lat = (
                    max(abs(lat.min()), abs(lat.max())) * axes[3].unit_conversion_factor
                )
                span = _projected_span_limit(source_crs, max_abs_lat)
                if span is not None:
                    axis, limit = span
                    if axis is not None:
                        probe = bool(np.ptp(rows[:, axis]) >= 0.99 * limit)
                        if probe:
                            assert half is not None
                            src_axis = source_crs.axes[
                                source_crs.value_axis_order[axis]
                            ]
                            scale = half / limit
                            if src_axis.direction.lower() != axes[1].direction.lower():
                                scale = -scale
                            linear_longitude = (axis, scale)
                    else:
                        probe = (
                            math.hypot(np.ptp(rows[:, 0]), np.ptp(rows[:, 1])) >= limit
                        )

        def blocks(
            points: FloatArray,
            moved: FloatArray,
            origins: IndexArray,
            active: IndexArray,
        ) -> Iterator[tuple[FloatArray, FloatArray, IndexArray]]:
            """Process runs of edges, sharing the last endpoint with the next run."""
            stack = [(points, moved, origins, active, 0)]
            while stack:
                points, moved, origins, a, depth = stack.pop()
                if not len(a):
                    yield points[:-1], moved[:-1], origins
                    continue
                work = moved
                use_lifted: NDArray[np.bool_] | None = None
                suspect_edge: NDArray[np.bool_] | None = None
                if lift is not None and continuous is not None:
                    selected = continuous[np.r_[origins, origins[-1] + 1]]
                    if selected.any():
                        work = moved[:, :2].copy()
                        residual = lift(points, work, selected)
                        edge_cont = continuous[origins[a]]
                        # Near a displaced pole, np.rint can jump by a full turn;
                        # fall back to raw wrapped coords for those edges.
                        if np.any(np.abs(residual) >= 0.25):
                            suspect_v = np.zeros(len(points), dtype=bool)
                            suspect_v[selected] = np.abs(residual) >= 0.25
                            suspect_edge = edge_cont & (suspect_v[a] | suspect_v[a + 1])
                            use_lifted = edge_cont & ~suspect_edge
                        else:
                            use_lifted = edge_cont
                delta = work[a + 1, :2] - work[a, :2]
                if suspect_edge is not None and suspect_edge.any():
                    delta = delta.copy()
                    sa = a[suspect_edge]
                    delta[suspect_edge] = moved[sa + 1, :2] - moved[sa, :2]
                # A datum shift can move a just-under-half-turn edge past
                # the seam. Compare signed displacements, not source length.
                expected = None
                if linear_longitude is not None:
                    src_col, factor = linear_longitude
                    x = points[:, src_col]
                    expected = (x[a + 1] - x[a]) * factor
                source_failed = None
                if (
                    depth
                    and self.follow_seam is not None
                    and self.max_source_step is not None
                ):
                    chord = points[a + 1, :2] - points[a, :2]
                    source_failed = (
                        np.hypot(chord[:, 0], chord[:, 1]) > self.max_source_step
                    )
                if self.max_error is None and (
                    not probe or span is not None or expected is not None
                ):
                    needed = self.long_steps(delta, col)
                    if source_failed is not None:
                        needed |= source_failed
                    if expected is not None and half is not None:
                        lost_turn = np.abs(expected - delta[:, col]) > half
                        if suspect_edge is not None:
                            lost_turn &= ~suspect_edge
                        needed |= lost_turn
                    elif probe and span is not None:
                        needed |= (
                            np.hypot(
                                points[a + 1, 0] - points[a, 0],
                                points[a + 1, 1] - points[a, 1],
                            )
                            >= span[1]
                        )
                    if not needed.any():
                        yield points[:-1], moved[:-1], origins
                        continue
                    a, delta = a[needed], delta[needed]
                    if expected is not None:
                        expected = expected[needed]
                    if source_failed is not None:
                        source_failed = source_failed[needed]
                    if use_lifted is not None:
                        use_lifted = use_lifted[needed]
                    if suspect_edge is not None:
                        suspect_edge = suspect_edge[needed]
                samples = 0.5 * points[a] + 0.5 * points[a + 1]
                if self.follow_seam is not None:
                    width = rows.shape[1] - has_m
                    self.follow_seam(points[:, :width], a, samples[:, :width])
                mid = project(samples, origins[a])
                middle = mid[:, :2]
                if lift is not None and use_lifted is not None and use_lifted.any():
                    middle = middle.copy()
                    lift(samples, middle, use_lifted)
                base_a = work[a, :2]
                base_b = work[a + 1, :2]
                if suspect_edge is not None and suspect_edge.any():
                    base_a = base_a.copy()
                    base_b = base_b.copy()
                    sa = a[suspect_edge]
                    base_a[suspect_edge] = moved[sa, :2]
                    base_b[suspect_edge] = moved[sa + 1, :2]
                error = middle - base_a - 0.5 * delta
                if half is not None and self.wrap_longitude:
                    # A long chord through Greenwich has its midpoint between
                    # its endpoints. Only wrap a confirmed crossing.
                    step = delta[:, col]
                    across = np.flatnonzero(np.abs(step) > half)
                    if use_lifted is not None:
                        across = across[~use_lifted[across]]
                    if len(across):
                        across = across[
                            np.abs(error[across, col]) > 0.5 * np.abs(step[across])
                        ]
                        turns = np.rint(step[across] / (2 * half))
                        wrapped = (base_b[across, col] - turns * (2 * half)) - base_a[
                            across, col
                        ]
                        step[across] = wrapped
                        error[across, col] = (
                            middle[across, col] - base_a[across, col] - 0.5 * wrapped
                        )
                    residual = error[:, col]
                    outside = np.abs(residual) > half
                    if outside.any():
                        residual[outside] = (residual[outside] + half) % (
                            2 * half
                        ) - half
                failed = self.long_steps(delta, col)
                if source_failed is not None:
                    failed |= source_failed
                if probe and half is not None:
                    # Close endpoints can hide the long way round. A midpoint
                    # on the opposite hemisphere disambiguates the two arcs.
                    if self.has_step_limits:
                        failed |= np.abs(error[:, col]) > half / 2
                    if expected is not None:
                        # Subdivide if even the seam-corrected chord lost a turn.
                        lost_turn = np.abs(expected - delta[:, col]) > half
                        if suspect_edge is not None:
                            lost_turn &= ~suspect_edge
                        failed |= lost_turn
                if self.max_error is not None:
                    failed |= self.exceeds_error(error, mid, axes)
                if not failed.any():
                    yield points[:-1], moved[:-1], origins
                    continue
                self.check_depth(depth)
                self.reserve(int(failed.sum()))
                left = a[failed]
                right = left + 1
                points = np.insert(points, right, samples[failed], axis=0)
                moved = np.insert(moved, right, mid[failed], axis=0)
                origins = np.insert(origins, right, origins[left])
                left += np.arange(len(left))
                active = np.column_stack((left, left + 1)).ravel()
                # At most two work blocks result from one bisection pass.
                # Visit the left one first to emit final rows in source order.
                for offset in reversed(range(0, len(origins), chunk)):
                    end = offset + chunk
                    subset = active[(active >= offset) & (active < end)] - offset
                    stack.append(
                        (
                            points[offset : end + 1],
                            moved[offset : end + 1],
                            origins[offset:end],
                            subset,
                            depth + 1,
                        )
                    )

        initial = self.used
        width = rows.shape[1]
        out = np.empty((0, width))
        projected = np.empty_like(out)
        owners = np.empty(0, dtype=np.intp)
        cursor = 0
        for start in range(0, len(rows) - 1, chunk):
            stop = min(start + chunk, len(rows) - 1)
            active = np.flatnonzero(parts[start:stop] == parts[start + 1 : stop + 1])
            for source, target_rows, ids in blocks(
                rows[start : stop + 1],
                xy[start : stop + 1],
                np.arange(start, stop, dtype=np.intp),
                active,
            ):
                if self.used == initial:
                    cursor += len(ids)
                    continue
                # Allocate only after the first insertion. Grow owned buffers
                # geometrically so no list of page-sized intermediates survives.
                required = len(rows) + self.used - initial
                if required > len(out):
                    first = not len(out)
                    capacity = max(required, len(out) + len(out) // 8)
                    if self.max_vertices is not None:
                        limit = (
                            self.max_work
                            if self.max_work is not None
                            else self.max_vertices
                        )
                        capacity = max(required, min(capacity, limit))
                    out.resize((capacity, width))
                    projected.resize((capacity, width))
                    owners.resize(capacity)
                    if first:
                        out[:cursor] = rows[:cursor]
                        projected[:cursor] = xy[:cursor]
                        owners[:cursor] = parts[:cursor]
                dest = slice(cursor, cursor + len(ids))
                out[dest] = source
                projected[dest] = target_rows
                owners[dest] = parts[ids]
                cursor += len(ids)
        if not len(out):
            return rows, parts, xy, provenance
        out[cursor], projected[cursor], owners[cursor] = rows[-1], xy[-1], parts[-1]
        out.resize((cursor + 1, width))
        projected.resize((cursor + 1, width))
        owners.resize(cursor + 1)
        return out, owners, projected, provenance


def interpolate(
    start: FloatArray, end: FloatArray, fraction: FloatArray | float
) -> FloatArray:
    """``start + fraction * (end - start)``, weighted where the difference overflows.

    The direct form keeps interpolated ordinates bit-identical to earlier
    releases. Opposite-sign extremes are blended without subtracting them.
    """
    with np.errstate(over="ignore", invalid="ignore"):
        delta = end - start
        result = start + fraction * delta
        lost = ~np.isfinite(delta)
        if lost.any():
            weighted = np.where(
                start == end, start, (1.0 - fraction) * start + fraction * end
            )
            result = np.where(lost, weighted, result)
    return result


def recover_edge_depths(
    edges: IndexArray,
    edge_parts: IndexArray,
    refined_rows: FloatArray,
    refined_offsets: NDArray[np.integer[Any]],
    before_rows: FloatArray,
    before_offsets: NDArray[np.integer[Any]],
    source_crs: CoordinateReferenceSystem,
    densify_step: float | None,
    *,
    strict_source_step: bool,
    max_refinements: int,
    has_m: bool = False,
    part_has_z: NDArray[np.bool_] | None = None,
) -> tuple[IndexArray, IndexArray]:
    """Recover bisection depths and pre-refinement origins in one pass per part."""
    depths = np.empty(len(edges), dtype=np.intp)
    orig_rows = np.empty(len(edges), dtype=np.intp)
    breaks = np.flatnonzero(edge_parts[1:] != edge_parts[:-1]) + 1
    starts = np.r_[0, breaks]
    ends = np.r_[breaks, len(edges)]
    for run_start, run_end in zip(starts.tolist(), ends.tolist(), strict=True):
        part = int(edge_parts[run_start])
        ss, se = int(refined_offsets[part]), int(refined_offsets[part + 1])
        bs, be = int(before_offsets[part]), int(before_offsets[part + 1])
        if se - ss == be - bs:
            depths[run_start:run_end] = 0
            orig_rows[run_start:run_end] = bs + (edges[run_start:run_end] - ss)
            continue
        p0 = before_rows[bs:be]
        s_coords = refined_rows[ss:se]
        width = (
            (3 if part_has_z[part] else 2)
            if part_has_z is not None
            else refined_rows.shape[1]
        )
        j = 0
        prev_i = 0
        i = 0
        cached_j = -1
        seg = p0[:0, :width]
        sub_j = 0
        sub_prev = 0
        sub_i = 0
        for idx in range(run_start, run_end):
            lk = int(edges[idx]) - ss
            while i <= lk and j < len(p0) - 1:
                prev_i = i
                target = p0[j + 1, :width]
                i = prev_i + 1
                while i < len(s_coords) - 1 and not np.array_equal(
                    s_coords[i, :width], target, equal_nan=True
                ):
                    i += 1
                j += 1
            cur_j = j - 1
            orig_rows[idx] = bs + cur_j
            a0, b0 = p0[cur_j, :width], p0[cur_j + 1, :width]
            if densify_step is not None:
                if cur_j != cached_j:
                    cached_j = cur_j
                    seg_budget = (
                        Refinement(
                            None,
                            None,
                            max_refinements,
                            max_source_step=densify_step,
                        )
                        if strict_source_step
                        else None
                    )
                    seg, _, _ = densify_rows(
                        np.vstack((a0, b0)),
                        np.zeros(2, dtype=np.intp),
                        source_crs,
                        densify_step,
                        "straight",
                        seg_budget,
                        has_m=has_m,
                    )
                    sub_j = 0
                    sub_prev = 0
                    sub_i = 0
                sub_s = s_coords[prev_i : i + 1, :width]
                sub_lk = lk - prev_i
                while sub_i <= sub_lk and sub_j < len(seg) - 1:
                    sub_prev = sub_i
                    target = seg[sub_j + 1]
                    sub_i = sub_prev + 1
                    while sub_i < len(sub_s) - 1 and not np.array_equal(
                        sub_s[sub_i], target, equal_nan=True
                    ):
                        sub_i += 1
                    sub_j += 1
                cur_sub = sub_j - 1
                a_edge, b_edge = seg[cur_sub], seg[cur_sub + 1]
            else:
                a_edge, b_edge = a0, b0
            src_a, src_b = s_coords[lk, :width], s_coords[lk + 1, :width]
            lo, hi = a_edge.copy(), b_edge.copy()
            depth = 0
            while depth < max_refinements and not (
                np.array_equal(lo, src_a, equal_nan=True)
                and np.array_equal(hi, src_b, equal_nan=True)
            ):
                mid = 0.5 * lo + 0.5 * hi
                axis = int(np.argmax(np.abs(hi[:2] - lo[:2])))
                if (
                    (src_b[axis] <= mid[axis])
                    if hi[axis] >= lo[axis]
                    else (src_b[axis] >= mid[axis])
                ):
                    hi = mid
                else:
                    lo = mid
                depth += 1
            depths[idx] = depth
    return depths, orig_rows


def _check_source_steps(
    rows: FloatArray,
    parts: IndexArray,
    origins: IndexArray,
    budget: Refinement,
    width: int,
) -> tuple[FloatArray, IndexArray, IndexArray]:
    """Repair intervals lengthened by rounding or following a curved seam."""
    limit = budget.max_source_step
    assert limit is not None
    failures = []
    for start in range(0, len(rows) - 1, VERTEX_CHUNK):
        block = rows[start : start + VERTEX_CHUNK + 1]
        long = np.hypot(np.diff(block[:, 0]), np.diff(block[:, 1])) > limit
        if long.any():
            left = start + np.flatnonzero(long)
            failures.append(left[parts[left] == parts[left + 1]])
    if not failures:
        return rows, parts, origins
    left = np.concatenate(failures)
    depth = 0
    while len(left):
        budget.check_depth(depth)
        a, b = rows[left], rows[left + 1]
        mid = 0.5 * a + 0.5 * b
        if budget.follow_seam is not None:
            budget.follow_seam(rows[:, :width], left, mid[:, :width])
        if any(np.all(mid[:, :2] == end[:, :2], axis=1).any() for end in (a, b)):
            raise GeometryError("max_source_step is smaller than coordinate precision")
        budget.reserve(len(left))
        rows = np.insert(rows, left + 1, mid, axis=0)
        parts = np.insert(parts, left + 1, parts[left])
        origins = np.insert(origins, left + 1, origins[left])
        left += np.arange(len(left))
        children = np.column_stack((left, left + 1)).ravel()
        delta = rows[children + 1, :2] - rows[children, :2]
        left = children[np.hypot(delta[:, 0], delta[:, 1]) > limit]
        depth += 1
    return rows, parts, origins


def densify_rows(
    rows: FloatArray,
    parts: IndexArray,
    crs: CoordinateReferenceSystem,
    length: float,
    segments: Segments,
    budget: Refinement | None = None,
    *,
    has_m: bool = False,
) -> tuple[FloatArray, IndexArray, IndexArray]:
    """``rows`` with vertices between them, no segment longer than ``length``.

    Args:
        rows: Positions, one row each, in value order.
        parts: The line or ring each row is on; a part's rows are consecutive.
        crs: The CRS the positions are in.
        length: The longest segment: in ``crs`` units for straight segments,
            in metres along the ellipsoid for geodesics.
        segments: ``"straight"`` or ``"geodesic"``.
        budget: Optional shared allowance for inserted vertices.
        has_m: Exclude the trailing measure from datum seam calculations.

    Returns:
        The positions with those inserted, the part each is on, and for each
        the row of ``rows`` it is or follows. With no insertions the first
        two arrays are the inputs themselves.

    Raises:
        ValueError: If ``length`` is not a positive number, ``segments`` is
            neither of the above, or a geodesic is asked of a CRS that is not
            on an ellipsoid with longitude and latitude or a map projection.
    """
    require_length(length)
    if segments not in SEGMENTS:
        raise ValueError(f"segments must be one of {SEGMENTS}, not {segments!r}")
    count = len(rows)
    if count < 2:
        return rows, parts, np.arange(count, dtype=np.intp)
    if segments == "straight":
        lengths = np.hypot(np.diff(rows[:, 0]), np.diff(rows[:, 1]))
    else:
        geodesic = _Geodesic(crs)
        lon, lat = geodesic.degrees(rows[:, 0], rows[:, 1])
        azimuth, _, distances = geodesic.geod.inv(lon[:-1], lat[:-1], lon[1:], lat[1:])
        lengths = np.asarray(distances)
    edges = np.flatnonzero((lengths > length) & (parts[1:] == parts[:-1]))
    if not len(edges):
        return rows, parts, np.arange(count, dtype=np.intp)

    with np.errstate(over="ignore"):
        extra = np.ceil(lengths[edges] / length) - 1
    total = float(extra.sum())
    if not math.isfinite(total) or total >= np.iinfo(np.intp).max - count:
        raise GeometryError("densify would exceed the addressable vertex count")
    if budget is not None:
        budget.reserve(int(total))
    strict = budget is not None and budget.max_source_step is not None

    def finish(
        out: FloatArray, owners: IndexArray, origins: IndexArray
    ) -> tuple[FloatArray, IndexArray, IndexArray]:
        width = rows.shape[1] - has_m
        if budget is not None and budget.follow_seam is not None:
            at = np.flatnonzero(origins[1:] == origins[:-1]) + 1
            samples = out[at, :width]
            budget.follow_seam(rows[:, :width], origins[at], samples)
            out[at, :width] = samples
        if strict and budget is not None:
            return _check_source_steps(out, owners, origins, budget, width)
        return out, owners, origins

    # Regularly sampled lines can be expanded directly into strided views,
    # without building a source index and a fraction for each new vertex.
    if segments == "straight" and len(edges) == count - 1 and np.all(extra == extra[0]):
        stride = int(extra[0]) + 1
        del lengths, edges, extra
        out = np.empty((count + int(total), rows.shape[1]))
        out[::stride] = rows
        fractions = np.arange(1, stride, dtype=np.float64)
        if not strict:
            fractions /= stride
        # Loop over the smaller dimension, not the number of edges.
        if len(fractions) <= rows.shape[1]:
            # Compute in contiguous blocks, writing each strided view only once.
            for first in range(0, count - 1, VERTEX_CHUNK):
                block = rows[first : first + VERTEX_CHUNK + 1]
                differences = np.diff(block[:, :2], axis=0)
                if strict:
                    differences /= stride
                stop = (first + len(block) - 1) * stride
                for offset, share in enumerate(fractions, 1):
                    dest = out[first * stride + offset : stop : stride]
                    dest[:, :2] = block[:-1, :2] + differences * share
                    if rows.shape[1] > 2:
                        dest[:, 2:] = interpolate(
                            block[:-1, 2:], block[1:, 2:], offset / stride
                        )
        else:
            interior = out[:-1].reshape(count - 1, stride, rows.shape[1])[:, 1:]
            for col in range(rows.shape[1]):
                if col >= 2:
                    interior[:, :, col] = interpolate(
                        rows[:-1, None, col],
                        rows[1:, None, col],
                        fractions / stride if strict else fractions,
                    )
                    continue
                delta = np.diff(rows[:, col])
                if strict:
                    delta /= stride
                np.multiply(delta[:, None], fractions, out=interior[:, :, col])
                interior[:, :, col] += rows[:-1, None, col]
        origins = np.empty(len(out), dtype=np.intp)
        origins[:-1].reshape(-1, stride)[:] = np.arange(count - 1)[:, None]
        origins[-1] = count - 1
        owners = np.full(len(out), parts[0], dtype=np.intp)
        return finish(out, owners, origins)

    # Only expanding edges need interpolation. Each inserted row follows
    # its original edge start and all preceding insertions.
    pieces = np.ones(count, dtype=np.intp)
    pieces[edges] += extra.astype(np.intp)
    del extra, edges
    origins = np.repeat(np.arange(count, dtype=np.intp), pieces)
    out = np.take(rows, origins, axis=0)
    ends = np.cumsum(pieces)
    for first in range(1, len(out), VERTEX_CHUNK):
        stop = min(first + VERTEX_CHUNK, len(out))
        where = first + np.flatnonzero(
            origins[first:stop] == origins[first - 1 : stop - 1]
        )
        if not len(where):
            continue
        start = origins[where]
        step = where - ends[start] + pieces[start]
        fraction = step / pieces[start]
        if segments == "geodesic":
            ins_lon, ins_lat, _ = geodesic.geod.fwd(
                lon[start],
                lat[start],
                np.asarray(azimuth)[start],
                lengths[start] * fraction,
            )
            # Near the vertex before, as the geodesic runs: 181, not -179.
            ins_lon = (
                lon[start] + (np.asarray(ins_lon) - lon[start] + 180.0) % 360.0 - 180.0
            )
            out[where, 0], out[where, 1] = geodesic.values(ins_lon, np.asarray(ins_lat))
        else:
            for col in range(2):
                low = rows[start, col]
                delta = rows[start + 1, col] - low
                out[where, col] = low + (
                    step * (delta / pieces[start]) if strict else fraction * delta
                )
        if rows.shape[1] > 2:
            out[where, 2:] = interpolate(
                rows[start, 2:], rows[start + 1, 2:], fraction[:, None]
            )
    return finish(out, parts[origins], origins)


def require_length(length: object) -> None:
    """Refuse a segment length that is not a positive, finite number."""
    if (
        isinstance(length, bool)
        or not isinstance(length, int | float)
        or not math.isfinite(length)
        or length <= 0
    ):
        raise ValueError(f"densify is a positive segment length, not {length!r}")


class _Geodesic:
    """A CRS's ellipsoid, and its positions in degrees of longitude and latitude."""

    def __init__(self, crs: CoordinateReferenceSystem) -> None:
        horizontal = _horizontal(crs.crs)
        geod = horizontal.get_geod() if horizontal is not None else None
        if (
            horizontal is None
            or geod is None
            or not (horizontal.is_geographic or horizontal.is_projected)
        ):
            raise ValueError(
                f"geodesics are drawn on an ellipsoid, and {label(crs)} gives "
                "neither longitude and latitude nor a map projection of them"
            )
        self.geod: Geod = geod
        self._factors: tuple[float, float] | None = None
        self._inverse: Transformer | None = None
        self._forward: Transformer | None = None
        if horizontal.is_geographic:
            axes = _geographic_horizontal_axes(crs)
            if axes is None:
                raise ValueError(
                    f"cannot identify longitude and latitude for {label(crs)}"
                )
            self._lon_col, lon_axis, _, lat_axis = axes
            self._factors = (
                math.degrees(lon_axis.unit_conversion_factor)
                * (-1 if lon_axis.direction.lower() == "west" else 1),
                math.degrees(lat_axis.unit_conversion_factor)
                * (-1 if lat_axis.direction.lower() == "south" else 1),
            )
        else:
            base = horizontal.geodetic_crs
            self._inverse = Transformer.from_crs(horizontal, base, always_xy=True)
            self._forward = Transformer.from_crs(base, horizontal, always_xy=True)

    def degrees(self, x: FloatArray, y: FloatArray) -> tuple[FloatArray, FloatArray]:
        if self._factors is not None:
            if self._lon_col:
                x, y = y, x
            return x * self._factors[0], y * self._factors[1]
        assert self._inverse is not None
        lon, lat = self._inverse.transform(x, y)
        return np.asarray(lon), np.asarray(lat)

    def values(self, lon: FloatArray, lat: FloatArray) -> tuple[FloatArray, FloatArray]:
        if self._factors is not None:
            x, y = lon / self._factors[0], lat / self._factors[1]
            return (y, x) if self._lon_col else (x, y)
        assert self._forward is not None
        x, y = (np.asarray(value) for value in self._forward.transform(lon, lat))
        if not (np.isfinite(x).all() and np.isfinite(y).all()):
            raise ValueError(
                "a geodesic leaves the area the source CRS's map projection covers"
            )
        return x, y


def _horizontal(crs: CRS) -> CRS | None:
    """The CRS of a position's longitude and latitude, or easting and northing."""
    current: CRS | None = crs.source_crs if crs.is_bound else crs
    if current is not None and current.is_compound:
        current = current.sub_crs_list[0]
    if current is not None and current.is_bound:
        current = current.source_crs
    if current is None or not (current.is_geographic or current.is_projected):
        return None
    return current
