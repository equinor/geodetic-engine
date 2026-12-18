"""Fast NumPy-native Esri JSON geometry reading, writing, and ragged batches.

Private to :mod:`geodetic_engine.geodesy`, backing
:func:`~geodetic_engine.geodesy.geometry.read_geometry`,
:func:`~geodetic_engine.geodesy.geometry.write_geometry`, and
:func:`~geodetic_engine.geodesy.geometry.read_esri_batch`.

Geometries are constructed directly from contiguous ``float64`` NumPy arrays
via Shapely's array/ragged-array C constructors (and ISO WKB for measured
``M``/``ZM`` geometries), avoiding all WKT text formatting and parsing. Polygon
holes are paired to their smallest enclosing exterior ring in bounded blocks using
GEOS's ``STRtree``, with geographic-degree longitude unwrapping, polar closure,
and ``±360°`` shift handling when the CRS is geographic in degrees.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from itertools import batched, chain, pairwise
from typing import TYPE_CHECKING, Any, Final, Literal, cast

import numpy as np
from numpy.typing import NDArray
from pyproj import CRS
from pyproj.exceptions import CRSError

from geodetic_engine._referencing.database import DatabaseIdentity, database_identity
from geodetic_engine.geodesy._antimeridian import (
    _cut_line,
    _cut_polygon,
    _difference,
    _fold_to_sheets,
    _polar_is_ccw,
    clip_polar_ring,
    crossing_edges,
    edge_turns,
    middles,
    unwrapped_ring_is_polar,
)
from geodetic_engine.geodesy._crs_tools import (
    axis_permutation,
    compound,
    half_turn,
    integer_code,
    label,
    matches_source_crs,
    prefer_bound_crs,
    same_crs,
)
from geodetic_engine.geodesy._extent import (
    _geog_to_greenwich_degrees,
    _geographic_horizontal_axes,
    _horizontal_raw,
    _inverse_projection,
    _prime_meridian_degrees,
    check_columns_within_area,
)
from geodetic_engine.geodesy._failures import failing_rows, relocated
from geodetic_engine.geodesy._pipeline_opt import is_horizontal_bookkeeping, parse_steps
from geodetic_engine.geodesy._segments import (
    VERTEX_CHUNK,
    ErrorMetric,
    Refinement,
    densify_rows,
    interpolate,
    longitude_lift,
    recover_edge_depths,
    vertex_batches,
)
from geodetic_engine.geodesy._wkb import (
    empty_wkb,
    linestring_wkb,
    multilinestring_wkb,
    multipoint_wkb,
    multipolygon_wkb,
    point_wkb,
    polygon_wkb,
)
from geodetic_engine.geodesy.crs import CoordinateReferenceSystem
from geodetic_engine.geodesy.errors import (
    CRSNotFoundError,
    GeometryError,
    TransformationFailedError,
    UnresolvableCRSError,
)
from geodetic_engine.geodesy.operation import OperationRoute
from geodetic_engine.geodesy.result import ArrayTransformationResult
from geodetic_engine.geodesy.transformation import _require_in_range

if TYPE_CHECKING:
    import shapely

    from geodetic_engine.geodesy.transformation import Transformation
else:
    from geodetic_engine.geodesy import _shapely as shapely

type FloatArray = NDArray[np.float64]
type OffsetArray = NDArray[np.int64]
type ObjectArray = NDArray[np.object_]
type OuterIndexes = list[tuple[int, shapely.STRtree | None]]
type EsriKind = Literal["point", "multipoint", "polyline", "polygon"]
type EsriRings = Literal["strict", "lenient"]
type Containment = Literal["covers", "representative", "valid"]
type GeographicEdges = Literal["auto", "planar", "shortest"]

ESRI_RINGS: Final = ("strict", "lenient")
ESRI_KINDS: Final = ("point", "multipoint", "polyline", "polygon")
_PART_KEYS: Final = {"multipoint": "points", "polyline": "paths", "polygon": "rings"}

_WKB_POINT: Final = 1
_WKB_LINE_STRING: Final = 2
_WKB_POLYGON: Final = 3
_WKB_MULTI_POINT: Final = 4
_BOOL_TYPES: Final = frozenset({bool, np.bool_})
_MAX_WRAP_SHIFTS: Final = 8
_MAX_RING_PAIRS: Final = 1 << 16
_HELMERT_HEIGHT_LIMIT: Final = 100_000.0


class _LegacyWebMercator(CoordinateReferenceSystem):
    """Keep the Esri wire identifier separate from the operational CRS."""

    __slots__ = ("vertical_wkid",)

    def __init__(
        self, resolved: CoordinateReferenceSystem, vertical: int | None
    ) -> None:
        super().__init__(resolved.crs, resolved.definition)
        self.vertical_wkid = vertical


def _parse_spatial_reference(
    value: object,
) -> tuple[str | None, int | None, int | None] | None:
    """Validate an Esri ``spatialReference`` object into ``(wkt, wkid, vertical)``."""
    if value is None:
        return None
    if type(value) is dict and len(value) == 1:
        wkid = value.get("wkid")
        if type(wkid) is int:
            return (None, wkid, None)
    if type(value) is not dict and not isinstance(value, Mapping):
        raise GeometryError(f"a spatialReference is a JSON object, not {value!r}")
    raw_wkt2 = value.get("wkt2")
    raw_wkt = value.get("wkt")
    if raw_wkt2 is not None and not isinstance(raw_wkt2, str):
        raise GeometryError(
            f"a spatialReference wkt2 is text, not {type(raw_wkt2).__name__}"
        )
    if raw_wkt is not None and not isinstance(raw_wkt, str):
        raise GeometryError(
            f"a spatialReference wkt is text, not {type(raw_wkt).__name__}"
        )
    wkt: str | None = None
    if raw_wkt2 is not None and raw_wkt2.strip():
        wkt = raw_wkt2
    elif raw_wkt is not None and raw_wkt.strip():
        wkt = raw_wkt
    has_wkt = wkt is not None
    wkid_val: int | None = None
    if not has_wkt:
        raw_wkid = value.get("latestWkid", value.get("wkid"))
        if raw_wkid is None:
            if raw_wkt2 is not None or raw_wkt is not None:
                wkt = ""
                has_wkt = True
            else:
                return None
        else:
            wkid_val = (
                raw_wkid if type(raw_wkid) is int else _require_wkid_int(raw_wkid)
            )
            if wkid_val == 3857 and value.get("wkid") == 102113:
                wkid_val = 102113
    raw_vertical = value.get("latestVcsWkid", value.get("vcsWkid"))
    vertical_val: int | None = None
    if raw_vertical is not None:
        vertical_val = (
            raw_vertical
            if type(raw_vertical) is int
            else _require_wkid_int(raw_vertical)
        )
    return (wkt if has_wkt else None, wkid_val, vertical_val)


class _SpatialReferences:
    """Batch cache for Esri ``spatialReference`` resolution.

    Reads :func:`database_identity` at most once per batch instead of stat'ing
    the active PROJ data files on every feature.
    """

    __slots__ = ("_by_key", "_identity")

    def __init__(self) -> None:
        self._identity: DatabaseIdentity | None = None
        self._by_key: dict[
            tuple[str | None, int | None, int | None], CoordinateReferenceSystem
        ] = {}

    def __call__(self, value: object) -> CoordinateReferenceSystem | None:
        if value is None:
            return None
        parsed = _parse_spatial_reference(value)
        if parsed is None:
            return None
        cached = self._by_key.get(parsed)
        if cached is not None:
            return cached
        if self._identity is None:
            self._identity = database_identity()
        resolved = _cached_spatial_reference(*parsed, self._identity)
        self._by_key[parsed] = resolved
        return resolved


def spatial_reference(value: object) -> CoordinateReferenceSystem | None:
    """The CRS an Esri ``spatialReference`` names, by WKT or by WKID."""
    parsed = _parse_spatial_reference(value)
    if parsed is None:
        return None
    return _cached_spatial_reference(*parsed, database_identity())


def _require_wkid_int(wkid: object) -> int:
    if not isinstance(wkid, int) or isinstance(wkid, bool):
        raise GeometryError(f"a WKID is an integer, not {wkid!r}")
    return wkid


@lru_cache(maxsize=256)
def _cached_spatial_reference(
    wkt: str | None,
    wkid: int | None,
    vertical: int | None,
    identity: DatabaseIdentity,
) -> CoordinateReferenceSystem:
    del identity
    if wkt is not None:
        try:
            parsed = CRS.from_wkt(wkt)
        except CRSError as error:
            raise UnresolvableCRSError(
                f"could not resolve Esri spatialReference WKT as a CRS: {error}"
            ) from error
        horizontal = CoordinateReferenceSystem.from_user_input(parsed)
    else:
        assert wkid is not None
        # ArcGIS uses 102113 for Web Mercator metres. The retired registry
        # definition instead declares a sphere with a different datum.
        horizontal = _wkid(3857 if wkid == 102113 else wkid)
    resolved = horizontal if vertical is None else compound(horizontal, _wkid(vertical))
    if wkid == 102113:
        return _LegacyWebMercator(resolved, vertical)
    return resolved


def _wkid(wkid: int) -> CoordinateReferenceSystem:
    """The CRS of an Esri WKID, which counts EPSG codes and Esri's own."""
    if wkid.bit_length() > 63:
        # Also too long to write out past sys.get_int_max_str_digits() digits.
        raise CRSNotFoundError(
            f"the WKID is too large to name a CRS in the active proj.db: {_shown(wkid)}"
        )
    try:
        return CoordinateReferenceSystem.from_user_input(f"EPSG:{wkid}")
    except UnresolvableCRSError:
        try:
            return CoordinateReferenceSystem.from_user_input(f"ESRI:{wkid}")
        except UnresolvableCRSError as error:
            raise UnresolvableCRSError(
                f"WKID {wkid} is neither EPSG:{wkid} nor ESRI:{wkid} in the "
                "active proj.db"
            ) from error


def esri_reference(crs: CoordinateReferenceSystem) -> dict[str, Any]:
    """An Esri ``spatialReference`` for ``crs``: its WKID, else its WKT."""
    if isinstance(crs, _LegacyWebMercator):
        reference = {"wkid": 102113, "latestWkid": 3857}
        if crs.vertical_wkid is not None:
            reference["vcsWkid"] = crs.vertical_wkid
        return reference
    code = integer_code(crs)
    if code is not None and code[0] in ("EPSG", "ESRI"):
        return {"wkid": code[1]}
    if crs.crs.is_compound and len(crs.crs.sub_crs_list) == 2:
        parts = [
            integer_code(CoordinateReferenceSystem(part, part.name))
            for part in crs.crs.sub_crs_list
        ]
        if all(part is not None and part[0] in ("EPSG", "ESRI") for part in parts):
            horizontal, vertical = cast("list[tuple[str, int]]", parts)
            return {"wkid": horizontal[1], "vcsWkid": vertical[1]}
    if crs.is_geographic and any(
        axis.direction.lower() in ("west", "south") for axis in crs.axes
    ):
        # WKT1_ESRI omits AXIS, silently changing the meaning of coordinates.
        return {"wkt2": crs.crs.to_wkt("WKT2_2019")}
    text = crs.crs.to_wkt("WKT1_ESRI")
    if not text:
        raise GeometryError(
            f"{label(crs)} has neither a WKID nor an Esri WKT to write as a "
            "spatialReference"
        )
    return {"wkt": text}


def _coord_permutation(
    crs: CoordinateReferenceSystem | None,
    *,
    has_z: bool,
    has_m: bool,
    to_values: bool,
) -> list[int] | None:
    """Column permutation between declared CRS order and ``xy`` value order."""
    if crs is None:
        raise ValueError("axis_order='crs' needs the CRS whose declared order it is")
    spatial = 3 if has_z else 2
    columns = axis_permutation(crs, spatial, to_values=to_values)
    if has_m:
        columns = [*columns, spatial]
    if columns == list(range(len(columns))):
        return None
    return columns


def from_esri(
    data: Mapping[str, Any],
    *,
    crs: CoordinateReferenceSystem | None = None,
    rings: EsriRings = "strict",
    axis_order: Literal["xy", "crs"] = "xy",
    order_crs: CoordinateReferenceSystem | None = None,
    spatial_refs: _SpatialReferences | None = None,
) -> tuple[shapely.Geometry, CoordinateReferenceSystem | None]:
    """Parse one Esri JSON geometry directly into a Shapely geometry."""
    sr = data.get("spatialReference")
    stated = spatial_reference(sr) if spatial_refs is None else spatial_refs(sr)
    effective_crs = stated if stated is not None else crs
    perm_crs = order_crs if order_crs is not None else effective_crs
    if "curvePaths" in data or "curveRings" in data:
        raise GeometryError("curved geometries are not supported")
    if "x" in data:
        has_z = data.get("z") is not None
        has_m = data.get("m") is not None
        perm = (
            _coord_permutation(perm_crs, has_z=has_z, has_m=has_m, to_values=True)
            if axis_order == "crs"
            else None
        )
        return _esri_point(data, perm=perm), stated
    has_z = bool(data.get("hasZ"))
    has_m = bool(data.get("hasM"))
    width = 2 + has_z + has_m
    perm = (
        _coord_permutation(perm_crs, has_z=has_z, has_m=has_m, to_values=True)
        if axis_order == "crs"
        else None
    )
    if "points" in data:
        return (
            _esri_multipoint(
                data["points"], width, has_z=has_z, has_m=has_m, perm=perm
            ),
            stated,
        )
    if "paths" in data:
        return (
            _esri_polyline(
                data["paths"],
                width,
                has_z=has_z,
                has_m=has_m,
                strict=rings == "strict",
                perm=perm,
            ),
            stated,
        )
    if "rings" in data:
        return (
            _esri_polygon(
                data["rings"],
                width,
                has_z=has_z,
                has_m=has_m,
                axis_info=_geographic_axis_info(effective_crs),
                strict=rings == "strict",
                perm=perm,
            ),
            stated,
        )
    if "xmin" in data:
        xmin, ymin, xmax, ymax = (
            _number(data.get(key)) for key in ("xmin", "ymin", "xmax", "ymax")
        )
        if perm is not None and perm[:2] == [1, 0]:
            xmin, ymin, xmax, ymax = ymin, xmin, ymax, xmax
        return shapely.box(xmin, ymin, xmax, ymax), stated
    raise GeometryError("an Esri JSON geometry has x, points, paths or rings")


def _is_empty_coord(value: object) -> bool:
    return (
        value is None
        or value == "NaN"
        or (isinstance(value, float) and math.isnan(value))
    )


def _empty_geometry(kind: int, *, has_z: bool, has_m: bool) -> shapely.Geometry:
    """Empty Shapely geometry of ``kind`` built directly via ISO WKB (no WKT)."""
    return cast(
        "shapely.Geometry",
        shapely.from_wkb(empty_wkb(kind, has_z=has_z, has_m=has_m)),
    )


def _esri_point(
    data: Mapping[str, Any], *, perm: list[int] | None = None
) -> shapely.Geometry:
    has_z = data.get("z") is not None
    has_m = data.get("m") is not None
    x = data.get("x")
    if _is_empty_coord(x):
        return _empty_geometry(_WKB_POINT, has_z=has_z, has_m=has_m)
    values = [_number(x), _number(data.get("y"))]
    if has_z:
        values.append(_number(data["z"]))
    if has_m:
        values.append(_number(data["m"]))
    if perm is not None:
        values = [values[idx] for idx in perm]
    if not has_m:
        if has_z:
            return shapely.Point(values[0], values[1], values[2])
        return shapely.Point(values[0], values[1])
    arr = np.array(values, dtype=np.float64)
    return cast(
        "shapely.Geometry",
        shapely.from_wkb(point_wkb(arr, has_z=has_z, has_m=True)),
    )


def _esri_multipoint(
    raw: object,
    width: int,
    *,
    has_z: bool,
    has_m: bool,
    perm: list[int] | None = None,
) -> shapely.Geometry:
    items = _array(raw)
    if not items:
        return _empty_geometry(_WKB_MULTI_POINT, has_z=has_z, has_m=has_m)
    coords = _coords_2d(items, width)
    if perm is not None:
        coords = np.ascontiguousarray(coords[:, perm])
    if not has_m:
        offsets = (np.array([0, len(coords)], dtype=np.int64),)
        return cast(
            "shapely.Geometry",
            shapely.from_ragged_array(shapely.GeometryType.MULTIPOINT, coords, offsets)[
                0
            ],
        )
    return cast(
        "shapely.Geometry",
        shapely.from_wkb(multipoint_wkb(coords, has_z=has_z, has_m=True)),
    )


def _esri_polyline(
    raw: object,
    width: int,
    *,
    has_z: bool,
    has_m: bool,
    strict: bool,
    perm: list[int] | None = None,
) -> shapely.Geometry:
    coords, offsets = _parse_paths(raw, width, strict=strict, perm=perm)
    return _polyline_geometry(coords, offsets, has_z=has_z, has_m=has_m)


def _polyline_geometry(
    coords: FloatArray, offsets: OffsetArray, *, has_z: bool, has_m: bool
) -> shapely.Geometry:
    count = len(offsets) - 1
    if count == 0:
        return _empty_geometry(_WKB_LINE_STRING, has_z=has_z, has_m=has_m)
    if count == 1:
        if not has_m:
            return cast("shapely.Geometry", shapely.linestrings(coords))
        return cast(
            "shapely.Geometry",
            shapely.from_wkb(linestring_wkb(coords, has_z=has_z, has_m=True)),
        )
    if not has_m:
        part_offsets = np.array([0, count], dtype=np.int64)
        return cast(
            "shapely.Geometry",
            shapely.from_ragged_array(
                shapely.GeometryType.MULTILINESTRING, coords, (offsets, part_offsets)
            )[0],
        )
    return cast(
        "shapely.Geometry",
        shapely.from_wkb(multilinestring_wkb(coords, offsets, has_z=has_z, has_m=True)),
    )


def _parse_paths(
    raw: object,
    width: int,
    *,
    strict: bool,
    perm: list[int] | None = None,
) -> tuple[FloatArray, OffsetArray]:
    raw_paths = _array(raw)
    if not raw_paths:
        return np.empty((0, width), dtype=np.float64), np.zeros(1, dtype=np.int64)
    kept: list[list[Any]] = []
    lengths: list[int] = []
    for path in raw_paths:
        pts = _array(path)
        n = len(pts)
        if n == 0:
            continue
        if n < 2:
            if not strict:
                continue
            raise GeometryError(f"path has {n} position; a line needs at least 2")
        kept.append(pts)
        lengths.append(n)
    if not kept:
        return np.empty((0, width), dtype=np.float64), np.zeros(1, dtype=np.int64)
    flat = [pt for path in kept for pt in path]
    coords = _coords_2d(flat, width)
    if perm is not None:
        coords = np.ascontiguousarray(coords[:, perm])
    offsets = np.empty(len(lengths) + 1, dtype=np.int64)
    offsets[0] = 0
    np.cumsum(np.asarray(lengths, dtype=np.int64), out=offsets[1:])
    return coords, offsets


def _reverses_xy(perm: list[int] | None) -> bool:
    """Whether ``perm`` swaps the first two axes (reflecting 2D ring winding)."""
    return perm is not None and perm[:2] == [1, 0]


@dataclass(frozen=True, slots=True)
class _PairedFeature:
    """Ring pairing result together with any geographic normalization applied."""

    groups: list[tuple[int, list[int]]]
    ring_xy: dict[int, FloatArray]
    hole_shift: dict[int, float]
    polar_flags: NDArray[np.bool_]
    work_polys: ObjectArray | None
    wide_edges: NDArray[np.intp] | None = None

    @property
    def normalized(self) -> bool:
        return bool(
            self.wide_edges is not None
            or self.ring_xy
            or self.polar_flags.any()
            or any(self.hole_shift.values())
        )


def _swap_xy_coords(coords: FloatArray) -> FloatArray:
    """Return a contiguous copy of ``coords`` with columns 0 and 1 swapped."""
    out = coords.copy()
    out[:, [0, 1]] = coords[:, [1, 0]]
    return out


def _swap_xy_geom(geom: shapely.Geometry) -> shapely.Geometry:
    """Swap columns 0 and 1 of a non-measured Shapely geometry, preserving Z."""
    if shapely.is_empty(geom):
        return geom
    has_z = bool(shapely.has_z(geom))
    coords = shapely.get_coordinates(geom, include_z=has_z)
    coords[:, [0, 1]] = coords[:, [1, 0]]
    return shapely.set_coordinates(geom, coords)


def _esri_polygon(
    raw: object,
    width: int,
    *,
    has_z: bool,
    has_m: bool,
    axis_info: tuple[int, float, float] | None,
    strict: bool,
    perm: list[int] | None = None,
) -> shapely.Geometry:
    raw_rings = _array(raw)
    if not raw_rings:
        return _empty_geometry(_WKB_POLYGON, has_z=has_z, has_m=has_m)

    kept_rings: list[list[Any]] = []
    kept_indices: list[int] = []
    lengths: list[int] = []
    for index, ring in enumerate(raw_rings):
        pts = _array(ring)
        if len(pts) < 3:
            if not pts or not strict:
                continue
            raise GeometryError(
                f"ring {index} is not a ring: a ring needs at least 3 positions, "
                f"got {len(pts)}"
            )
        kept_rings.append(pts)
        kept_indices.append(index)
        lengths.append(len(pts))

    if not kept_rings:
        return _empty_geometry(_WKB_POLYGON, has_z=has_z, has_m=has_m)

    flat = [pt for ring in kept_rings for pt in ring]
    orig_coords = _coords_2d(flat, width)
    if perm is not None:
        orig_coords = np.ascontiguousarray(orig_coords[:, perm])
    if (
        len(lengths) == 1
        and lengths[0] >= 4
        and not has_m
        and (axis_info is None or np.ptp(orig_coords[:, axis_info[0]]) <= axis_info[1])
    ):
        # GEOS closes a single ordinary shell without ragged packing or pairing.
        polygon = shapely.Polygon(orig_coords)
        if not polygon.area:
            if strict:
                raise GeometryError(f"ring {kept_indices[0]} is not a ring: zero area")
            return _empty_geometry(_WKB_POLYGON, has_z=has_z, has_m=False)
        if strict and polygon.exterior.is_ccw != _reverses_xy(perm):
            raise GeometryError(
                f"ring {kept_indices[0]} runs counterclockwise, which makes it a hole, "
                "but it is inside no clockwise ring"
            )
        return polygon
    orig_lengths = np.asarray(lengths, dtype=np.int64)
    orig_offsets = np.empty(len(lengths) + 1, dtype=np.int64)
    orig_offsets[0] = 0
    np.cumsum(orig_lengths, out=orig_offsets[1:])

    orig_coords, orig_offsets, kept = _close_and_filter_batch_rings(
        orig_coords, orig_offsets, None, kept_indices, strict=strict
    )
    if not kept.all():
        kept_indices = [kept_indices[i] for i in np.flatnonzero(kept)]
    ring_count = len(orig_offsets) - 1
    if ring_count == 0:
        return _empty_geometry(_WKB_POLYGON, has_z=has_z, has_m=has_m)

    swap_lonlat = axis_info is not None and axis_info[0] == 1
    geographic = None if axis_info is None else (axis_info[1], axis_info[2])
    work_coords = _swap_xy_coords(orig_coords) if swap_lonlat else orig_coords
    xy = np.ascontiguousarray(work_coords[:, :2])

    paired = _pair_feature_rings(
        xy,
        orig_offsets,
        kept_indices,
        geographic=geographic,
        strict=strict,
        invert_winding=_reverses_xy(perm) ^ swap_lonlat,
        full_coords=work_coords if has_z and not has_m else None,
    )
    return _build_polygon_from_paired(
        work_coords,
        orig_offsets,
        paired,
        has_z=has_z,
        has_m=has_m,
        geographic=geographic,
        swap_output_xy=swap_lonlat,
    )


def _build_polygon_from_paired(
    orig_coords: FloatArray,
    orig_offsets: OffsetArray,
    paired: _PairedFeature,
    *,
    has_z: bool,
    has_m: bool,
    geographic: tuple[float, float] | None,
    swap_output_xy: bool = False,
) -> shapely.Geometry:
    """Materialize a paired feature, normalizing polar/dateline/shifted footprints."""
    groups = paired.groups
    if not groups:
        return _empty_geometry(_WKB_POLYGON, has_z=has_z, has_m=has_m)

    if paired.normalized:
        assert geographic is not None
        rings, lengths, counts = _materialize_paired_rings(
            orig_coords,
            orig_offsets,
            paired,
            has_z=has_z,
            has_m=has_m,
            geographic=geographic,
            swap_output_xy=swap_output_xy,
        )
        if not rings:
            return _empty_geometry(_WKB_POLYGON, has_z=has_z, has_m=has_m)
        coords = np.vstack(rings)
        ring_offsets = _offsets(lengths)
        poly_offsets = _offsets(counts)
    else:
        src = _swap_xy_coords(orig_coords) if swap_output_xy else orig_coords
        coords, ring_offsets, poly_offsets = _pack_groups(src, orig_offsets, groups)
    single = len(poly_offsets) == 2
    if has_m:
        data = (
            polygon_wkb(coords, ring_offsets, has_z=has_z, has_m=True)
            if single
            else multipolygon_wkb(
                coords, ring_offsets, poly_offsets, has_z=has_z, has_m=True
            )
        )
        return cast("shapely.Geometry", shapely.from_wkb(data))
    offsets = (ring_offsets, poly_offsets)
    return cast(
        "shapely.Geometry",
        shapely.from_ragged_array(
            shapely.GeometryType.POLYGON
            if single
            else shapely.GeometryType.MULTIPOLYGON,
            coords,
            offsets
            if single
            else (*offsets, np.array([0, len(poly_offsets) - 1], dtype=np.int64)),
        )[0],
    )


def _offsets(lengths: Sequence[int] | OffsetArray) -> OffsetArray:
    offsets = np.empty(len(lengths) + 1, dtype=np.int64)
    offsets[0] = 0
    np.cumsum(lengths, out=offsets[1:])
    return offsets


def _materialize_paired_rings(
    orig_coords: FloatArray,
    orig_offsets: OffsetArray,
    paired: _PairedFeature,
    *,
    has_z: bool,
    has_m: bool,
    geographic: tuple[float, float],
    swap_output_xy: bool = False,
) -> tuple[list[FloatArray], list[int], list[int]]:
    """Extract normalized ``(ring_arrays, ring_lengths, part_counts)`` for a batch."""
    half, pole = geographic
    ring_arrays: list[FloatArray] = []
    ring_lengths: list[int] = []
    part_ring_counts: list[int] = []
    if paired.wide_edges is not None:
        # Encode the long way round explicitly, interpolating Z and M as well.
        edges = paired.wide_edges
        mid = 0.5 * orig_coords[edges] + 0.5 * orig_coords[edges + 1]
        orig_coords = np.insert(orig_coords, edges + 1, mid, axis=0)
        orig_offsets = orig_offsets + np.searchsorted(edges, orig_offsets)
    for outer_idx, holes in paired.groups:
        needs_overlay = bool(paired.polar_flags[outer_idx]) or any(
            bool(paired.polar_flags[h]) or math.isnan(paired.hole_shift.get(h, 0.0))
            for h in holes
        )
        if needs_overlay and has_m:
            raise GeometryError(
                "Esri JSON polygon rings with M values cannot be closed across "
                "poles or clipped across the antimeridian"
            )
        if not needs_overlay:
            for pos, r_idx in enumerate((outer_idx, *holes)):
                s, e = int(orig_offsets[r_idx]), int(orig_offsets[r_idx + 1])
                arr = orig_coords[s:e].copy()
                if r_idx in paired.ring_xy:
                    arr[:, :2] = paired.ring_xy[r_idx]
                if pos > 0:
                    sh = paired.hole_shift.get(r_idx, 0.0)
                    if math.isfinite(sh) and sh != 0.0:
                        arr[:, 0] += sh
                if swap_output_xy:
                    arr = _swap_xy_coords(arr)
                ring_arrays.append(arr)
                ring_lengths.append(len(arr))
            part_ring_counts.append(1 + len(holes))
            continue

        assert paired.work_polys is not None
        outer_geom = paired.work_polys[outer_idx]
        hole_geoms: list[shapely.Geometry] = []
        for h_idx in holes:
            h_geom = paired.work_polys[h_idx]
            sh = paired.hole_shift.get(h_idx, 0.0)
            if math.isnan(sh):
                wrapped = _wrap_polygon_to_world(h_geom, half=half, pole=pole)
                if wrapped is not None:
                    hole_geoms.append(wrapped)
            elif sh != 0.0:
                hole_geoms.append(_shift_x(np.array([h_geom], dtype=object), sh)[0])
            else:
                hole_geoms.append(h_geom)
        diff = _difference(outer_geom, hole_geoms) if hole_geoms else outer_geom
        polys = [
            p
            for p in shapely.get_parts(diff)
            if isinstance(p, shapely.Polygon) and not p.is_empty
        ]
        if not polys:
            continue
        _, p_coords, p_offs = shapely.to_ragged_array(polys, include_z=has_z)
        if swap_output_xy:
            p_coords = _swap_xy_coords(p_coords)
        p_ring_off, p_poly_off = p_offs[0], p_offs[1]
        for rs, re in pairwise(p_poly_off):
            part_ring_counts.append(int(re) - int(rs))
            for r in range(int(rs), int(re)):
                vs, ve = int(p_ring_off[r]), int(p_ring_off[r + 1])
                ring_arrays.append(np.ascontiguousarray(p_coords[vs:ve]))
                ring_lengths.append(ve - vs)
    return ring_arrays, ring_lengths, part_ring_counts


def _scale_axis(values: FloatArray, origin: float) -> tuple[FloatArray, int]:
    """Translate one coordinate axis and scale by an exact power of two if needed."""
    with np.errstate(over="ignore"):
        delta = values - origin
    if not len(delta):
        return delta, 0
    peak = float(np.max(np.abs(delta)))
    if peak == 0.0:
        return delta, 0
    if not math.isfinite(peak):
        raw_peak = float(np.max(np.abs(values)))
        _, exp = math.frexp(raw_peak)
        shift = min(1020, exp)
        factor = math.ldexp(1.0, -shift)
        return values * factor - origin * factor, shift
    if 1e-145 <= peak <= 1e145:
        return delta, 0
    _, exp = math.frexp(peak)
    shift = max(-1020, min(1020, exp))
    factor = math.ldexp(1.0, -shift)
    return delta * factor, shift


def _ring_scaled_deltas(
    ring_xy: FloatArray, ox: float, oy: float
) -> tuple[FloatArray, FloatArray, int]:
    """Translate one ring and scale X and Y independently by exact powers of two."""
    dx, shift_x = _scale_axis(ring_xy[:, 0], ox)
    dy, shift_y = _scale_axis(ring_xy[:, 1], oy)
    return dx, dy, shift_x + shift_y


def _signed_areas2(xy: FloatArray, offsets: NDArray[np.integer[Any]]) -> FloatArray:
    """Twice the signed area of every closed ring, translated to its first vertex.

    Negative for clockwise rings (Esri JSON exteriors), positive for
    counterclockwise rings (Esri JSON holes). Translating each ring to its
    origin prevents catastrophic cancellation at large coordinate offsets.
    """
    ring_count = len(offsets) - 1
    if ring_count == 0:
        return np.empty(0, dtype=np.float64)
    lengths = np.diff(offsets)
    starts = offsets[:-1]
    ox = np.repeat(xy[starts, 0], lengths)
    oy = np.repeat(xy[starts, 1], lengths)
    with np.errstate(over="ignore"):
        dx = xy[:, 0] - ox
        dy = xy[:, 1] - oy
    peak = max(float(np.max(np.abs(dx))), float(np.max(np.abs(dy))))
    if peak <= 1e145:
        cross = dx[:-1] * dy[1:] - dx[1:] * dy[:-1]
        if ring_count > 1:
            cross[offsets[1:-1] - 1] = 0.0
        out = cast("FloatArray", np.add.reduceat(cross, starts))
        for r in np.flatnonzero(np.abs(out) < 1e-290).tolist():
            s, e = int(offsets[r]), int(offsets[r + 1])
            rdx, rdy, _ = _ring_scaled_deltas(xy[s:e], float(xy[s, 0]), float(xy[s, 1]))
            out[r] = _fsum_area2(rdx[:-1] * rdy[1:] - rdx[1:] * rdy[:-1])
        return out
    out = np.empty(ring_count, dtype=np.float64)
    for r, (s, e) in enumerate(pairwise(offsets.tolist())):
        rdx, rdy, _ = _ring_scaled_deltas(xy[s:e], float(xy[s, 0]), float(xy[s, 1]))
        out[r] = _fsum_area2(rdx[:-1] * rdy[1:] - rdx[1:] * rdy[:-1])
    return out


def _fsum_area2(cross: FloatArray) -> float:
    try:
        return math.fsum(cross)
    except (OverflowError, ValueError):
        with np.errstate(over="ignore", invalid="ignore"):
            return float(np.sum(cross))


def _canonical_signed_areas2(
    xy: FloatArray, offsets: NDArray[np.integer[Any]]
) -> FloatArray:
    """Rotation- and reversal-invariant twice-signed area for shell ranking."""
    ring_count = len(offsets) - 1
    if ring_count == 0:
        return np.empty(0, dtype=np.float64)
    lengths = np.diff(offsets)
    starts = offsets[:-1]
    min_x = np.minimum.reduceat(xy[:, 0], starts)
    min_y = np.minimum.reduceat(xy[:, 1], starts)
    ox = np.repeat(min_x, lengths)
    oy = np.repeat(min_y, lengths)
    with np.errstate(over="ignore"):
        dx = xy[:, 0] - ox
        dy = xy[:, 1] - oy
    peak = max(float(np.max(np.abs(dx))), float(np.max(np.abs(dy))))
    if peak <= 1e145:
        cross = dx[:-1] * dy[1:] - dx[1:] * dy[:-1]
        out = np.fromiter(
            (_fsum_area2(cross[s : e - 1]) for s, e in pairwise(offsets.tolist())),
            dtype=np.float64,
            count=ring_count,
        )
        recompute = np.flatnonzero(np.abs(out) < 1e-290).tolist()
        if not recompute:
            return out
    else:
        out = np.empty(ring_count, dtype=np.float64)
        recompute = list(range(ring_count))
    huge: list[tuple[int, float, tuple[int, float]]] = []
    tiny: list[tuple[int, float, tuple[int, float]]] = []
    for r in recompute:
        s, e = int(offsets[r]), int(offsets[r + 1])
        rdx, rdy, shift = _ring_scaled_deltas(xy[s:e], float(min_x[r]), float(min_y[r]))
        m = _fsum_area2(rdx[:-1] * rdy[1:] - rdx[1:] * rdy[:-1])
        if m == 0.0:
            out[r] = 0.0
            continue
        sig, exp_m = math.frexp(abs(m))
        total_exp = exp_m + shift
        if total_exp > 1020:
            huge.append((r, math.copysign(1.0, m), (total_exp, sig)))
        elif total_exp < -1020:
            tiny.append((r, math.copysign(1.0, m), (total_exp, sig)))
        else:
            out[r] = math.ldexp(m, shift)
    if huge:
        # Preserve exact relative ordering for > 2^1020 areas strictly above
        # every non-overflowing area and below math.inf.
        rank_of = {key: idx for idx, key in enumerate(sorted({k for _, _, k in huge}))}
        base = math.ldexp(1.0, 1021)
        step = math.ulp(base)
        for r, sign, key in huge:
            out[r] = sign * (base + rank_of[key] * step)
    if tiny:
        # Preserve exact relative ordering for < 2^-1021 areas strictly above
        # zero and below every normal reconstructed area (>= 2^-1021).
        rank_of = {key: idx for idx, key in enumerate(sorted({k for _, _, k in tiny}))}
        sub_step = math.ldexp(1.0, -1074)
        for r, sign, key in tiny:
            out[r] = sign * ((rank_of[key] + 1) * sub_step)
    return out


def _ring_area2_fsum(xy: FloatArray) -> float:
    if len(xy) < 4:
        return 0.0
    dx, dy, shift = _ring_scaled_deltas(
        xy, float(xy[:, 0].min()), float(xy[:, 1].min())
    )
    m = abs(_fsum_area2(dx[:-1] * dy[1:] - dx[1:] * dy[:-1]))
    if m == 0.0 or shift == 0:
        return m
    _, exp_m = math.frexp(m)
    if exp_m + shift > 1020:
        return math.ldexp(1.0, 1021)
    if exp_m + shift < -1020:
        return math.ldexp(1.0, -1074)
    return math.ldexp(m, shift)


def _canonical_area2(geom: shapely.Geometry) -> float:
    """Rotation-invariant twice-unsigned area of a polygon or multipolygon."""
    if shapely.is_empty(geom):
        return 0.0
    if isinstance(geom, shapely.Polygon):
        total = _ring_area2_fsum(shapely.get_coordinates(geom.exterior))
        if geom.interiors:
            total -= math.fsum(
                _ring_area2_fsum(shapely.get_coordinates(ring))
                for ring in geom.interiors
            )
        return total
    if isinstance(geom, shapely.MultiPolygon | shapely.GeometryCollection):
        return math.fsum(_canonical_area2(part) for part in geom.geoms)
    return 0.0


def _shortest_turns(delta: FloatArray, half: float) -> FloatArray:
    """Whole-turn adjustments for shortest paths, keeping the sign of half-turn ties."""
    return cast(
        "FloatArray", np.sign(delta) * np.ceil((np.abs(delta) - half) / (2 * half))
    )


def _shortest_longitudes(
    lon: FloatArray,
    offsets: OffsetArray,
    half: float,
    *,
    locked: NDArray[np.bool_] | None = None,
) -> None:
    """Unwrap each run independently, keeping the sign of half-turn ties."""
    if len(lon) < 2:
        return
    delta = np.diff(lon, prepend=lon[0])
    delta[offsets[:-1]] = 0
    turns = _shortest_turns(delta, half)
    if locked is not None:
        turns[locked] = 0
    full = 2 * half
    same = delta == turns * full
    same[offsets[:-1]] = False
    has_full_turn = np.any(same & (turns != 0))
    np.cumsum(turns, out=turns)
    turns -= np.repeat(turns[offsets[:-1]], np.diff(offsets))
    unwrapped = lon - turns * full
    # Original coordinates have already passed the CRS range checks.
    # A 350 -> 10 edge would otherwise reach 370. Move the whole run.
    if unwrapped.max() > full or unwrapped.min() < -full:
        starts = offsets[:-1]
        low = np.minimum.reduceat(unwrapped, starts)
        high = np.maximum.reduceat(unwrapped, starts)
        outside = (low < -full) | (high > full)
        for i in np.flatnonzero(outside):
            shift = np.rint((low[i] + high[i]) / (2 * full))
            if shift:
                run = slice(offsets[i], offsets[i + 1])
                unwrapped[run] = lon[run] - (turns[run] + shift) * full
    if has_full_turn:
        # A full-turn difference can be exact even when subtracting the
        # period from an endpoint is not (e.g. 359.9 - 360 != -0.1).
        anchors = np.maximum.accumulate(np.where(same, 0, np.arange(len(lon))))
        first, last = offsets[:-1], offsets[1:] - 1
        closed = last[lon[first] == lon[last]]
        unwrapped[anchors[closed]] = unwrapped[closed]
        unwrapped[same] = unwrapped[anchors[same]]
    lon[:] = unwrapped


def _resolved_longitudes(
    coords: FloatArray,
    offsets: OffsetArray,
    info: tuple[int, float, float] | None,
) -> FloatArray | None:
    """Remember per-edge endpoints when sheet rounding pushed a step past half."""
    if info is None or len(coords) < 2:
        return None
    col, half, _ = info
    lon = coords[:, col]
    diffs = np.abs(np.diff(lon))
    diffs[offsets[1:-1] - 1] = 0
    over = np.flatnonzero(diffs > half)
    if not len(over):
        return None
    saved = np.full((len(lon), 2), np.nan, dtype=np.float64)
    saved[over + 1, 0] = lon[over]
    saved[over + 1, 1] = lon[over + 1]
    saved.flags.writeable = False
    return saved


def _unchanged_edges(
    lon: FloatArray, offsets: OffsetArray, saved: FloatArray | None
) -> NDArray[np.bool_] | None:
    """Edges whose endpoints still hold their saved unwrapped longitudes."""
    if saved is None or len(lon) < 2:
        return None
    locked = np.zeros(len(lon), dtype=bool)
    locked[1:] = (lon[:-1] == saved[1:, 0]) & (lon[1:] == saved[1:, 1])
    locked[offsets[:-1]] = False
    return locked if locked.any() else None


def _extended_longitudes(
    coords: FloatArray, info: tuple[int, float, float] | None
) -> FloatArray | None:
    """Remember generated turns only when no single sheet fits the input range."""
    if info is None or not len(coords):
        return None
    col, half, _ = info
    lon = coords[:, col]
    if lon.min() >= -2 * half and lon.max() <= 2 * half:
        return None
    saved = lon.copy()
    saved.flags.writeable = False
    return saved


def _prepare_geographic_rings(
    xy: FloatArray,
    offsets: OffsetArray,
    jumps: NDArray[np.bool_],
    *,
    half: float = 180.0,
) -> tuple[FloatArray, NDArray[np.bool_]]:
    """Unwrap geographic rings jumping past ``±half`` and flag pole-winding rings."""
    # Accumulate integer sheet changes, resetting at each ring. Only explicit
    # sheet displacements and full-turn edges require individual interpretation.
    xs = xy[:, 0]
    delta = np.diff(xs, prepend=xs[0])
    starts = offsets[:-1]
    delta[starts] = 0
    sheets = np.cumsum(np.where(delta > half, -1, delta < -half))
    sheets -= np.repeat(sheets[starts], np.diff(offsets))
    out = xy.copy()
    out[:, 0] += sheets * (2 * half)
    polar = sheets[offsets[1:] - 1] != 0
    special = _ring_overhang_flags(xy, offsets, half=half) | (
        np.maximum.reduceat(np.abs(delta), starts) >= 2 * half - 1e-9 * half / 180
    )
    for i in np.flatnonzero(special & jumps):
        start, end = offsets[i : i + 2]
        out[start:end], polar[i] = _unwrap_ring(xy[start:end], half=half)
    return out, polar


def _unwrap_ring(ring: FloatArray, *, half: float = 180.0) -> tuple[FloatArray, bool]:
    """Unwrap one closed geographic ring; flag pole-winding rings.

    Distinguishes pole-winding rings from planar full-world bands using
    rotation-invariant longitude winding, and preserves explicit displacements
    on already-unwrapped rings outside ``[-half, half]`` (suppressing only
    single-turn ``±2*half`` seam returns so ``0..2*half`` polar rings still
    close through the pole).
    """
    full = 2.0 * half
    eps = 1e-9 * (full / 360.0)
    xs = ring[:, 0]
    raw_diffs = np.diff(xs)
    abs_diffs = np.abs(raw_diffs)
    single_turn = np.abs(abs_diffs - full) <= eps
    already_unwrapped = (
        float(xs.min()) < -half
        or float(xs.max()) > half
        or (
            bool(single_turn.any()) and not bool((abs_diffs[~single_turn] > half).any())
        )
    )
    if already_unwrapped:
        if unwrapped_ring_is_polar(xs, ring[:, 1], raw_diffs, single_turn, half=half):
            deltas = np.where(single_turn, 0.0, raw_diffs)
            unwrapped = ring.copy()
            np.cumsum(deltas, out=unwrapped[1:, 0])
            unwrapped[1:, 0] += ring[0, 0]
            return unwrapped, True
        return ring, False

    deltas = (raw_diffs + half) % full - half
    deltas = np.where(raw_diffs == half, half, deltas)
    winding = float(np.sum(deltas))
    if abs(winding) > half:
        unwrapped = ring.copy()
        np.cumsum(deltas, out=unwrapped[1:, 0])
        unwrapped[1:, 0] += ring[0, 0]
        return unwrapped, True
    if np.any(single_turn):
        return ring, False
    unwrapped = ring.copy()
    np.cumsum(deltas, out=unwrapped[1:, 0])
    unwrapped[1:, 0] += ring[0, 0]
    unwrapped[-1] = unwrapped[0]
    return unwrapped, False


def _ring_overhang_flags(
    xy: FloatArray, offsets: OffsetArray, *, half: float = 180.0
) -> NDArray[np.bool_]:
    """Whether each ring in ``(xy, offsets)`` extends outside ``[-half, half]``."""
    ring_count = len(offsets) - 1
    if ring_count == 0 or len(xy) == 0:
        return np.zeros(ring_count, dtype=np.bool_)
    outside = (xy[:, 0] < -half) | (xy[:, 0] > half)
    return cast("NDArray[np.bool_]", np.maximum.reduceat(outside, offsets[:-1]))


def _ring_jump_flags(
    xy: FloatArray, offsets: OffsetArray, *, half: float = 180.0
) -> NDArray[np.bool_]:
    """Flag longitude jumps and rings that close on a different sheet."""
    ring_count = len(offsets) - 1
    if ring_count == 0 or len(xy) < 2:
        return np.zeros(ring_count, dtype=np.bool_)
    diffs = np.abs(np.diff(xy[:, 0]))
    if ring_count > 1:
        diffs[offsets[1:-1] - 1] = 0.0
    jumps = np.maximum.reduceat(diffs, offsets[:-1]) > half
    jumps |= xy[offsets[:-1], 0] != xy[offsets[1:] - 1, 0]
    return jumps


def _outer_indexes(outers: ObjectArray) -> OuterIndexes:
    """Partition even a single hole's worst-case fan-out before querying GEOS."""
    if len(outers) == 1:
        return [(0, None)]
    return [
        (start, shapely.STRtree(outers[start : start + _MAX_RING_PAIRS]))
        for start in range(0, len(outers), _MAX_RING_PAIRS)
    ]


def _periodic_pairs(
    fixed: FloatArray, moving: FloatArray, full: float, *, containment: bool
) -> Iterator[tuple[int, int, int, int]]:
    """Yield moving/fixed indexes and the feasible range of whole-turn shifts."""
    eps = 1e-9 * full / 360

    def windows(bounds: FloatArray) -> tuple[FloatArray, FloatArray]:
        center = (bounds[:, 0] + bounds[:, 2]) * 0.5 % full
        radius = np.minimum(bounds[:, 2] - bounds[:, 0], full) * 0.5 + eps
        return center, radius

    # Index one period of bounding boxes, not a copy of every ring per turn.
    # The nearest of three images suffices to find every candidate pair.
    centers, radius = windows(fixed)
    boxes = shapely.box(centers - radius, fixed[:, 1], centers + radius, fixed[:, 3])
    moving_centers, reach = windows(moving)
    for base in range(0, len(boxes), _MAX_RING_PAIRS):
        tree = shapely.STRtree(boxes[base : base + _MAX_RING_PAIRS])
        step = _MAX_RING_PAIRS // len(tree)
        for start in range(0, len(moving), step):
            block = slice(start, start + step)
            for image in (0, 1, -1):
                center = moving_centers[block] + image * full
                queries = shapely.box(
                    center - reach[block],
                    moving[block, 1],
                    center + reach[block],
                    moving[block, 3],
                )
                q, o = tree.query(queries)
                if not len(q):
                    continue
                q += start
                o += base
                keep = np.rint((centers[o] - moving_centers[q]) / full) == image
                if containment:
                    keep &= (fixed[o, 1] <= moving[q, 1]) & (
                        fixed[o, 3] >= moving[q, 3]
                    )
                else:
                    keep &= q < o  # Each distinct pair only once.
                q, o = q[keep], o[keep]
                west, east = (0, 2) if containment else (2, 0)
                lo = np.ceil((fixed[o, 0] - moving[q, west] - eps) / full).astype(
                    np.intp
                )
                hi = np.floor((fixed[o, 2] - moving[q, east] + eps) / full).astype(
                    np.intp
                )
                keep = (lo <= hi) & ((lo < 0) | (hi > 0))
                yield from zip(
                    q[keep].tolist(),
                    o[keep].tolist(),
                    lo[keep].tolist(),
                    hi[keep].tolist(),
                    strict=True,
                )


def _covering_pairs(
    outers: ObjectArray,
    indexes: OuterIndexes,
    queries: ObjectArray,
    *,
    representative: bool = False,
) -> Iterator[tuple[NDArray[np.intp], NDArray[np.intp]]]:
    """Yield bounded (hole, shell) matches, reusing shell edges across holes."""
    if representative:
        bounds = shapely.bounds(queries)
        envelopes = shapely.bounds(outers)
        queries = shapely.point_on_surface(queries)
    for base, tree in indexes:
        width = 1 if tree is None else len(tree)
        step = _MAX_RING_PAIRS // width
        seen = np.zeros(width, dtype=np.bool_) if len(queries) > step else None
        for start in range(0, len(queries), step):
            block = queries[start : start + step]
            if tree is None:
                outer = outers[0]
                if len(queries) > 1 and start == 0:
                    shapely.prepare(outer)
                try:
                    mask = shapely.covers(outer, block)
                except shapely.errors.GEOSException:
                    mask = np.array([_safe_covers(outer, q) for q in block])
                q = np.flatnonzero(mask)
                o = np.zeros(len(q), dtype=np.intp)
            else:
                q, o = tree.query(block)
                if not len(q):
                    continue
                # covers uses the prepared *first* argument, unlike a
                # covered_by predicate on the tree's input holes.
                if len(queries) > 1:
                    ids, counts = np.unique(o, return_counts=True)
                    repeated = counts > 1
                    if seen is not None:
                        repeated |= seen[ids]
                        seen[ids] = True
                    if repeated.any():
                        shapely.prepare(outers[base + ids[repeated]])
                o += base
                try:
                    mask = shapely.covers(outers[o], block[q])
                except shapely.errors.GEOSException:
                    mask = np.fromiter(
                        (
                            _safe_covers(outers[j], block[i])
                            for i, j in zip(q, o, strict=True)
                        ),
                        dtype=np.bool_,
                        count=len(q),
                    )
                q, o = q[mask], o[mask]
            q += start
            if representative and len(q):
                inner, outer_bounds = bounds[q], envelopes[o]
                keep = np.all(inner[:, :2] >= outer_bounds[:, :2], axis=1) & np.all(
                    inner[:, 2:] <= outer_bounds[:, 2:], axis=1
                )
                q, o = q[keep], o[keep]
            if len(q):
                yield q, o


def _find_enclosed_by_tree(
    cand_ids: list[int],
    cand_polys: ObjectArray,
    cand_areas: FloatArray,
    outer_ids: NDArray[np.intp],
    outer_polys: ObjectArray,
    outer_areas: FloatArray,
    *,
    containment: Containment,
    outer_world_span: NDArray[np.bool_] | None = None,
    allow_shifts: bool = False,
    half: float = 180.0,
    pole: float = 90.0,
) -> set[int]:
    """Return candidate ring IDs enclosed under the selected ownership policy."""
    if not cand_ids or len(outer_ids) == 0:
        return set()
    full = 2.0 * half
    enclosed: set[int] = set()
    indexes = _outer_indexes(outer_polys)
    candidates = np.asarray(cand_ids, dtype=np.intp)

    def _query(
        queries: ObjectArray,
        query_pos: list[int],
        target_indexes: OuterIndexes,
        target_ids: NDArray[np.intp],
        target_polys: ObjectArray,
        target_areas: FloatArray,
    ) -> None:
        if len(queries) == 0:
            return
        positions = np.asarray(query_pos, dtype=np.intp)
        for q, o in _covering_pairs(
            target_polys,
            target_indexes,
            queries,
            representative=containment == "representative",
        ):
            pos = positions[q]
            valid = (target_ids[o] != candidates[pos]) & (
                target_areas[o] > cand_areas[pos]
            )
            enclosed.update(candidates[np.unique(pos[valid])].tolist())

    all_pos = list(range(len(cand_ids)))
    _query(cand_polys, all_pos, indexes, outer_ids, outer_polys, outer_areas)

    if allow_shifts:
        for shift in (full, -full):
            rem = [pos for pos in all_pos if cand_ids[pos] not in enclosed]
            if not rem:
                break
            shifted = _shift_x(cand_polys[rem], shift)
            _query(shifted, rem, indexes, outer_ids, outer_polys, outer_areas)

        if outer_world_span is not None and bool(outer_world_span.any()):
            rem = [pos for pos in all_pos if cand_ids[pos] not in enclosed]
            if rem:
                rem_bounds = shapely.bounds(cand_polys[rem])
                wrapped_polys: list[shapely.Geometry] = []
                wrapped_pos: list[int] = []
                for local_i, pos in enumerate(rem):
                    if (
                        float(rem_bounds[local_i, 0]) < -half
                        or float(rem_bounds[local_i, 2]) > half
                    ):
                        wrapped = _wrap_polygon_to_world(
                            cand_polys[pos], half=half, pole=pole
                        )
                        if wrapped is not None:
                            wrapped_polys.append(wrapped)
                            wrapped_pos.append(pos)
                if wrapped_polys:
                    ws_idx = np.flatnonzero(outer_world_span)
                    ws_ids = outer_ids[ws_idx]
                    ws_polys = outer_polys[ws_idx]
                    ws_areas = outer_areas[ws_idx]
                    ws_tree = _outer_indexes(ws_polys)
                    _query(
                        np.array(wrapped_polys, dtype=object),
                        wrapped_pos,
                        ws_tree,
                        ws_ids,
                        ws_polys,
                        ws_areas,
                    )

    return enclosed


def _pair_feature_rings(
    xy: FloatArray,
    offsets: OffsetArray,
    orig_indices: list[int],
    *,
    geographic: tuple[float, float] | None,
    strict: bool,
    invert_winding: bool = False,
    full_coords: FloatArray | None = None,
    containment: Containment = "covers",
    shortest: bool = False,
    locked: NDArray[np.bool_] | None = None,
    keep_zero_area: bool = False,
) -> _PairedFeature:
    """Classify and pair one polygon feature's rings per component.

    For geographic CRSs (degrees, grads, or radians) with ``> half`` longitude
    jumps, resolves planar versus geographic interpretation per ring and
    returns normalized ring coordinates / clipped work polygons alongside the
    paired groups so downstream callers materialize valid footprints.
    """
    ring_count = len(offsets) - 1
    zeros = np.zeros(ring_count, dtype=np.bool_)
    area_sign = -1.0 if invert_winding else 1.0
    jump_flags = (
        zeros
        if geographic is None
        else _ring_jump_flags(xy, offsets, half=geographic[0])
    )
    if not jump_flags.any():
        groups, first_bad, _, hole_shifts = _try_pair_rings(
            xy,
            offsets,
            orig_indices,
            geographic=geographic,
            polar_flags=zeros,
            strict=strict,
            area_sign=area_sign,
            containment=containment,
            shortest=shortest,
            keep_zero_area=keep_zero_area,
        )
        if strict and first_bad is not None:
            raise GeometryError(
                f"ring {first_bad} runs counterclockwise, which makes it a hole, "
                "but it is inside no clockwise ring"
            )
        fast_polys: ObjectArray | None = None
        if any(math.isnan(sh) for sh in hole_shifts.values()):
            src = (
                full_coords[:, :3]
                if full_coords is not None and full_coords.shape[1] >= 3
                else xy
            )
            fast_polys = shapely.from_ragged_array(
                shapely.GeometryType.POLYGON,
                src,
                (offsets, np.arange(ring_count + 1, dtype=np.int64)),
            )
        return _PairedFeature(groups, {}, hole_shifts, zeros, fast_polys)

    assert geographic is not None
    half, pole = geographic
    full = 2.0 * half
    eps = 1e-9 * (full / 360.0)
    if shortest:
        geo_xy = xy.copy()
        _shortest_longitudes(geo_xy[:, 0], offsets, half, locked=locked)
        polar_flags = (
            np.abs(geo_xy[offsets[1:] - 1, 0] - geo_xy[offsets[:-1], 0]) > half
        )
    else:
        geo_xy, polar_flags = _prepare_geographic_rings(
            xy, offsets, jump_flags, half=half
        )
    planar_areas2 = _canonical_signed_areas2(xy, offsets) * area_sign
    geo_areas2 = _canonical_signed_areas2(geo_xy, offsets) * area_sign
    work_areas2 = planar_areas2.copy()
    src = full_coords if full_coords is not None else xy
    geo_src = (
        np.column_stack((geo_xy, src[:, 2])) if full_coords is not None else geo_xy
    )
    ring_parts = (offsets, np.arange(ring_count + 1, dtype=np.int64))
    work_polys = shapely.from_ragged_array(
        shapely.GeometryType.POLYGON, src, ring_parts
    )
    geo_polys = shapely.from_ragged_array(
        shapely.GeometryType.POLYGON, geo_src, ring_parts
    )
    ring_geo_xy: dict[int, FloatArray] = {}
    jumping_nonpolar = jump_flags & ~polar_flags
    # A planar shell owning an ordinary hole is unambiguous, even when its
    # closing edge would wind round the southern (rather than northern) pole.
    if (
        not shortest
        and np.any(polar_flags & (planar_areas2 < 0))
        and np.any(~jump_flags & (planar_areas2 > 0))
    ):
        # Include ordinary shells so a nested island claims its own holes.
        planar_groups, _, _, _ = _try_pair_rings(
            xy,
            offsets,
            orig_indices,
            geographic=None,
            polar_flags=zeros,
            strict=False,
            prebuilt=(work_polys, planar_areas2),
            containment=containment,
        )
        for shell, children in planar_groups:
            if (
                polar_flags[shell]
                and children
                and work_polys[shell].is_valid
                and any(not jump_flags[h] for h in children)
            ):
                polar_flags[shell] = False
    for idx in np.flatnonzero(polar_flags).tolist():
        ring = geo_src[offsets[idx] : offsets[idx + 1]]
        clipped = clip_polar_ring(ring, -half, half, pole, full=full)
        work_polys[idx] = clipped
        sign = (1.0 if _polar_is_ccw(ring, pole) else -1.0) * area_sign
        work_areas2[idx] = sign * _canonical_area2(clipped)

    # A wide clockwise exterior can look like an eastward polar hole after
    # unwrapping. Use that interpretation only with a covering cap or world band.
    ambiguous = np.flatnonzero(polar_flags & (planar_areas2 < 0) & (work_areas2 > 0))
    if not shortest and len(ambiguous):
        outer = np.flatnonzero(work_areas2 < 0)
        enclosed = _find_enclosed_by_tree(
            ambiguous.tolist(),
            work_polys[ambiguous],
            work_areas2[ambiguous],
            outer,
            work_polys[outer],
            -work_areas2[outer],
            containment=containment,
        )
        for idx in ambiguous.tolist():
            if idx not in enclosed:
                planar = shapely.Polygon(src[offsets[idx] : offsets[idx + 1]])
                if planar.is_valid:
                    polar_flags[idx] = False
                    work_polys[idx] = planar
                    work_areas2[idx] = planar_areas2[idx]

    if shortest:
        work_polys[jumping_nonpolar] = geo_polys[jumping_nonpolar]
        work_areas2[jumping_nonpolar] = geo_areas2[jumping_nonpolar]
        for idx in np.flatnonzero(jumping_nonpolar).tolist():
            ring_geo_xy[idx] = geo_xy[offsets[idx] : offsets[idx + 1]]
        jumping_nonpolar = zeros

    # Step 1: Unwrap planar-CCW jumping rings unless enclosed by a planar-CW outer.
    step1_cands = np.flatnonzero(
        jumping_nonpolar & (planar_areas2 > 0) & (geo_areas2 < 0)
    ).tolist()
    if step1_cands:
        p_outer_ids = np.flatnonzero((~polar_flags) & (work_areas2 < 0.0))
        enclosed_s1 = _find_enclosed_by_tree(
            step1_cands,
            work_polys[step1_cands],
            planar_areas2[step1_cands],
            p_outer_ids,
            work_polys[p_outer_ids],
            np.abs(work_areas2[p_outer_ids]),
            containment=containment,
            allow_shifts=False,
            half=half,
            pole=pole,
        )
        for idx in step1_cands:
            if idx not in enclosed_s1:
                work_polys[idx] = geo_polys[idx]
                work_areas2[idx] = geo_areas2[idx]
                ring_geo_xy[idx] = geo_xy[offsets[idx] : offsets[idx + 1]]

    # Step 2: Unwrap planar-CW jumping rings whose geo-CCW form is enclosed by
    # another exterior (e.g. a dateline hole inside a dateline/polar/world
    # outer), excluding planar islands that sit inside an already-classified
    # planar-CCW hole (such as world shell + planar hole + wide CW island).
    step2_cands = np.flatnonzero(
        jumping_nonpolar & (planar_areas2 < 0) & (geo_areas2 > 0)
    ).tolist()
    if step2_cands:
        p_hole_ids = np.flatnonzero((~polar_flags) & (work_areas2 > 0.0))
        if len(p_hole_ids):
            planar_islands = _find_enclosed_by_tree(
                step2_cands,
                work_polys[step2_cands],
                -planar_areas2[step2_cands],
                p_hole_ids,
                work_polys[p_hole_ids],
                work_areas2[p_hole_ids],
                containment=containment,
                allow_shifts=False,
                half=half,
                pole=pole,
            )
            step2_cands = [idx for idx in step2_cands if idx not in planar_islands]
    if step2_cands:
        all_outer_ids = np.flatnonzero(work_areas2 < 0.0)
        if len(all_outer_ids):
            outer_polys_s2 = work_polys[all_outer_ids]
            outer_bounds_s2 = shapely.bounds(outer_polys_s2)
            outer_ws = polar_flags[all_outer_ids] | (
                (outer_bounds_s2[:, 0] <= -half + eps)
                & (outer_bounds_s2[:, 2] >= half - eps)
            )
            enclosed_s2 = _find_enclosed_by_tree(
                step2_cands,
                geo_polys[step2_cands],
                geo_areas2[step2_cands],
                all_outer_ids,
                outer_polys_s2,
                np.abs(work_areas2[all_outer_ids]),
                containment=containment,
                outer_world_span=outer_ws,
                allow_shifts=True,
                half=half,
                pole=pole,
            )
            for idx in enclosed_s2:
                work_polys[idx] = geo_polys[idx]
                work_areas2[idx] = geo_areas2[idx]
                ring_geo_xy[idx] = geo_xy[offsets[idx] : offsets[idx + 1]]

    groups, first_bad, _, hole_shifts = _try_pair_rings(
        xy,
        offsets,
        orig_indices,
        geographic=geographic,
        polar_flags=polar_flags,
        strict=strict,
        prebuilt=(work_polys, work_areas2),
        area_sign=area_sign,
        containment=containment,
        shortest=shortest,
        keep_zero_area=keep_zero_area,
    )
    if strict and first_bad is not None:
        raise GeometryError(
            f"ring {first_bad} runs counterclockwise, which makes it a hole, "
            "but it is inside no clockwise ring"
        )
    wide_edges = None
    standalone = [o for o, children in groups if not children and o not in ring_geo_xy]
    if standalone:
        lo = np.minimum.reduceat(xy[:, 0], offsets[:-1])
        hi = np.maximum.reduceat(xy[:, 0], offsets[:-1])
        wide = np.zeros(ring_count, dtype=bool)
        wide[standalone] = True
        wide &= (
            jump_flags
            & ~polar_flags
            & (lo >= -half)
            & (hi <= half)
            & (hi - lo < full - eps)
        )
        if wide.any():
            jumps = np.abs(np.diff(xy[:, 0])) > half
            jumps[offsets[1:-1] - 1] = False
            edges = np.flatnonzero(jumps)
            wide_edges = edges[wide[np.searchsorted(offsets[1:], edges, side="right")]]
    return _PairedFeature(
        groups, ring_geo_xy, hole_shifts, polar_flags, work_polys, wide_edges
    )


def _try_pair_rings(
    work_xy: FloatArray,
    work_offsets: OffsetArray,
    orig_indices: list[int],
    *,
    geographic: tuple[float, float] | None,
    polar_flags: NDArray[np.bool_],
    strict: bool,
    prebuilt: tuple[ObjectArray, FloatArray] | None = None,
    area_sign: float = 1.0,
    containment: Containment = "covers",
    shortest: bool = False,
    keep_zero_area: bool = False,
) -> tuple[list[tuple[int, list[int]]], int | None, int, dict[int, float]]:
    """Pair holes with outers, returning groups, error info, and matched hole shifts."""
    ring_count = len(work_offsets) - 1
    prebuilt_polys: ObjectArray | None = None

    if prebuilt is not None:
        prebuilt_polys, areas2 = prebuilt
    else:
        areas2 = _canonical_signed_areas2(work_xy, work_offsets) * area_sign

    if strict and (areas2 == 0).any():
        bad = int(np.argmax(areas2 == 0))
        raise GeometryError(f"ring {orig_indices[bad]} is not a ring: zero area")
    outer_idx = np.flatnonzero(areas2 < 0)
    hole_idx = np.flatnonzero(areas2 > 0)
    zero_idx = (
        np.flatnonzero(areas2 == 0)
        if keep_zero_area and not strict
        else np.empty(0, dtype=np.intp)
    )

    if len(hole_idx) == 0:
        groups: list[tuple[int, list[int]]] = [(int(o), []) for o in outer_idx]
        if len(zero_idx):
            groups.extend((int(z), []) for z in zero_idx)
            groups.sort(key=lambda item: item[0])
        return groups, None, 0, {}
    if len(outer_idx) == 0:
        if not strict:
            groups = [(int(i), []) for i in hole_idx]
            if len(zero_idx):
                groups.extend((int(z), []) for z in zero_idx)
                groups.sort(key=lambda item: item[0])
            return groups, None, 0, {}
        return [], orig_indices[int(hole_idx[0])], len(hole_idx), {}

    all_polys = (
        prebuilt_polys
        if prebuilt_polys is not None
        else shapely.from_ragged_array(
            shapely.GeometryType.POLYGON,
            work_xy,
            (work_offsets, np.arange(ring_count + 1, dtype=np.int64)),
        )
    )
    outer_polys = all_polys[outer_idx]
    hole_polys = all_polys[hole_idx]
    outer_area = np.abs(areas2[outer_idx])
    hole_area = np.abs(areas2[hole_idx])
    n_holes = len(hole_idx)

    best_outer = np.full(n_holes, -1, dtype=np.intp)
    best_area = np.full(n_holes, math.inf, dtype=np.float64)
    best_shift = np.zeros(n_holes, dtype=np.float64)
    duplicates: set[int] = set()

    outer_indexes = _outer_indexes(outer_polys)

    def _record_hits(
        query_geoms: ObjectArray,
        hole_locals: NDArray[np.intp],
        *,
        shift_value: float = 0.0,
        world: NDArray[np.intp] | None = None,
    ) -> None:
        shells = outer_polys if world is None else outer_polys[world]
        indexes = outer_indexes if world is None else _outer_indexes(shells)
        for q, o in _covering_pairs(
            shells, indexes, query_geoms, representative=containment == "representative"
        ):
            if world is not None:
                o = world[o]
            h = hole_locals[q]
            area = outer_area[o]
            inner = hole_area[h]
            if world is None:
                equal = np.flatnonzero(area == inner)
                if len(equal):
                    same = shapely.equals(outer_polys[o[equal]], query_geoms[q[equal]])
                    coincident = h[equal[same]]
                    if strict and len(coincident):
                        ring = orig_indices[int(hole_idx[coincident[0]])]
                        raise GeometryError(f"ring {ring} coincides with its exterior")
                    duplicates.update(coincident.tolist())
            better = (
                (area < best_area[h]) | ((area == best_area[h]) & (o < best_outer[h]))
            ) & (area > inner)
            h, o, area = h[better], o[better], area[better]
            if not len(h):
                continue
            # Tree traversal order is not a tie-breaker. Equal areas prefer
            # the first input shell across sheets as well as within one.
            if len(shells) > 1 and np.any(h[1:] == h[:-1]):
                np.minimum.at(best_area, h, area)
                winners = np.flatnonzero(area == best_area[h])
                winners = winners[np.lexsort((o[winners], h[winners]))]
                owners = h[winners]
                first = winners[np.r_[True, owners[1:] != owners[:-1]]]
                h, o = h[first], o[first]
            else:
                best_area[h] = area
            best_outer[h] = o
            best_shift[h] = shift_value

    all_hole_locals = np.arange(n_holes, dtype=np.intp)
    _record_hits(hole_polys, all_hole_locals)

    # Rotating a shortest-path ring can place it several sheets from its owner.
    hole_polar = polar_flags[hole_idx]
    if geographic is not None and not np.all(hole_polar):
        half, pole = geographic
        full = 2.0 * half
        eps = 1e-9 * (full / 360.0)
        outer_bounds = shapely.bounds(outer_polys)
        hole_bounds = shapely.bounds(hole_polys)
        any_outer_overhang = bool(
            np.any((outer_bounds[:, 0] < -half) | (outer_bounds[:, 2] > half))
        )
        hole_overhang = (hole_bounds[:, 0] < -half) | (hole_bounds[:, 2] > half)
        shift_mask = (~hole_polar) & (any_outer_overhang | hole_overhang)
        shift_locals = np.flatnonzero(shift_mask)
        if shortest and len(shift_locals):
            pairs = _periodic_pairs(
                outer_bounds, hole_bounds[shift_locals], full, containment=True
            )
            shifts = (
                (turn, int(shift_locals[q]))
                for q, o, lo, hi in pairs
                if outer_area[o] < best_area[shift_locals[q]]
                or (
                    outer_area[o] == best_area[shift_locals[q]]
                    and o < best_outer[shift_locals[q]]
                )
                for turn in range(lo, hi + 1)
                if turn
            )
            for block in batched(shifts, _MAX_RING_PAIRS, strict=False):
                by_turn: dict[int, set[int]] = {}
                for turn, hole in block:
                    by_turn.setdefault(turn, set()).add(hole)
                for turn in sorted(by_turn, key=lambda k: (abs(k), -k)):
                    ids = np.asarray(sorted(by_turn[turn]), dtype=np.intp)
                    shift = turn * full
                    _record_hits(
                        _shift_x(hole_polys[ids], shift), ids, shift_value=shift
                    )
        elif len(shift_locals):
            west, east = outer_bounds[:, 0].min(), outer_bounds[:, 2].max()
            lo, hi = hole_bounds[shift_locals, 0], hole_bounds[shift_locals, 2]
            for shift in (full, -full):
                ids = shift_locals[
                    (lo + shift >= west - eps) & (hi + shift <= east + eps)
                ]
                if len(ids):
                    _record_hits(
                        _shift_x(hole_polys[ids], shift), ids, shift_value=shift
                    )

        world_span_outers = np.flatnonzero(
            polar_flags[outer_idx]
            | ((outer_bounds[:, 0] <= -half + eps) & (outer_bounds[:, 2] >= half - eps))
        )
        overhanging_holes = np.flatnonzero((~hole_polar) & hole_overhang)
        if len(world_span_outers) and len(overhanging_holes):
            wrapped_polys: list[shapely.Geometry] = []
            wrapped_locals: list[int] = []
            for h_local in overhanging_holes.tolist():
                wrapped = _wrap_polygon_to_world(
                    hole_polys[h_local], half=half, pole=pole
                )
                if wrapped is not None:
                    wrapped_polys.append(wrapped)
                    wrapped_locals.append(h_local)
            if wrapped_polys:
                _record_hits(
                    np.array(wrapped_polys, dtype=object),
                    np.asarray(wrapped_locals, dtype=np.intp),
                    shift_value=math.nan,
                    world=world_span_outers,
                )

    holes_by_outer: dict[int, list[int]] = {int(o): [] for o in outer_idx}
    hole_shifts: dict[int, float] = {}
    promoted: list[int] = []
    first_bad: int | None = None
    for h_local, h_ring in enumerate(hole_idx.tolist()):
        if h_local in duplicates:
            continue
        holder_local = int(best_outer[h_local])
        if holder_local >= 0:
            holes_by_outer[int(outer_idx[holder_local])].append(h_ring)
            hole_shifts[h_ring] = float(best_shift[h_local])
        else:
            if first_bad is None:
                first_bad = orig_indices[h_ring]
            promoted.append(h_ring)

    groups = list(holes_by_outer.items())
    if promoted:
        groups.extend((extra, []) for extra in promoted)
    if len(zero_idx):
        groups.extend((int(z), []) for z in zero_idx)
    if promoted or len(zero_idx):
        groups.sort(key=lambda item: item[0])
    return groups, first_bad, len(promoted), hole_shifts


def _safe_covers(outer: shapely.Geometry, inner: shapely.Geometry) -> bool:
    try:
        return bool(shapely.covers(outer, inner))
    except shapely.errors.GEOSException:
        try:
            return bool(
                shapely.covers(shapely.make_valid(outer), shapely.make_valid(inner))
            )
        except shapely.errors.GEOSException:
            return False


def _shift_x(geoms: ObjectArray, shift: float) -> ObjectArray:
    """Shift x coordinates of ``geoms`` by ``shift``, preserving Z dimensions."""
    out = geoms.copy()
    if len(out) == 0:
        return out
    z_mask = shapely.has_z(out)
    if bool(z_mask.all()):
        coords = shapely.get_coordinates(out, include_z=True)
        coords[:, 0] += shift
        shapely.set_coordinates(out, coords)
        return out
    if not bool(z_mask.any()):
        coords = shapely.get_coordinates(out, include_z=False)
        coords[:, 0] += shift
        shapely.set_coordinates(out, coords)
        return out
    for has_z, mask in ((True, z_mask), (False, ~z_mask)):
        sub = out[mask]
        coords = shapely.get_coordinates(sub, include_z=has_z)
        coords[:, 0] += shift
        shapely.set_coordinates(sub, coords)
        out[mask] = sub
    return out


@lru_cache(maxsize=8)
def _world_window(half: float, pole: float) -> shapely.Geometry:
    return shapely.box(-half, -pole, half, pole)


def _wrap_polygon_to_world(
    polygon: shapely.Geometry,
    *,
    half: float = 180.0,
    pole: float = 90.0,
) -> shapely.Geometry | None:
    """Clip ``polygon`` across every ``2*half`` shift overlapping ``[-half, half]``."""
    full = 2.0 * half
    min_x, min_y, max_x, max_y = shapely.bounds(polygon)
    if not (math.isfinite(float(min_x)) and math.isfinite(float(max_x))):
        return None
    if float(max_x) - float(min_x) > _MAX_WRAP_SHIFTS * full:
        return None
    k_lo = math.floor((-half - float(max_x)) / full)
    k_hi = math.ceil((half - float(min_x)) / full)
    if k_hi - k_lo > _MAX_WRAP_SHIFTS:
        return None
    # Match longitude sheets without hiding out-of-range latitudes.
    pole = max(pole, -min_y, max_y)
    window = _world_window(half, pole)
    pieces: list[shapely.Geometry] = []
    for k in range(k_lo, k_hi + 1):
        shift = full * k
        candidate = (
            polygon
            if shift == 0.0
            else _shift_x(np.array([polygon], dtype=object), shift)[0]
        )
        try:
            clipped = shapely.intersection(candidate, window)
        except shapely.errors.GEOSException:
            clipped = shapely.intersection(shapely.make_valid(candidate), window)
        if not clipped.is_empty:
            pieces.append(clipped)
    if not pieces:
        return None
    if len(pieces) == 1:
        return pieces[0]
    return cast("shapely.Geometry", shapely.union_all(np.array(pieces, dtype=object)))


def _pack_groups(
    orig_coords: FloatArray,
    orig_offsets: OffsetArray,
    groups: list[tuple[int, list[int]]],
) -> tuple[FloatArray, OffsetArray, OffsetArray]:
    """Reorder ``orig_coords`` into ``(outer, *holes)`` order for each polygon."""
    ring_order: list[int] = []
    poly_counts: list[int] = []
    for outer, holes in groups:
        ring_order.append(outer)
        ring_order.extend(holes)
        poly_counts.append(1 + len(holes))

    poly_offsets = np.empty(len(poly_counts) + 1, dtype=np.int64)
    poly_offsets[0] = 0
    np.cumsum(np.asarray(poly_counts, dtype=np.int64), out=poly_offsets[1:])

    # Fast path: rings already in exact order (common for clean Esri polygons).
    order_arr = np.asarray(ring_order, dtype=np.int64)
    if len(order_arr) == len(orig_offsets) - 1 and np.array_equal(
        order_arr, np.arange(len(order_arr), dtype=np.int64)
    ):
        return orig_coords, orig_offsets, poly_offsets

    starts = orig_offsets[order_arr]
    ends = orig_offsets[order_arr + 1]
    lengths = ends - starts
    ring_offsets = np.empty(len(order_arr) + 1, dtype=np.int64)
    ring_offsets[0] = 0
    np.cumsum(lengths, out=ring_offsets[1:])
    total = int(ring_offsets[-1])
    # Vectorized index gather: O(total) in C with zero Python ring copy loop!
    gather = np.repeat(starts - ring_offsets[:-1], lengths) + np.arange(
        total, dtype=np.int64
    )
    return np.ascontiguousarray(orig_coords[gather]), ring_offsets, poly_offsets


# -- Fast Esri JSON writer ----------------------------------------------------


def to_esri(
    geometry: shapely.Geometry | None,
    reference: dict[str, Any] | None,
    *,
    crs: CoordinateReferenceSystem | None = None,
    axis_order: Literal["xy", "crs"] = "xy",
) -> dict[str, Any] | None:
    """Write a Shapely geometry as an Esri JSON geometry object."""
    if geometry is None:
        return None
    has_z = bool(shapely.has_z(geometry))
    has_m = bool(shapely.has_m(geometry))
    perm = (
        _coord_permutation(crs, has_z=has_z, has_m=has_m, to_values=False)
        if axis_order == "crs"
        else None
    )
    out: dict[str, Any]
    if isinstance(geometry, shapely.Point):
        if geometry.is_empty:
            out = {"x": None}
        else:
            values = _positions(geometry, has_z, has_m, perm=perm)[0]
            out = {"x": values[0], "y": values[1]}
            if has_z:
                out["z"] = values[2]
            if has_m:
                out["m"] = values[-1]
    else:
        out = _flags(has_z, has_m)
        if isinstance(geometry, shapely.MultiPoint):
            out["points"] = _positions(geometry, has_z, has_m, perm=perm)
        elif isinstance(geometry, shapely.LineString | shapely.LinearRing):
            out["paths"] = (
                []
                if geometry.is_empty
                else [_positions(geometry, has_z, has_m, perm=perm)]
            )
        elif isinstance(geometry, shapely.MultiLineString):
            out["paths"] = _multilinestring_paths(geometry, has_z, has_m, perm=perm)
        elif isinstance(geometry, shapely.Polygon | shapely.MultiPolygon):
            out["rings"] = _polygon_rings_out(
                geometry,
                has_z,
                has_m,
                axis_info=_geographic_axis_info(crs),
                perm=perm,
            )
        else:
            raise GeometryError(
                f"Esri JSON has no {type(geometry).__name__}; write its parts "
                "one by one"
            )
    if reference is not None:
        out["spatialReference"] = dict(reference)
    return out


def to_esri_points(
    geometries: ObjectArray,
    reference: dict[str, Any] | None,
    *,
    crs: CoordinateReferenceSystem | None = None,
    axis_order: Literal["xy", "crs"] = "xy",
) -> list[dict[str, Any] | None]:
    """Vectorized :func:`to_esri` for batches containing only Points and None."""
    count = len(geometries)
    out: list[dict[str, Any] | None] = [None] * count
    if not count:
        return out
    present = ~shapely.is_missing(geometries)
    empty = shapely.is_empty(geometries)
    has_z = shapely.has_z(geometries)
    has_m = shapely.has_m(geometries)

    empty_indices = np.flatnonzero(present & empty)
    if len(empty_indices):
        if reference is None:
            for idx in empty_indices.tolist():
                out[idx] = {"x": None}
        else:
            for idx in empty_indices.tolist():
                out[idx] = {"x": None, "spatialReference": reference.copy()}

    filled = present & ~empty
    for z in (False, True):
        for m in (False, True):
            members = np.flatnonzero(filled & (has_z == z) & (has_m == m))
            if not len(members):
                continue
            rows = shapely.get_coordinates(
                geometries[members], include_z=z, include_m=m
            )
            _require_json_coordinates(rows)
            if axis_order == "crs":
                perm = _coord_permutation(crs, has_z=z, has_m=m, to_values=False)
                if perm is not None:
                    rows = rows[:, perm]
            coords_list = rows.tolist()
            indices = members.tolist()
            if not z and not m:
                if reference is None:
                    for idx, row in zip(indices, coords_list, strict=True):
                        out[idx] = {"x": row[0], "y": row[1]}
                else:
                    for idx, row in zip(indices, coords_list, strict=True):
                        out[idx] = {
                            "x": row[0],
                            "y": row[1],
                            "spatialReference": reference.copy(),
                        }
            elif z and not m:
                if reference is None:
                    for idx, row in zip(indices, coords_list, strict=True):
                        out[idx] = {"x": row[0], "y": row[1], "z": row[2]}
                else:
                    for idx, row in zip(indices, coords_list, strict=True):
                        out[idx] = {
                            "x": row[0],
                            "y": row[1],
                            "z": row[2],
                            "spatialReference": reference.copy(),
                        }
            elif not z and m:
                if reference is None:
                    for idx, row in zip(indices, coords_list, strict=True):
                        out[idx] = {"x": row[0], "y": row[1], "m": row[2]}
                else:
                    for idx, row in zip(indices, coords_list, strict=True):
                        out[idx] = {
                            "x": row[0],
                            "y": row[1],
                            "m": row[2],
                            "spatialReference": reference.copy(),
                        }
            else:
                if reference is None:
                    for idx, row in zip(indices, coords_list, strict=True):
                        out[idx] = {
                            "x": row[0],
                            "y": row[1],
                            "z": row[2],
                            "m": row[3],
                        }
                else:
                    for idx, row in zip(indices, coords_list, strict=True):
                        out[idx] = {
                            "x": row[0],
                            "y": row[1],
                            "z": row[2],
                            "m": row[3],
                            "spatialReference": reference.copy(),
                        }
    return out


def _require_json_coordinates(rows: FloatArray) -> None:
    # Shapely fills missing ordinates in mixed-dimensional parts with NaN.
    for start in range(0, len(rows), VERTEX_CHUNK):
        if not np.isfinite(rows[start : start + VERTEX_CHUNK]).all():
            raise GeometryError(
                "Esri JSON requires finite coordinates and the same Z/M dimensions "
                "on every position"
            )


def _multilinestring_paths(
    geometry: shapely.MultiLineString,
    has_z: bool,
    has_m: bool,
    *,
    perm: list[int] | None = None,
) -> list[list[list[float]]]:
    if geometry.is_empty:
        return []
    if not has_m:
        parts = [part for part in geometry.geoms if not part.is_empty]
        if not parts:
            return []
        _, coords, offsets = shapely.to_ragged_array(parts, include_z=has_z)
        _require_json_coordinates(coords)
        if perm is not None:
            coords = np.ascontiguousarray(coords[:, perm])
        line_offsets = offsets[0]
        return [
            cast("list[list[float]]", coords[int(s) : int(e)].tolist())
            for s, e in pairwise(line_offsets)
        ]
    return [
        _positions(part, has_z, has_m, perm=perm)
        for part in geometry.geoms
        if not part.is_empty
    ]


def _polygon_flip_flags(
    ring_xys: list[FloatArray],
    planar_areas2: FloatArray,
    *,
    geographic: tuple[float, float] | None,
    invert_winding: bool = False,
) -> list[bool]:
    """Whether each ring ``[shell, *holes]`` must be reversed for Esri JSON.

    Supports any geographic angular unit via ``geographic=(half, pole)``.
    When ``invert_winding`` is True (an axis-swapped ``axis_order="crs"``
    export such as latitude-first EPSG:4326), targets ``xy``-CCW exteriors and
    ``xy``-CW holes so the emitted file-plane coordinates remain clockwise
    exteriors and counterclockwise holes.
    """
    sign = -1.0 if invert_winding else 1.0
    p_a2 = planar_areas2 * sign
    if geographic is None:
        return [
            bool(p_a2[0] > 0.0),
            *(bool(a < 0.0) for a in p_a2[1:].tolist()),
        ]
    half, pole = geographic
    full = 2.0 * half
    eps = 1e-9 * (full / 360.0)
    has_jump = any(
        len(r) >= 2 and bool(np.any(np.abs(np.diff(r[:, 0])) > half)) for r in ring_xys
    )
    if not has_jump:
        return [
            bool(p_a2[0] > 0.0),
            *(bool(a < 0.0) for a in p_a2[1:].tolist()),
        ]

    worked = [_unwrap_ring(r, half=half) for r in ring_xys]
    polar_flags = [p for _, p in worked]
    geo_areas2: list[float] = []
    for w_ring, is_polar in worked:
        if is_polar:
            geo_areas2.append((1.0 if _polar_is_ccw(w_ring, pole) else -1.0) * sign)
        else:
            geo_areas2.append(
                float(
                    _signed_areas2(w_ring, np.array([0, len(w_ring)], dtype=np.int64))[
                        0
                    ]
                )
                * sign
            )

    shell_xy = ring_xys[0]
    if (
        polar_flags[0]
        and (len(ring_xys) > 1 or p_a2[0] * geo_areas2[0] < 0)
        and not any(polar_flags[1:])
    ):
        planar_shell = shapely.Polygon(shell_xy)
        if planar_shell.is_valid and all(
            _safe_covers(planar_shell, shapely.Polygon(h)) for h in ring_xys[1:]
        ):
            return [bool(p_a2[0] > 0), *(bool(a < 0) for a in p_a2[1:])]
    shell_is_world_band = not polar_flags[0] and bool(
        np.any(np.abs(np.abs(np.diff(shell_xy[:, 0])) - full) <= eps)
    )
    if any(polar_flags) or shell_is_world_band:
        shell_flip = bool(geo_areas2[0] > 0.0)
        shell_poly = shapely.Polygon(shell_xy) if shell_is_world_band else None
        hole_flips: list[bool] = []
        for idx in range(1, len(ring_xys)):
            if polar_flags[idx]:
                hole_flips.append(geo_areas2[idx] < 0.0)
                continue
            h_xy = ring_xys[idx]
            h_jump = len(h_xy) >= 2 and bool(np.any(np.abs(np.diff(h_xy[:, 0])) > half))
            if not h_jump or (
                shell_poly is not None
                and _safe_covers(shell_poly, shapely.Polygon(h_xy))
            ):
                hole_flips.append(bool(p_a2[idx] < 0.0))
            elif p_a2[idx] > 0.0 or geo_areas2[idx] > 0.0:
                hole_flips.append(False)
            else:
                hole_flips.append(True)
        return [shell_flip, *hole_flips]

    if len(ring_xys) > 1:
        shell_poly = shapely.Polygon(shell_xy)
        if all(_safe_covers(shell_poly, shapely.Polygon(h)) for h in ring_xys[1:]):
            return [
                bool(p_a2[0] > 0.0),
                *(bool(a < 0.0) for a in p_a2[1:].tolist()),
            ]
        return [geo_areas2[0] > 0.0, *(a < 0.0 for a in geo_areas2[1:])]

    # Single-ring non-polar, non-world-band Shapely polygon (e.g.
    # shapely.box(-100, -20, 100, 20), CW or CCW): interpret its planar
    # footprint independently of input winding and orient clockwise. Dateline
    # rings read via read_geometry are already materialized unwrapped (e.g.
    # [170..190]) and have no > half jump, so they preserve their 20° footprint.
    return [bool(p_a2[0] > 0.0)]


def _polygon_rings_out(
    geometry: shapely.Polygon | shapely.MultiPolygon,
    has_z: bool,
    has_m: bool,
    *,
    axis_info: tuple[int, float, float] | None = None,
    perm: list[int] | None = None,
) -> list[list[list[float]]]:
    """Polygon rings as Esri JSON requires: exteriors clockwise, holes CCW."""
    if geometry.is_empty:
        return []
    polygons = (
        [p for p in geometry.geoms if not p.is_empty]
        if isinstance(geometry, shapely.MultiPolygon)
        else [geometry]
    )
    if not polygons:
        return []
    swap_lonlat = axis_info is not None and axis_info[0] == 1
    geographic = None if axis_info is None else (axis_info[1], axis_info[2])
    invert_winding = _reverses_xy(perm) ^ swap_lonlat
    sign = -1.0 if invert_winding else 1.0
    if not has_m:
        _, coords, offsets = shapely.to_ragged_array(polygons, include_z=has_z)
        _require_json_coordinates(coords)
        ring_offsets, poly_offsets = offsets[0], offsets[1]
        ring_count = len(ring_offsets) - 1
        xy = np.ascontiguousarray(coords[:, [1, 0]] if swap_lonlat else coords[:, :2])
        planar_areas2 = _signed_areas2(xy, ring_offsets)
        out_coords = coords if perm is None else np.ascontiguousarray(coords[:, perm])
        if (
            geographic is None
            or not _ring_jump_flags(
                xy, np.asarray(ring_offsets, dtype=np.int64), half=geographic[0]
            ).any()
        ):
            signed = planar_areas2 * sign
            is_exterior = np.zeros(ring_count, dtype=np.bool_)
            is_exterior[poly_offsets[:-1]] = True
            flip = np.where(is_exterior, signed > 0.0, signed < 0.0)
            rings: list[list[list[float]]] = []
            for idx in range(ring_count):
                s, e = int(ring_offsets[idx]), int(ring_offsets[idx + 1])
                ring_arr = out_coords[s:e]
                if flip[idx]:
                    ring_arr = ring_arr[::-1]
                rings.append(cast("list[list[float]]", ring_arr.tolist()))
            return rings

        rings_geo: list[list[list[float]]] = []
        for p_start, p_end in pairwise(poly_offsets):
            rs, re = int(p_start), int(p_end)
            ring_xys = [
                xy[int(ring_offsets[r]) : int(ring_offsets[r + 1])]
                for r in range(rs, re)
            ]
            flips = _polygon_flip_flags(
                ring_xys,
                planar_areas2[rs:re],
                geographic=geographic,
                invert_winding=invert_winding,
            )
            for local_i, r in enumerate(range(rs, re)):
                s, e = int(ring_offsets[r]), int(ring_offsets[r + 1])
                ring_arr = out_coords[s:e]
                if flips[local_i]:
                    ring_arr = ring_arr[::-1]
                rings_geo.append(cast("list[list[float]]", ring_arr.tolist()))
        return rings_geo

    rings_m: list[list[list[float]]] = []
    for polygon in polygons:
        poly_coords = [
            shapely.get_coordinates(ring, include_z=has_z, include_m=True)
            for ring in (polygon.exterior, *polygon.interiors)
        ]
        for rows in poly_coords:
            _require_json_coordinates(rows)
        ring_xys = [
            np.ascontiguousarray(c[:, [1, 0]] if swap_lonlat else c[:, :2])
            for c in poly_coords
        ]
        planar_a2 = np.array(
            [
                float(_signed_areas2(r, np.array([0, len(r)], dtype=np.int64))[0])
                for r in ring_xys
            ],
            dtype=np.float64,
        )
        flips = _polygon_flip_flags(
            ring_xys,
            planar_a2,
            geographic=geographic,
            invert_winding=invert_winding,
        )
        for coords_arr, should_flip in zip(poly_coords, flips, strict=True):
            if should_flip:
                coords_arr = coords_arr[::-1]
            if perm is not None:
                coords_arr = np.ascontiguousarray(coords_arr[:, perm])
            rings_m.append(cast("list[list[float]]", coords_arr.tolist()))
    return rings_m


def _positions(
    geometry: shapely.Geometry,
    has_z: bool,
    has_m: bool,
    *,
    perm: list[int] | None = None,
) -> list[list[float]]:
    coordinates = shapely.get_coordinates(geometry, include_z=has_z, include_m=has_m)
    _require_json_coordinates(coordinates)
    if perm is not None:
        coordinates = np.ascontiguousarray(coordinates[:, perm])
    return cast("list[list[float]]", coordinates.tolist())


def _flags(has_z: bool, has_m: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if has_z:
        out["hasZ"] = True
    if has_m:
        out["hasM"] = True
    return out


# -- Circular geographic bounds helpers ---------------------------------------


def _geographic_axis_info(
    crs: CoordinateReferenceSystem | None,
) -> tuple[int, float, float] | None:
    """Longitude column, half-turn and pole latitude in CRS value order."""
    if crs is None:
        return None
    geog = (
        CoordinateReferenceSystem(crs.crs.sub_crs_list[0], crs.crs.sub_crs_list[0].name)
        if crs.crs.is_compound
        else crs
    )
    axes = _geographic_horizontal_axes(geog)
    if axes is None:
        return None
    col, lon, _, lat = axes
    return col, half_turn(lon), half_turn(lat) / 2


def _has_full_turn(
    low: FloatArray, high: FloatArray, period: float, *, exact: bool
) -> bool:
    """Whether any interval spans a full period (or wraps an exact multiple)."""
    with np.errstate(over="ignore"):
        span = high - low
    if exact:
        margin = 4 * math.ulp(period)
        if np.any(span > period + margin):
            return True
        near = np.flatnonzero(span >= period - margin)
        if any(
            math.fsum((float(high[idx]), -float(low[idx]), -period)) >= 0.0
            for idx in near.tolist()
        ):
            return True
    else:
        eps = 1e-9 * (period / 360)
        if bool(np.any(span >= period - eps)):
            return True
    with np.errstate(invalid="ignore"):
        neg = np.flatnonzero((span < 0) & (span % period == 0))
    return bool(
        len(neg)
        and any(
            math.fsum(
                (
                    float(high[idx]),
                    -float(low[idx]),
                    period * round((float(low[idx]) - float(high[idx])) / period),
                )
            )
            == 0.0
            for idx in neg.tolist()
        )
    )


def _canonicalize_longitudes(
    values: FloatArray, half: float, period: float
) -> FloatArray:
    """Fold out-of-range longitudes into ``[-half, half)`` exactly."""
    outside = np.abs(values) > half
    if not outside.any():
        return values
    out = values.copy()
    # Adding half first can round the first float beyond the seam onto it.
    reduced = np.fmod(values[outside], period)
    reduced[reduced >= half] -= period
    reduced[reduced < -half] += period
    out[outside] = reduced
    return out


def _sorted_intervals(
    low: FloatArray, high: FloatArray, half: float, *, exact: bool = False
) -> tuple[FloatArray, FloatArray]:
    """Sorted starts and running ends, split at the antimeridian."""
    period = 2 * half
    if _has_full_turn(low, high, period, exact=exact):
        return np.array([-half]), np.array([half])
    lo = _canonicalize_longitudes(low, half, period)
    hi = _canonicalize_longitudes(high, half, period)
    crossing = lo > hi
    if crossing.any():
        lo = np.concatenate((lo, np.full(crossing.sum(), -half)))
        hi = np.concatenate((np.where(crossing, half, hi), hi[crossing]))
    order = np.argsort(lo, kind="stable")
    return lo[order], np.maximum.accumulate(hi[order])


def _gap_diff(
    starts: FloatArray, ends: FloatArray, period: float, a: int, b: int
) -> float:
    """Exact difference ``gap(a) - gap(b)`` using ``math.fsum``."""
    n = len(starts)
    terms = [float(starts[(a + 1) % n]), -float(ends[a])]
    if a == n - 1:
        terms.append(period)
    terms.extend((-float(starts[(b + 1) % n]), float(ends[b])))
    if b == n - 1:
        terms.append(-period)
    return math.fsum(terms)


def _circular_bounds(
    starts: FloatArray,
    ends: FloatArray,
    half: float,
    south: float,
    north: float,
    *,
    prefer_nonwrapping: bool = False,
    exact: bool = False,
) -> tuple[float, float, float, float]:
    """Complement the largest gap; streaming coverage prefers non-wrapping ties."""
    period = 2 * half
    eps = 0.0 if exact else 1e-9 * (period / 360)
    gaps = np.roll(starts, -1) - ends
    gaps[-1] = math.fsum((float(starts[0]), -float(ends[-1]), period))
    i = int(gaps.argmax())
    if gaps[i] <= eps:
        return -half, south, half, north
    if exact:
        near = np.flatnonzero(gaps >= gaps[i] - 2 * math.ulp(float(gaps[i])))
        if len(near) > 1:
            i = int(near[0])
            for cand in near[1:].tolist():
                if _gap_diff(starts, ends, period, cand, i) > 0.0:
                    i = cand
    if prefer_nonwrapping:
        n = len(starts)

        def is_tie(cand: int) -> bool:
            return (
                bool(gaps[cand] > eps)
                and _gap_diff(starts, ends, period, i, cand) == 0.0
            )

        if is_tie(n - 1):
            i = n - 1
        elif n > 1 and ends[0] == -half and is_tie(0):
            return float(starts[1]), south, half, north
        elif n > 1 and starts[-1] == half and is_tie(n - 2):
            return -half, south, float(ends[-2]), north
    west, east = float(starts[(i + 1) % len(starts)]), float(ends[i])
    if west == half and east == -half:
        west = -half
    return west, south, east, north


def _source_vertex(
    rows: FloatArray,
    breaks: OffsetArray,
    position: FloatArray,
    info: tuple[int, float, float],
) -> tuple[int, bool]:
    """Match a clipped position to a source vertex or the edge that produced it."""
    col, half, _ = info
    delta = rows[:, :2] - position
    delta[:, col] -= np.rint(delta[:, col] / (2 * half)) * (2 * half)
    match = np.flatnonzero(np.all(np.abs(delta) < 1e-10, axis=1))
    if len(match):
        return int(match[0]), False
    edge = np.diff(rows[:, :2], axis=0)
    squared = np.sum(edge * edge, axis=1)
    fraction = np.divide(
        -np.sum(delta[:-1] * edge, axis=1),
        squared,
        out=np.zeros_like(squared),
        where=squared > 0,
    )
    nearest = delta[:-1] + np.clip(fraction, 0, 1)[:, None] * edge
    distance = np.sum(nearest * nearest, axis=1)
    distance[breaks - 1] = np.inf
    return int(np.argmin(distance)), True


def _inner_half(half: float) -> float:
    """Stay just inside PROJ's wrap tolerance at a shifted projection seam."""
    return half * (1 - 1e-12)


def _sheet_offsets(
    low: FloatArray, high: FloatArray, half: float, limit: float
) -> tuple[FloatArray, NDArray[np.bool_]]:
    """Return sheet shifts (NaN for crossings) and parts touching a seam."""
    full = 2 * half
    offsets = np.rint((low + high) / (2 * full)) * full
    reach = np.maximum(offsets - low, high - offsets)
    touches = (reach > limit) & (reach <= half)
    return np.where(reach <= half, offsets, np.nan), touches


def _seam_adjustment(relative: FloatArray, width: float) -> FloatArray:
    """Keep endpoints on their part's side without moving interior vertices."""
    return np.clip(relative, -width, width) - relative


def _projection_window(
    transformation: Transformation,
    info: tuple[int, float, float],
    epoch: float | None,
) -> tuple[float, float, _DatumSeam | None]:
    """Projection center, safe half-width and datum shift in source coordinates."""
    _, half, _ = info
    source = transformation.source_crs
    target = _horizontal_raw(transformation.target_crs)
    meridian = _prime_meridian_degrees(_horizontal_raw(source))
    center = _prime_meridian_degrees(target) - meridian
    conversion = target.coordinate_operation
    if conversion is not None:
        for param in conversion.params:
            if param.code in ("8802", "8822", "8812"):
                center += math.degrees(
                    float(param.value) * param.unit_conversion_factor
                )
                break
    if center:
        axes = _geographic_horizontal_axes(source)
        if axes and axes[1].direction.lower() == "west":
            center = -center
        center = ((center + 180) % 360 - 180) * half / 180
    datum = _datum_seam(transformation, info, epoch, center)
    # Even with a shared non-Greenwich meridian, PROJ can wrap both exact
    # endpoints onto the same side during the intermediate longitude rotation.
    limit = _inner_half(half) if meridian or center or datum is not None else half
    return center, limit, datum


@lru_cache(maxsize=128)
def _helmert_displacement(pipeline: str | None) -> float | None:
    """Upper bound in metres for a single static geocentric datum change."""
    steps = parse_steps(pipeline)
    if not steps:
        return None
    core = [
        step
        for step in steps[:-1]
        if step not in ("proj=push v_3", "proj=pop v_3")
        and not is_horizontal_bookkeeping(step)
    ]
    if (
        len(core) != 3
        or not core[0].startswith("proj=cart ")
        or not core[2].startswith("inv proj=cart ")
        or any("pm=" in step for step in core)
    ):
        return None
    tokens = core[1].removeprefix("inv ").split()
    if not tokens or tokens[0] != "proj=helmert":
        return None
    params = {}
    for token in tokens[1:]:
        key, _, value = token.partition("=")
        if key == "convention":
            continue
        if key not in ("x", "y", "z", "rx", "ry", "rz", "s"):
            return None
        params[key] = float(value)
    translation = math.hypot(*(params.get(k, 0.0) for k in ("x", "y", "z")))
    rotation = math.radians(
        math.hypot(*(params.get(k, 0.0) for k in ("rx", "ry", "rz"))) / 3600
    )
    scale = abs(params.get("s", 0.0)) * 1e-6
    if not math.isfinite(translation + rotation + scale) or rotation + scale > 0.01:
        return None
    # For terrestrial ellipsoids and heights within 100 km the radius is
    # below 7000 km. Double the bound for inverse and scale/rotation terms.
    return 2 * (translation + 7_000_000 * (rotation + scale))


@dataclass(slots=True)
class _DatumSeam:
    """Source longitude of the target seam varies with latitude after a datum shift."""

    transformation: Transformation
    epoch: float | None
    col: int
    half: float
    center: float
    scale: float
    meridian: float
    inverse: Transformation
    displacement: float | None
    cached: dict[tuple[float, ...], float] = field(default_factory=dict)

    def candidates(
        self, low: FloatArray, high: FloatArray, latitude: FloatArray, pole: float
    ) -> NDArray[np.bool_]:
        """Only exclude parts provably inside the projection's central sheet."""
        assert self.displacement is not None
        # A horizontal displacement d at distance r from the polar axis
        # changes longitude by at most asin(d/r). Near a pole solve exactly.
        radius = 6_000_000 * np.cos(latitude * (math.pi / (2 * pole)))
        ratio = self.displacement / np.maximum(radius, 1.0)
        margin = self.half / math.pi * np.arcsin(np.minimum(1.0, ratio))
        mask: NDArray[np.bool_] = (
            (radius <= max(1.0, self.displacement))
            | (latitude >= pole)
            | (low <= self.center - self.half + margin)
            | (high >= self.center + self.half - margin)
        )
        return mask

    def ring(
        self, rows: FloatArray, budget: Refinement | None, *, has_m: bool = False
    ) -> FloatArray:
        """Straighten the seam, intersecting sloped edges in source coordinates."""
        shifts = self.offsets(rows[:, :-1] if has_m else rows)
        out = rows.copy()
        x = out[:, self.col]
        x -= self.center + shifts
        # Interpolating after straightening would move the crossing off the
        # original edge whenever its endpoints have different datum shifts.
        full = 2 * self.half
        low = np.minimum(x[:-1], x[1:])
        high = np.maximum(x[:-1], x[1:])
        first = np.floor((low + self.half) / full)
        count = np.ceil((high - self.half) / full) - first
        edges = np.flatnonzero((count > 0) & (shifts[:-1] != shifts[1:]))
        if not len(edges):
            return out
        repeats = count[edges].astype(np.intp)
        if budget is not None:
            budget.check(budget.used + int(repeats.sum()))
        left = np.repeat(edges, repeats)
        offset = np.arange(len(left)) - np.repeat(np.cumsum(repeats) - repeats, repeats)
        turn = np.where(x[left] < x[left + 1], offset, count[left] - 1 - offset)
        seam = (first[left] + turn) * full + self.half
        a, b = rows[left], rows[left + 1]
        lo, hi = x[left] - seam, x[left + 1] - seam
        for _ in range(48):
            fraction = lo / (lo - hi)
            point = interpolate(a, b, fraction[:, None])
            shifts = self.offsets(point[:, :-1] if has_m else point)
            residual = point[:, self.col] - self.center - shifts - seam
            active = np.abs(residual) >= self.half * 1e-13
            if not active.any():
                break
            same = np.signbit(residual) == np.signbit(lo)
            lower, upper = active & same, active & ~same
            a[lower], lo[lower] = point[lower], residual[lower]
            b[upper], hi[upper] = point[upper], residual[upper]
        else:
            raise GeometryError("cannot locate the datum-shifted seam on an edge")
        point[:, self.col] = seam
        return np.insert(out, left + 1, point, axis=0)

    def follow(
        self, rows: FloatArray, edges: NDArray[np.intp], samples: FloatArray
    ) -> None:
        """Keep inserted vertices on a clipped edge on its side of the curved seam."""
        if not len(edges):
            return
        ends = np.unique(np.concatenate((edges, edges + 1)))
        relative = rows[ends, self.col] - self.center - self.offsets(rows[ends])
        width = _inner_half(self.half)
        side = np.where(
            np.abs(np.abs(relative) - width) < self.half * 1e-13, np.sign(relative), 0
        )
        left = np.searchsorted(ends, edges)
        on = (side[left] != 0) & (side[left] == side[left + 1])
        if on.any():
            samples[on, self.col] = (
                self.center + width * side[left[on]] + self.offsets(samples[on])
            )

    def offsets(self, rows: FloatArray) -> FloatArray:
        """Solve for target longitude on the selected operation, not its default."""
        out = np.zeros(len(rows))
        if rows.shape[1] == 3 and np.isnan(rows[:, 2]).any():
            flat = np.isnan(rows[:, 2])
            out[flat] = self.offsets(rows[flat, :2])
            out[~flat] = self.offsets(rows[~flat])
            return out
        for start in range(0, len(rows), VERTEX_CHUNK):
            block = rows[start : start + VERTEX_CHUNK]
            if len(block) <= 32 and self.cached:
                keys = [tuple(row) for row in np.delete(block, self.col, axis=1)]
                if all(key in self.cached for key in keys):
                    out[start : start + len(block)] = [self.cached[key] for key in keys]
                    continue
            # A ring often uses each latitude many times. Only latitude and
            # height affect the preimage at a given epoch.
            probes = block.copy()
            base = self.center + (self.half if self.center <= 0 else -self.half)
            probes[:, self.col] = base
            probes, inverse = np.unique(probes, axis=0, return_inverse=True)
            valid = np.ones(len(probes), dtype=bool)
            for _ in range(8):
                columns, failed = self.transformation._transform_marking_failures(
                    probes, self.epoch
                )
                coords, invalid = self.inverse._transform_marking_failures(
                    np.column_stack(columns[:2]), None
                )
                geographic = _geog_to_greenwich_degrees(
                    self.inverse.target_crs, coords[0], coords[1]
                )
                if geographic is None:
                    raise GeometryError("cannot locate the target projection seam")
                residual = (geographic[0] - self.meridian + 180) % 360 - 180
                # A synthetic probe outside an operation's grid cannot establish
                # a shift. The actual input remains subject to normal validation.
                valid &= ~(failed | invalid)
                residual[~valid] = 0
                probes[:, self.col] -= residual / self.scale
                if np.all(np.abs(residual) < 1e-11):
                    break
            else:
                # Near a displaced pole a latitude circle may never intersect
                # the target seam. Do not move it onto a different sheet.
                valid &= np.abs(residual) < 1e-11
            shifts = np.where(valid, probes[:, self.col] - base, 0.0)
            if len(probes) <= 1024:
                if len(self.cached) + len(probes) > 1024:
                    self.cached.clear()
                self.cached.update(
                    zip(
                        map(tuple, np.delete(probes, self.col, axis=1)),
                        shifts,
                        strict=True,
                    )
                )
            out[start : start + len(block)] = shifts[inverse.ravel()]
        return out


def _datum_seam(
    transformation: Transformation,
    info: tuple[int, float, float],
    epoch: float | None,
    center: float,
) -> _DatumSeam | None:
    operation = transformation.operation
    if (
        operation.route == OperationRoute.PROJ_DEFAULT
        or operation.method_name == "Longitude rotation"
    ):
        return None
    col, half, _ = info
    source = transformation.source_crs
    axes = _geographic_horizontal_axes(source)
    scale = (-180 if axes and axes[1].direction.lower() == "west" else 180) / half
    meridian = _prime_meridian_degrees(_horizontal_raw(source)) + center * scale + 180
    ellipsoid = _horizontal_raw(source).ellipsoid
    displacement = None
    if (
        ellipsoid is not None
        and (source.dimension == 2 or source.axes[2].unit_conversion_factor == 1)
        and 6_100_000
        <= ellipsoid.semi_minor_metre
        <= ellipsoid.semi_major_metre
        <= 6_900_000
    ):
        displacement = _helmert_displacement(transformation._pipeline_text)
    return _DatumSeam(
        transformation,
        epoch,
        col,
        half,
        center,
        scale,
        meridian,
        _inverse_projection(_horizontal_raw(transformation.target_crs)),
        displacement,
    )


def _projection_seam(
    transformation: Transformation,
    position: FloatArray,
    axis_info: tuple[int, float, float],
    coordinate_epoch: float | None,
    center: float,
    limit: float,
    datum: _DatumSeam | None,
) -> float | None:
    """Return the usable half-width of a split projection, or None if continuous."""
    col, half, pole = axis_info
    ends = np.tile(position, (2, 1))
    ends[:, col] = (center - half, center + half)
    if math.isclose(abs(position[1 - col]), pole):
        ends[:, 1 - col] = math.copysign(pole / 2, position[1 - col])
    if datum is not None:
        center += float(datum.offsets(ends[:1])[0])
    else:
        try:
            columns = transformation.transform_arrays(
                ends, coordinate_epoch=coordinate_epoch
            ).columns
        except TransformationFailedError:
            # A synthetic endpoint can be singular (e.g. transverse Mercator
            # at the equator). Only split at a demonstrated discontinuity.
            ends[:, 1 - col] = math.copysign(pole / 2, position[1 - col])
            columns, failed = failing_rows(transformation, ends, coordinate_epoch)
            if failed.any():
                return None
        if any(
            not math.isclose(a, b, rel_tol=1e-10, abs_tol=1e-7) for a, b in columns[:2]
        ):
            return half
    if limit < half:
        # Probe just inside the wrap tolerance to distinguish a map-width
        # jump from local variation.
        ends[:, col] = (center - limit, center + limit)
        columns, failed = failing_rows(transformation, ends, coordinate_epoch)
        if not failed.any() and any(
            not math.isclose(a, b, rel_tol=1e-8, abs_tol=1e-3) for a, b in columns[:2]
        ):
            return limit
    return None


def _check_seam_growth(
    rows: FloatArray, half: float, budget: Refinement, extra: int = 0
) -> int:
    """Each strict crossing adds an exit and an entry before topology changes."""
    if budget.max_vertices is None:
        return 0
    for start in range(0, len(rows) - 1, VERTEX_CHUNK):
        x = rows[start : start + VERTEX_CHUNK + 1, 0]
        low = np.minimum(x[:-1], x[1:])
        high = np.maximum(x[:-1], x[1:])
        count = np.ceil((high - half) / (2 * half)) - np.floor(
            (low + half) / (2 * half)
        )
        extra += 2 * int(np.maximum(count, 0).sum())
        budget.check(budget.used + extra)
    return extra


def _split_unwrapped_path(
    path: FloatArray,
    info: tuple[int, float, float],
    center: float,
    width: float,
    datum: _DatumSeam | None,
    budget: Refinement,
    *,
    has_m: bool,
) -> list[FloatArray]:
    """Cut a continuous path in source order, interpolating Z/M at the seam."""
    col, half, _ = info
    original = len(path)
    if datum is not None:
        path = datum.ring(path, budget, has_m=has_m)
    elif center:
        path = path.copy()
        path[:, col] -= center
    if col:
        path = _swap_xy_coords(path)
    growth = _check_seam_growth(path, half, budget, len(path) - original)
    budget.reserve(growth)
    rows, turns = _fold_to_sheets(path, None, half)
    pieces = _cut_line(rows, turns, half, budget=budget, reserved=original + growth)
    for i, piece in enumerate(pieces):
        if col:
            pieces[i] = piece = _swap_xy_coords(piece)
        if center or width < half or datum is not None:
            piece[:, col] = np.clip(piece[:, col], -width, width) + center
            if datum is not None:
                piece[:, col] += datum.offsets(piece[:, :-1] if has_m else piece)
    return pieces


def _cut_projection_polygon(
    lines: list[tuple[FloatArray, NDArray[np.intp]]],
    half: float,
    pole: float,
    original: int,
    budget: Refinement | None,
) -> shapely.Geometry:
    growth = 0
    if budget is not None and budget.max_vertices is not None:
        # The split shell needs another closure. An opened hole can lose one.
        extra = sum(len(rows) for rows, _ in lines) - original + 1 - (len(lines) - 1)
        for rows, _ in lines:
            extra = _check_seam_growth(rows, half, budget, extra)
        growth = max(0, extra)
        budget.reserve(growth)
    result = _cut_polygon(lines, "split", half, pole)
    if budget is not None and budget.max_vertices is not None:
        # Reconcile additional closures and holes after the topology is known.
        budget.reserve(int(shapely.get_num_coordinates(result)) - original - growth)
    return result


def _split_unwrapped_polygon(
    polygon: shapely.Polygon,
    axis_info: tuple[int, float, float],
    center: float,
    width: float,
    datum: _DatumSeam | None,
    budget: Refinement,
) -> shapely.Geometry:
    """Split explicitly unwrapped rings without reinterpreting wide planar edges."""
    col, half, pole = axis_info
    if shapely.has_m(polygon):
        raise GeometryError(
            "splitting a polygon at the projection seam would lose M values"
        )
    lines = []
    for ring in shapely.get_rings(polygon):
        rows = shapely.get_coordinates(ring, include_z=bool(shapely.has_z(ring)))
        if datum is not None:
            rows = datum.ring(rows, budget)
        elif center:
            rows[:, col] -= center
        lines.append(
            (_swap_xy_coords(rows) if col else rows, np.zeros(len(rows), dtype=np.intp))
        )
    result = _cut_projection_polygon(
        lines, half, pole, int(shapely.get_num_coordinates(polygon)), budget
    )
    if center or width < half or datum is not None:
        coords = shapely.get_coordinates(result, include_z=bool(shapely.has_z(result)))
        coords[:, 0] = np.clip(coords[:, 0], -width, width) + center
        if datum is not None:
            coords[:, 0] += datum.offsets(_swap_xy_coords(coords) if col else coords)
        result = shapely.set_coordinates(result, coords)
    return _swap_xy_geom(result) if col else result


# -- Ragged-array batch API ---------------------------------------------------


@dataclass(frozen=True, slots=True, eq=False)
class EsriBatch:
    """A homogeneous batch of Esri JSON geometries held as contiguous ragged arrays.

    Avoids per-feature Python and Shapely object overhead when streaming large
    ArcGIS Feature Service layers into
    :meth:`~geodetic_engine.geodesy.Transformation.transform_arrays`
    or WebGL / NumPy pipelines.

    ``offsets`` uses the bottom-up GeoArrow / Shapely ragged convention:

    * ``"point"`` / ``"multipoint"``: ``(feature_offsets,)`` where feature ``i``
      owns ``coordinates[feature_offsets[i] : feature_offsets[i + 1]]``.
    * ``"polyline"``: ``(path_offsets, feature_offsets)`` where feature ``i``
      owns paths ``feature_offsets[i] : feature_offsets[i + 1]`` and path ``p``
      owns ``coordinates[path_offsets[p] : path_offsets[p + 1]]``.
    * ``"polygon"``: ``(ring_offsets, part_offsets, feature_offsets)`` where
      feature ``i`` owns polygon parts ``feature_offsets[i] : feature_offsets[i + 1]``,
      part ``p`` owns rings ``part_offsets[p] : part_offsets[p + 1]`` (outer
      ring first, then its holes), and ring ``r`` owns
      ``coordinates[ring_offsets[r] : ring_offsets[r + 1]]``.

    An empty or ``None`` feature has an empty span in ``feature_offsets``.
    Compatible writable C-contiguous ``float64`` coordinates are used in place.
    Structural offsets are copied to read-only ``int64`` arrays.
    With ``preserve=True`` the rings are ungrouped (one per part) until
    :meth:`group_rings` groups them, may be open or degenerate and are not
    implicitly repaired or cut on transform.

    Attributes:
        kind: Geometry kind (``"point"``, ``"multipoint"``, ``"polyline"`` or
            ``"polygon"``).
        coordinates: Contiguous ``float64`` array of shape ``(N, 2..4)`` in
            ``xy[z][m]`` column order.
        offsets: Bottom-up tuple of read-only ``int64`` offset arrays whose
            final element is :attr:`feature_offsets`.
        has_z: Whether ``coordinates`` carries a Z column.
        has_m: Whether ``coordinates`` carries an M (measure) column.
        crs: The CRS the coordinates are in, or ``None`` if unspecified.
        provenance: Transformation provenance produced by :meth:`transform`,
            or ``None`` before transformation.
        preserve: Whether the batch retains raw, unnormalized Esri rings and
            paths from ``preserve=True``.
    """

    kind: EsriKind
    coordinates: NDArray[np.float64]
    offsets: tuple[NDArray[np.int64], ...]
    has_z: bool = False
    has_m: bool = False
    crs: CoordinateReferenceSystem | None = None
    provenance: ArrayTransformationResult | None = None
    preserve: bool = False
    _edges: GeographicEdges = field(default="auto", repr=False, kw_only=True)
    # After a target overlay the projected rows and output vertices can
    # have different feature boundaries even when their totals agree.
    _provenance_offsets: OffsetArray | None = field(
        default=None, repr=False, kw_only=True
    )
    # Retain the validated longitudes only for runs beyond the one-turn range.
    _extended: FloatArray | None = field(default=None, repr=False, kw_only=True)
    # Retain read-time unwrapped longitudes only when rounding crossed half a turn.
    _resolved: FloatArray | None = field(default=None, repr=False, kw_only=True)
    # Original closing step and the two unwrapped longitudes it belongs to.
    _closing: FloatArray | None = field(default=None, repr=False, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in ESRI_KINDS:
            raise GeometryError(f"kind must be one of {ESRI_KINDS}, not {self.kind!r}")
        if not isinstance(self.has_z, bool) or not isinstance(self.has_m, bool):
            raise GeometryError("has_z and has_m must be booleans")
        if not isinstance(self.preserve, bool):
            raise GeometryError("preserve must be a boolean")
        width = 2 + self.has_z + self.has_m
        coords = self.coordinates
        if (
            not isinstance(coords, np.ndarray)
            or coords.ndim != 2
            or coords.shape[1] != width
            or coords.dtype.kind not in "fiu"
        ):
            raise GeometryError(
                f"coordinates must be a numeric array of shape (N, {width})"
            )

        minimum_spans = {
            "point": (0,),
            "multipoint": (0,),
            "polyline": (1 if self.preserve else 2, 0),
            "polygon": (1 if self.preserve else 4, 1, 0),
        }[self.kind]
        levels = len(minimum_spans)
        if not isinstance(self.offsets, tuple) or len(self.offsets) != levels:
            raise GeometryError(f"{self.kind} requires {levels} levels of offsets")
        size = len(coords)
        owned: list[OffsetArray] = []
        for level, raw in enumerate(self.offsets):
            if (
                not isinstance(raw, np.ndarray)
                or raw.ndim != 1
                or not raw.size
                or raw.dtype.kind not in "iu"
            ):
                raise GeometryError(
                    f"offsets[{level}] must be a nonempty 1D integer array"
                )
            offsets = np.array(raw, dtype=np.int64, copy=True)
            if (
                offsets[0] != 0
                or offsets[-1] != size
                or np.any(offsets[1:] < offsets[:-1])
            ):
                raise GeometryError(
                    f"offsets[{level}] must start at zero, be nondecreasing "
                    f"and end at {size}"
                )
            if self.kind == "point" and np.any(np.diff(offsets) > 1):
                raise GeometryError("a point feature can own at most one vertex")
            minimum = minimum_spans[level]
            if minimum and np.any(np.diff(offsets) < minimum):
                raise GeometryError(
                    f"offsets[{level}] spans must have length at least {minimum}"
                )
            if self.kind == "polygon" and level == 0 and not self.preserve:
                for start in range(0, len(offsets) - 1, VERTEX_CHUNK):
                    block = offsets[start : start + VERTEX_CHUNK + 1]
                    first, last = block[:-1], block[1:] - 1
                    open_rings = (coords[first, 0] != coords[last, 0]) | (
                        coords[first, 1] != coords[last, 1]
                    )
                    if open_rings.any():
                        ring = start + int(open_rings.argmax())
                        raise GeometryError(f"ring {ring} must be closed in XY")
            offsets.flags.writeable = False
            owned.append(offsets)
            size = len(offsets) - 1
        object.__setattr__(self, "offsets", tuple(owned))
        if self._provenance_offsets is not None:
            spans = self._provenance_offsets.copy()
            if (
                self.provenance is None
                or spans.shape != self.feature_offsets.shape
                or spans.dtype != np.int64
                or spans[0] != 0
                or spans[-1] != self.provenance.count
                or np.any(spans[1:] < spans[:-1])
            ):
                raise GeometryError("invalid per-feature provenance offsets")
            spans.flags.writeable = False
            object.__setattr__(self, "_provenance_offsets", spans)
        object.__setattr__(
            self,
            "coordinates",
            np.require(coords, dtype=np.float64, requirements=["C", "W"]),
        )

    @property
    def feature_count(self) -> int:
        """Number of features in this batch (including empty/None features)."""
        return len(self.offsets[-1]) - 1

    @property
    def vertex_count(self) -> int:
        """Total number of vertices across all features."""
        return len(self.coordinates)

    @property
    def feature_offsets(self) -> NDArray[np.int64]:
        """Top-level offset array indexing into points, paths, or polygon parts."""
        return self.offsets[-1]

    def _check_source_range(self, crs: CoordinateReferenceSystem) -> None:
        columns = list(self.coordinates[:, :2].T)
        if self._extended is not None:
            info = _geographic_axis_info(crs)
            assert info is not None
            col = info[0]
            # The coordinate buffer is writable. Only unchanged, generated
            # longitudes have already passed validation on the original sheet.
            columns[col] = np.where(columns[col] == self._extended, 0, columns[col])
        _require_in_range(crs, columns)

    def _continuous_parts(self) -> NDArray[np.bool_] | None:
        """Identify entire paths still spanning multiple sheets after seam cuts."""
        if self._extended is None or not self.vertex_count:
            return None
        info = _geographic_axis_info(self.crs)
        assert info is not None
        col, half, _ = info
        outside = np.abs(self.coordinates[:, col]) > 2 * half
        if not outside.any():
            return None
        winding = np.logical_or.reduceat(outside, self._part_starts()[:-1])
        if self.kind == "polygon":
            # Lift a shell and all its holes together, not unrelated parts.
            return np.repeat(winding, np.diff(self.offsets[1]))
        return winding

    def _remember_turns(self, info: tuple[int, float, float]) -> EsriBatch:
        extended = _extended_longitudes(self.coordinates, info)
        return self if extended is None else replace(self, _extended=extended)

    def normalize(
        self,
        *,
        rings: EsriRings = "strict",
        containment: Containment = "covers",
        edges: GeographicEdges | None = None,
    ) -> EsriBatch:
        """Close and group raw rings or validate raw paths without re-reading JSON.

        Normalize before projection if ownership is defined in the source CRS.
        After transformation, polygon normalization must preserve the vertex
        rows and their feature boundaries to retain the original provenance.
        ``edges`` defaults to the read-time policy. May share the input
        coordinate buffer when no changes are needed.

        Args:
            rings: ``"strict"`` raises
                :class:`~geodetic_engine.geodesy.GeometryError` on unenclosed
                counterclockwise rings or degenerate rings/paths; ``"lenient"``
                promotes unenclosed counterclockwise rings to outer rings and
                drops degenerate rings/paths.
            containment: Polygon hole-ownership policy: ``"covers"`` requires
                full shell coverage, ``"representative"`` checks the bounding
                box and an interior point, and ``"valid"`` also rejects
                invalid polygons.
            edges: Geographic edge interpretation (``"auto"``, ``"planar"`` or
                ``"shortest"``), or ``None`` to keep the read-time policy.

        Returns:
            A normalized :class:`EsriBatch` with ``preserve=False``.

        Raises:
            GeometryError: If the batch was not read with ``preserve=True``,
                contains non-finite horizontal coordinates, fails ring/path
                validation, or cannot preserve post-transform provenance.
            ValueError: If ``rings``, ``containment`` or ``edges`` is invalid.
        """
        if not self.preserve:
            raise GeometryError("normalize requires a batch read with preserve=True")
        if edges is None:
            edges = self._edges
        _validate_policies(rings, containment, edges)
        # The caller may have edited the writable coordinates since ingestion.
        info = _geographic_axis_info(self.crs)
        if not np.isfinite(self.coordinates[:, :2]).all():
            axes = "longitudes and latitudes" if info else "XY coordinates"
            raise GeometryError(f"normalization requires finite {axes}")
        if edges == "shortest" and info is None:
            raise GeometryError("shortest edges require a geographic CRS")
        if edges == "shortest":
            assert self.crs is not None
            self._check_source_range(self.crs)
        unedited_extended = False
        if self._extended is not None and info is not None:
            lon = self.coordinates[:, info[0]]
            unedited_extended = bool(
                np.all((np.abs(lon) <= 2 * info[1]) | (lon == self._extended))
            )
        if self.kind == "polygon":
            offsets, parts, features = self.offsets
            counts = np.diff(parts[features])
            owners = np.repeat(np.arange(self.feature_count), counts)
            local = np.arange(len(owners)) - parts[features[owners]]
            polygons = _normalize_polygons(
                self.coordinates,
                offsets,
                owners.tolist(),
                local.tolist(),
                counts,
                has_z=self.has_z,
                has_m=self.has_m,
                crs=self.crs,
                axis_info=None if edges == "planar" else info,
                strict=rings == "strict",
                containment=containment,
                shortest=edges == "shortest",
                closing=self._closing,
                resolved=self._resolved,
            )
            if self.provenance is not None:
                rings_out, parts_out, features_out = polygons.offsets
                if not np.array_equal(
                    offsets[parts[features]], rings_out[parts_out[features_out]]
                ) or (
                    polygons.coordinates is not self.coordinates
                    and not np.array_equal(self.coordinates, polygons.coordinates)
                ):
                    raise GeometryError(
                        "polygon normalization would misalign provenance; "
                        "normalize before transforming"
                    )
            return replace(
                _validated(polygons, containment, edges),
                provenance=self.provenance,
                _extended=_extended_longitudes(polygons.coordinates, info)
                if edges == "shortest" or unedited_extended
                else None,
            )
        if self.kind != "polyline":
            return replace(self, preserve=False, _edges="auto")
        paths, features = self.offsets
        keep = np.diff(paths) >= 2
        coords = self.coordinates
        prov = self.provenance
        resolved = self._resolved
        extended = self._extended
        if not keep.all():
            if rings == "strict":
                raise GeometryError("a line needs at least 2 positions")
            kept_rows = np.repeat(keep, np.diff(paths))
            if prov is not None:
                prov = replace(prov, columns=tuple(c[kept_rows] for c in prov.columns))
            if resolved is not None:
                resolved = resolved[kept_rows]
            if extended is not None:
                extended = extended[kept_rows]
            coords, paths = _gather_slices(coords, paths[:-1][keep], paths[1:][keep])
            features = _offsets(keep.astype(np.int64))[features]
        if edges == "shortest" and info is not None:
            coords = coords.copy()
            _shortest_longitudes(
                coords[:, info[0]],
                paths,
                info[1],
                locked=_unchanged_edges(coords[:, info[0]], paths, resolved),
            )
        return replace(
            self,
            coordinates=coords,
            offsets=(paths, features),
            preserve=False,
            _edges="planar" if edges == "planar" else "auto",
            provenance=prov,
            _extended=_extended_longitudes(coords, info)
            if edges == "shortest" or unedited_extended
            else extended,
            _resolved=None,
            _closing=None,
        )

    def group_rings(
        self,
        *,
        rings: EsriRings = "strict",
        containment: Containment = "covers",
        edges: GeographicEdges | None = None,
    ) -> EsriBatch:
        """Group polygon rings into parts without closing or seam-cutting rings.

        Computes winding, area, and hole ownership on temporary closed/geographic
        working copies while packing the original unmodified ring coordinates.
        Returns a batch with ``preserve=True`` so open ring vertex counts are
        preserved and ``preserve=False`` closed-ring invariants stay strict.

        Under ``rings="lenient"``, rings with fewer than 3 vertices are dropped,
        rings with at least 3 vertices and zero signed area are retained as
        standalone parts, and promoted unenclosed counterclockwise rings keep
        their original input part order relative to clockwise shells. Under
        geographic edge policies (``"auto"`` or ``"shortest"``), polar caps and
        polar holes are grouped into ``(outer, hole)`` parts without seam
        cutting or merging.

        Args:
            rings: ``"strict"`` raises
                :class:`~geodetic_engine.geodesy.GeometryError` on unenclosed
                counterclockwise rings or degenerate/zero-area rings;
                ``"lenient"`` promotes unenclosed counterclockwise rings,
                retains ``>= 3``-vertex zero-area rings as standalone parts,
                and drops rings with fewer than 3 vertices.
            containment: Polygon hole-ownership policy: ``"covers"`` requires
                full shell coverage, ``"representative"`` checks the bounding
                box, an interior point, and larger shell area, and ``"valid"``
                also rejects invalid polygons (validated on closed working
                copies). ``"valid"`` skips the zero-area rings that
                ``rings="lenient"`` keeps as standalone parts.
            edges: Geographic edge interpretation (``"auto"``, ``"planar"`` or
                ``"shortest"``), or ``None`` to keep the read-time policy.

        Returns:
            A grouped :class:`EsriBatch` with ``preserve=True``.

        Raises:
            GeometryError: If the batch was not read with ``preserve=True``, is
                not a polygon batch, contains non-finite horizontal
                coordinates, fails ring validation, or cannot preserve
                post-transform provenance.
            ValueError: If ``rings``, ``containment`` or ``edges`` is invalid.
        """
        if not self.preserve:
            raise GeometryError("group_rings requires a batch read with preserve=True")
        if self.kind != "polygon":
            raise GeometryError("group_rings requires a polygon batch")
        if edges is None:
            edges = self._edges
        _validate_policies(rings, containment, edges)
        info = _geographic_axis_info(self.crs)
        if not np.isfinite(self.coordinates[:, :2]).all():
            axes = "longitudes and latitudes" if info else "XY coordinates"
            raise GeometryError(f"ring grouping requires finite {axes}")
        if edges == "shortest" and info is None:
            raise GeometryError("shortest edges require a geographic CRS")
        if edges == "shortest":
            assert self.crs is not None
            self._check_source_range(self.crs)
        return _group_polygon_rings(
            self,
            axis_info=None if edges == "planar" else info,
            strict=rings == "strict",
            containment=containment,
            edges=edges,
        )

    def _projected_offsets(self) -> OffsetArray:
        if self._provenance_offsets is not None:
            return self._provenance_offsets
        if self.provenance is not None and self.provenance.count != self.vertex_count:
            raise GeometryError("cannot determine per-feature provenance boundaries")
        offsets = self.feature_offsets
        for level in reversed(self.offsets[:-1]):
            offsets = level[offsets]
        return offsets

    def slice(self, start: int | None = None, stop: int | None = None) -> EsriBatch:
        """Select consecutive features, sharing coordinates and rebasing offsets.

        Args:
            start: Inclusive start feature index (supports negative indices),
                or ``None`` for the beginning of the batch.
            stop: Exclusive stop feature index (supports negative indices),
                or ``None`` for the end of the batch.

        Returns:
            An :class:`EsriBatch` viewing the selected feature range, with
            rebased offsets and sliced per-feature provenance when present.

        Raises:
            GeometryError: If provenance is attached but per-feature
                provenance boundaries cannot be determined.
        """
        lo, hi, _ = slice(start, stop).indices(self.feature_count)
        hi = max(lo, hi)
        spans = self._provenance_offsets
        if spans is not None:
            projection = slice(spans[lo], spans[hi])
            spans = spans[lo : hi + 1] - spans[lo]
        levels = []
        closing = self._closing
        for offsets in reversed(self.offsets):
            if closing is not None and offsets is self.offsets[0]:
                closing = closing[lo:hi]
            levels.append(offsets[lo : hi + 1] - offsets[lo])
            lo, hi = int(offsets[lo]), int(offsets[hi])
        prov = self.provenance
        if prov is not None:
            if spans is None:
                if prov.count != self.vertex_count:
                    raise GeometryError(
                        "cannot determine per-feature provenance boundaries"
                    )
                projection = slice(lo, hi)
            prov = replace(prov, columns=tuple(c[projection] for c in prov.columns))
        return replace(
            self,
            coordinates=self.coordinates[lo:hi],
            offsets=tuple(reversed(levels)),
            provenance=prov,
            _provenance_offsets=spans,
            _extended=None if self._extended is None else self._extended[lo:hi],
            _resolved=None if self._resolved is None else self._resolved[lo:hi],
            _closing=closing,
        )

    @staticmethod
    def concatenate(batches: Iterable[EsriBatch]) -> EsriBatch:
        """Join compatible pages with one allocation per coordinate buffer.

        Args:
            batches: Non-empty iterable of :class:`EsriBatch` pages sharing
                ``kind``, ``has_z``, ``has_m``, ``preserve``, ``crs``, edge
                policy, and transformation provenance metadata.

        Returns:
            A single :class:`EsriBatch` containing all features in order.

        Raises:
            GeometryError: If ``batches`` is empty, pages disagree on kind,
                dimensions, topology, CRS or edge policy, or their
                transformation provenance metadata does not match.
        """
        pages = list(batches)
        if not pages:
            raise GeometryError("concatenate requires at least one batch")
        first = pages[0]
        prov = first.provenance
        first_meta: dict[str, Any] | None = None
        for page in pages[1:]:
            if (
                page.kind != first.kind
                or page.has_z != first.has_z
                or page.has_m != first.has_m
                or page.preserve != first.preserve
                or page._edges != first._edges
                or (
                    page.crs is not first.crs
                    and (
                        page.crs is None
                        or first.crs is None
                        or not same_crs(page.crs, first.crs)
                    )
                )
            ):
                raise GeometryError(
                    "batches must share kind, dimensions, topology and CRS, "
                    "and edge policy"
                )
            other = page.provenance
            if other is prov:
                continue
            if other is None or prov is None:
                raise GeometryError("batches must share transformation provenance")
            if first_meta is None:
                first_meta = prov.metadata_json_dict()
            if other.metadata_json_dict() != first_meta:
                raise GeometryError("batches must share transformation provenance")
        spans = None
        if prov is not None:
            if any(
                p._provenance_offsets is not None
                or (p.provenance is not None and p.provenance.count != p.vertex_count)
                for p in pages
            ):
                spans = _offsets(
                    np.concatenate([np.diff(p._projected_offsets()) for p in pages])
                )
            prov = replace(
                prov,
                columns=tuple(
                    np.concatenate(
                        [
                            p.provenance.columns[i]
                            for p in pages
                            if p.provenance is not None
                        ]
                    )
                    for i in range(len(prov.columns))
                ),
            )
        extended = None
        if any(p._extended is not None for p in pages):
            extended = np.concatenate(
                [
                    p._extended
                    if p._extended is not None
                    else np.full(p.vertex_count, np.nan)
                    for p in pages
                ]
            )
            extended.flags.writeable = False
        resolved = None
        if any(p._resolved is not None for p in pages):
            resolved = np.concatenate(
                [
                    p._resolved
                    if p._resolved is not None
                    else np.full((p.vertex_count, 2), np.nan)
                    for p in pages
                ]
            )
            resolved.flags.writeable = False
        closing = None
        if any(p._closing is not None for p in pages):
            closing = np.concatenate(
                [
                    p._closing
                    if p._closing is not None
                    else np.full((len(p.offsets[0]) - 1, 3), np.nan)
                    for p in pages
                ]
            )
        return replace(
            first,
            coordinates=np.concatenate([p.coordinates for p in pages]),
            offsets=tuple(
                _offsets(np.concatenate([np.diff(p.offsets[i]) for p in pages]))
                for i in range(len(first.offsets))
            ),
            provenance=prov,
            _provenance_offsets=spans,
            _extended=extended,
            _resolved=resolved,
            _closing=closing,
        )

    def _longitude_intervals(self, lons: FloatArray) -> tuple[FloatArray, FloatArray]:
        if self.kind in ("point", "multipoint"):
            return lons, lons
        offsets = self.offsets[0]
        if self.kind == "polygon" and not self.preserve:
            offsets = offsets[self.offsets[1]]
        starts = offsets[:-1]
        return np.minimum.reduceat(lons, starts), np.maximum.reduceat(lons, starts)

    @property
    def bounds(self) -> tuple[float, float, float, float] | None:
        """CRS-aware ``(xmin, ymin, xmax, ymax)`` extent, or ``None`` if empty.

        For projected or unspecified CRSs, returns the planar minimum and
        maximum across all vertices. Nonfinite horizontal coordinates raise
        ``GeometryError``. For geographic CRSs, returns the tightest
        circular longitude span in the CRS's own angular units (with
        ``xmin > xmax`` when the batch crosses the antimeridian, and full-turn
        longitudes plus the enclosed pole latitude for pole-winding polygon
        caps), suitable for passing directly to
        :func:`~geodetic_engine.geodesy.available_operations` as ``extent=``.
        """
        if len(self.coordinates) == 0:
            return None
        c0 = self.coordinates[:, 0]
        c1 = self.coordinates[:, 1]
        min_0 = float(c0.min())
        min_1 = float(c1.min())
        max_0 = float(c0.max())
        max_1 = float(c1.max())
        if not (
            math.isfinite(min_0)
            and math.isfinite(min_1)
            and math.isfinite(max_0)
            and math.isfinite(max_1)
        ):
            raise GeometryError("bounds require finite horizontal coordinates")
        axis_info = _geographic_axis_info(self.crs)
        if axis_info is None:
            return (min_0, min_1, max_0, max_1)
        lon_col, half, _ = axis_info
        lons = c0 if lon_col == 0 else c1
        min_lon = min_0 if lon_col == 0 else min_1
        max_lon = max_0 if lon_col == 0 else max_1
        min_lat = min_1 if lon_col == 0 else min_0
        max_lat = max_1 if lon_col == 0 else max_0
        # Fast path: all vertices inside [-half, half] within a span < half
        # cannot jump > half, cannot wind around a pole, and have their unique
        # largest circular gap outside [min_lon, max_lon].
        if min_lon >= -half and max_lon <= half and (max_lon - min_lon) < half:
            return (min_0, min_1, max_0, max_1)
        low, high = self._longitude_intervals(lons)
        west, south, east, north = _circular_bounds(
            *_sorted_intervals(low, high, half), half, min_lat, max_lat
        )
        return (
            (west, south, east, north) if lon_col == 0 else (south, west, north, east)
        )

    @staticmethod
    def merge_bounds(
        extents: Iterable[tuple[float, float, float, float] | None],
        *,
        crs: object = None,
    ) -> tuple[float, float, float, float] | None:
        """Combine multiple ``(xmin, ymin, xmax, ymax)`` extents for ``crs``.

        Useful when streaming features across multiple paged :class:`EsriBatch`
        instances. For projected or unspecified CRSs, takes the planar envelope.
        For geographic CRSs, merges longitude arcs on the circle in the CRS's
        value order (handling antimeridian-crossing spans, full-turn extents,
        non-degree angular units, and non-standard axis orientations).

        Raises:
            ValueError: If any non-``None`` extent lacks four finite numbers.
        """
        resolved_crs = (
            None if crs is None else CoordinateReferenceSystem.from_user_input(crs)
        )
        axis_info = _geographic_axis_info(resolved_crs)
        items: list[tuple[float, float, float, float]] = []
        for ext in extents:
            if ext is None:
                continue
            if len(ext) != 4:
                raise ValueError(
                    f"each extent must be a 4-tuple (xmin, ymin, xmax, ymax), "
                    f"got {len(ext)} values"
                )
            if any(isinstance(v, bool | np.bool_) for v in ext):
                raise ValueError("extent coordinates must be numbers, not booleans")
            item = (float(ext[0]), float(ext[1]), float(ext[2]), float(ext[3]))
            if not all(map(math.isfinite, item)):
                raise ValueError("extent coordinates must be finite")
            items.append(item)
        if not items:
            return None
        if axis_info is None:
            return (
                min(e[0] for e in items),
                min(e[1] for e in items),
                max(e[2] for e in items),
                max(e[3] for e in items),
            )
        lon_col, half, _ = axis_info
        lat_col = 1 - lon_col
        min_lat = min(e[lat_col] for e in items)
        max_lat = max(e[lat_col + 2] for e in items)
        values = np.asarray(items, dtype=np.float64)
        west, south, east, north = _circular_bounds(
            *_sorted_intervals(values[:, lon_col], values[:, lon_col + 2], half),
            half,
            min_lat,
            max_lat,
        )
        return (
            (west, south, east, north) if lon_col == 0 else (south, west, north, east)
        )

    @property
    def within_area_of_use(self) -> bool | None:
        """Whether all current spatial coordinates lie in the operation's area."""
        if self.provenance is None:
            return None
        width = 3 if self.has_z else 2
        columns = tuple(self.coordinates[:, axis] for axis in range(width))
        return check_columns_within_area(
            self.provenance.operation, self.provenance.target_crs, columns
        )

    def _location(self, row: int) -> str:
        """Walk the ragged offsets bottom-up only when a vertex fails."""
        index = row
        local = []
        for offsets in self.offsets:
            owner = int(np.searchsorted(offsets, index, side="right")) - 1
            local.append(index - int(offsets[owner]))
            index = owner
        names = (
            ("vertex", "ring", "part") if self.kind == "polygon" else ("vertex", "part")
        )
        steps = [f"{name} {value}" for name, value in zip(names, local, strict=False)]
        return ", ".join([f"feature {index}", *reversed(steps)]) + f" (point {row})"

    def _part_starts(self) -> OffsetArray:
        if self.kind == "polyline":
            return self.offsets[0]
        rings, parts, _ = self.offsets
        return rings[parts]

    def _source_location(
        self,
        source: EsriBatch,
        row: int,
        splits: list[tuple[int, int]],
        crs: CoordinateReferenceSystem,
        midpoint: bool,
    ) -> str:
        """Undo part expansion and ring reordering at a projection seam."""
        if not splits:
            return self._location(row)
        starts = source._part_starts()
        part = int(np.searchsorted(starts, row, side="right")) - 1
        local = row - starts[part]
        original = self._part_starts()
        for split, count in splits:
            if part < split:
                break
            if part < split + count:
                info = _geographic_axis_info(crs)
                assert info is not None
                start, stop = original[split : split + 2]
                breaks = np.empty(0, dtype=np.int64)
                if self.kind == "polygon":
                    rings, polygons, _ = self.offsets
                    breaks = rings[polygons[split] + 1 : polygons[split + 1]] - start
                position = source.coordinates[row, :2]
                if midpoint:
                    position = (position + source.coordinates[row + 1, :2]) / 2
                vertex, inserted = _source_vertex(
                    self.coordinates[start:stop],
                    breaks,
                    position,
                    info,
                )
                location = self._location(int(start + vertex))
                return location + (
                    ", inserted seam position" if inserted and not midpoint else ""
                )
            part -= count - 1
        return self._location(int(original[part] + local))

    def _projection_source(
        self,
        transformation: Transformation,
        coordinate_epoch: float | None,
        splits: list[tuple[int, int]],
        budget: Refinement,
    ) -> EsriBatch:
        if (
            self.kind not in ("polygon", "polyline")
            or not transformation.target_crs.crs.is_projected
        ):
            return self
        info = _geographic_axis_info(transformation.source_crs)
        if info is None:
            return self
        col, half, _ = info
        center, limit, datum = _projection_window(
            transformation, info, coordinate_epoch
        )
        lon = self.coordinates[:, col]
        if not len(lon) or (
            datum is None
            and lon.min() >= center - limit
            and lon.max() <= center + limit
        ):
            return self
        if self._extended is None:
            self._check_projection_range(transformation.source_crs)
        starts = self._part_starts()
        if datum is not None:
            candidates = None
            if datum.displacement is not None:
                candidates = datum.candidates(
                    np.minimum.reduceat(lon, starts[:-1]),
                    np.maximum.reduceat(lon, starts[:-1]),
                    np.maximum.reduceat(
                        np.abs(self.coordinates[:, 1 - col]), starts[:-1]
                    ),
                    info[2],
                )
                if self.has_z:
                    candidates |= (
                        np.maximum.reduceat(np.abs(self.coordinates[:, 2]), starts[:-1])
                        > _HELMERT_HEIGHT_LIMIT
                    )
                if not candidates.any():
                    return self
            rows = self.coordinates[:, : 3 if self.has_z else 2]
            if candidates is None or candidates.all():
                lon = lon - datum.offsets(rows)
            else:
                selected = np.repeat(candidates, np.diff(starts))
                lon = lon.copy()
                lon[selected] -= datum.offsets(rows[selected])
        offsets, touches = _sheet_offsets(
            np.minimum.reduceat(lon, starts[:-1]) - center,
            np.maximum.reduceat(lon, starts[:-1]) - center,
            half,
            limit,
        )
        affected = np.flatnonzero(np.isnan(offsets))
        offsets[affected] = 0
        width = None
        if len(affected) or touches.any():
            probe = affected[0] if len(affected) else touches.argmax()
            width = _projection_seam(
                transformation,
                self.coordinates[starts[probe], : 3 if self.has_z else 2],
                info,
                coordinate_epoch,
                center,
                limit,
                datum,
            )
            if width is not None and datum is not None:
                budget.follow_seam = datum.follow
        source = self
        inset = width is not None and width < half and touches.any()
        if offsets.any() or inset:
            coords = self.coordinates.copy()
            shifts = np.repeat(offsets, np.diff(starts))
            coords[:, col] -= shifts
            if inset and width is not None:
                mask = np.repeat(touches, np.diff(starts))
                relative = lon[mask] - center - shifts[mask]
                coords[mask, col] += _seam_adjustment(relative, width)
            source = replace(
                self,
                coordinates=coords,
                _extended=_extended_longitudes(coords, info)
                if self._extended is not None
                else None,
                _resolved=None,
                _closing=None,
            )
        if not len(affected) or width is None:
            return source
        if self.kind == "polyline":
            return source._cut_paths(
                affected, info, center, width, datum, splits, budget
            )
        return source._cut_parts(
            affected,
            info,
            center=center,
            width=width,
            splits=splits,
            datum=datum,
            budget=budget,
        )

    def _cut_paths(
        self,
        affected: NDArray[np.intp],
        info: tuple[int, float, float],
        center: float,
        width: float,
        datum: _DatumSeam | None,
        splits: list[tuple[int, int]],
        budget: Refinement,
    ) -> EsriBatch:
        """Repack split paths and copy unaffected runs as blocks."""
        paths, features = self.offsets
        feature_counts = np.diff(features)
        chunks: list[FloatArray] = []
        lengths: list[OffsetArray] = []
        cursor = 0
        for part in affected.tolist():
            if cursor < part:
                chunks.append(self.coordinates[paths[cursor] : paths[part]])
                lengths.append(np.diff(paths[cursor : part + 1]))
            path = self.coordinates[paths[part] : paths[part + 1]]
            pieces = _split_unwrapped_path(
                path, info, center, width, datum, budget, has_m=self.has_m
            )
            splits.append((part, len(pieces)))
            feature_counts[np.searchsorted(features, part, side="right") - 1] += (
                len(pieces) - 1
            )
            chunks.extend(pieces)
            lengths.append(np.array([len(piece) for piece in pieces], dtype=np.int64))
            cursor = part + 1
        chunks.append(self.coordinates[paths[cursor] :])
        lengths.append(np.diff(paths[cursor:]))
        return replace(
            self,
            coordinates=np.vstack(chunks),
            offsets=(_offsets(np.concatenate(lengths)), _offsets(feature_counts)),
            _extended=None,
            _resolved=None,
            _closing=None,
        )

    def _cut_parts(
        self,
        affected: NDArray[np.intp],
        info: tuple[int, float, float],
        shift: NDArray[np.intp] | None = None,
        *,
        center: float = 0,
        width: float = math.inf,
        datum: _DatumSeam | None = None,
        splits: list[tuple[int, int]] | None = None,
        budget: Refinement | None = None,
        seam_name: str = "the projection seam",
    ) -> EsriBatch:
        """Repack only split parts, copying intervening coordinate runs as blocks."""
        if self.has_m:
            raise GeometryError(
                f"splitting a polygon at {seam_name} would lose M values"
            )
        col, half, pole = info
        rings, parts, features = self.offsets
        feature_counts = np.diff(features)
        if shift is not None and budget is not None:
            # Target overlays replace these parts. Release all of them first:
            # a later cap can lose duplicate vertices that an earlier cap gains.
            starts = rings[parts[affected]]
            ends = rings[parts[affected + 1]]
            budget.reserve(-int((ends - starts).sum()))
        chunks: list[FloatArray] = []
        lengths: list[OffsetArray] = []
        counts: list[OffsetArray] = []
        cursor = 0
        for part in chain(affected.tolist(), (len(parts) - 1,)):
            if cursor < part:
                chunks.append(
                    self.coordinates[rings[parts[cursor]] : rings[parts[part]]]
                )
                lengths.append(np.diff(rings[parts[cursor] : parts[part] + 1]))
                counts.append(np.diff(parts[cursor : part + 1]))
            if part == len(parts) - 1:
                break
            start, end = parts[part : part + 2]
            lines = []
            for a, b in pairwise(rings[start : end + 1]):
                path = self.coordinates[a:b]
                if datum is not None:
                    path = datum.ring(path, budget)
                elif center:
                    path = path.copy()
                    path[:, col] -= center
                steps = (
                    np.zeros(len(path), dtype=np.intp) if shift is None else shift[a:b]
                )
                lines.append((_swap_xy_coords(path) if col else path, steps))
            if shift is None:
                polygon = _cut_projection_polygon(
                    lines, half, pole, int(rings[end] - rings[start]), budget
                )
            else:
                # Source seam-crossing estimates do not apply to a polar
                # closure. Charge the actual overlay before packing or refining.
                polygon = _cut_polygon(lines, "split", half, pole)
                if budget is not None:
                    budget.reserve(int(shapely.get_num_coordinates(polygon)))
            pieces = shapely.get_parts(polygon)
            if splits is not None:
                splits.append((part, len(pieces)))
            feature_counts[np.searchsorted(features, part, side="right") - 1] += (
                len(pieces) - 1
            )
            cursor = part + 1
            if not len(pieces):
                continue
            _, coords, offsets = shapely.to_ragged_array(pieces, include_z=self.has_z)
            sizes = np.diff(offsets[0])
            if shift is not None and budget is not None and budget.has_step_limits:
                # Target cap overlays are longitude-first here. Only expand
                # generated seam and pole edges on the affected rings.
                owners = np.repeat(np.arange(len(sizes), dtype=np.intp), sizes)
                x, y = coords[:, 0], coords[:, 1]
                allowed = (
                    ((x[:-1] == -half) & (x[1:] == -half))
                    | ((x[:-1] == half) & (x[1:] == half))
                    | ((y[:-1] == -pole) & (y[1:] == -pole))
                    | ((y[:-1] == pole) & (y[1:] == pole))
                )
                coords, owners = budget.refine_closure(
                    coords, owners, 0, allowed=allowed
                )
                sizes = np.bincount(owners)
            if center or width < half or datum is not None:
                coords[:, 0] = np.clip(coords[:, 0], -width, width) + center
                if datum is not None:
                    coords[:, 0] += datum.offsets(
                        _swap_xy_coords(coords) if col else coords
                    )
            chunks.append(_swap_xy_coords(coords) if col else coords)
            lengths.append(sizes)
            counts.append(np.diff(offsets[1]))
        if not chunks:
            empty = np.zeros(1, dtype=np.int64)
            return replace(
                self,
                coordinates=self.coordinates[:0],
                offsets=(empty, empty, _offsets(feature_counts)),
                _extended=None,
                _resolved=None,
                _closing=None,
            )
        return replace(
            self,
            coordinates=np.vstack(chunks),
            offsets=(
                _offsets(np.concatenate(lengths)),
                _offsets(np.concatenate(counts)),
                _offsets(feature_counts),
            ),
            _extended=None,
            _resolved=None,
            _closing=None,
        )

    def transform(
        self,
        transformation: Transformation,
        *,
        coordinate_epoch: float | None = None,
        max_error: float | None = None,
        max_source_step: float | None = None,
        max_target_step: float | None = None,
        max_longitude_step: float | None = None,
        max_latitude_step: float | None = None,
        error_metric: ErrorMetric = "euclidean",
        max_vertices: int | None = None,
        max_refinements: int = 12,
        wrap_longitude: bool | None = None,
    ) -> EsriBatch:
        """Transform every vertex in this batch through ``transformation``.

        Geographic paths and polygon parts lying wholly in an adjacent longitude
        sheet are folded without cutting. Geographic targets retain
        continuous paths and rings even when a datum change wraps longitudes.
        All coordinates go through
        :meth:`~geodetic_engine.geodesy.Transformation.transform_arrays` (or
        :meth:`~geodetic_engine.geodesy.Transformation.transform_batches` for
        larger batches). Geographic paths crossing a discontinuous projection seam
        split before refinement, interpolating Z and M. Only polygons needing a
        projection seam split require Shapely. Such splits reject M values;
        otherwise measures are carried through unchanged.

        ``max_error`` adaptively bisects straight edges using the horizontal
        midpoint error in target CRS units. ``max_vertices`` applies across all
        features and defaults to the input count plus 1,000,000 when refining.
        ``max_refinements`` limits bisections per edge. ``max_source_step``
        uniformly subdivides each edge in source units before refinement.
        ``max_target_step`` bounds horizontal distance in target units;
        ``max_longitude_step`` and ``max_latitude_step`` bound individual
        geographic target axes. ``error_metric="geographic"`` uses the larger
        of absolute latitude and cosine-weighted longitude errors. Measures
        are interpolated linearly, never passed to the CRS operation.

        Multi-turn paths keep their continuous longitudes during subdivision.
        Only the positions sent to PROJ are folded into range. Supplied or
        subsequently edited coordinates still undergo the CRS range checks.

        Args:
            transformation: Resolved
                :class:`~geodetic_engine.geodesy.Transformation` to apply.
            coordinate_epoch: Coordinate epoch for time-dependent operations,
                as for :meth:`~geodetic_engine.geodesy.Transformation.transform`.
            max_error: Maximum horizontal midpoint error in target CRS units.
            max_source_step: Maximum straight edge length in source CRS units.
            max_target_step: Maximum horizontal chord length in target CRS units.
            max_longitude_step: Maximum longitude change in target angular units.
            max_latitude_step: Maximum latitude change in target angular units.
            error_metric: ``"euclidean"`` or ``"geographic"`` for the larger of
                latitude error and cosine-weighted longitude error.
            max_vertices: Total output vertex limit across the batch; defaults
                to the input count plus 1,000,000 when refining.
            max_refinements: Maximum adaptive bisections per edge.
            wrap_longitude: Whether adaptive refinement follows each edge's
                route in a geographic target. When ``True``, a short edge
                across the antimeridian is measured as a short step, and an
                edge whose midpoint shows it runs the long way round is refined
                along that route. When ``False``, steps are plain differences
                of the output longitudes, so a jump from 179° to -179° counts
                as 358°. ``None`` (the default) wraps for normalized batches
                and for raw batches from a non-geographic source CRS (output
                longitudes stay in ``[-180, 180]`` without seam splits), and
                uses plain differences for raw geographic batches. Normalized
                batches always wrap, so they reject ``False``.

        Returns:
            A new :class:`EsriBatch` in ``transformation.target_crs`` carrying
            the :class:`~geodetic_engine.geodesy.ArrayTransformationResult`
            provenance.

        Raises:
            GeometryError: If this batch states a CRS other than
                ``transformation.source_crs``, the target axis count does not
                match the geometry width, a seam split encounters M values, or
                a vertex/refinement budget is exceeded.
            ValueError: If a step, error, metric, budget, or ``wrap_longitude``
                parameter is invalid, or ``wrap_longitude=False`` is passed for
                a normalized batch.
            TransformationFailedError: If any position fails to transform.
        """
        if wrap_longitude is not None and not isinstance(wrap_longitude, bool):
            raise ValueError("wrap_longitude must be a boolean or None")
        if wrap_longitude is False and not self.preserve:
            raise ValueError(
                "wrap_longitude=False requires a batch read with preserve=True"
            )
        effective_wrap = (
            wrap_longitude
            if wrap_longitude is not None
            else (
                not self.preserve
                or _geographic_horizontal_axes(transformation.source_crs) is None
            )
        )
        budget = Refinement(
            max_error,
            max_vertices,
            max_refinements,
            wrap_longitude=effective_wrap,
            max_source_step=max_source_step,
            max_target_step=max_target_step,
            max_longitude_step=max_longitude_step,
            max_latitude_step=max_latitude_step,
            error_metric=error_metric,
        )
        budget.validate_target(transformation.target_crs)
        budget.reserve_input(self.vertex_count)
        if self.crs is not None and not matches_source_crs(
            self.crs, transformation.source_crs
        ):
            raise GeometryError(
                f"the batch is in {label(self.crs)}, but the transformation is "
                f"from {label(transformation.source_crs)}"
            )
        if self._extended is not None:
            self._check_projection_range(transformation.source_crs)
        width = 3 if self.has_z else 2
        splits: list[tuple[int, int]] = []
        source = (
            self
            if self.preserve
            else self._projection_source(
                transformation, coordinate_epoch, splits, budget
            )
        )
        before_refinement = source
        winding = source._continuous_parts()
        origins = None

        def locate(row: int, midpoint: bool = False) -> str:
            if origins is not None:
                row = int(origins[row])
            return self._source_location(
                before_refinement, row, splits, transformation.source_crs, midpoint
            )

        lines = self.kind in ("polyline", "polygon") and source.vertex_count > 0
        target_info = _geographic_axis_info(transformation.target_crs)
        if lines and (budget.adaptive or max_source_step is not None):
            if self.kind == "polygon" and not self.preserve and target_info is not None:
                budget.set_replaceable(
                    _duplicate_ring_rows(source.coordinates, source.offsets[0])
                )
            lengths = np.diff(source.offsets[0])
            owners = np.repeat(np.arange(len(lengths), dtype=np.intp), lengths)
            refined = source.coordinates
            if max_source_step is not None:
                refined, owners, origins = densify_rows(
                    refined,
                    owners,
                    transformation.source_crs,
                    max_source_step,
                    "straight",
                    budget,
                    has_m=self.has_m,
                )
                if refined is source.coordinates:
                    origins = None
            if budget.adaptive:
                refined, owners, moved, metadata = budget.refine(
                    refined,
                    owners,
                    transformation,
                    coordinate_epoch,
                    locate,
                    has_m=self.has_m,
                    continuous=None if winding is None else winding[owners],
                )
                origins = None
            if refined is not source.coordinates:
                source = replace(
                    source,
                    coordinates=refined,
                    offsets=(
                        _offsets(np.bincount(owners, minlength=len(lengths))),
                        *source.offsets[1:],
                    ),
                )
            del owners
            if budget.adaptive:
                prov = replace(
                    metadata,
                    columns=tuple(column.copy() for column in moved[:, :width].T),
                )
        continuous = (
            None if winding is None else np.repeat(winding, np.diff(source.offsets[0]))
        )
        if not (budget.adaptive and lines):
            moved, prov = source._project(
                transformation, coordinate_epoch, locate, continuous
            )
        result = replace(
            source,
            coordinates=moved,
            crs=transformation.target_crs,
            provenance=prov,
            _provenance_offsets=None,
            _edges=source._edges if transformation.target_crs.is_geographic else "auto",
            _extended=None,
            _resolved=_transformed_resolved(
                self, source, moved, transformation, target_info
            ),
            _closing=None,
        )
        if lines and not self.preserve:
            info = target_info
            check_rows = None
            lift_source = (
                info is not None
                and _geographic_horizontal_axes(transformation.source_crs) is not None
            )
            if lift_source and info is not None:
                # Normalization has already resolved how each source edge runs.
                # A datum shift can wrap it even when the target jump is < half.
                lift = longitude_lift(transformation)
                for start in range(0, len(moved), VERTEX_CHUNK):
                    block = slice(start, start + VERTEX_CHUNK)
                    residual = lift(
                        source.coordinates[block], moved[block], slice(None)
                    )
                    # A displaced pole can change winding. If the residual
                    # jumps by half a turn, at least one end is a quarter
                    # turn from its expected longitude.
                    suspect = np.abs(residual) >= 0.25
                    if suspect.any():
                        if check_rows is None:
                            check_rows = np.zeros(len(moved), dtype=bool)
                        check_rows[block] = suspect
                # Anchor ordinary parts at the first projected vertex. Extended
                # parts already have a validated sheet, shared by all their rings.
                starts = source._part_starts()
                first = starts[:-1]
                col = info[0]
                offsets = prov.columns[col][first] - moved[first, col]
                if continuous is not None:
                    offsets[continuous[first]] = 0
                if offsets.any():
                    moved[:, col] += np.repeat(offsets, np.diff(starts))
                if check_rows is not None:
                    affected = np.logical_or.reduceat(check_rows, first)
                    check_rows = np.repeat(affected, np.diff(starts))
                    moved[check_rows, col] = prov.columns[col][check_rows]
                else:
                    result = result._remember_turns(info)
            caps: list[int] = []
            shift: NDArray[np.intp] | None = None
            if info is not None and (check_rows is not None or not lift_source):
                result, caps, shift = _unwrap_geographic_parts(
                    result,
                    source.coordinates[:, :width],
                    transformation,
                    coordinate_epoch,
                    info,
                    check_rows,
                    continuous=continuous,
                )
            if info is not None and budget.has_step_limits:
                result, source, shift = _refine_shifted_steps(
                    result,
                    source,
                    before_refinement,
                    transformation,
                    coordinate_epoch,
                    info,
                    budget,
                    lambda row: self._source_location(
                        before_refinement,
                        row,
                        splits,
                        transformation.source_crs,
                        True,
                    ),
                    winding,
                    max_source_step,
                    caps,
                    shift,
                )
            if caps and info is not None:
                budget.set_replaceable(0)
                assert shift is not None
                cut = result._cut_parts(
                    np.asarray(caps, dtype=np.intp),
                    info,
                    shift,
                    budget=budget,
                )
                result = replace(cut, _provenance_offsets=result._projected_offsets())
                result = result._remember_turns(info)
            elif info is not None and (
                check_rows is not None or not lift_source or budget.has_step_limits
            ):
                result = result._remember_turns(info)
            if info is not None and budget.has_step_limits:
                budget.check_target_steps(
                    result.coordinates, result.offsets[0], info[0]
                )
        budget.set_replaceable(0)
        budget.check(result.vertex_count)
        return result

    def _check_projection_range(self, crs: CoordinateReferenceSystem) -> None:
        try:
            self._check_source_range(crs)
        except TransformationFailedError as error:
            if error.point is None:
                raise
            raise relocated(error, self._location(error.point)) from error

    def _project(
        self,
        transformation: Transformation,
        coordinate_epoch: float | None,
        locate: Callable[[int], str],
        continuous: NDArray[np.bool_] | None,
    ) -> tuple[FloatArray, ArrayTransformationResult]:
        width = 3 if self.has_z else 2
        rows = self.coordinates[:, :width]
        moved = np.empty_like(self.coordinates)
        prov = None
        start = 0
        for block in vertex_batches(
            transformation,
            rows,
            coordinate_epoch,
            locate,
            continuous=continuous,
        ):
            if prov is None:
                # Keep provenance independent of rows unwrapped or clipped below.
                prov = block
                if block.count < len(rows):
                    prov = replace(
                        block, columns=tuple(np.empty(len(rows)) for _ in range(width))
                    )
            stop = start + block.count
            for axis, column in enumerate(block.columns):
                moved[start:stop, axis] = column
                if prov is not block:
                    prov.columns[axis][start:stop] = column
            if self.has_m:
                moved[start:stop, -1] = self.coordinates[start:stop, -1]
            start = stop
        assert prov is not None
        return moved, prov

    def _split_extended(self) -> EsriBatch:
        """Shapely cannot retain proof that out-of-range turns were generated."""
        if self._extended is None:
            return self
        info = _geographic_axis_info(self.crs)
        assert info is not None
        _, half, _ = info
        outside = np.abs(self._extended) > 2 * half
        affected = np.flatnonzero(
            np.logical_or.reduceat(outside, self._part_starts()[:-1])
        )
        if self.kind == "polyline":
            return self._cut_paths(
                affected, info, 0, half, None, [], Refinement(None, None, 0)
            )
        return self._cut_parts(affected, info, seam_name="the antimeridian")

    def to_shapely(self) -> NDArray[np.object_]:
        """Materialize one Shapely geometry (or ``None`` for empty) per feature.

        Returns:
            1D object array of length :attr:`feature_count` containing one
            Shapely geometry or ``None`` per feature.

        Raises:
            GeometryError: If ``preserve=True`` on a polyline or polygon batch
                that has not been normalized with :meth:`normalize`.
        """
        if self.preserve and self.kind in ("polygon", "polyline"):
            raise GeometryError(
                "raw rings and paths require normalization before Shapely conversion"
            )
        count = self.feature_count
        out: ObjectArray = np.empty(count, dtype=object)
        if count == 0:
            return out
        f_off = self.feature_offsets
        non_empty = np.flatnonzero(np.diff(f_off) > 0)
        if not len(non_empty):
            return out
        if self.has_m:
            return self._to_shapely_measured(out, non_empty)

        if self.kind == "point":
            out[non_empty] = shapely.points(self.coordinates)
            return out
        if self.kind == "multipoint":
            compact_off = _compact_offsets(f_off, non_empty)
            out[non_empty] = shapely.from_ragged_array(
                shapely.GeometryType.MULTIPOINT, self.coordinates, (compact_off,)
            )
            return out
        if self.kind == "polyline":
            path_off = self.offsets[0]
            counts = np.diff(f_off)[non_empty]
            singles = non_empty[counts == 1]
            multis = non_empty[counts > 1]
            if len(singles):
                s_paths = f_off[singles]
                s_coords, s_off = _gather_slices(
                    self.coordinates, path_off[s_paths], path_off[s_paths + 1]
                )
                out[singles] = shapely.from_ragged_array(
                    shapely.GeometryType.LINESTRING, s_coords, (s_off,)
                )
            if len(multis):
                m_coords, m_p_off, m_f_off = _gather_two_level(
                    self.coordinates, path_off, f_off, multis
                )
                out[multis] = shapely.from_ragged_array(
                    shapely.GeometryType.MULTILINESTRING,
                    m_coords,
                    (m_p_off, m_f_off),
                )
            return out

        # Polygon: single-part features -> Polygon, multi-part -> MultiPolygon.
        # Rings were already normalized at read time, so to_shapely() preserves
        # stored part/ring relationships directly without reclassifying.
        ring_off, part_off = self.offsets[0], self.offsets[1]
        counts = np.diff(f_off)[non_empty]
        singles = non_empty[counts == 1]
        multis = non_empty[counts > 1]
        if len(singles):
            s_parts = f_off[singles]
            s_coords, s_r_off, s_p_off = _gather_two_level(
                self.coordinates, ring_off, part_off, s_parts
            )
            out[singles] = shapely.from_ragged_array(
                shapely.GeometryType.POLYGON, s_coords, (s_r_off, s_p_off)
            )
        if len(multis):
            m_coords, m_r_off, m_p_off, m_f_off = _gather_three_level(
                self.coordinates, ring_off, part_off, f_off, multis
            )
            out[multis] = shapely.from_ragged_array(
                shapely.GeometryType.MULTIPOLYGON,
                m_coords,
                (m_r_off, m_p_off, m_f_off),
            )
        return out

    def _to_shapely_measured(
        self, out: ObjectArray, non_empty: NDArray[np.intp]
    ) -> ObjectArray:
        f_off = self.feature_offsets
        if self.kind == "point":
            for idx in non_empty.tolist():
                row = self.coordinates[int(f_off[idx])]
                out[idx] = shapely.from_wkb(
                    point_wkb(row, has_z=self.has_z, has_m=True)
                )
            return out
        if self.kind == "multipoint":
            for idx in non_empty.tolist():
                sub = self.coordinates[int(f_off[idx]) : int(f_off[idx + 1])]
                out[idx] = shapely.from_wkb(
                    multipoint_wkb(sub, has_z=self.has_z, has_m=True)
                )
            return out
        if self.kind == "polyline":
            path_off = self.offsets[0]
            for idx in non_empty.tolist():
                ps, pe = int(f_off[idx]), int(f_off[idx + 1])
                vs, ve = int(path_off[ps]), int(path_off[pe])
                sub = self.coordinates[vs:ve]
                if pe - ps == 1:
                    out[idx] = shapely.from_wkb(
                        linestring_wkb(sub, has_z=self.has_z, has_m=True)
                    )
                else:
                    local_off = path_off[ps : pe + 1] - vs
                    out[idx] = shapely.from_wkb(
                        multilinestring_wkb(
                            sub, local_off, has_z=self.has_z, has_m=True
                        )
                    )
            return out
        ring_off, part_off = self.offsets[0], self.offsets[1]
        for idx in non_empty.tolist():
            ps, pe = int(f_off[idx]), int(f_off[idx + 1])
            rs, re = int(part_off[ps]), int(part_off[pe])
            vs, ve = int(ring_off[rs]), int(ring_off[re])
            sub = self.coordinates[vs:ve]
            local_r = ring_off[rs : re + 1] - vs
            if pe - ps == 1:
                out[idx] = shapely.from_wkb(
                    polygon_wkb(sub, local_r, has_z=self.has_z, has_m=True)
                )
            else:
                local_p = part_off[ps : pe + 1] - rs
                out[idx] = shapely.from_wkb(
                    multipolygon_wkb(
                        sub, local_r, local_p, has_z=self.has_z, has_m=True
                    )
                )
        return out


class GeographicCoverage:
    """Accumulate complete longitude intervals rather than page envelopes.

    Intervals use the CRS's own prime meridian and angular units. In a tie
    prefer the non-wrapping envelope, then the first gap in longitude order.

    Attributes:
        crs: The resolved geographic
            :class:`~geodetic_engine.geodesy.CoordinateReferenceSystem`.
    """

    def __init__(self, crs: object) -> None:
        """Initialize an empty coverage accumulator for a geographic CRS.

        Args:
            crs: Any CRS input accepted by
                :meth:`~geodetic_engine.geodesy.CoordinateReferenceSystem.from_user_input`;
                must be geographic.

        Raises:
            GeometryError: If ``crs`` is not a geographic CRS.
            UnresolvableCRSError: If ``crs`` cannot be resolved.
        """
        self.crs = CoordinateReferenceSystem.from_user_input(crs)
        info = _geographic_axis_info(self.crs)
        if info is None:
            raise GeometryError("GeographicCoverage requires a geographic CRS")
        self._col, self._half, _ = info
        self._low = self._high = np.empty(0)
        self._pending_low: list[FloatArray] = []
        self._pending_high: list[FloatArray] = []
        self._pending = 0
        self._south, self._north = math.inf, -math.inf

    def _coalesce(self) -> None:
        if not self._pending_low:
            return
        if len(self._low):
            self._pending_low.append(self._low)
            self._pending_high.append(self._high)
        low = (
            self._pending_low[0]
            if len(self._pending_low) == 1
            else np.concatenate(self._pending_low)
        )
        high = (
            self._pending_high[0]
            if len(self._pending_high) == 1
            else np.concatenate(self._pending_high)
        )
        starts, ends = _sorted_intervals(low, high, self._half, exact=True)
        gaps = starts[1:] > ends[:-1]
        self._low = starts[np.r_[True, gaps]]
        self._high = ends[np.r_[gaps, True]]
        self._pending_low.clear()
        self._pending_high.clear()
        self._pending = 0

    def add(self, batch: EsriBatch) -> None:
        """Snapshot a page's intervals and latitude extrema, not its coordinates.

        Args:
            batch: An :class:`EsriBatch` whose CRS matches :attr:`crs`.

        Raises:
            GeometryError: If ``batch.crs`` is missing or differs from
                :attr:`crs`, or if any horizontal coordinate is non-finite.
        """
        if batch.crs is None or not same_crs(batch.crs, self.crs):
            raise GeometryError("batch CRS must match the geographic coverage CRS")
        if not batch.vertex_count:
            return
        if not np.isfinite(batch.coordinates[:, :2]).all():
            raise GeometryError("coverage requires finite horizontal coordinates")
        lat = batch.coordinates[:, 1 - self._col]
        self._south = min(self._south, float(lat.min()))
        self._north = max(self._north, float(lat.max()))
        if (
            len(self._low) == 1
            and self._low[0] == -self._half
            and self._high[0] == self._half
        ):
            return
        low, high = batch._longitude_intervals(batch.coordinates[:, self._col])
        if low is high:
            low = high = low.copy()
        self._pending_low.append(low)
        self._pending_high.append(high)
        self._pending += len(low)
        if self._pending >= max(len(self._low), 64):
            self._coalesce()

    def bounds(self) -> tuple[float, float, float, float] | None:
        """Return the tightest envelope so far, or ``None`` before any vertices.

        Returns:
            ``(xmin, ymin, xmax, ymax)`` in ``xy`` axis order (with
            ``xmin > xmax`` when the tightest span wraps the antimeridian), or
            ``None`` if no non-empty page has been added.
        """
        self._coalesce()
        if not len(self._low):
            return None
        west, south, east, north = _circular_bounds(
            self._low,
            self._high,
            self._half,
            self._south,
            self._north,
            prefer_nonwrapping=True,
            exact=True,
        )
        return (
            (west, south, east, north) if self._col == 0 else (south, west, north, east)
        )


def _validate_policies(
    rings: EsriRings, containment: Containment, edges: GeographicEdges
) -> None:
    if rings not in ESRI_RINGS:
        raise ValueError(f"rings must be one of {ESRI_RINGS}, not {rings!r}")
    if containment not in ("covers", "representative", "valid"):
        raise ValueError("containment must be 'covers', 'representative' or 'valid'")
    if edges not in ("auto", "planar", "shortest"):
        raise ValueError("edges must be 'auto', 'planar' or 'shortest'")


def read_esri_batch(
    geometries: Sequence[Mapping[str, Any] | str | bytes | bytearray | None],
    *,
    kind: EsriKind | None = None,
    crs: object = None,
    rings: EsriRings = "strict",
    preserve: bool = False,
    containment: Containment = "covers",
    edges: GeographicEdges = "auto",
) -> EsriBatch:
    """Read a batch of homogeneous Esri JSON geometries into contiguous arrays.

    Args:
        geometries: Sequence of Esri JSON geometry dicts (or JSON text/bytes)
            and/or ``None`` entries, all of one geometry kind.
        kind: Explicit geometry kind (``"point"``, ``"multipoint"``,
            ``"polyline"``, or ``"polygon"``), or ``None`` to detect from the
            first non-``None`` geometry.
        crs: CRS the geometries are in, when not stated in ``spatialReference``.
        rings: ``"strict"`` (default) raises
            :class:`~geodetic_engine.geodesy.GeometryError` on unenclosed
            counterclockwise rings or degenerate rings/paths; ``"lenient"``
            promotes unenclosed counterclockwise rings to outer rings and drops
            degenerate rings (fewer than 3 positions) and paths (fewer than 2
            positions). Both modes skip empty rings and paths.
        preserve: Keep original nonempty paths and ungrouped rings, including
            open and degenerate rings, without inferring ownership or cutting
            seams. No implicit normalization on transformation.
        containment: ``"covers"`` requires full shell coverage;
            ``"representative"`` checks the bounding box and a point on the
            hole's surface; ``"valid"`` additionally rejects invalid results.
        edges: Geographic interpolation. ``"auto"`` retains the original
            mixed polygon heuristics. ``"planar"`` keeps longitudes as given;
            ``"shortest"`` unwraps each edge, preserving half-turn direction.

    Returns:
        An :class:`EsriBatch` holding contiguous ``float64`` coordinates and
        ``int64`` ragged offsets.

    Raises:
        GeometryError: If geometries are malformed, curved, disagree on
            kind/dimensions, or state a CRS conflicting with ``crs``.
        ValueError: If ``kind``, ``rings``, ``preserve``, ``containment`` or
            ``edges`` is invalid, or ``preserve=True`` is combined with a
            non-default ``containment``.
    """
    if kind is not None and kind not in ESRI_KINDS:
        raise ValueError(f"kind must be one of {ESRI_KINDS} or None, not {kind!r}")
    _validate_policies(rings, containment, edges)
    if not isinstance(preserve, bool):
        raise ValueError("preserve must be a boolean")
    if preserve and containment != "covers":
        raise ValueError("preserve leaves rings ungrouped; cannot apply containment")
    given_crs = None if crs is None else CoordinateReferenceSystem.from_user_input(crs)
    strict = rings == "strict"

    # Decode JSON text entries and inspect kind / dimensions / CRS once.
    decoded: list[Mapping[str, Any] | None] = []
    detected_kind: EsriKind | None = kind
    has_z: bool | None = None
    has_m: bool | None = None
    empty_z = False
    empty_m = False
    stated_crs: CoordinateReferenceSystem | None = None
    spatial_refs = _SpatialReferences()
    checked_crs: set[int] = set()

    for index, raw in enumerate(geometries):
        if raw is None:
            decoded.append(None)
            continue
        if type(raw) is dict:
            item: Any = raw
        elif isinstance(raw, str | bytes | bytearray):
            try:
                item = json.loads(raw)
            except ValueError as error:
                # Also an integer longer than sys.get_int_max_str_digits() digits.
                raise GeometryError(f"geometry {index}: not JSON: {error}") from error
            except RecursionError:
                raise GeometryError(
                    f"geometry {index}: not JSON: nests too deeply to be read"
                ) from None
            if type(item) is not dict and not isinstance(item, Mapping):
                raise GeometryError(
                    f"geometry {index}: Esri JSON is a JSON object, not "
                    f"{type(item).__name__}"
                )
        elif isinstance(raw, Mapping):
            item = raw
        else:
            raise GeometryError(
                f"geometry {index}: Esri JSON is a JSON object, not "
                f"{type(raw).__name__}"
            )
        if "curvePaths" in item or "curveRings" in item:
            raise GeometryError(
                f"geometry {index}: curved geometries are not supported"
            )
        sr = item.get("spatialReference")
        if sr is not None:
            item_crs = spatial_refs(sr)
            if item_crs is not None:
                if given_crs is not None:
                    crs_id = id(item_crs)
                    if crs_id not in checked_crs:
                        if not matches_source_crs(item_crs, given_crs):
                            raise GeometryError(
                                f"geometry {index} states {label(item_crs)}, not crs, "
                                f"{label(given_crs)}"
                            )
                        checked_crs.add(crs_id)
                    if stated_crs is None:
                        stated_crs = item_crs
                elif stated_crs is None:
                    stated_crs = item_crs
                elif item_crs is not stated_crs and not same_crs(item_crs, stated_crs):
                    raise GeometryError(
                        f"geometry {index} states {label(item_crs)}, not "
                        f"{label(stated_crs)}"
                    )
        item_kind = _esri_kind_of(item)
        if item_kind is None:
            if not item:
                decoded.append(None)
                continue
            raise GeometryError(
                f"geometry {index}: an Esri JSON geometry has x, points, paths or rings"
            )
        if detected_kind is None:
            detected_kind = item_kind
        elif item_kind != detected_kind:
            raise GeometryError(
                f"geometry {index} is {item_kind}, expected {detected_kind}"
            )
        if item_kind == "point":
            x_val = item.get("x")
            x_type = type(x_val)
            empty = (
                x_val != x_val
                if x_type is float
                else (False if x_type is int else _is_empty_coord(x_val))
            )
            iz = item.get("z") is not None
            im = item.get("m") is not None
        else:
            iz = bool(item.get("hasZ"))
            im = bool(item.get("hasM"))
            values = item[_PART_KEYS[item_kind]]
            empty = isinstance(values, list | tuple) and (
                not values
                or (
                    item_kind != "multipoint"
                    and all(
                        isinstance(part, list | tuple) and not part for part in values
                    )
                )
            )
        if empty:
            empty_z = empty_z or iz or bool(item.get("hasZ"))
            empty_m = empty_m or im or bool(item.get("hasM"))
        elif has_z is None:
            has_z, has_m = iz, im
        elif (iz, im) != (has_z, has_m):
            raise GeometryError(
                f"geometry {index} has different Z/M dimensions than "
                "earlier geometries in the batch"
            )
        decoded.append(item)

    resolved_crs = prefer_bound_crs(stated_crs, given_crs)
    final_kind: EsriKind = detected_kind or "point"
    final_z = empty_z if has_z is None else has_z
    final_m = empty_m if has_m is None else has_m
    width = 2 + final_z + final_m

    axis_info = _geographic_axis_info(resolved_crs)
    if edges == "shortest" and axis_info is None:
        raise GeometryError("shortest edges require a geographic CRS")
    if final_kind == "point" or final_kind == "multipoint":
        reader = _batch_points if final_kind == "point" else _batch_multipoints
        points = reader(
            decoded,
            width=width,
            has_z=final_z,
            has_m=final_m,
            crs=resolved_crs,
            preserve=preserve,
            edges=edges if preserve else "auto",
        )
        if edges == "shortest":
            assert resolved_crs is not None
            points._check_source_range(resolved_crs)
        return points
    if final_kind == "polyline" or preserve:
        return _batch_paths(
            decoded,
            width=width,
            has_z=final_z,
            has_m=final_m,
            crs=resolved_crs,
            strict=strict,
            preserve=preserve,
            kind=final_kind,
            edges=edges,
            shortest=axis_info if edges == "shortest" else None,
        )
    polygons = _batch_polygons(
        decoded,
        width=width,
        has_z=final_z,
        has_m=final_m,
        crs=resolved_crs,
        axis_info=None if edges == "planar" else axis_info,
        strict=strict,
        containment=containment,
        shortest=edges == "shortest",
    )
    if edges == "shortest" and axis_info is not None:
        polygons = polygons._remember_turns(axis_info)
    return _validated(polygons, containment, edges)


def _validated(
    polygons: EsriBatch, containment: Containment, edges: GeographicEdges
) -> EsriBatch:
    if containment == "valid":
        shapes = polygons.to_shapely()
        bad = np.flatnonzero(~shapely.is_missing(shapes) & ~shapely.is_valid(shapes))
        if len(bad):
            reason = shapely.is_valid_reason(shapes[bad[0]])
            raise GeometryError(f"geometry {bad[0]}: invalid polygon: {reason}")
        if edges == "shortest":
            info = _geographic_axis_info(polygons.crs)
            assert info is not None
            col, half, _ = info
            for index in np.flatnonzero(np.diff(polygons.feature_offsets) > 1):
                if _periodic_overlap(shapes[index], col, 2 * half):
                    raise GeometryError(
                        f"geometry {index}: invalid polygon: "
                        "parts overlap across longitude sheets"
                    )
    return replace(polygons, _edges=edges) if edges == "planar" else polygons


def _periodic_overlap(shape: shapely.Geometry, col: int, full: float) -> bool:
    """Reject shared interiors and boundary segments, but not point contacts."""
    bounds = shapely.bounds(shape)
    width = bounds[col + 2] - bounds[col]
    if width < full:
        return False
    flat = shapely.force_2d(shape)
    parts = shapely.get_parts(_swap_xy_geom(flat) if col else flat)
    bounds = shapely.bounds(parts)
    sizes = shapely.get_num_coordinates(parts)
    for q, o, lo, hi in _periodic_pairs(bounds, bounds, full, containment=False):
        if sizes[q] > sizes[o]:
            q, o, lo, hi = o, q, -hi, -lo
        for turn in range(lo, hi + 1):
            if not turn:
                continue
            shifted = _shift_x(parts[q : q + 1], turn * full)[0]
            relation = shapely.relate(shifted, parts[o])
            # DE-9IM: intersecting interiors or a common boundary segment.
            if relation[0] != "F" or relation[4] == "1":
                return True
    return False


def _esri_kind_of(data: Mapping[str, Any]) -> EsriKind | None:
    if "x" in data:
        return "point"
    if "points" in data:
        return "multipoint"
    if "paths" in data:
        return "polyline"
    if "rings" in data:
        return "polygon"
    return None


def _batch_points(
    items: Sequence[Mapping[str, Any] | None],
    *,
    width: int,
    has_z: bool,
    has_m: bool,
    crs: CoordinateReferenceSystem | None,
    preserve: bool,
    edges: GeographicEdges,
) -> EsriBatch:
    coords = np.empty((len(items), width), dtype=np.float64)
    count = 0
    f_offsets = np.empty(len(items) + 1, dtype=np.int64)
    f_offsets[0] = 0
    isfinite = math.isfinite
    for index, item in enumerate(items):
        if item is not None:
            x: Any = item.get("x")
            x_type = type(x)
            if x_type is float:
                is_empty = x != x
            elif x_type is int:
                is_empty = False
            else:
                is_empty = _is_empty_coord(x)
            if not is_empty:
                y: Any = item.get("y")
                y_type = type(y)
                try:
                    fast_ok = (
                        not has_z
                        and not has_m
                        and (x_type is float or x_type is int)
                        and (y_type is float or y_type is int)
                        and isfinite(x)
                        and isfinite(y)
                    )
                except OverflowError:
                    fast_ok = False
                if fast_ok:
                    coords[count, 0] = x
                    coords[count, 1] = y
                    count += 1
                else:
                    try:
                        coords[count, 0] = _number(x)
                        coords[count, 1] = _number(y)
                        if has_z:
                            coords[count, 2] = _number(item["z"])
                        if has_m:
                            coords[count, -1] = _number(item["m"])
                        count += 1
                    except GeometryError as error:
                        raise GeometryError(f"geometry {index}: {error}") from error
        f_offsets[index + 1] = count
    if count < len(items):
        coords.resize((count, width))
    return EsriBatch(
        "point",
        coords,
        (f_offsets,),
        has_z,
        has_m,
        crs,
        preserve=preserve,
        _edges=edges,
    )


def _batch_multipoints(
    items: Sequence[Mapping[str, Any] | None],
    *,
    width: int,
    has_z: bool,
    has_m: bool,
    crs: CoordinateReferenceSystem | None,
    preserve: bool,
    edges: GeographicEdges,
) -> EsriBatch:
    flat: list[Any] = []
    f_offsets = np.empty(len(items) + 1, dtype=np.int64)
    f_offsets[0] = 0
    for index, item in enumerate(items):
        if item is not None:
            try:
                pts = _array(item["points"])
            except GeometryError as error:
                raise GeometryError(f"geometry {index}: {error}") from error
            flat.extend(pts)
        f_offsets[index + 1] = len(flat)
    coords = _coords_2d(flat, width) if flat else np.empty((0, width), dtype=np.float64)
    return EsriBatch(
        "multipoint",
        coords,
        (f_offsets,),
        has_z,
        has_m,
        crs,
        preserve=preserve,
        _edges=edges,
    )


def _validate_dropped_parts(
    dropped: list[tuple[int, list[Any]]],
    width: int,
    crs: CoordinateReferenceSystem,
) -> None:
    """Range-check short parts that lenient normalization will discard."""
    try:
        coords = _coords_2d([pt for _, pts in dropped for pt in pts], width)
    except GeometryError:
        for index, pts in dropped:
            try:
                _coords_2d(pts, width)
            except GeometryError as error:
                raise GeometryError(f"geometry {index}: {error}") from error
        raise
    _require_in_range(crs, tuple(coords[:, :2].T))


def _batch_paths(
    items: Sequence[Mapping[str, Any] | None],
    *,
    width: int,
    has_z: bool,
    has_m: bool,
    crs: CoordinateReferenceSystem | None,
    strict: bool,
    preserve: bool,
    kind: Literal["polyline", "polygon"],
    edges: GeographicEdges,
    shortest: tuple[int, float, float] | None,
) -> EsriBatch:
    flat: list[Any] = []
    dropped: list[tuple[int, list[Any]]] = []
    path_lengths: list[int] = []
    f_offsets = np.empty(len(items) + 1, dtype=np.int64)
    f_offsets[0] = 0
    for index, item in enumerate(items):
        if item is not None:
            try:
                raw_paths = _array(item[_PART_KEYS[kind]])
                for path in raw_paths:
                    pts = _array(path)
                    if len(pts) == 0:
                        continue
                    if len(pts) < 2 and not preserve:
                        if not strict:
                            if shortest is not None:
                                dropped.append((index, pts))
                            continue
                        raise GeometryError(
                            f"path has {len(pts)} position; a line needs at least 2"
                        )
                    flat.extend(pts)
                    path_lengths.append(len(pts))
            except GeometryError as error:
                raise GeometryError(f"geometry {index}: {error}") from error
        f_offsets[index + 1] = len(path_lengths)
    if dropped:
        assert crs is not None
        _validate_dropped_parts(dropped, width, crs)
    coords = _coords_2d(flat, width) if flat else np.empty((0, width), dtype=np.float64)
    p_offsets = np.empty(len(path_lengths) + 1, dtype=np.int64)
    p_offsets[0] = 0
    if path_lengths:
        np.cumsum(np.asarray(path_lengths, dtype=np.int64), out=p_offsets[1:])
    closing = None
    resolved = None
    if shortest is not None:
        assert crs is not None
        _require_in_range(crs, tuple(coords[:, :2].T))
        col, half, _ = shortest
        if kind == "polygon" and path_lengths:
            orig_delta = coords[p_offsets[:-1], col] - coords[p_offsets[1:] - 1, col]
            orig_step = orig_delta - _shortest_turns(orig_delta, half) * (2 * half)
        _shortest_longitudes(coords[:, col], p_offsets, half)
        if preserve:
            resolved = _resolved_longitudes(coords, p_offsets, shortest)
        if kind == "polygon" and path_lengths:
            first = coords[p_offsets[:-1], col]
            last = coords[p_offsets[1:] - 1, col]
            unw_delta = first - last
            unw_step = unw_delta - _shortest_turns(unw_delta, half) * (2 * half)
            flipped = orig_step * unw_step < 0
            exact_zero = (orig_step == 0) & (unw_step != 0)
            needed = flipped | exact_zero
            if needed.any():
                closing = np.column_stack(
                    (np.where(needed, orig_step, np.nan), first, last)
                )
    levels = (
        (p_offsets, f_offsets)
        if kind == "polyline"
        else (p_offsets, np.arange(len(p_offsets), dtype=np.int64), f_offsets)
    )
    return EsriBatch(
        kind,
        coords,
        levels,
        has_z,
        has_m,
        crs,
        preserve=preserve,
        _edges=edges if preserve or edges == "planar" else "auto",
        _extended=_extended_longitudes(coords, shortest),
        _resolved=resolved,
        _closing=closing,
    )


def _batch_polygons(
    items: Sequence[Mapping[str, Any] | None],
    *,
    width: int,
    has_z: bool,
    has_m: bool,
    crs: CoordinateReferenceSystem | None,
    axis_info: tuple[int, float, float] | None,
    strict: bool,
    containment: Containment,
    shortest: bool,
) -> EsriBatch:
    n_items = len(items)
    flat_pts: list[Any] = []
    dropped: list[tuple[int, list[Any]]] = []
    ring_lengths: list[int] = []
    ring_orig_idx: list[int] = []
    ring_feat_idx: list[int] = []
    feat_ring_counts = np.zeros(n_items, dtype=np.int64)

    for f_idx, item in enumerate(items):
        if item is None:
            continue
        try:
            raw_rings = _array(item["rings"])
        except GeometryError as error:
            raise GeometryError(f"geometry {f_idx}: {error}") from error
        kept_here = 0
        for r_idx, ring in enumerate(raw_rings):
            try:
                pts = _array(ring)
            except GeometryError as error:
                raise GeometryError(f"geometry {f_idx}: {error}") from error
            if len(pts) < 3:
                if not pts or not strict:
                    if pts and shortest:
                        dropped.append((f_idx, pts))
                    continue
                raise GeometryError(
                    f"geometry {f_idx}: ring {r_idx} is not a ring: a ring "
                    f"needs at least 3 positions, got {len(pts)}"
                )
            flat_pts.extend(pts)
            ring_lengths.append(len(pts))
            ring_orig_idx.append(r_idx)
            ring_feat_idx.append(f_idx)
            kept_here += 1
        feat_ring_counts[f_idx] = kept_here

    if dropped:
        assert crs is not None
        _validate_dropped_parts(dropped, width, crs)

    if not ring_lengths:
        empty = np.empty((0, width), dtype=np.float64)
        zero = np.zeros(1, dtype=np.int64)
        return EsriBatch(
            "polygon",
            empty,
            (zero, zero, np.zeros(n_items + 1, dtype=np.int64)),
            has_z,
            has_m,
            crs,
        )

    try:
        orig_coords = _coords_2d(flat_pts, width)
    except GeometryError:
        # Re-validate per feature to report the exact failing geometry index.
        pos = 0
        for r_len, f_idx in zip(ring_lengths, ring_feat_idx, strict=True):
            try:
                _coords_2d(flat_pts[pos : pos + r_len], width)
            except GeometryError as error:
                raise GeometryError(f"geometry {f_idx}: {error}") from error
            pos += r_len
        raise

    del flat_pts
    if shortest:
        assert crs is not None
        _require_in_range(crs, tuple(orig_coords[:, :2].T))
    return _normalize_polygons(
        orig_coords,
        _offsets(ring_lengths),
        ring_feat_idx,
        ring_orig_idx,
        feat_ring_counts,
        has_z=has_z,
        has_m=has_m,
        crs=crs,
        axis_info=axis_info,
        strict=strict,
        containment=containment,
        shortest=shortest,
    )


def _shortest_edge_state(
    orig_coords: FloatArray,
    orig_offsets: OffsetArray,
    axis_info: tuple[int, float, float] | None,
    shortest: bool,
    closing: FloatArray | None,
    resolved: FloatArray | None,
) -> tuple[NDArray[np.bool_] | None, FloatArray | None]:
    """Capture unchanged-edge masks and closing directions before ring filtering."""
    if not shortest or axis_info is None:
        return None, closing
    lon = orig_coords[:, axis_info[0]]
    locked = _unchanged_edges(lon, orig_offsets, resolved)
    if closing is not None:
        direction, first, last = closing.T
        unchanged = (lon[orig_offsets[:-1]] == first) & (
            lon[orig_offsets[1:] - 1] == last
        )
        closing = np.where(unchanged, direction, np.nan)
    return locked, closing


def _apply_shortest_closing(
    work_coords: FloatArray,
    work_offsets: OffsetArray,
    raw_starts: OffsetArray,
    raw_lengths: OffsetArray,
    kept_mask: NDArray[np.bool_],
    axis_info: tuple[int, float, float] | None,
    shortest: bool,
    locked: NDArray[np.bool_] | None,
    closing: FloatArray | None,
) -> tuple[FloatArray, FloatArray, NDArray[np.bool_] | None]:
    """Map locked edges onto closed working rings and apply shortest closing turns.

    Snapped closing longitudes are written to copies of both ``xy`` and
    ``work_coords``, never to the caller's buffers.
    """
    if locked is not None and (not kept_mask.all() or len(work_coords) != len(locked)):
        mapped = np.zeros(len(work_coords), dtype=bool)
        for src_s, src_n, dst_s in zip(
            raw_starts[kept_mask].tolist(),
            raw_lengths[kept_mask].tolist(),
            work_offsets[:-1].tolist(),
            strict=True,
        ):
            mapped[dst_s : dst_s + src_n] = locked[src_s : src_s + src_n]
        locked = mapped

    swap_lonlat = axis_info is not None and axis_info[0] == 1
    xy = np.ascontiguousarray(
        work_coords[:, [1, 0]] if swap_lonlat else work_coords[:, :2]
    )
    if shortest and closing is not None and axis_info is not None:
        lon_col, half, _ = axis_info
        original = closing[kept_mask]
        active = ~np.isnan(original)
        nonzero = active & (original != 0)
        if nonzero.any():
            idx = work_offsets[1:][nonzero] - 1
            delta = xy[idx, 0] - xy[idx - 1, 0]
            turns = np.rint((original[nonzero] - delta) / (2 * half))
            if turns.any():
                xy = xy.copy()
                xy[idx, 0] += turns * (2 * half)
            if locked is None:
                locked = np.zeros(len(xy), dtype=bool)
            locked[idx] = True
        exact_zero = active & (original == 0)
        if exact_zero.any():
            full = 2 * half
            copied = False
            for r in np.flatnonzero(exact_zero).tolist():
                s = int(work_offsets[r])
                e = int(work_offsets[r + 1])
                if e - s < 2:
                    continue
                first_x = float(xy[s, 0])
                old_last = float(xy[e - 2, 0])
                snapped = first_x + round((old_last - first_x) / full) * full
                if old_last == snapped:
                    continue
                if not copied:
                    xy = xy.copy()
                    work_coords = work_coords.copy()
                    copied = True
                j = e - 2
                while j > s and xy[j - 1, 0] == old_last:
                    j -= 1
                xy[j : e - 1, 0] = snapped
                work_coords[j : e - 1, lon_col] = snapped
    return xy, work_coords, locked


def _normalize_polygons(
    orig_coords: FloatArray,
    orig_offsets: OffsetArray,
    ring_feat_idx: list[int],
    ring_orig_idx: list[int],
    feat_ring_counts: OffsetArray,
    *,
    has_z: bool,
    has_m: bool,
    crs: CoordinateReferenceSystem | None,
    axis_info: tuple[int, float, float] | None,
    strict: bool,
    containment: Containment,
    shortest: bool,
    closing: FloatArray | None = None,
    resolved: FloatArray | None = None,
) -> EsriBatch:
    n_items = len(feat_ring_counts)
    width = orig_coords.shape[1]

    raw_starts = orig_offsets[:-1]
    raw_lengths = np.diff(orig_offsets)
    locked, closing = _shortest_edge_state(
        orig_coords, orig_offsets, axis_info, shortest, closing, resolved
    )

    orig_coords, orig_offsets, kept_mask = _close_and_filter_batch_rings(
        orig_coords, orig_offsets, ring_feat_idx, ring_orig_idx, strict=strict
    )
    if not kept_mask.all():
        ring_orig_idx = [
            idx
            for idx, keep in zip(ring_orig_idx, kept_mask.tolist(), strict=True)
            if keep
        ]
        ring_feat_idx = [
            idx
            for idx, keep in zip(ring_feat_idx, kept_mask.tolist(), strict=True)
            if keep
        ]
        feat_ring_counts = np.bincount(
            np.asarray(ring_feat_idx, dtype=np.intp), minlength=n_items
        ).astype(np.int64)

    total_rings = len(orig_offsets) - 1
    if total_rings == 0:
        empty = np.empty((0, width), dtype=np.float64)
        zero = np.zeros(1, dtype=np.int64)
        return EsriBatch(
            "polygon",
            empty,
            (zero, zero, np.zeros(n_items + 1, dtype=np.int64)),
            has_z,
            has_m,
            crs,
        )

    feat_ring_offsets = np.empty(n_items + 1, dtype=np.int64)
    feat_ring_offsets[0] = 0
    np.cumsum(feat_ring_counts, out=feat_ring_offsets[1:])

    swap_lonlat = axis_info is not None and axis_info[0] == 1
    geographic = None if axis_info is None else (axis_info[1], axis_info[2])
    xy, orig_coords, locked = _apply_shortest_closing(
        orig_coords,
        orig_offsets,
        raw_starts,
        raw_lengths,
        kept_mask,
        axis_info,
        shortest,
        locked,
        closing,
    )
    area_sign = -1.0 if swap_lonlat else 1.0
    planar_areas2 = _signed_areas2(xy, orig_offsets) * area_sign
    needs_pair_ring = planar_areas2 >= 0.0
    if not strict:
        needs_pair_ring &= (planar_areas2 == 0) | (feat_ring_counts[ring_feat_idx] > 1)
    if geographic is not None:
        # Also route geographic features with > half jumps or out-of-range
        # longitudes so polar closure, dateline unwrapping, shifted holes, and
        # measured overlays are materialized/validated right at read time.
        jump_flags = _ring_jump_flags(xy, orig_offsets, half=geographic[0])
        overhang_flags = _ring_overhang_flags(xy, orig_offsets, half=geographic[0])
        geo_special_ring = jump_flags | overhang_flags
        needs_pair_ring = needs_pair_ring | geo_special_ring

    feat_needs_pair = np.zeros(n_items, dtype=np.bool_)
    if needs_pair_ring.any():
        feat_needs_pair[np.asarray(ring_feat_idx, dtype=np.intp)[needs_pair_ring]] = (
            True
        )

    # Fast path: no feature in the batch needs hole pairing or normalization.
    if not feat_needs_pair.any():
        part_offsets = np.arange(total_rings + 1, dtype=np.int64)
        return EsriBatch(
            "polygon",
            orig_coords,
            (orig_offsets, part_offsets, feat_ring_offsets),
            has_z,
            has_m,
            crs,
        )

    # Only inspect exceptional features. Copy intervening runs in bulk.
    part_counts = feat_ring_counts.copy()
    ring_counts: list[OffsetArray] = []
    lengths_out: list[OffsetArray] = []
    chunks: list[FloatArray] = []
    cursor = 0

    def append_run(stop: int) -> None:
        if stop > cursor:
            chunks.append(orig_coords[orig_offsets[cursor] : orig_offsets[stop]])
            lengths_out.append(np.diff(orig_offsets[cursor : stop + 1]))
            ring_counts.append(np.ones(stop - cursor, dtype=np.int64))

    for f_idx in np.flatnonzero(feat_needs_pair).tolist():
        rs, re = int(feat_ring_offsets[f_idx]), int(feat_ring_offsets[f_idx + 1])
        append_run(rs)
        cursor = re
        vs = int(orig_offsets[rs])
        ve = int(orig_offsets[re])
        sub_xy = xy[vs:ve]
        sub_off = orig_offsets[rs : re + 1] - vs
        sub_orig_idx = ring_orig_idx[rs:re]
        sub_coords_work = (
            _swap_xy_coords(orig_coords[vs:ve]) if swap_lonlat else orig_coords[vs:ve]
        )
        try:
            paired = _pair_feature_rings(
                sub_xy,
                sub_off,
                sub_orig_idx,
                geographic=geographic,
                strict=strict,
                invert_winding=swap_lonlat,
                full_coords=sub_coords_work if has_z and not has_m else None,
                containment=containment,
                shortest=shortest,
                locked=None if locked is None else locked[vs:ve],
            )
            if paired.normalized:
                assert geographic is not None
                rings_out, lengths, counts = _materialize_paired_rings(
                    sub_coords_work,
                    sub_off,
                    paired,
                    has_z=has_z,
                    has_m=has_m,
                    geographic=geographic,
                    swap_output_xy=swap_lonlat,
                )
                chunks.extend(rings_out)
                lengths_out.append(np.asarray(lengths, dtype=np.int64))
                ring_counts.append(np.asarray(counts, dtype=np.int64))
                part_counts[f_idx] = len(counts)
            else:
                coords, rings, parts = _pack_groups(
                    orig_coords[vs:ve], sub_off, paired.groups
                )
                chunks.append(coords)
                lengths_out.append(np.diff(rings))
                ring_counts.append(np.diff(parts))
                part_counts[f_idx] = len(paired.groups)
        except GeometryError as error:
            raise GeometryError(f"geometry {f_idx}: {error}") from error
    append_run(total_rings)
    return EsriBatch(
        "polygon",
        np.vstack(chunks) if chunks else orig_coords[:0],
        (
            _offsets(np.concatenate(lengths_out)),
            _offsets(np.concatenate(ring_counts)),
            _offsets(part_counts),
        ),
        has_z,
        has_m,
        crs,
    )


def _close_working_rings(
    coords: FloatArray,
    offsets: OffsetArray,
    feat_indices: list[int],
    orig_indices: list[int],
    *,
    strict: bool,
) -> tuple[FloatArray, OffsetArray, NDArray[np.bool_]]:
    """Build temporary closed working rings for non-mutating ring grouping.

    Under ``strict=True``, rings whose closed length is below 4 raise
    :class:`GeometryError`. Under ``strict=False``, rings with fewer than 3
    vertices are dropped; rings with 3 closed vertices are padded to 4 in the
    working copy (retaining zero signed area) so Shapely accepts them safely.
    """
    ring_count = len(offsets) - 1
    starts = offsets[:-1]
    ends = offsets[1:]
    lengths = ends - starts
    unclosed = (lengths == 0) | np.any(
        coords[starts, :2] != coords[ends - 1, :2], axis=1
    )
    closed_lengths = lengths + unclosed.astype(np.int64)
    if strict:
        too_short = closed_lengths < 4
        if too_short.any():
            bad = int(np.flatnonzero(too_short)[0])
            raise GeometryError(
                f"geometry {feat_indices[bad]}: ring {orig_indices[bad]} is not a "
                "ring: a closed ring needs at least 4 positions"
            )
        valid_mask = np.ones(ring_count, dtype=np.bool_)
        pad_extra = unclosed.astype(np.int64)
    else:
        valid_mask = lengths >= 3
        if not valid_mask.any():
            return (
                np.empty((0, coords.shape[1]), dtype=np.float64),
                np.zeros(1, dtype=np.int64),
                valid_mask,
            )
        # Pad open rings by 1 (to close) and 3-vertex closed rings by 1 (to 4).
        pad_extra = (unclosed | (closed_lengths < 4)).astype(np.int64)

    if valid_mask.all() and not pad_extra.any():
        return coords, offsets, valid_mask

    work_lengths = (lengths + pad_extra)[valid_mask]
    work_offsets = np.empty(len(work_lengths) + 1, dtype=np.int64)
    work_offsets[0] = 0
    np.cumsum(work_lengths, out=work_offsets[1:])
    work_coords = np.empty((int(work_offsets[-1]), coords.shape[1]), dtype=np.float64)
    dst = 0
    for idx in np.flatnonzero(valid_mask).tolist():
        s, e = int(starts[idx]), int(ends[idx])
        n = e - s
        work_coords[dst : dst + n] = coords[s:e]
        if pad_extra[idx]:
            work_coords[dst + n] = coords[s]
            dst += n + 1
        else:
            dst += n
    return work_coords, work_offsets, valid_mask


def _group_polygon_rings(
    batch: EsriBatch,
    *,
    axis_info: tuple[int, float, float] | None,
    strict: bool,
    containment: Containment,
    edges: GeographicEdges,
) -> EsriBatch:
    """Group rings of a ``preserve=True`` polygon batch without mutating vertices."""
    orig_coords = batch.coordinates
    orig_offsets, orig_parts, orig_features = batch.offsets
    n_items = batch.feature_count
    width = orig_coords.shape[1]
    raw_total_rings = len(orig_offsets) - 1
    shortest = edges == "shortest"

    feat_ring_counts = np.diff(orig_parts[orig_features])
    ring_feat_idx = np.repeat(np.arange(n_items), feat_ring_counts).tolist()
    ring_orig_idx = (
        np.arange(raw_total_rings) - orig_parts[orig_features[ring_feat_idx]]
    ).tolist()

    raw_starts = orig_offsets[:-1]
    raw_lengths = np.diff(orig_offsets)
    locked, closing = _shortest_edge_state(
        orig_coords, orig_offsets, axis_info, shortest, batch._closing, batch._resolved
    )

    work_coords, work_offsets, kept_mask = _close_working_rings(
        orig_coords, orig_offsets, ring_feat_idx, ring_orig_idx, strict=strict
    )
    kept_raw_indices = np.flatnonzero(kept_mask)
    if not kept_mask.all():
        ring_orig_idx = [
            idx
            for idx, keep in zip(ring_orig_idx, kept_mask.tolist(), strict=True)
            if keep
        ]
        ring_feat_idx = [
            idx
            for idx, keep in zip(ring_feat_idx, kept_mask.tolist(), strict=True)
            if keep
        ]
        feat_ring_counts = np.bincount(
            np.asarray(ring_feat_idx, dtype=np.intp), minlength=n_items
        ).astype(np.int64)

    total_rings = len(work_offsets) - 1
    if total_rings == 0:
        empty = np.empty((0, width), dtype=np.float64)
        zero = np.zeros(1, dtype=np.int64)
        out_prov = batch.provenance
        if out_prov is not None:
            if batch._provenance_offsets is not None:
                raise GeometryError(
                    "polygon ring grouping would misalign provenance; "
                    "group rings before transforming"
                )
            out_prov = replace(out_prov, columns=tuple(c[:0] for c in out_prov.columns))
        return EsriBatch(
            "polygon",
            empty,
            (zero, zero, np.zeros(n_items + 1, dtype=np.int64)),
            batch.has_z,
            batch.has_m,
            batch.crs,
            provenance=out_prov,
            preserve=True,
            _edges=edges,
        )

    feat_ring_offsets = np.empty(n_items + 1, dtype=np.int64)
    feat_ring_offsets[0] = 0
    np.cumsum(feat_ring_counts, out=feat_ring_offsets[1:])

    swap_lonlat = axis_info is not None and axis_info[0] == 1
    geographic = None if axis_info is None else (axis_info[1], axis_info[2])
    xy, work_coords, locked = _apply_shortest_closing(
        work_coords,
        work_offsets,
        raw_starts,
        raw_lengths,
        kept_mask,
        axis_info,
        shortest,
        locked,
        closing,
    )

    area_sign = -1.0 if swap_lonlat else 1.0
    planar_areas2 = _signed_areas2(xy, work_offsets) * area_sign
    needs_pair_ring = planar_areas2 >= 0.0
    if not strict:
        needs_pair_ring &= feat_ring_counts[ring_feat_idx] > 1
    if geographic is not None:
        jump_flags = _ring_jump_flags(xy, work_offsets, half=geographic[0])
        overhang_flags = _ring_overhang_flags(xy, work_offsets, half=geographic[0])
        needs_pair_ring = needs_pair_ring | jump_flags | overhang_flags

    feat_needs_pair = np.zeros(n_items, dtype=np.bool_)
    if needs_pair_ring.any():
        feat_needs_pair[np.asarray(ring_feat_idx, dtype=np.intp)[needs_pair_ring]] = (
            True
        )

    part_counts = feat_ring_counts.copy()
    ring_order: list[int] = []
    part_ring_counts: list[int] = []
    validate = containment == "valid"
    val_part_counts = feat_ring_counts.copy() if validate else None
    val_chunks: list[FloatArray] = []
    val_lengths: list[OffsetArray] = []
    val_ring_counts: list[OffsetArray] = []
    cursor = 0

    def append_run(stop: int) -> None:
        if stop > cursor:
            ring_order.extend(range(cursor, stop))
            part_ring_counts.extend([1] * (stop - cursor))
            if validate:
                val_chunks.append(
                    work_coords[work_offsets[cursor] : work_offsets[stop]]
                )
                val_lengths.append(np.diff(work_offsets[cursor : stop + 1]))
                val_ring_counts.append(np.ones(stop - cursor, dtype=np.int64))

    for f_idx in np.flatnonzero(feat_needs_pair).tolist():
        rs, re = int(feat_ring_offsets[f_idx]), int(feat_ring_offsets[f_idx + 1])
        append_run(rs)
        cursor = re
        vs, ve = int(work_offsets[rs]), int(work_offsets[re])
        sub_xy = xy[vs:ve]
        sub_off = work_offsets[rs : re + 1] - vs
        sub_orig_idx = ring_orig_idx[rs:re]
        sub_coords_work = (
            _swap_xy_coords(work_coords[vs:ve]) if swap_lonlat else work_coords[vs:ve]
        )
        try:
            paired = _pair_feature_rings(
                sub_xy,
                sub_off,
                sub_orig_idx,
                geographic=geographic,
                strict=strict,
                invert_winding=swap_lonlat,
                full_coords=sub_coords_work
                if batch.has_z and not batch.has_m
                else None,
                containment=containment,
                shortest=shortest,
                locked=None if locked is None else locked[vs:ve],
                keep_zero_area=not strict,
            )
            if validate:
                assert val_part_counts is not None
                if paired.normalized:
                    assert geographic is not None
                    rings_out, lengths, counts = _materialize_paired_rings(
                        sub_coords_work,
                        sub_off,
                        paired,
                        has_z=batch.has_z,
                        has_m=batch.has_m,
                        geographic=geographic,
                        swap_output_xy=swap_lonlat,
                    )
                    val_chunks.extend(rings_out)
                    val_lengths.append(np.asarray(lengths, dtype=np.int64))
                    val_ring_counts.append(np.asarray(counts, dtype=np.int64))
                    val_part_counts[f_idx] = len(counts)
                else:
                    v_coords, v_rings, v_parts = _pack_groups(
                        work_coords[vs:ve], sub_off, paired.groups
                    )
                    val_chunks.append(v_coords)
                    val_lengths.append(np.diff(v_rings))
                    val_ring_counts.append(np.diff(v_parts))
                    val_part_counts[f_idx] = len(paired.groups)
        except GeometryError as error:
            raise GeometryError(f"geometry {f_idx}: {error}") from error
        for outer_local, holes_local in paired.groups:
            ring_order.append(rs + outer_local)
            ring_order.extend(rs + h for h in holes_local)
            part_ring_counts.append(1 + len(holes_local))
        part_counts[f_idx] = len(paired.groups)
    append_run(total_rings)

    order_arr = np.asarray(ring_order, dtype=np.intp)
    src_rings = kept_raw_indices[order_arr]
    out_part_offsets = _offsets(np.asarray(part_ring_counts, dtype=np.int64))
    out_feat_offsets = _offsets(part_counts)

    if validate:
        assert val_part_counts is not None
        val_coords = np.vstack(val_chunks) if val_chunks else work_coords[:0]
        val_rings = (
            _offsets(np.concatenate(val_lengths))
            if val_lengths
            else np.zeros(1, dtype=np.int64)
        )
        val_parts = (
            _offsets(np.concatenate(val_ring_counts))
            if val_ring_counts
            else np.zeros(1, dtype=np.int64)
        )
        val_features = _offsets(val_part_counts)
        if not strict and len(val_parts) > 1:
            # Lenient grouping keeps zero-area rings as standalone parts on
            # purpose, and GEOS would reject every one of them.
            areas2 = _canonical_signed_areas2(
                np.ascontiguousarray(val_coords[:, :2]), val_rings
            )
            degenerate = (np.diff(val_parts) == 1) & (areas2[val_parts[:-1]] == 0)
            if degenerate.any():
                kept_parts = np.flatnonzero(~degenerate)
                part_owners = np.repeat(np.arange(n_items), np.diff(val_features))
                val_coords, val_rings, val_parts = _gather_two_level(
                    val_coords, val_rings, val_parts, kept_parts
                )
                val_features = _offsets(
                    np.bincount(part_owners[kept_parts], minlength=n_items)
                )
        closed_batch = EsriBatch(
            "polygon",
            val_coords,
            (val_rings, val_parts, val_features),
            batch.has_z,
            batch.has_m,
            batch.crs,
            preserve=False,
            _edges=edges,
        )
        _validated(closed_batch, containment, edges)

    unchanged_order = len(src_rings) == raw_total_rings and np.array_equal(
        src_rings, np.arange(raw_total_rings, dtype=np.intp)
    )
    if unchanged_order:
        out_coords = orig_coords
        out_ring_offsets = orig_offsets
        out_prov = batch.provenance
        out_resolved = batch._resolved
        out_closing = batch._closing
        out_extended = batch._extended
    else:
        rows, out_ring_offsets = _slice_rows(
            orig_offsets[src_rings], orig_offsets[src_rings + 1]
        )
        out_coords = np.ascontiguousarray(orig_coords[rows])
        out_closing = None if batch._closing is None else batch._closing[src_rings]
        out_prov = batch.provenance
        if out_prov is not None:
            if batch._provenance_offsets is not None:
                raise GeometryError(
                    "polygon ring grouping would misalign provenance; "
                    "group rings before transforming"
                )
            out_prov = replace(
                out_prov, columns=tuple(c[rows] for c in out_prov.columns)
            )
        out_resolved = None if batch._resolved is None else batch._resolved[rows]
        out_extended = None if batch._extended is None else batch._extended[rows]

    return EsriBatch(
        "polygon",
        out_coords,
        (out_ring_offsets, out_part_offsets, out_feat_offsets),
        batch.has_z,
        batch.has_m,
        batch.crs,
        provenance=out_prov,
        preserve=True,
        _provenance_offsets=batch._provenance_offsets,
        _edges=edges,
        _resolved=out_resolved,
        _closing=out_closing,
        _extended=out_extended,
    )


def _close_and_filter_batch_rings(
    coords: FloatArray,
    offsets: OffsetArray,
    feat_indices: list[int] | None,
    orig_indices: list[int],
    *,
    strict: bool,
) -> tuple[FloatArray, OffsetArray, NDArray[np.bool_]]:
    """Close unclosed rings and check ``len >= 4`` across an entire batch."""
    ring_count = len(offsets) - 1
    starts = offsets[:-1]
    ends = offsets[1:]
    lengths = ends - starts
    unclosed = np.any(coords[starts, :2] != coords[ends - 1, :2], axis=1)
    final_lengths = lengths + unclosed.astype(np.int64)
    too_short = final_lengths < 4

    if not unclosed.any() and not too_short.any():
        return coords, offsets, np.ones(ring_count, dtype=np.bool_)

    if too_short.any() and strict:
        bad = int(np.flatnonzero(too_short)[0])
        raise GeometryError(
            (f"geometry {feat_indices[bad]}: " if feat_indices is not None else "")
            + f"ring {orig_indices[bad]} is not a "
            "ring: a closed ring needs at least 4 positions"
        )

    valid_mask = ~too_short
    if not valid_mask.any():
        return (
            np.empty((0, coords.shape[1]), dtype=np.float64),
            np.zeros(1, dtype=np.int64),
            valid_mask,
        )

    out_lengths = final_lengths[valid_mask]
    out_offsets = np.empty(len(out_lengths) + 1, dtype=np.int64)
    out_offsets[0] = 0
    np.cumsum(out_lengths, out=out_offsets[1:])
    out_coords = np.empty((int(out_offsets[-1]), coords.shape[1]), dtype=np.float64)
    dst = 0
    for idx in range(ring_count):
        if too_short[idx]:
            continue
        s, e = int(starts[idx]), int(ends[idx])
        n = e - s
        out_coords[dst : dst + n] = coords[s:e]
        if unclosed[idx]:
            out_coords[dst + n] = coords[s]
            dst += n + 1
        else:
            dst += n
    return out_coords, out_offsets, valid_mask


def _duplicate_ring_rows(coords: FloatArray, offsets: OffsetArray) -> int:
    """Consecutive duplicate XY rows within rings, dropped by polar overlays."""
    if len(coords) < 2:
        return 0
    same = (coords[1:, 0] == coords[:-1, 0]) & (coords[1:, 1] == coords[:-1, 1])
    same[offsets[1:-1] - 1] = False
    return int(same.sum())


def _transformed_resolved(
    original: EsriBatch,
    source: EsriBatch,
    moved: FloatArray,
    transformation: Transformation,
    target_info: tuple[int, float, float] | None,
) -> FloatArray | None:
    """Preserve rounded half-turn markers on raw geographic shortest-edge batches."""
    if (
        not original.preserve
        or original._edges != "shortest"
        or target_info is None
        or original.kind not in ("polyline", "polygon")
        or len(moved) < 2
    ):
        return None
    tcol, thalf, _ = target_info
    offsets = source.offsets[0]
    tlon = moved[:, tcol]
    tdiffs = np.abs(np.diff(tlon))
    tdiffs[offsets[1:-1] - 1] = 0.0
    over = np.flatnonzero(
        (tdiffs > thalf) & (tdiffs <= thalf + 16 * math.ulp(2 * thalf))
    )
    if not len(over):
        return None
    src_info = _geographic_axis_info(transformation.source_crs)
    if src_info is None:
        return None
    scol, shalf, _ = src_info
    src_locked = _unchanged_edges(
        original.coordinates[:, scol], original.offsets[0], original._resolved
    )
    slon = source.coordinates[:, scol]
    valid = np.abs(slon[over + 1] - slon[over]) <= shalf
    if src_locked is not None:
        if source.coordinates is original.coordinates:
            valid |= src_locked[over + 1]
        else:
            o_lon = original.coordinates[:, scol]
            o_off = original.offsets[0]
            s_parts = np.searchsorted(offsets[1:], over, side="right")
            for idx, (edge, part) in enumerate(
                zip(over.tolist(), s_parts.tolist(), strict=True)
            ):
                if valid[idx]:
                    continue
                os_, oe = int(o_off[part]), int(o_off[part + 1])
                if oe - os_ < 2:
                    continue
                a_x, b_x = slon[edge], slon[edge + 1]
                part_lock = np.flatnonzero(src_locked[os_ + 1 : oe]) + os_
                if any(
                    o_lon[k] == a_x and o_lon[k + 1] == b_x for k in part_lock.tolist()
                ):
                    valid[idx] = True
    kept = over[valid]
    if not len(kept):
        return None
    saved = np.full((len(moved), 2), np.nan, dtype=np.float64)
    saved[kept + 1, 0] = tlon[kept]
    saved[kept + 1, 1] = tlon[kept + 1]
    saved.flags.writeable = False
    return saved


def _edge_depths_and_origins(
    edges: NDArray[np.intp],
    edge_parts: NDArray[np.intp],
    source: EsriBatch,
    before_refinement: EsriBatch,
    max_source_step: float | None,
    max_refinements: int,
    source_crs: CoordinateReferenceSystem,
) -> tuple[NDArray[np.intp], NDArray[np.intp]]:
    """Recover bisection depths and pre-refinement origins in one pass per part."""
    return recover_edge_depths(
        edges,
        edge_parts,
        source.coordinates,
        source.offsets[0],
        before_refinement.coordinates,
        before_refinement.offsets[0],
        source_crs,
        max_source_step,
        strict_source_step=max_source_step is not None,
        max_refinements=max_refinements,
        has_m=source.has_m,
    )


def _refine_shifted_steps(
    result: EsriBatch,
    source: EsriBatch,
    before_refinement: EsriBatch,
    transformation: Transformation,
    epoch: float | None,
    info: tuple[int, float, float],
    budget: Refinement,
    locate_origin: Callable[[int], str],
    winding: NDArray[np.bool_] | None,
    max_source_step: float | None,
    caps: list[int],
    shift: NDArray[np.intp] | None,
) -> tuple[EsriBatch, EsriBatch, NDArray[np.intp] | None]:
    """Bisect chords that only exceeded target step limits after sheet shifting."""
    col, half, _ = info
    full = 2 * half
    edges = budget.failing_target_steps(result.coordinates, result.offsets[0], col)
    in_cap: NDArray[np.bool_] | None = None
    if caps:
        assert shift is not None
        rings, parts, _ = result.offsets
        in_cap = np.zeros(len(result.coordinates), dtype=bool)
        for part in caps:
            in_cap[int(rings[parts[part]]) : int(rings[parts[part + 1]])] = True
        noncap_edges = edges[~in_cap[edges]]
        cap_xy = result.coordinates[:, :2].copy()
        cap_xy[in_cap, col] = (
            cap_xy[in_cap, col] + full * shift[in_cap]
        ) - full * shift[in_cap]
        cap_cand = budget.failing_target_steps(cap_xy, result.offsets[0], col)
        cap_edges = cap_cand[
            in_cap[cap_cand]
            & (shift[cap_cand] == shift[cap_cand + 1])
            & (shift[cap_cand] != 0)
        ]
        if len(noncap_edges) and len(cap_edges):
            edges = np.sort(np.concatenate((noncap_edges, cap_edges)))
        elif len(cap_edges):
            edges = cap_edges
        else:
            edges = noncap_edges
    if not len(edges):
        return result, source, shift
    assert result.provenance is not None
    prov = result.provenance
    spatial_width = 3 if result.has_z else 2
    edge_parts = np.searchsorted(source.offsets[0][1:], edges, side="right")
    depths, orig_rows = _edge_depths_and_origins(
        edges,
        edge_parts,
        source,
        before_refinement,
        max_source_step,
        budget.max_refinements,
        transformation.source_crs,
    )
    edge_cont = None if winding is None else winding[edge_parts]
    edge_cap = in_cap[edges] if in_cap is not None else np.zeros(len(edges), dtype=bool)
    axes = (
        _geographic_horizontal_axes(transformation.target_crs)
        if budget.max_error is not None
        else None
    )
    pairs = np.column_stack((edges, edges + 1)).ravel()
    work_src = source.coordinates[pairs].copy()
    work_raw = result.coordinates[pairs].copy()
    work_dst = work_raw.copy()
    work_turn = (
        shift[pairs].copy()
        if shift is not None
        else np.zeros(len(pairs), dtype=np.intp)
    )
    if edge_cap.any():
        pair_cap = np.repeat(edge_cap, 2)
        work_dst[pair_cap, col] += full * work_turn[pair_cap]
    work_prov = np.column_stack([c[pairs] for c in prov.columns])
    owners = np.repeat(np.arange(len(edges), dtype=np.intp), 2)
    left = np.arange(0, 2 * len(edges), 2, dtype=np.intp)
    levels = depths

    def project_midpoints(
        at: NDArray[np.intp],
        rows: NDArray[np.intp],
        cont: NDArray[np.bool_] | None,
    ) -> tuple[FloatArray, FloatArray, FloatArray, FloatArray, NDArray[np.intp]]:
        mid_src = 0.5 * work_src[at] + 0.5 * work_src[at + 1]
        mid_prov = np.empty((len(at), spatial_width), dtype=np.float64)
        cursor = 0

        def locate_mid(row: int) -> str:
            return locate_origin(int(rows[row]))

        for block in vertex_batches(
            transformation,
            mid_src[:, :spatial_width],
            epoch,
            locate_mid,
            continuous=cont,
        ):
            stop = cursor + block.count
            for axis, column in enumerate(block.columns):
                mid_prov[cursor:stop, axis] = column
            cursor = stop
        mid_raw = np.empty_like(mid_src)
        mid_raw[:, :spatial_width] = mid_prov
        if result.has_m:
            mid_raw[:, -1] = mid_src[:, -1]
        avg_lon = 0.5 * work_dst[at, col] + 0.5 * work_dst[at + 1, col]
        mid_turn = np.rint((avg_lon - mid_raw[:, col]) / full).astype(np.intp)
        mid_dst = mid_raw.copy()
        mid_dst[:, col] = mid_raw[:, col] + mid_turn * full
        return mid_src, mid_dst, mid_raw, mid_prov, mid_turn

    cached_mid: (
        tuple[FloatArray, FloatArray, FloatArray, FloatArray, NDArray[np.intp]] | None
    ) = None
    while len(left):
        budget.check_depth(int(levels.max()))
        budget.reserve(len(left))
        if cached_mid is not None:
            mid_src, mid_dst, mid_raw, mid_prov, mid_turn = cached_mid
            cached_mid = None
        else:
            mid_src, mid_dst, mid_raw, mid_prov, mid_turn = project_midpoints(
                left, orig_rows, edge_cont
            )
        if any(
            np.all(mid_src[:, :2] == work_src[end, :2], axis=1).any()
            for end in (left, left + 1)
        ):
            raise GeometryError(
                "final geometry exceeds the requested target step limits"
            )
        work_src = np.insert(work_src, left + 1, mid_src, axis=0)
        work_dst = np.insert(work_dst, left + 1, mid_dst, axis=0)
        work_raw = np.insert(work_raw, left + 1, mid_raw, axis=0)
        work_prov = np.insert(work_prov, left + 1, mid_prov, axis=0)
        work_turn = np.insert(work_turn, left + 1, mid_turn)
        owners = np.insert(owners, left + 1, owners[left])
        left += np.arange(len(left))
        children = np.column_stack((left, left + 1)).ravel()
        child_levels = np.repeat(levels + 1, 2)
        child_rows = np.repeat(orig_rows, 2)
        child_cont = None if edge_cont is None else np.repeat(edge_cont, 2)
        child_cap = np.repeat(edge_cap, 2)
        delta = work_dst[children + 1, :2] - work_dst[children, :2]
        if child_cap.any():
            cap_same = child_cap & (work_turn[children] == work_turn[children + 1])
            if cap_same.any():
                delta = delta.copy()
                c_idx = children[cap_same]
                rt_a = work_dst[c_idx, col] - full * work_turn[c_idx]
                rt_b = work_dst[c_idx + 1, col] - full * work_turn[c_idx + 1]
                delta[cap_same, col] = rt_b - rt_a
        failed = budget.long_steps(delta, col)
        if budget.max_error is not None:
            child_src, child_dst, child_raw, child_prov, child_turn = project_midpoints(
                children, child_rows, child_cont
            )
            unw_delta = work_dst[children + 1, :2] - work_dst[children, :2]
            error = child_dst[:, :2] - work_dst[children, :2] - 0.5 * unw_delta
            failed |= budget.exceeds_error(error, child_dst, axes)
            if failed.any():
                cached_mid = (
                    child_src[failed],
                    child_dst[failed],
                    child_raw[failed],
                    child_prov[failed],
                    child_turn[failed],
                )
        left = children[failed]
        levels = child_levels[failed]
        orig_rows = child_rows[failed]
        edge_cap = child_cap[failed]
        if child_cont is not None:
            edge_cont = child_cont[failed]
    within = owners[1:] == owners[:-1]
    interior = within[1:] & within[:-1]
    ins_owners = owners[1:-1][interior]
    at = edges[ins_owners]
    ins_dst = work_dst[1:-1][interior]
    if in_cap is not None:
        ins_cap = in_cap[at]
        if ins_cap.any():
            ins_dst = ins_dst.copy()
            ins_dst[ins_cap] = work_raw[1:-1][interior][ins_cap]
    new_src = np.insert(source.coordinates, at + 1, work_src[1:-1][interior], axis=0)
    new_dst = np.insert(result.coordinates, at + 1, ins_dst, axis=0)
    new_cols = tuple(
        np.insert(column, at + 1, work_prov[1:-1][interior, axis])
        for axis, column in enumerate(prov.columns)
    )
    part_ids = np.searchsorted(source.offsets[0][1:], at, side="right")
    added = np.bincount(part_ids, minlength=len(source.offsets[0]) - 1)
    new_first = source.offsets[0].copy()
    new_first[1:] += np.cumsum(added)
    new_offsets = (new_first, *source.offsets[1:])
    if shift is not None:
        ins_shift = shift[at].copy()
        if in_cap is not None:
            ins_cap = in_cap[at]
            if ins_cap.any():
                ins_shift[ins_cap] = work_turn[1:-1][interior][ins_cap]
        shift = np.insert(shift, at + 1, ins_shift)
    source = replace(source, coordinates=new_src, offsets=new_offsets)
    result = replace(
        result,
        coordinates=new_dst,
        offsets=new_offsets,
        provenance=replace(prov, columns=new_cols),
    )
    return result, source, shift


def _unwrap_geographic_parts(
    batch: EsriBatch,
    rows: FloatArray,
    transformation: Transformation,
    epoch: float | None,
    info: tuple[int, float, float],
    check_rows: NDArray[np.bool_] | None,
    *,
    continuous: NDArray[np.bool_] | None = None,
) -> tuple[EsriBatch, list[int], NDArray[np.intp] | None]:
    """Resolve target crossings after inverse projection or near a displaced pole."""
    col, half, _ = info
    lon = batch.coordinates[:, col]
    if np.ptp(lon) <= half:
        return batch, [], None
    paths = batch.offsets[0]
    # Check only jumps within paths. A global layer may span the world
    # without a single crossing, so avoid expanding offsets to vertex IDs.
    jumps = np.abs(np.diff(lon)) > half
    jumps[paths[1:-1] - 1] = False
    if check_rows is not None:
        jumps &= check_rows[:-1]
    edges = crossing_edges(
        lon,
        np.flatnonzero(jumps),
        lambda at: middles(
            transformation,
            rows,
            at,
            epoch,
            longitude_column=col,
            continuous=continuous,
        ),
    )
    if not len(edges):
        return batch, [], None
    shift = edge_turns(lon, paths, edges)
    if batch.kind == "polyline":
        lon += shift * (2 * half)
        return batch, [], None
    rings, parts, _ = batch.offsets
    if len(rings) == len(parts) and not shift[rings[1:] - 1].any():
        lon += shift * (2 * half)
        return batch, [], None
    caps: list[int] = []
    for part in np.unique(np.searchsorted(rings[parts], edges, side="right") - 1):
        start, end = parts[part : part + 2]
        # A winding cap cannot be unwrapped by translating vertices alone.
        if shift[rings[start + 1 : end + 1] - 1].any():
            caps.append(int(part))
            continue
        for ring in range(start, end):
            a, b = rings[ring : ring + 2]
            path = lon[a:b]
            path += shift[a:b] * (2 * half)
            center = (path.min() + path.max()) / 2
            if ring == start:
                shell_center = center
            else:
                path += round((shell_center - center) / (2 * half)) * (2 * half)
    return batch, caps, shift if caps else None


def _compact_offsets(offsets: OffsetArray, kept: NDArray[np.intp]) -> OffsetArray:
    counts = offsets[kept + 1] - offsets[kept]
    out = np.empty(len(counts) + 1, dtype=np.int64)
    out[0] = 0
    np.cumsum(counts, out=out[1:])
    return out


def _slice_rows(
    starts: OffsetArray, ends: OffsetArray
) -> tuple[NDArray[np.int64], OffsetArray]:
    """Row indices gathering consecutive ``[start, end)`` spans, and their offsets."""
    lengths = ends - starts
    out_off = _offsets(lengths)
    rows = np.repeat(starts - out_off[:-1], lengths) + np.arange(
        int(out_off[-1]), dtype=np.int64
    )
    return rows, out_off


def _gather_slices(
    coords: FloatArray, starts: OffsetArray, ends: OffsetArray
) -> tuple[FloatArray, OffsetArray]:
    rows, out_off = _slice_rows(starts, ends)
    return np.ascontiguousarray(coords[rows]), out_off


def _gather_two_level(
    coords: FloatArray,
    inner_off: OffsetArray,
    outer_off: OffsetArray,
    outer_indices: NDArray[np.intp],
) -> tuple[FloatArray, OffsetArray, OffsetArray]:
    o_starts = outer_off[outer_indices]
    o_ends = outer_off[outer_indices + 1]
    o_counts = o_ends - o_starts
    new_outer = np.empty(len(o_counts) + 1, dtype=np.int64)
    new_outer[0] = 0
    np.cumsum(o_counts, out=new_outer[1:])
    total_inner = int(new_outer[-1])
    inner_indices = np.repeat(o_starts - new_outer[:-1], o_counts) + np.arange(
        total_inner, dtype=np.int64
    )
    new_coords, new_inner = _gather_slices(
        coords, inner_off[inner_indices], inner_off[inner_indices + 1]
    )
    return new_coords, new_inner, new_outer


def _gather_three_level(
    coords: FloatArray,
    ring_off: OffsetArray,
    part_off: OffsetArray,
    feat_off: OffsetArray,
    feat_indices: NDArray[np.intp],
) -> tuple[FloatArray, OffsetArray, OffsetArray, OffsetArray]:
    f_starts = feat_off[feat_indices]
    f_ends = feat_off[feat_indices + 1]
    f_counts = f_ends - f_starts
    new_feat = np.empty(len(f_counts) + 1, dtype=np.int64)
    new_feat[0] = 0
    np.cumsum(f_counts, out=new_feat[1:])
    total_parts = int(new_feat[-1])
    part_indices = np.repeat(f_starts - new_feat[:-1], f_counts) + np.arange(
        total_parts, dtype=np.int64
    )
    new_coords, new_ring, new_part = _gather_two_level(
        coords, ring_off, part_off, part_indices
    )
    return new_coords, new_ring, new_part, new_feat


# -- Low-level validation helpers ---------------------------------------------


def _coords_2d(items: list[Any], width: int) -> FloatArray:
    """Convert a list of Esri position arrays to a validated ``(N, width)`` array."""
    if not items:
        return np.empty((0, width), dtype=np.float64)
    try:
        raw = np.asarray(items)
    except ValueError:
        return _coords_2d_slow(items, width)
    if (
        raw.ndim == 2
        and raw.shape[1] == width
        and raw.dtype.kind in ("f", "i", "u")
        and _BOOL_TYPES.isdisjoint(map(type, chain.from_iterable(items)))
    ):
        arr = np.ascontiguousarray(raw, dtype=np.float64)
        if np.isfinite(arr).all():
            return arr
    return _coords_2d_slow(items, width)


def _coords_2d_slow(items: list[Any], width: int) -> FloatArray:
    """Element-by-element validator raising precise :class:`GeometryError`."""
    rows: list[list[float]] = []
    for item in items:
        values = _array(item)
        if len(values) != width:
            raise GeometryError(
                f"a position of this Esri JSON geometry has {width} values, as "
                f"its hasZ and hasM say, not {len(values)}"
            )
        rows.append([_number(v) for v in values])
    return np.array(rows, dtype=np.float64)


def _shown(value: object) -> str:
    """``value`` for an error message, cut short, and never failing itself."""
    try:
        text = repr(value)
    except ValueError:
        # More than sys.get_int_max_str_digits() digits, possibly nested in value.
        if isinstance(value, int):
            return "a number too long to show"
        return "a value that cannot be shown"
    return text if len(text) <= 40 else f"{text[:37]}..."


def _array(value: object) -> list[Any]:
    if not isinstance(value, list | tuple):
        raise GeometryError(f"expected a JSON array, not {_shown(value)}")
    return value if isinstance(value, list) else list(value)


def _number(value: object) -> float:
    if isinstance(value, bool | np.bool_) or not isinstance(value, int | float):
        raise GeometryError(f"{_shown(value)} is not a number")
    try:
        number = float(value)
    except OverflowError as error:
        raise GeometryError(
            f"{_shown(value)} cannot be held as a 64-bit float"
        ) from error
    if not math.isfinite(number):
        raise GeometryError(f"{number!r} is not a finite number")
    return number
