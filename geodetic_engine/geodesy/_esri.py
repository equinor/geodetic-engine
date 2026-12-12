"""Fast NumPy-native Esri JSON geometry reading, writing, and ragged batches.

Private to :mod:`geodetic_engine.geodesy`, backing
:func:`~geodetic_engine.geodesy.geometry.read_geometry`,
:func:`~geodetic_engine.geodesy.geometry.write_geometry`, and
:func:`~geodetic_engine.geodesy.geometry.read_esri_batch`.

Geometries are constructed directly from contiguous ``float64`` NumPy arrays
via Shapely's array/ragged-array C constructors (and ISO WKB for measured
``M``/``ZM`` geometries), avoiding all WKT text formatting and parsing. Polygon
holes are paired to their smallest enclosing exterior ring in O(N log N) using
GEOS's ``STRtree``, with geographic-degree longitude unwrapping, polar closure,
and ``±360°`` shift handling when the CRS is geographic in degrees.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import chain, pairwise
from typing import TYPE_CHECKING, Any, Final, Literal, cast

import numpy as np
import shapely
from numpy.typing import NDArray
from shapely.errors import GEOSException

from geodetic_engine._referencing.database import DatabaseIdentity, database_identity
from geodetic_engine.geodesy._antimeridian import (
    _difference,
    clip_polar_ring,
    polar_pole_latitude,
    unwrapped_ring_is_polar,
)
from geodetic_engine.geodesy._crs_tools import (
    axis_permutation,
    compound,
    integer_code,
    label,
    longitude,
    same_crs,
)
from geodetic_engine.geodesy._extent import check_columns_within_area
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
from geodetic_engine.geodesy.errors import GeometryError, UnresolvableCRSError
from geodetic_engine.geodesy.result import ArrayTransformationResult

if TYPE_CHECKING:
    from geodetic_engine.geodesy.transformation import Transformation

type FloatArray = NDArray[np.float64]
type OffsetArray = NDArray[np.int64]
type ObjectArray = NDArray[np.object_]
type EsriKind = Literal["point", "multipoint", "polyline", "polygon"]
type EsriRings = Literal["strict", "lenient"]

ESRI_RINGS: Final = ("strict", "lenient")
ESRI_KINDS: Final = ("point", "multipoint", "polyline", "polygon")

_WKB_POINT: Final = 1
_WKB_LINE_STRING: Final = 2
_WKB_POLYGON: Final = 3
_WKB_MULTI_POINT: Final = 4
_CHUNK: Final = 1 << 20
_WORLD_WINDOW: Final = shapely.box(-180.0, -90.0, 180.0, 90.0)
_BOOL_TYPES: Final = frozenset({bool, np.bool_})
_MAX_WRAP_SHIFTS: Final = 8


def is_geographic_degrees(crs: CoordinateReferenceSystem | None) -> bool:
    """Whether ``crs`` has geographic longitude/latitude axes measured in degrees."""
    if crs is None:
        return False
    bounds = longitude(crs)
    if bounds is None:
        return False
    half, pole = bounds
    return math.isclose(half, 180.0, rel_tol=0.0, abs_tol=1e-9) and math.isclose(
        pole, 90.0, rel_tol=0.0, abs_tol=1e-9
    )


def spatial_reference(value: object) -> CoordinateReferenceSystem | None:
    """The CRS an Esri ``spatialReference`` names, by WKT or by WKID."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise GeometryError(f"a spatialReference is a JSON object, not {value!r}")
    wkt = value.get("wkt")
    has_wkt = isinstance(wkt, str)
    wkid = None if has_wkt else value.get("latestWkid", value.get("wkid"))
    if not has_wkt and wkid is None:
        return None
    vertical = value.get("latestVcsWkid", value.get("vcsWkid"))
    if not has_wkt:
        _require_wkid_int(wkid)
    if vertical is not None:
        _require_wkid_int(vertical)
    return _cached_spatial_reference(
        wkt if has_wkt else None,
        cast("int | None", wkid),
        cast("int | None", vertical),
        database_identity(),
    )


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
        horizontal = CoordinateReferenceSystem.from_user_input(wkt)
    else:
        assert wkid is not None
        horizontal = _wkid(wkid)
    if vertical is None:
        return horizontal
    return compound(horizontal, _wkid(vertical))


def _wkid(wkid: int) -> CoordinateReferenceSystem:
    """The CRS of an Esri WKID, which counts EPSG codes and Esri's own."""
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
) -> tuple[shapely.Geometry, CoordinateReferenceSystem | None]:
    """Parse one Esri JSON geometry directly into a Shapely geometry."""
    stated = spatial_reference(data.get("spatialReference"))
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
    axis_info: tuple[int, float, float, float] | None,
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
            if not strict:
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
    orig_lengths = np.asarray(lengths, dtype=np.int64)
    orig_offsets = np.empty(len(lengths) + 1, dtype=np.int64)
    orig_offsets[0] = 0
    np.cumsum(orig_lengths, out=orig_offsets[1:])

    orig_coords, orig_offsets, kept_indices = _close_and_check_rings(
        orig_coords, orig_offsets, kept_indices, strict=strict
    )
    ring_count = len(orig_offsets) - 1
    if ring_count == 0:
        return _empty_geometry(_WKB_POLYGON, has_z=has_z, has_m=has_m)

    swap_lonlat = axis_info is not None and axis_info[0] == 1
    geographic = None if axis_info is None else (axis_info[1], axis_info[2])
    work_coords = _swap_xy_coords(orig_coords) if swap_lonlat else orig_coords
    xy = np.ascontiguousarray(work_coords[:, :2])

    # Fast path for a single non-jumping ring in lenient mode: one exterior ring.
    if (
        ring_count == 1
        and not strict
        and (
            geographic is None
            or not _ring_jump_flags(xy, orig_offsets, half=geographic[0]).any()
        )
    ):
        poly_offsets = np.array([0, 1], dtype=np.int64)
        if not has_m:
            return cast(
                "shapely.Geometry",
                shapely.from_ragged_array(
                    shapely.GeometryType.POLYGON,
                    orig_coords,
                    (orig_offsets, poly_offsets),
                )[0],
            )
        return cast(
            "shapely.Geometry",
            shapely.from_wkb(
                polygon_wkb(orig_coords, orig_offsets, has_z=has_z, has_m=True)
            ),
        )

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

    has_geo_norm = bool(
        paired.ring_xy
        or paired.polar_flags.any()
        or any(sh != 0.0 for sh in paired.hole_shift.values())
    )
    if not has_geo_norm:
        out_src = _swap_xy_coords(orig_coords) if swap_output_xy else orig_coords
        coords, ring_offsets, poly_offsets = _pack_groups(out_src, orig_offsets, groups)
        poly_count = len(poly_offsets) - 1
        if poly_count == 1:
            if not has_m:
                return cast(
                    "shapely.Geometry",
                    shapely.from_ragged_array(
                        shapely.GeometryType.POLYGON,
                        coords,
                        (ring_offsets, poly_offsets),
                    )[0],
                )
            return cast(
                "shapely.Geometry",
                shapely.from_wkb(
                    polygon_wkb(coords, ring_offsets, has_z=has_z, has_m=True)
                ),
            )
        if not has_m:
            mp_offsets = np.array([0, poly_count], dtype=np.int64)
            return cast(
                "shapely.Geometry",
                shapely.from_ragged_array(
                    shapely.GeometryType.MULTIPOLYGON,
                    coords,
                    (ring_offsets, poly_offsets, mp_offsets),
                )[0],
            )
        return cast(
            "shapely.Geometry",
            shapely.from_wkb(
                multipolygon_wkb(
                    coords, ring_offsets, poly_offsets, has_z=has_z, has_m=True
                )
            ),
        )

    assert geographic is not None
    half, pole = geographic
    parts: list[shapely.Polygon] = []
    for outer_idx, holes in groups:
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
            part_rings: list[FloatArray] = []
            part_lengths: list[int] = []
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
                part_rings.append(arr)
                part_lengths.append(len(arr))
            p_coords = np.vstack(part_rings)
            p_r_off = np.empty(len(part_lengths) + 1, dtype=np.int64)
            p_r_off[0] = 0
            np.cumsum(np.asarray(part_lengths, dtype=np.int64), out=p_r_off[1:])
            if not has_m:
                poly = cast(
                    "shapely.Polygon",
                    shapely.from_ragged_array(
                        shapely.GeometryType.POLYGON,
                        p_coords,
                        (p_r_off, np.array([0, len(part_lengths)], dtype=np.int64)),
                    )[0],
                )
            else:
                poly = cast(
                    "shapely.Polygon",
                    shapely.from_wkb(
                        polygon_wkb(p_coords, p_r_off, has_z=has_z, has_m=True)
                    ),
                )
            if not poly.is_empty:
                parts.append(poly)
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
        for piece in shapely.get_parts(diff):
            if isinstance(piece, shapely.Polygon) and not piece.is_empty:
                if swap_output_xy:
                    piece = cast("shapely.Polygon", _swap_xy_geom(piece))
                parts.append(piece)

    if not parts:
        return _empty_geometry(_WKB_POLYGON, has_z=has_z, has_m=has_m)
    if len(parts) == 1:
        return parts[0]
    return shapely.MultiPolygon(parts)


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


def _close_and_check_rings(
    coords: FloatArray,
    offsets: OffsetArray,
    indices: list[int],
    *,
    strict: bool,
) -> tuple[FloatArray, OffsetArray, list[int]]:
    """Ensure every ring closes (first == last) and has at least 4 vertices."""
    ring_count = len(offsets) - 1
    starts = offsets[:-1]
    ends = offsets[1:]
    lengths = ends - starts
    unclosed = np.any(coords[starts, :2] != coords[ends - 1, :2], axis=1)
    final_lengths = lengths + unclosed.astype(np.int64)
    too_short = final_lengths < 4

    if not unclosed.any() and not too_short.any():
        return coords, offsets, indices

    if too_short.any() and strict:
        bad = int(np.flatnonzero(too_short)[0])
        raise GeometryError(
            f"ring {indices[bad]} is not a ring: a closed ring needs at least "
            "4 positions"
        )

    valid_mask = ~too_short
    if not valid_mask.any():
        return (
            np.empty((0, coords.shape[1]), dtype=np.float64),
            np.zeros(1, dtype=np.int64),
            [],
        )

    out_lengths = final_lengths[valid_mask]
    out_offsets = np.empty(len(out_lengths) + 1, dtype=np.int64)
    out_offsets[0] = 0
    np.cumsum(out_lengths, out=out_offsets[1:])
    out_coords = np.empty((int(out_offsets[-1]), coords.shape[1]), dtype=np.float64)
    out_indices: list[int] = []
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
        out_indices.append(indices[idx])
    return out_coords, out_offsets, out_indices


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
    dx = xy[:, 0] - ox
    dy = xy[:, 1] - oy
    cross = dx[:-1] * dy[1:] - dx[1:] * dy[:-1]
    if ring_count > 1:
        cross[offsets[1:-1] - 1] = 0.0
    return cast("FloatArray", np.add.reduceat(cross, starts))


def _prepare_geographic_rings(
    xy: FloatArray,
    offsets: OffsetArray,
    *,
    half: float = 180.0,
) -> tuple[FloatArray, OffsetArray, NDArray[np.bool_]]:
    """Unwrap geographic rings jumping past ``±half`` and flag pole-winding rings."""
    ring_count = len(offsets) - 1
    polar_flags = np.zeros(ring_count, dtype=np.bool_)
    if len(xy) < 2:
        return xy, offsets, polar_flags

    diffs = np.abs(np.diff(xy[:, 0]))
    if ring_count > 1:
        diffs[offsets[1:-1] - 1] = 0.0
    if not np.any(diffs > half):
        # Fast path: no ring in this geometry jumps past half a turn.
        return xy, offsets, polar_flags

    # Only unwrap rings that actually have a > half longitude jump.
    starts = offsets[:-1]
    ends = offsets[1:]
    ring_has_jump = np.maximum.reduceat(diffs, starts) > half
    parts: list[FloatArray] = []
    out_lengths = np.empty(ring_count, dtype=np.int64)
    for idx in range(ring_count):
        s, e = int(starts[idx]), int(ends[idx])
        ring = xy[s:e]
        if ring_has_jump[idx]:
            worked, is_polar = _unwrap_ring(ring, half=half)
            polar_flags[idx] = is_polar
        else:
            worked = ring
        parts.append(worked)
        out_lengths[idx] = len(worked)
    work_offsets = np.empty(ring_count + 1, dtype=np.int64)
    work_offsets[0] = 0
    np.cumsum(out_lengths, out=work_offsets[1:])
    return np.vstack(parts), work_offsets, polar_flags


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


def _polar_ring_is_ccw(unwrapped: FloatArray, *, pole: float = 90.0) -> bool:
    """Sampling- and rotation-invariant winding sign of an unwrapped polar ring."""
    winding = float(unwrapped[-1, 0] - unwrapped[0, 0])
    pole_lat = polar_pole_latitude(unwrapped, pole)
    return (winding > 0.0) == (pole_lat > 0.0)


def _paired_needs_overlay(paired: _PairedFeature) -> bool:
    """Whether any part of ``paired`` needs polar closure or world clipping."""
    return any(
        bool(paired.polar_flags[outer_idx])
        or any(
            bool(paired.polar_flags[h]) or math.isnan(paired.hole_shift.get(h, 0.0))
            for h in holes
        )
        for outer_idx, holes in paired.groups
    )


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
    """Whether each ring in ``(xy, offsets)`` has a longitude jump ``> half``."""
    ring_count = len(offsets) - 1
    if ring_count == 0 or len(xy) < 2:
        return np.zeros(ring_count, dtype=np.bool_)
    diffs = np.abs(np.diff(xy[:, 0]))
    if ring_count > 1:
        diffs[offsets[1:-1] - 1] = 0.0
    return np.maximum.reduceat(diffs, offsets[:-1]) > half


def _find_enclosed_by_tree(
    cand_ids: list[int],
    cand_polys: ObjectArray,
    cand_areas: FloatArray,
    outer_ids: NDArray[np.intp],
    outer_polys: ObjectArray,
    outer_areas: FloatArray,
    *,
    outer_world_span: NDArray[np.bool_] | None = None,
    allow_shifts: bool = False,
    half: float = 180.0,
    pole: float = 90.0,
) -> set[int]:
    """Return candidate ring IDs enclosed by a strictly larger outer in O(N log N)."""
    if not cand_ids or len(outer_ids) == 0:
        return set()
    full = 2.0 * half
    enclosed: set[int] = set()
    tree = shapely.STRtree(outer_polys)

    def _query(
        queries: ObjectArray,
        query_pos: list[int],
        target_tree: shapely.STRtree,
        target_ids: NDArray[np.intp],
        target_polys: ObjectArray,
        target_areas: FloatArray,
    ) -> None:
        if len(queries) == 0:
            return
        q_idx, o_idx = target_tree.query(queries)
        for q_i, o_i in zip(q_idx.tolist(), o_idx.tolist(), strict=True):
            pos = query_pos[q_i]
            cid = cand_ids[pos]
            if cid in enclosed:
                continue
            oid = int(target_ids[o_i])
            if oid == cid or float(target_areas[o_i]) <= float(cand_areas[pos]):
                continue
            if _safe_covers(target_polys[o_i], queries[q_i]):
                enclosed.add(cid)

    all_pos = list(range(len(cand_ids)))
    _query(cand_polys, all_pos, tree, outer_ids, outer_polys, outer_areas)

    if allow_shifts:
        for shift in (full, -full):
            rem = [pos for pos in all_pos if cand_ids[pos] not in enclosed]
            if not rem:
                break
            shifted = _shift_x(cand_polys[rem], shift)
            _query(shifted, rem, tree, outer_ids, outer_polys, outer_areas)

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
                    ws_tree = shapely.STRtree(ws_polys)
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
    if geographic is None:
        groups, first_bad, _, hole_shifts = _try_pair_rings(
            xy,
            offsets,
            orig_indices,
            geographic=None,
            polar_flags=zeros,
            strict=strict,
            area_sign=area_sign,
        )
        if strict and first_bad is not None:
            raise GeometryError(
                f"ring {first_bad} runs counterclockwise, which makes it a hole, "
                "but it is inside no clockwise ring"
            )
        return _PairedFeature(groups, {}, hole_shifts, zeros, None)

    half, pole = geographic
    full = 2.0 * half
    eps = 1e-9 * (full / 360.0)
    jump_flags = _ring_jump_flags(xy, offsets, half=half)
    if not jump_flags.any():
        groups, first_bad, _, hole_shifts = _try_pair_rings(
            xy,
            offsets,
            orig_indices,
            geographic=geographic,
            polar_flags=zeros,
            strict=strict,
            area_sign=area_sign,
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

    geo_xy, geo_offsets, polar_flags = _prepare_geographic_rings(xy, offsets, half=half)
    planar_areas2 = _signed_areas2(xy, offsets) * area_sign

    work_polys: ObjectArray = np.empty(ring_count, dtype=object)
    work_areas2 = np.empty(ring_count, dtype=np.float64)
    planar_polys: dict[int, shapely.Geometry] = {}
    geo_polys: dict[int, shapely.Geometry] = {}
    geo_areas2: dict[int, float] = {}
    ring_geo_xy: dict[int, FloatArray] = {}

    for idx in range(ring_count):
        ps, pe = int(offsets[idx]), int(offsets[idx + 1])
        p_ring = xy[ps:pe]
        if polar_flags[idx]:
            gs, ge = int(geo_offsets[idx]), int(geo_offsets[idx + 1])
            g_ring = geo_xy[gs:ge]
            clip_input = g_ring
            if full_coords is not None and full_coords.shape[1] >= 3:
                clip_input = np.column_stack((g_ring, full_coords[ps:pe, 2]))
            clipped = clip_polar_ring(clip_input, -half, half, pole, full=full)
            work_polys[idx] = clipped
            sign = (2.0 if _polar_ring_is_ccw(g_ring, pole=pole) else -2.0) * area_sign
            work_areas2[idx] = sign * float(shapely.area(clipped))
        elif not jump_flags[idx]:
            p_src = (
                full_coords[ps:pe, :3]
                if full_coords is not None and full_coords.shape[1] >= 3
                else p_ring
            )
            work_polys[idx] = shapely.Polygon(p_src)
            work_areas2[idx] = float(planar_areas2[idx])
        else:
            p_src = (
                full_coords[ps:pe, :3]
                if full_coords is not None and full_coords.shape[1] >= 3
                else p_ring
            )
            p_poly = shapely.Polygon(p_src)
            planar_polys[idx] = p_poly
            gs, ge = int(geo_offsets[idx]), int(geo_offsets[idx + 1])
            g_ring = geo_xy[gs:ge]
            g_src = (
                np.column_stack((g_ring, full_coords[ps:pe, 2]))
                if full_coords is not None and full_coords.shape[1] >= 3
                else g_ring
            )
            geo_polys[idx] = shapely.Polygon(g_src)
            geo_areas2[idx] = (
                float(
                    _signed_areas2(g_ring, np.array([0, len(g_ring)], dtype=np.int64))[
                        0
                    ]
                )
                * area_sign
            )
            # Start provisionally with planar geometry.
            work_polys[idx] = p_poly
            work_areas2[idx] = float(planar_areas2[idx])

    jumping_nonpolar = [
        idx for idx in range(ring_count) if jump_flags[idx] and not polar_flags[idx]
    ]

    # Step 1: Unwrap planar-CCW jumping rings unless enclosed by a planar-CW outer.
    step1_cands = [
        idx
        for idx in jumping_nonpolar
        if planar_areas2[idx] > 0.0 and geo_areas2[idx] < 0.0
    ]
    if step1_cands:
        p_outer_ids = np.flatnonzero((~polar_flags) & (work_areas2 < 0.0))
        enclosed_s1 = _find_enclosed_by_tree(
            step1_cands,
            np.array([planar_polys[idx] for idx in step1_cands], dtype=object),
            np.array(
                [abs(float(planar_areas2[idx])) for idx in step1_cands],
                dtype=np.float64,
            ),
            p_outer_ids,
            work_polys[p_outer_ids],
            np.abs(work_areas2[p_outer_ids]),
            allow_shifts=False,
            half=half,
            pole=pole,
        )
        for idx in step1_cands:
            if idx not in enclosed_s1:
                work_polys[idx] = geo_polys[idx]
                work_areas2[idx] = geo_areas2[idx]
                gs, ge = int(geo_offsets[idx]), int(geo_offsets[idx + 1])
                ring_geo_xy[idx] = geo_xy[gs:ge]

    # Step 2: Unwrap planar-CW jumping rings whose geo-CCW form is enclosed by
    # another exterior (e.g. a dateline hole inside a dateline/polar/world
    # outer), excluding planar islands that sit inside an already-classified
    # planar-CCW hole (such as world shell + planar hole + wide CW island).
    step2_cands = [
        idx
        for idx in jumping_nonpolar
        if planar_areas2[idx] < 0.0 and geo_areas2[idx] > 0.0
    ]
    if step2_cands:
        p_hole_ids = np.flatnonzero((~polar_flags) & (work_areas2 > 0.0))
        if len(p_hole_ids):
            planar_islands = _find_enclosed_by_tree(
                step2_cands,
                np.array([planar_polys[idx] for idx in step2_cands], dtype=object),
                np.array(
                    [abs(float(planar_areas2[idx])) for idx in step2_cands],
                    dtype=np.float64,
                ),
                p_hole_ids,
                work_polys[p_hole_ids],
                work_areas2[p_hole_ids],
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
                np.array([geo_polys[idx] for idx in step2_cands], dtype=object),
                np.array([geo_areas2[idx] for idx in step2_cands], dtype=np.float64),
                all_outer_ids,
                outer_polys_s2,
                np.abs(work_areas2[all_outer_ids]),
                outer_world_span=outer_ws,
                allow_shifts=True,
                half=half,
                pole=pole,
            )
            for idx in enclosed_s2:
                work_polys[idx] = geo_polys[idx]
                work_areas2[idx] = geo_areas2[idx]
                gs, ge = int(geo_offsets[idx]), int(geo_offsets[idx + 1])
                ring_geo_xy[idx] = geo_xy[gs:ge]

    groups, first_bad, _, hole_shifts = _try_pair_rings(
        xy,
        offsets,
        orig_indices,
        geographic=geographic,
        polar_flags=polar_flags,
        strict=strict,
        prebuilt=(work_polys, work_areas2),
        area_sign=area_sign,
    )
    if strict and first_bad is not None:
        raise GeometryError(
            f"ring {first_bad} runs counterclockwise, which makes it a hole, "
            "but it is inside no clockwise ring"
        )
    return _PairedFeature(groups, ring_geo_xy, hole_shifts, polar_flags, work_polys)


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
) -> tuple[list[tuple[int, list[int]]], int | None, int, dict[int, float]]:
    """Pair holes with outers, returning groups, error info, and matched hole shifts."""
    ring_count = len(work_offsets) - 1
    prebuilt_polys: ObjectArray | None = None

    if prebuilt is not None:
        prebuilt_polys, areas2 = prebuilt
    elif not bool(polar_flags.any()):
        areas2 = _signed_areas2(work_xy, work_offsets) * area_sign
    else:
        assert geographic is not None
        half, pole = geographic
        full = 2.0 * half
        prebuilt_polys = np.empty(ring_count, dtype=object)
        areas2 = np.empty(ring_count, dtype=np.float64)
        for idx in range(ring_count):
            s, e = int(work_offsets[idx]), int(work_offsets[idx + 1])
            ring_xy = work_xy[s:e]
            if polar_flags[idx]:
                clipped = clip_polar_ring(ring_xy, -half, half, pole, full=full)
                prebuilt_polys[idx] = clipped
                sign = (
                    2.0 if _polar_ring_is_ccw(ring_xy, pole=pole) else -2.0
                ) * area_sign
                areas2[idx] = sign * float(shapely.area(clipped))
            else:
                prebuilt_polys[idx] = shapely.Polygon(ring_xy)
                areas2[idx] = (
                    float(
                        _signed_areas2(
                            ring_xy, np.array([0, len(ring_xy)], dtype=np.int64)
                        )[0]
                    )
                    * area_sign
                )

    if strict:
        is_outer = areas2 <= 0.0
    else:
        is_outer = areas2 < 0.0
        if not is_outer.any():
            return (
                [(idx, []) for idx in range(ring_count)],
                orig_indices[0] if ring_count else None,
                ring_count,
                {},
            )

    outer_idx = np.flatnonzero(is_outer)
    hole_idx = np.flatnonzero(~is_outer)

    if len(hole_idx) == 0:
        return [(int(o), []) for o in outer_idx], None, 0, {}
    if len(outer_idx) == 0:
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

    tree = shapely.STRtree(outer_polys) if len(outer_polys) > 1 else None

    def _record_hits(
        query_geoms: ObjectArray,
        hole_locals: NDArray[np.intp],
        *,
        predicate: Literal["covered_by", "within"],
        shift_value: float = 0.0,
        strict_area: bool = False,
    ) -> None:
        if len(query_geoms) == 0:
            return
        if tree is not None:
            try:
                q_idx, o_idx = tree.query(query_geoms, predicate=predicate)
            except GEOSException:
                q_idx, o_idx = _safe_tree_query(
                    tree, outer_polys, query_geoms, predicate=predicate
                )
        else:
            q_idx, o_idx = _single_outer_query(
                outer_polys[0], query_geoms, predicate=predicate
            )
        for q_pos, o_local in zip(q_idx.tolist(), o_idx.tolist(), strict=True):
            h_local = int(hole_locals[q_pos])
            o_a = float(outer_area[o_local])
            h_a = float(hole_area[h_local])
            if strict_area:
                if o_a <= h_a:
                    continue
            elif o_a < h_a:
                continue
            if o_a < best_area[h_local]:
                best_area[h_local] = o_a
                best_outer[h_local] = o_local
                best_shift[h_local] = shift_value

    all_hole_locals = np.arange(n_holes, dtype=np.intp)
    _record_hits(hole_polys, all_hole_locals, predicate="covered_by", shift_value=0.0)

    # Geographic ±full shifts for non-polar holes when an outer or hole
    # overhangs [-half, half], plus polar/world-band overhang wrapping.
    hole_polar = polar_flags[hole_idx]
    shift_locals = np.empty(0, dtype=np.intp)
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
        if len(shift_locals):
            sub_holes = hole_polys[shift_locals]
            for shift in (full, -full):
                shifted = _shift_x(sub_holes, shift)
                _record_hits(
                    shifted,
                    shift_locals,
                    predicate="covered_by",
                    shift_value=shift,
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
                ws_polys = outer_polys[world_span_outers]
                ws_tree = shapely.STRtree(ws_polys)
                wrapped_arr = np.array(wrapped_polys, dtype=object)
                q_idx, o_idx = ws_tree.query(wrapped_arr)
                for q_i, o_i in zip(q_idx.tolist(), o_idx.tolist(), strict=True):
                    h_local = wrapped_locals[q_i]
                    o_local = int(world_span_outers[o_i])
                    o_a = float(outer_area[o_local])
                    if o_a <= float(hole_area[h_local]) or o_a >= best_area[h_local]:
                        continue
                    if _safe_covers(ws_polys[o_i], wrapped_arr[q_i]):
                        best_area[h_local] = o_a
                        best_outer[h_local] = o_local
                        best_shift[h_local] = math.nan

    # Lenient-mode fallback for slightly protruding real-world rings: test a
    # strictly interior point with strict area check. Strict mode requires
    # complete hole coverage (already tested via _record_hits / _safe_covers).
    if not strict:
        unmatched = np.flatnonzero(best_outer < 0)
        if len(unmatched):
            pts = _interior_points(
                hole_polys[unmatched], work_xy, work_offsets, hole_idx[unmatched]
            )
            _record_hits(
                pts, unmatched, predicate="within", shift_value=0.0, strict_area=True
            )
            if len(shift_locals) and geographic is not None:
                full = 2.0 * geographic[0]
                still = np.flatnonzero(best_outer < 0)
                still_shift = np.intersect1d(still, shift_locals)
                if len(still_shift):
                    s_pts = _interior_points(
                        hole_polys[still_shift],
                        work_xy,
                        work_offsets,
                        hole_idx[still_shift],
                    )
                    for shift in (full, -full):
                        _record_hits(
                            _shift_x(s_pts, shift),
                            still_shift,
                            predicate="within",
                            shift_value=shift,
                            strict_area=True,
                        )

    holes_by_outer: dict[int, list[int]] = {int(o): [] for o in outer_idx}
    hole_shifts: dict[int, float] = {}
    promoted: list[int] = []
    first_bad: int | None = None
    for h_local, h_ring in enumerate(hole_idx.tolist()):
        holder_local = int(best_outer[h_local])
        if holder_local >= 0:
            holes_by_outer[int(outer_idx[holder_local])].append(h_ring)
            hole_shifts[h_ring] = float(best_shift[h_local])
        else:
            if first_bad is None:
                first_bad = orig_indices[h_ring]
            promoted.append(h_ring)

    groups = list(holes_by_outer.items())
    for extra in promoted:
        groups.append((extra, []))
    return groups, first_bad, len(promoted), hole_shifts


def _single_outer_query(
    outer: shapely.Geometry,
    queries: ObjectArray,
    *,
    predicate: Literal["covered_by", "within"],
) -> tuple[NDArray[np.intp], NDArray[np.intp]]:
    test = shapely.covers if predicate == "covered_by" else shapely.contains
    try:
        mask = test(outer, queries)
    except GEOSException:
        mask = np.array(
            [_safe_predicate(test, outer, q) for q in queries], dtype=np.bool_
        )
    hits = np.flatnonzero(mask)
    return hits, np.zeros(len(hits), dtype=np.intp)


def _safe_tree_query(
    tree: shapely.STRtree,
    outers: ObjectArray,
    queries: ObjectArray,
    *,
    predicate: Literal["covered_by", "within"],
) -> tuple[NDArray[np.intp], NDArray[np.intp]]:
    """Fallback when GEOS raises on an invalid ring during prepared query."""
    test = shapely.covers if predicate == "covered_by" else shapely.contains
    q_cand, o_cand = tree.query(queries)
    keep_q: list[int] = []
    keep_o: list[int] = []
    for qi, oi in zip(q_cand.tolist(), o_cand.tolist(), strict=True):
        if _safe_predicate(test, outers[oi], queries[qi]):
            keep_q.append(qi)
            keep_o.append(oi)
    return np.array(keep_q, dtype=np.intp), np.array(keep_o, dtype=np.intp)


def _safe_predicate(
    func: Any, outer: shapely.Geometry, inner: shapely.Geometry
) -> bool:
    try:
        return bool(func(outer, inner))
    except GEOSException:
        try:
            return bool(func(shapely.make_valid(outer), shapely.make_valid(inner)))
        except GEOSException:
            return False


def _safe_covers(outer: shapely.Geometry, inner: shapely.Geometry) -> bool:
    return _safe_predicate(shapely.covers, outer, inner)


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


def _wrap_polygon_to_world(
    polygon: shapely.Geometry,
    *,
    half: float = 180.0,
    pole: float = 90.0,
) -> shapely.Geometry | None:
    """Clip ``polygon`` across every ``2*half`` shift overlapping ``[-half, half]``."""
    full = 2.0 * half
    min_x, _, max_x, _ = shapely.bounds(polygon)
    if not (math.isfinite(float(min_x)) and math.isfinite(float(max_x))):
        return None
    if float(max_x) - float(min_x) > _MAX_WRAP_SHIFTS * full:
        return None
    k_lo = math.floor((-half - float(max_x)) / full)
    k_hi = math.ceil((half - float(min_x)) / full)
    if k_hi - k_lo > _MAX_WRAP_SHIFTS:
        return None
    window = (
        _WORLD_WINDOW
        if half == 180.0 and pole == 90.0
        else shapely.box(-half, -pole, half, pole)
    )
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
        except GEOSException:
            clipped = shapely.intersection(shapely.make_valid(candidate), window)
        if not clipped.is_empty:
            pieces.append(clipped)
    if not pieces:
        return None
    if len(pieces) == 1:
        return pieces[0]
    return cast("shapely.Geometry", shapely.union_all(np.array(pieces, dtype=object)))


def _interior_points(
    polys: ObjectArray,
    work_xy: FloatArray,
    work_offsets: OffsetArray,
    ring_indices: NDArray[np.intp],
) -> ObjectArray:
    """A point strictly inside each polygon, falling back to its first vertex."""
    try:
        pts = shapely.point_on_surface(polys)
    except GEOSException:
        pts = np.empty(len(polys), dtype=object)
        for idx, poly in enumerate(polys):
            try:
                pts[idx] = shapely.point_on_surface(poly)
            except GEOSException:
                first = work_xy[int(work_offsets[int(ring_indices[idx])])]
                pts[idx] = shapely.Point(float(first[0]), float(first[1]))
    empty = shapely.is_empty(pts)
    if empty.any():
        for idx in np.flatnonzero(empty).tolist():
            first = work_xy[int(work_offsets[int(ring_indices[idx])])]
            pts[idx] = shapely.Point(float(first[0]), float(first[1]))
    return pts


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
    geographic_degrees: bool = False,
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
            axis_info = (
                _geographic_axis_info(crs)
                if crs is not None
                else ((0, 180.0, 90.0, 1.0) if geographic_degrees else None)
            )
            out["rings"] = _polygon_rings_out(
                geometry,
                has_z,
                has_m,
                axis_info=axis_info,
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
            geo_areas2.append(
                (1.0 if _polar_ring_is_ccw(w_ring, pole=pole) else -1.0) * sign
            )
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
    axis_info: tuple[int, float, float, float] | None = None,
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
) -> tuple[int, float, float, float] | None:
    """``(lon_col, half_turn, pole_lat, handedness)`` in ``crs`` value order.

    ``handedness`` is ``+1.0`` for right-handed ``(east, north)`` /
    ``(west, south)`` axis pairs and ``-1.0`` for reflected pairs such as
    ``(west, north)`` or ``(east, south)``.
    """
    if crs is None:
        return None
    geog = (
        CoordinateReferenceSystem(crs.crs.sub_crs_list[0], crs.crs.sub_crs_list[0].name)
        if crs.crs.is_compound
        else crs
    )
    if not geog.is_geographic or geog.dimension < 2:
        return None
    v0, v1 = geog.value_axis_order[:2]
    ax0, ax1 = geog.axes[v0], geog.axes[v1]
    d0, d1 = ax0.direction.lower(), ax1.direction.lower()
    if d0 in ("east", "west") and d1 in ("north", "south"):
        handed = (-1.0 if d0 == "west" else 1.0) * (-1.0 if d1 == "south" else 1.0)
        return (
            0,
            math.pi / ax0.unit_conversion_factor,
            (math.pi / 2.0) / ax1.unit_conversion_factor,
            handed,
        )
    if d0 in ("north", "south") and d1 in ("east", "west"):
        handed = (-1.0 if d1 == "west" else 1.0) * (-1.0 if d0 == "south" else 1.0)
        return (
            1,
            math.pi / ax1.unit_conversion_factor,
            (math.pi / 2.0) / ax0.unit_conversion_factor,
            handed,
        )
    return None


def _wrap_lon_half(value: float, half: float) -> float:
    period = 2.0 * half
    wrapped = (value + half) % period - half
    if wrapped >= half:
        return -half
    return wrapped


def _merge_intervals(
    intervals: list[tuple[float, float]], eps: float
) -> list[tuple[float, float]]:
    if len(intervals) <= 1:
        return intervals
    intervals.sort()
    merged: list[tuple[float, float]] = [intervals[0]]
    for lo, hi in intervals[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + eps:
            if hi > prev_hi:
                merged[-1] = (prev_lo, hi)
        else:
            merged.append((lo, hi))
    return merged


def _add_circular_span(
    intervals: list[tuple[float, float]],
    lo: float,
    hi: float,
    period: float,
    eps: float,
) -> bool:
    """Append ``[lo, hi]`` mod ``period`` to ``intervals``; return True if full turn."""
    if hi - lo >= period - eps:
        return True
    a = lo % period
    if a >= period:
        a = 0.0
    b = hi % period
    if b >= period:
        b = 0.0
    if a <= b:
        intervals.append((a, b))
    else:
        intervals.append((a, period))
        intervals.append((0.0, b))
    return False


def _circular_bounds_from_intervals(
    intervals: list[tuple[float, float]],
    full_circle: bool,
    half: float,
    min_y: float,
    max_y: float,
) -> tuple[float, float, float, float]:
    period = 2.0 * half
    eps = 1e-9 * (period / 360.0)
    if full_circle or not intervals:
        return (-half, min_y, half, max_y)
    merged = _merge_intervals(intervals, eps)
    if len(merged) == 1 and merged[0][1] - merged[0][0] >= period - eps:
        return (-half, min_y, half, max_y)
    m = len(merged)
    if m >= 2 and merged[0][0] <= eps and merged[-1][1] >= period - eps:
        best_gap = -1.0
        best_i = 0
        for i in range(m - 1):
            gap = merged[i + 1][0] - merged[i][1]
            if gap > best_gap:
                best_gap = gap
                best_i = i
        start = merged[best_i + 1][0]
        end = merged[best_i][1]
    else:
        best_gap = period + merged[0][0] - merged[-1][1]
        best_i = m - 1
        for i in range(m - 1):
            gap = merged[i + 1][0] - merged[i][1]
            if gap > best_gap:
                best_gap = gap
                best_i = i
        start = merged[(best_i + 1) % m][0]
        end = merged[best_i][1]
    if best_gap <= eps:
        return (-half, min_y, half, max_y)
    lon_min = _wrap_lon_half(start, half)
    lon_max = _wrap_lon_half(end, half)
    if abs(lon_max + half) <= eps and end > eps and abs(lon_min - lon_max) > eps:
        lon_max = half
    return (lon_min, min_y, lon_max, max_y)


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
    """

    kind: EsriKind
    coordinates: NDArray[np.float64]
    offsets: tuple[NDArray[np.int64], ...]
    has_z: bool = False
    has_m: bool = False
    crs: CoordinateReferenceSystem | None = None
    provenance: ArrayTransformationResult | None = None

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

    @property
    def bounds(self) -> tuple[float, float, float, float] | None:
        """CRS-aware ``(xmin, ymin, xmax, ymax)`` extent, or ``None`` if empty.

        For projected or unspecified CRSs, returns the planar minimum and
        maximum across all vertices. For geographic CRSs, returns the tightest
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
        axis_info = _geographic_axis_info(self.crs)
        if axis_info is None or not (
            math.isfinite(min_0)
            and math.isfinite(min_1)
            and math.isfinite(max_0)
            and math.isfinite(max_1)
        ):
            return (min_0, min_1, max_0, max_1)
        lon_col, half, pole, handedness = axis_info
        lons = c0 if lon_col == 0 else c1
        lats = c1 if lon_col == 0 else c0
        min_lon = min_0 if lon_col == 0 else min_1
        max_lon = max_0 if lon_col == 0 else max_1
        min_lat = min_1 if lon_col == 0 else min_0
        max_lat = max_1 if lon_col == 0 else max_0
        # Fast path: all vertices inside [-half, half] within a span < half
        # cannot jump > half, cannot wind around a pole, and have their unique
        # largest circular gap outside [min_lon, max_lon].
        if min_lon >= -half and max_lon <= half and (max_lon - min_lon) < half:
            return (min_0, min_1, max_0, max_1)
        lon_lo, lat_lo, lon_hi, lat_hi = self._geographic_bounds(
            lons,
            lats,
            min_lat,
            max_lat,
            half=half,
            pole=pole,
            lon_col=lon_col,
            handedness=handedness,
        )
        if lon_col == 0:
            return (lon_lo, lat_lo, lon_hi, lat_hi)
        return (lat_lo, lon_lo, lat_hi, lon_hi)

    def _geographic_bounds(
        self,
        xs: FloatArray,
        ys: FloatArray,
        min_y: float,
        max_y: float,
        *,
        half: float,
        pole: float,
        lon_col: int = 0,
        handedness: float = 1.0,
    ) -> tuple[float, float, float, float]:
        period = 2.0 * half
        eps = 1e-9 * (period / 360.0)
        if self.kind in ("point", "multipoint"):
            x_mod = np.mod(xs, period)
            x_mod = np.where(x_mod >= period, 0.0, x_mod)
            x_mod.sort()
            if len(x_mod) == 1:
                lon = _wrap_lon_half(float(x_mod[0]), half)
                return (lon, min_y, lon, max_y)
            gaps = np.diff(x_mod)
            wrap_gap = period + float(x_mod[0]) - float(x_mod[-1])
            best_internal = int(np.argmax(gaps))
            max_internal = float(gaps[best_internal])
            if max_internal > wrap_gap:
                best_gap = max_internal
                start = float(x_mod[best_internal + 1])
                end = float(x_mod[best_internal])
            else:
                best_gap = wrap_gap
                start = float(x_mod[0])
                end = float(x_mod[-1])
            if best_gap <= eps:
                return (-half, min_y, half, max_y)
            lon_min = _wrap_lon_half(start, half)
            lon_max = _wrap_lon_half(end, half)
            if (
                abs(lon_max + half) <= eps
                and end > eps
                and abs(lon_min - lon_max) > eps
            ):
                lon_max = half
            return (lon_min, min_y, lon_max, max_y)

        intervals: list[tuple[float, float]] = []
        full_circle = False
        xy_all = np.column_stack((xs, ys))

        if self.kind == "polyline":
            path_offsets = self.offsets[0]
            for s, e in pairwise(path_offsets):
                ps, pe = int(s), int(e)
                if ps == pe:
                    continue
                px = xy_all[ps:pe, 0]
                if len(px) == 1:
                    _add_circular_span(
                        intervals, float(px[0]), float(px[0]), period, eps
                    )
                    continue
                p_min = float(px.min())
                p_max = float(px.max())
                raw_dx = np.diff(px)
                max_abs_dx = float(np.abs(raw_dx).max())
                if max_abs_dx >= period - eps:
                    full_circle = True
                    break
                if p_min < -half or p_max > half or max_abs_dx <= half:
                    if _add_circular_span(intervals, p_min, p_max, period, eps):
                        full_circle = True
                        break
                else:
                    deltas = (raw_dx + half) % period - half
                    deltas = np.where(raw_dx == half, half, deltas)
                    unw = px[0] + np.concatenate(
                        (np.zeros(1, dtype=np.float64), np.cumsum(deltas))
                    )
                    if _add_circular_span(
                        intervals, float(unw.min()), float(unw.max()), period, eps
                    ):
                        full_circle = True
                        break
            return _circular_bounds_from_intervals(
                intervals, full_circle, half, min_y, max_y
            )

        # Polygon: evaluate each part (including clipped latitude bounds when
        # a polar hole removes the pole from a polar or explicitly pole-closed
        # shell).
        ring_offsets, part_offsets = self.offsets[0], self.offsets[1]
        part_min_y = math.inf
        part_max_y = -math.inf
        for p_start, p_end in pairwise(part_offsets):
            r0, r_end = int(p_start), int(p_end)
            if r0 == r_end:
                continue
            p_vs = int(ring_offsets[r0])
            p_ve = int(ring_offsets[r_end])
            shell_xy = xy_all[int(ring_offsets[r0]) : int(ring_offsets[r0 + 1])]
            if len(shell_xy) == 0:
                continue
            sx = shell_xy[:, 0]
            raw_dx = np.diff(sx)
            if len(raw_dx) == 0:
                p_y = float(shell_xy[0, 1])
                part_min_y = min(part_min_y, p_y)
                part_max_y = max(part_max_y, p_y)
                if not full_circle:
                    full_circle = _add_circular_span(
                        intervals, float(sx[0]), float(sx[0]), period, eps
                    )
                continue
            s_min = float(sx.min())
            s_max = float(sx.max())
            abs_dx = np.abs(raw_dx)
            single_turn = np.abs(abs_dx - period) <= eps
            shell_unwrapped = (
                s_min < -half
                or s_max > half
                or (
                    bool(single_turn.any())
                    and not bool((abs_dx[~single_turn] > half).any())
                )
            )
            if shell_unwrapped:
                is_polar = unwrapped_ring_is_polar(
                    sx, shell_xy[:, 1], raw_dx, single_turn, half=half
                )
                deltas = np.where(single_turn, 0.0, raw_dx)
            else:
                deltas = (raw_dx + half) % period - half
                deltas = np.where(raw_dx == half, half, deltas)
                is_polar = abs(float(np.sum(deltas))) > half

            has_polar_hole = False
            for h_idx in range(r0 + 1, r_end):
                h_xy = xy_all[int(ring_offsets[h_idx]) : int(ring_offsets[h_idx + 1])]
                if len(h_xy) >= 2:
                    h_x = h_xy[:, 0]
                    h_dx = np.diff(h_x)
                    h_abs = np.abs(h_dx)
                    h_single = np.abs(h_abs - period) <= eps
                    h_unwrapped = (
                        float(h_x.min()) < -half
                        or float(h_x.max()) > half
                        or (
                            bool(h_single.any())
                            and not bool((h_abs[~h_single] > half).any())
                        )
                    )
                    if h_unwrapped:
                        if unwrapped_ring_is_polar(
                            h_x, h_xy[:, 1], h_dx, h_single, half=half
                        ):
                            has_polar_hole = True
                            break
                    else:
                        h_deltas = (h_dx + half) % period - half
                        h_deltas = np.where(h_dx == half, half, h_deltas)
                        if abs(float(np.sum(h_deltas))) > half:
                            has_polar_hole = True
                            break

            # When a polar hole clips a polar or explicitly pole-closed outer,
            # derive the part's latitude bounds from the clipped polygon so
            # removed polar caps (e.g. 80..90°N) do not inflate bounds.
            if has_polar_hole:
                full_circle = True
                sub_xy = np.ascontiguousarray(xy_all[p_vs:p_ve])
                sub_r_off = ring_offsets[r0 : r_end + 1] - p_vs
                paired = _pair_feature_rings(
                    sub_xy,
                    sub_r_off,
                    list(range(r_end - r0)),
                    geographic=(half, pole),
                    strict=False,
                )
                mat = _build_polygon_from_paired(
                    sub_xy,
                    sub_r_off,
                    paired,
                    has_z=False,
                    has_m=False,
                    geographic=(half, pole),
                )
                if not shapely.is_empty(mat):
                    _, my0, _, my1 = shapely.bounds(mat)
                    part_min_y = min(part_min_y, float(my0))
                    part_max_y = max(part_max_y, float(my1))
                continue

            part_ys = xy_all[p_vs:p_ve, 1]
            part_min_y = min(part_min_y, float(part_ys.min()))
            part_max_y = max(part_max_y, float(part_ys.max()))
            if is_polar:
                full_circle = True
                unw_shell = shell_xy.copy()
                np.cumsum(deltas, out=unw_shell[1:, 0])
                unw_shell[1:, 0] += shell_xy[0, 0]
                if polar_pole_latitude(unw_shell, pole) >= 0.0:
                    part_max_y = max(part_max_y, pole)
                else:
                    part_min_y = min(part_min_y, -pole)
                continue

            if full_circle:
                continue
            max_abs_dx = float(abs_dx.max())
            if s_min < -half or s_max > half or max_abs_dx <= half:
                full_circle = _add_circular_span(intervals, s_min, s_max, period, eps)
                continue
            if max_abs_dx >= period - eps:
                full_circle = True
                continue

            # Non-polar ring inside [-half, half] with > half jump: preserve
            # wide planar exteriors (e.g. [-100..100]) and unwrap antimeridian
            # exteriors (e.g. [170..-170]).
            use_planar = False
            if r_end > r0 + 1:
                shell_poly = shapely.Polygon(shell_xy)
                use_planar = all(
                    _safe_covers(
                        shell_poly,
                        shapely.Polygon(
                            xy_all[int(ring_offsets[h]) : int(ring_offsets[h + 1])]
                        ),
                    )
                    for h in range(r0 + 1, r_end)
                )
            else:
                planar_a2 = float(
                    _signed_areas2(
                        shell_xy, np.array([0, len(shell_xy)], dtype=np.int64)
                    )[0]
                )
                if self.provenance is None:
                    cw_sign = -1.0 if lon_col == 1 else 1.0
                else:
                    src_info = _geographic_axis_info(self.provenance.source_crs)
                    src_plane = (
                        1.0
                        if src_info is None
                        else src_info[3] * (-1.0 if src_info[0] == 1 else 1.0)
                    )
                    cw_sign = handedness * src_plane
                use_planar = planar_a2 * cw_sign < 0.0
            if use_planar:
                full_circle = _add_circular_span(intervals, s_min, s_max, period, eps)
            else:
                unw = sx[0] + np.concatenate(
                    (np.zeros(1, dtype=np.float64), np.cumsum(deltas))
                )
                full_circle = _add_circular_span(
                    intervals, float(unw.min()), float(unw.max()), period, eps
                )

        if math.isfinite(part_min_y) and math.isfinite(part_max_y):
            min_y, max_y = part_min_y, part_max_y
        return _circular_bounds_from_intervals(
            intervals, full_circle, half, min_y, max_y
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
            ValueError: If any non-``None`` extent does not have 4 values.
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
            items.append((float(ext[0]), float(ext[1]), float(ext[2]), float(ext[3])))
        if not items:
            return None
        if axis_info is None or any(
            not (
                math.isfinite(e[0])
                and math.isfinite(e[1])
                and math.isfinite(e[2])
                and math.isfinite(e[3])
            )
            for e in items
        ):
            return (
                min(e[0] for e in items),
                min(e[1] for e in items),
                max(e[2] for e in items),
                max(e[3] for e in items),
            )
        lon_col, half, _, _ = axis_info
        lat_col = 1 - lon_col
        min_lat = min(e[lat_col] for e in items)
        max_lat = max(e[lat_col + 2] for e in items)
        period = 2.0 * half
        eps = 1e-9 * (period / 360.0)
        intervals: list[tuple[float, float]] = []
        full_circle = False
        for item in items:
            lon_min = item[lon_col]
            lon_max = item[lon_col + 2]
            if lon_min <= lon_max:
                if _add_circular_span(intervals, lon_min, lon_max, period, eps):
                    full_circle = True
                    break
            else:
                span = (lon_max - lon_min) % period
                if span <= eps or span >= period - eps:
                    full_circle = True
                    break
                if _add_circular_span(intervals, lon_min, lon_min + span, period, eps):
                    full_circle = True
                    break
        lon_lo, lat_lo, lon_hi, lat_hi = _circular_bounds_from_intervals(
            intervals, full_circle, half, min_lat, max_lat
        )
        if lon_col == 0:
            return (lon_lo, lat_lo, lon_hi, lat_hi)
        return (lat_lo, lon_lo, lat_hi, lon_hi)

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

    def transform(
        self,
        transformation: Transformation,
        *,
        coordinate_epoch: float | None = None,
    ) -> EsriBatch:
        """Transform every vertex in this batch through ``transformation``.

        All coordinates go through
        :meth:`~geodetic_engine.geodesy.Transformation.transform_arrays` (or
        :meth:`~geodetic_engine.geodesy.Transformation.transform_batches` for
        batches exceeding 1M vertices) without creating per-feature Shapely
        objects. M values, when present, are carried through unchanged.

        Raises:
            GeometryError: If this batch states a CRS other than
                ``transformation.source_crs``, or the target axis count does
                not match the geometry width.
        """
        if self.crs is not None and not same_crs(self.crs, transformation.source_crs):
            raise GeometryError(
                f"the batch is in {label(self.crs)}, but the transformation is "
                f"from {label(transformation.source_crs)}"
            )
        width = 3 if self.has_z else 2
        if len(self.coordinates) == 0:
            empty_in = np.empty((0, width), dtype=np.float64)
            prov = transformation.transform_arrays(
                empty_in, coordinate_epoch=coordinate_epoch
            )
            if len(prov.columns) != width:
                raise GeometryError(
                    f"{label(transformation.target_crs)} gives "
                    f"{len(prov.columns)} values per position for {width} "
                    "given, which is not a geometry"
                )
            return replace(
                self,
                coordinates=self.coordinates.copy(),
                crs=transformation.target_crs,
                provenance=prov,
            )

        rows = np.ascontiguousarray(self.coordinates[:, :width])
        if len(rows) <= _CHUNK:
            prov = transformation.transform_arrays(
                rows, coordinate_epoch=coordinate_epoch
            )
            columns = prov.columns
        else:
            parts = list(
                transformation.transform_batches(
                    (
                        rows[start : start + _CHUNK]
                        for start in range(0, len(rows), _CHUNK)
                    ),
                    coordinate_epoch=coordinate_epoch,
                )
            )
            columns = tuple(
                np.concatenate([part.columns[axis] for part in parts])
                for axis in range(len(parts[0].columns))
            )
            prov = replace(parts[0], columns=columns)

        if len(columns) != width:
            raise GeometryError(
                f"{label(transformation.target_crs)} gives {len(columns)} values "
                f"per position for {width} given, which is not a geometry"
            )
        moved = self.coordinates.copy()
        moved[:, :width] = np.column_stack(columns)
        return replace(
            self,
            coordinates=moved,
            crs=transformation.target_crs,
            provenance=prov,
        )

    def to_shapely(self) -> NDArray[np.object_]:
        """Materialize one Shapely geometry (or ``None`` for empty) per feature."""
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


def read_esri_batch(
    geometries: Sequence[Mapping[str, Any] | str | bytes | bytearray | None],
    *,
    kind: EsriKind | None = None,
    crs: object = None,
    rings: EsriRings = "strict",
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
            positions).

    Returns:
        An :class:`EsriBatch` holding contiguous ``float64`` coordinates and
        ``int64`` ragged offsets.

    Raises:
        GeometryError: If geometries are malformed, curved, disagree on
            kind/dimensions, or state a CRS conflicting with ``crs``.
        ValueError: If ``kind`` or ``rings`` is invalid.
    """
    if kind is not None and kind not in ESRI_KINDS:
        raise ValueError(f"kind must be one of {ESRI_KINDS} or None, not {kind!r}")
    if rings not in ESRI_RINGS:
        raise ValueError(f"rings must be one of {ESRI_RINGS}, not {rings!r}")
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

    for index, raw in enumerate(geometries):
        if raw is None:
            decoded.append(None)
            continue
        if isinstance(raw, str | bytes | bytearray):
            try:
                item = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                raise GeometryError(f"geometry {index}: not JSON: {error}") from error
        else:
            item = raw
        if not isinstance(item, Mapping):
            raise GeometryError(
                f"geometry {index}: Esri JSON is a JSON object, not "
                f"{type(item).__name__}"
            )
        if "curvePaths" in item or "curveRings" in item:
            raise GeometryError(
                f"geometry {index}: curved geometries are not supported"
            )
        item_crs = spatial_reference(item.get("spatialReference"))
        if item_crs is not None:
            if given_crs is not None and not same_crs(item_crs, given_crs):
                raise GeometryError(
                    f"geometry {index} states {label(item_crs)}, not crs, "
                    f"{label(given_crs)}"
                )
            if stated_crs is None:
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
            if not _is_empty_coord(item.get("x")):
                iz = item.get("z") is not None
                im = item.get("m") is not None
                if has_z is None:
                    has_z, has_m = iz, im
                elif (iz, im) != (has_z, has_m):
                    raise GeometryError(
                        f"geometry {index} has different Z/M dimensions than "
                        "earlier geometries in the batch"
                    )
            else:
                empty_z = empty_z or item.get("z") is not None or bool(item.get("hasZ"))
                empty_m = empty_m or item.get("m") is not None or bool(item.get("hasM"))
        else:
            iz = bool(item.get("hasZ"))
            im = bool(item.get("hasM"))
            if has_z is None:
                has_z, has_m = iz, im
            elif (iz, im) != (has_z, has_m):
                raise GeometryError(
                    f"geometry {index} has different Z/M dimensions than "
                    "earlier geometries in the batch"
                )
        decoded.append(item)

    resolved_crs = stated_crs if stated_crs is not None else given_crs
    final_kind: EsriKind = detected_kind or "point"
    final_z = empty_z if has_z is None else has_z
    final_m = empty_m if has_m is None else has_m
    width = 2 + final_z + final_m

    if final_kind == "point":
        return _batch_points(
            decoded,
            width=width,
            has_z=final_z,
            has_m=final_m,
            crs=resolved_crs,
        )
    if final_kind == "multipoint":
        return _batch_multipoints(
            decoded,
            width=width,
            has_z=final_z,
            has_m=final_m,
            crs=resolved_crs,
        )
    if final_kind == "polyline":
        return _batch_polylines(
            decoded,
            width=width,
            has_z=final_z,
            has_m=final_m,
            crs=resolved_crs,
            strict=strict,
        )
    return _batch_polygons(
        decoded,
        width=width,
        has_z=final_z,
        has_m=final_m,
        crs=resolved_crs,
        axis_info=_geographic_axis_info(resolved_crs),
        strict=strict,
    )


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
) -> EsriBatch:
    rows: list[tuple[float, ...]] = []
    f_offsets = np.empty(len(items) + 1, dtype=np.int64)
    f_offsets[0] = 0
    for index, item in enumerate(items):
        if item is not None:
            x, y = item.get("x"), item.get("y")
            if not _is_empty_coord(x):
                try:
                    vx, vy = _number(x), _number(y)
                    if has_z and has_m:
                        rows.append((vx, vy, _number(item["z"]), _number(item["m"])))
                    elif has_z:
                        rows.append((vx, vy, _number(item["z"])))
                    elif has_m:
                        rows.append((vx, vy, _number(item["m"])))
                    else:
                        rows.append((vx, vy))
                except GeometryError as error:
                    raise GeometryError(f"geometry {index}: {error}") from error
        f_offsets[index + 1] = len(rows)
    coords = (
        np.array(rows, dtype=np.float64)
        if rows
        else np.empty((0, width), dtype=np.float64)
    )
    return EsriBatch("point", coords, (f_offsets,), has_z, has_m, crs)


def _batch_multipoints(
    items: Sequence[Mapping[str, Any] | None],
    *,
    width: int,
    has_z: bool,
    has_m: bool,
    crs: CoordinateReferenceSystem | None,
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
    return EsriBatch("multipoint", coords, (f_offsets,), has_z, has_m, crs)


def _batch_polylines(
    items: Sequence[Mapping[str, Any] | None],
    *,
    width: int,
    has_z: bool,
    has_m: bool,
    crs: CoordinateReferenceSystem | None,
    strict: bool,
) -> EsriBatch:
    flat: list[Any] = []
    path_lengths: list[int] = []
    f_offsets = np.empty(len(items) + 1, dtype=np.int64)
    f_offsets[0] = 0
    for index, item in enumerate(items):
        if item is not None:
            try:
                raw_paths = _array(item["paths"])
                for path in raw_paths:
                    pts = _array(path)
                    if len(pts) == 0:
                        continue
                    if len(pts) < 2:
                        if not strict:
                            continue
                        raise GeometryError(
                            f"path has {len(pts)} position; a line needs at least 2"
                        )
                    flat.extend(pts)
                    path_lengths.append(len(pts))
            except GeometryError as error:
                raise GeometryError(f"geometry {index}: {error}") from error
        f_offsets[index + 1] = len(path_lengths)
    coords = _coords_2d(flat, width) if flat else np.empty((0, width), dtype=np.float64)
    p_offsets = np.empty(len(path_lengths) + 1, dtype=np.int64)
    p_offsets[0] = 0
    if path_lengths:
        np.cumsum(np.asarray(path_lengths, dtype=np.int64), out=p_offsets[1:])
    return EsriBatch("polyline", coords, (p_offsets, f_offsets), has_z, has_m, crs)


def _batch_polygons(
    items: Sequence[Mapping[str, Any] | None],
    *,
    width: int,
    has_z: bool,
    has_m: bool,
    crs: CoordinateReferenceSystem | None,
    axis_info: tuple[int, float, float, float] | None,
    strict: bool,
) -> EsriBatch:
    n_items = len(items)
    flat_pts: list[Any] = []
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
                if not strict:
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

    orig_offsets = np.empty(len(ring_lengths) + 1, dtype=np.int64)
    orig_offsets[0] = 0
    np.cumsum(np.asarray(ring_lengths, dtype=np.int64), out=orig_offsets[1:])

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

    # Fast path: in lenient non-geographic mode with at most one ring per
    # feature, every ring is a single-ring exterior polygon (zero Shapely).
    if not strict and geographic is None and int(feat_ring_counts.max()) <= 1:
        part_offsets = np.arange(total_rings + 1, dtype=np.int64)
        return EsriBatch(
            "polygon",
            orig_coords,
            (orig_offsets, part_offsets, feat_ring_offsets),
            has_z,
            has_m,
            crs,
        )

    xy = np.ascontiguousarray(
        orig_coords[:, [1, 0]] if swap_lonlat else orig_coords[:, :2]
    )
    area_sign = -1.0 if swap_lonlat else 1.0
    planar_areas2 = _signed_areas2(xy, orig_offsets) * area_sign
    needs_pair_ring = planar_areas2 > 0.0 if strict else planar_areas2 >= 0.0
    geo_special_ring = np.zeros(total_rings, dtype=np.bool_)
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
    if not strict:
        feat_geo_special = np.zeros(n_items, dtype=np.bool_)
        if geo_special_ring.any():
            feat_geo_special[
                np.asarray(ring_feat_idx, dtype=np.intp)[geo_special_ring]
            ] = True
        feat_needs_pair = (feat_needs_pair & (feat_ring_counts > 1)) | feat_geo_special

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

    # Pair and materialize normalized geographic rings once at read time so
    # bounds, transform(), and to_shapely() all work on valid geometry without
    # reclassifying transformed rings.
    ring_order: list[int] = []
    part_ring_counts: list[int] = []
    f_offsets = np.empty(n_items + 1, dtype=np.int64)
    f_offsets[0] = 0
    total_parts = 0
    # Lazily switch from index-only gathering to materialized ring arrays only
    # if at least one feature actually modifies/clips its rings.
    materialized = False
    mat_rings: list[FloatArray] = []
    mat_lengths: list[int] = []

    def _switch_to_materialized() -> None:
        nonlocal materialized
        if materialized:
            return
        materialized = True
        for r_idx in ring_order:
            s, e = int(orig_offsets[r_idx]), int(orig_offsets[r_idx + 1])
            mat_rings.append(orig_coords[s:e])
            mat_lengths.append(e - s)

    for f_idx in range(n_items):
        rs = int(feat_ring_offsets[f_idx])
        re = int(feat_ring_offsets[f_idx + 1])
        n_rings = re - rs
        if n_rings == 0:
            f_offsets[f_idx + 1] = total_parts
            continue
        if not feat_needs_pair[f_idx]:
            if materialized:
                for r_idx in range(rs, re):
                    s, e = int(orig_offsets[r_idx]), int(orig_offsets[r_idx + 1])
                    mat_rings.append(orig_coords[s:e])
                    mat_lengths.append(e - s)
            else:
                ring_order.extend(range(rs, re))
            part_ring_counts.extend([1] * n_rings)
            total_parts += n_rings
            f_offsets[f_idx + 1] = total_parts
            continue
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
            )
            if has_m and _paired_needs_overlay(paired):
                raise GeometryError(
                    "Esri JSON polygon rings with M values cannot be closed "
                    "across poles or clipped across the antimeridian"
                )
        except GeometryError as error:
            raise GeometryError(f"geometry {f_idx}: {error}") from error

        has_geo_norm = bool(
            paired.ring_xy
            or paired.polar_flags.any()
            or any(sh != 0.0 for sh in paired.hole_shift.values())
        )
        if not has_geo_norm:
            for outer, holes in paired.groups:
                if materialized:
                    for local_r in (outer, *holes):
                        s = int(orig_offsets[rs + local_r])
                        e = int(orig_offsets[rs + local_r + 1])
                        mat_rings.append(orig_coords[s:e])
                        mat_lengths.append(e - s)
                else:
                    ring_order.append(rs + outer)
                    for hole in holes:
                        ring_order.append(rs + hole)
                part_ring_counts.append(1 + len(holes))
            total_parts += len(paired.groups)
            f_offsets[f_idx + 1] = total_parts
            continue

        assert geographic is not None
        _switch_to_materialized()
        try:
            f_rings, f_lengths, f_part_counts = _materialize_paired_rings(
                sub_coords_work,
                sub_off,
                paired,
                has_z=has_z,
                has_m=has_m,
                geographic=geographic,
                swap_output_xy=swap_lonlat,
            )
        except GeometryError as error:
            raise GeometryError(f"geometry {f_idx}: {error}") from error
        mat_rings.extend(f_rings)
        mat_lengths.extend(f_lengths)
        part_ring_counts.extend(f_part_counts)
        total_parts += len(f_part_counts)
        f_offsets[f_idx + 1] = total_parts

    part_offsets = np.empty(len(part_ring_counts) + 1, dtype=np.int64)
    part_offsets[0] = 0
    np.cumsum(np.asarray(part_ring_counts, dtype=np.int64), out=part_offsets[1:])

    if materialized:
        final_coords = (
            np.vstack(mat_rings)
            if mat_rings
            else np.empty((0, width), dtype=np.float64)
        )
        ring_offsets = np.empty(len(mat_lengths) + 1, dtype=np.int64)
        ring_offsets[0] = 0
        if mat_lengths:
            np.cumsum(np.asarray(mat_lengths, dtype=np.int64), out=ring_offsets[1:])
    else:
        order_arr = np.asarray(ring_order, dtype=np.int64)
        if len(order_arr) == total_rings and np.array_equal(
            order_arr, np.arange(total_rings, dtype=np.int64)
        ):
            final_coords = orig_coords
            ring_offsets = orig_offsets
        else:
            final_coords, ring_offsets = _gather_slices(
                orig_coords, orig_offsets[order_arr], orig_offsets[order_arr + 1]
            )

    return EsriBatch(
        "polygon",
        final_coords,
        (ring_offsets, part_offsets, f_offsets),
        has_z,
        has_m,
        crs,
    )


def _close_and_filter_batch_rings(
    coords: FloatArray,
    offsets: OffsetArray,
    feat_indices: list[int],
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
            f"geometry {feat_indices[bad]}: ring {orig_indices[bad]} is not a "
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


def _compact_offsets(offsets: OffsetArray, kept: NDArray[np.intp]) -> OffsetArray:
    counts = offsets[kept + 1] - offsets[kept]
    out = np.empty(len(counts) + 1, dtype=np.int64)
    out[0] = 0
    np.cumsum(counts, out=out[1:])
    return out


def _gather_slices(
    coords: FloatArray, starts: OffsetArray, ends: OffsetArray
) -> tuple[FloatArray, OffsetArray]:
    lengths = ends - starts
    out_off = np.empty(len(lengths) + 1, dtype=np.int64)
    out_off[0] = 0
    np.cumsum(lengths, out=out_off[1:])
    total = int(out_off[-1])
    gather = np.repeat(starts - out_off[:-1], lengths) + np.arange(
        total, dtype=np.int64
    )
    return np.ascontiguousarray(coords[gather]), out_off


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


def _array(value: object) -> list[Any]:
    if not isinstance(value, list | tuple):
        raise GeometryError(f"expected a JSON array, not {value!r}")
    return list(value)


def _number(value: object) -> float:
    if isinstance(value, bool | np.bool_) or not isinstance(value, int | float):
        raise GeometryError(f"{value!r} is not a number")
    number = float(value)
    if not math.isfinite(number):
        raise GeometryError(f"{number!r} is not a finite number")
    return number
