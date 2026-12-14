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
from typing import TYPE_CHECKING, Final, Literal

import numpy as np
from numpy.typing import NDArray
from pyproj import CRS, Geod, Transformer

from geodetic_engine.geodesy._crs_tools import label
from geodetic_engine.geodesy._extent import _geographic_horizontal_axes
from geodetic_engine.geodesy._failures import first_failure, relocated
from geodetic_engine.geodesy.crs import CoordinateReferenceSystem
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
) -> Iterator[ArrayTransformationResult]:
    """Transform spatial columns in bounded blocks, including an empty width probe."""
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
    wrap_longitude: bool = True
    follow_seam: Callable[[FloatArray, IndexArray, FloatArray], None] | None = None
    max_source_step: float | None = None
    max_target_step: float | None = None
    max_longitude_step: float | None = None
    max_latitude_step: float | None = None
    error_metric: ErrorMetric = "euclidean"

    def __post_init__(self) -> None:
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

    def check(self, count: int) -> None:
        if self.max_vertices is not None and count > self.max_vertices:
            raise GeometryError(f"geometry exceeds max_vertices={self.max_vertices}")

    def reserve(self, count: int) -> None:
        self.check(self.used + count)
        self.used += count

    def _long_steps(self, delta: FloatArray, lon: int) -> NDArray[np.bool_]:
        failed = np.zeros(len(delta), dtype=bool)
        if self.max_target_step is not None:
            failed |= np.hypot(delta[:, 0], delta[:, 1]) > self.max_target_step
        if self.max_longitude_step is not None:
            failed |= np.abs(delta[:, lon]) > self.max_longitude_step
        if self.max_latitude_step is not None:
            failed |= np.abs(delta[:, 1 - lon]) > self.max_latitude_step
        return failed

    def _reserve_refinement(self, depth: int, count: int) -> None:
        if depth == self.max_refinements:
            raise GeometryError(
                "cannot meet target step or midpoint error limits within "
                f"max_refinements={self.max_refinements}"
            )
        self.reserve(count)

    def refine_closure(
        self, rows: FloatArray, parts: IndexArray, lon: int
    ) -> tuple[FloatArray, IndexArray]:
        """Bisect newly generated seam and pole edges, which have no source chord."""
        active = np.flatnonzero(parts[1:] == parts[:-1])
        for depth in range(self.max_refinements + 1):
            delta = rows[active + 1, :2] - rows[active, :2]
            left = active[self._long_steps(delta, lon)]
            if not len(left):
                break
            self._reserve_refinement(depth, len(left))
            mid = 0.5 * rows[left] + 0.5 * rows[left + 1]
            rows = np.insert(rows, left + 1, mid, axis=0)
            parts = np.insert(parts, left + 1, parts[left])
            left += np.arange(len(left))
            active = np.column_stack((left, left + 1)).ravel()
        return rows, parts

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
    ) -> tuple[FloatArray, IndexArray, FloatArray, ArrayTransformationResult]:
        """Bisect only failing source edges, retaining accepted endpoint transforms."""
        active = np.flatnonzero(parts[1:] == parts[:-1])
        target = transformation.target_crs
        axes = _geographic_horizontal_axes(target)
        if axes is None and not target.crs.is_projected:
            raise GeometryError("max_error requires a geographic or projected target")
        chunk = VERTEX_CHUNK
        provenance: ArrayTransformationResult | None = None
        source_parts = parts

        def project(points: FloatArray, edges: IndexArray | None = None) -> FloatArray:
            nonlocal provenance
            xy = np.empty_like(points)
            for start in range(0, len(points), chunk):
                block = points[start : start + chunk]
                # Only declared XY members have padding. A NaN in an XYZ
                # member must reach the same validation as an ordinary vertex.
                groups: tuple[tuple[IndexArray | slice, int], ...]
                if part_has_z is not None:
                    span = slice(start, start + len(block))
                    owners = (
                        source_parts[span]
                        if edges is None
                        else source_parts[edges[span]]
                    )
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
                        vertex_batches(transformation, values, epoch, location)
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
        # Both children still belong to the same input segment, even after
        # earlier insertions have shifted their row numbers.
        sources = active
        for depth in range(self.max_refinements + 1):
            indices: list[IndexArray] = []
            parents: list[IndexArray] = []
            projected: list[FloatArray] = []
            inserted: list[FloatArray] = []
            for start in range(0, len(active), chunk):
                a = active[start : start + chunk]
                source = sources[start : start + chunk]
                samples = 0.5 * rows[a] + 0.5 * rows[a + 1]
                if self.follow_seam is not None:
                    width = rows.shape[1] - has_m
                    self.follow_seam(rows[:, :width], a, samples[:, :width])
                mid = project(samples, source)
                delta = xy[a + 1, :2] - xy[a, :2]
                error = mid[:, :2] - xy[a, :2] - 0.5 * delta
                if axes is not None and self.wrap_longitude:
                    col, axis, _, _ = axes
                    half = math.pi / axis.unit_conversion_factor
                    # A long chord through Greenwich has its midpoint between
                    # its endpoints. Only wrap a confirmed crossing.
                    step = delta[:, col]
                    across = np.flatnonzero(np.abs(step) > half)
                    if len(across):
                        across = across[
                            np.abs(error[across, col]) > 0.5 * np.abs(step[across])
                        ]
                        wrapped = (step[across] + half) % (2 * half) - half
                        step[across] = wrapped
                        error[across, col] = (
                            mid[across, col] - xy[a[across], col] - 0.5 * wrapped
                        )
                    residual = error[:, col]
                    outside = np.abs(residual) > half
                    if outside.any():
                        residual[outside] = (residual[outside] + half) % (
                            2 * half
                        ) - half
                failed = self._long_steps(delta, axes[0] if axes is not None else 0)
                if self.max_error is not None:
                    if self.error_metric == "geographic":
                        assert axes is not None
                        lon, _, lat, latitude = axes
                        scale = np.cos(mid[:, lat] * latitude.unit_conversion_factor)
                        distance = np.maximum(
                            np.abs(error[:, lon] * scale), np.abs(error[:, lat])
                        )
                    else:
                        distance = np.hypot(error[:, 0], error[:, 1])
                    failed |= ~(distance <= self.max_error)
                if not failed.any():
                    continue
                self._reserve_refinement(depth, int(failed.sum()))
                indices.append(a[failed])
                parents.append(source[failed])
                projected.append(mid[failed])
                if self.follow_seam is not None:
                    inserted.append(samples[failed])
            if not indices:
                break
            left = np.concatenate(indices)
            right = left + 1
            points = (
                np.concatenate(inserted)
                if inserted
                else 0.5 * rows[left] + 0.5 * rows[right]
            )
            rows = np.insert(rows, right, points, axis=0)
            xy = np.insert(xy, right, np.concatenate(projected), axis=0)
            parts = np.insert(parts, right, parts[left])
            left += np.arange(len(left))
            active = np.column_stack((left, left + 1)).ravel()
            sources = np.repeat(np.concatenate(parents), 2)
        assert provenance is not None
        return rows, parts, xy, provenance


def densify_rows(
    rows: FloatArray,
    parts: IndexArray,
    crs: CoordinateReferenceSystem,
    length: float,
    segments: Segments,
    budget: Refinement | None = None,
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

    # Regularly sampled lines can be expanded directly into strided views,
    # without building a source index and a fraction for each new vertex.
    if segments == "straight" and len(edges) == count - 1 and np.all(extra == extra[0]):
        stride = int(extra[0]) + 1
        out = np.empty((count + int(total), rows.shape[1]))
        out[::stride] = rows
        fractions = np.arange(1, stride) / stride
        # Loop over the smaller dimension, not the number of edges.
        if len(fractions) <= rows.shape[1]:
            differences = np.diff(rows, axis=0)
            for offset, share in enumerate(fractions, 1):
                out[offset::stride] = rows[:-1] + differences * share
        else:
            interior = out[:-1].reshape(count - 1, stride, rows.shape[1])[:, 1:]
            for col in range(rows.shape[1]):
                delta = np.diff(rows[:, col])
                np.multiply(delta[:, None], fractions, out=interior[:, :, col])
                interior[:, :, col] += rows[:-1, None, col]
        origins = np.empty(len(out), dtype=np.intp)
        origins[:-1].reshape(-1, stride)[:] = np.arange(count - 1)[:, None]
        origins[-1] = count - 1
        return out, np.full(len(out), parts[0], dtype=np.intp), origins

    # Only expanding edges need interpolation. Each inserted row follows
    # its original edge start and all preceding insertions.
    repeats = extra.astype(np.intp)
    start = np.repeat(edges, repeats)
    index = np.arange(len(start), dtype=np.intp)
    where = start + index + 1
    step = index + 1 - np.repeat(np.cumsum(repeats) - repeats, repeats)
    fraction = step / np.repeat(extra + 1, repeats)
    pieces = np.ones(count, dtype=np.intp)
    pieces[edges] += repeats
    origins = np.repeat(np.arange(count, dtype=np.intp), pieces)
    out = np.take(rows, origins, axis=0)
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
    for col in range(2 if segments == "geodesic" else 0, rows.shape[1]):
        low = rows[start, col]
        out[where, col] = low + fraction * (rows[start + 1, col] - low)
    return out, parts[origins], origins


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
