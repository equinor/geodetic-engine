"""Read, write, round and transform vector geometries.

Geometries are read from, and written to, the encodings databases, GDAL and
web services exchange: WKT, WKB and hex WKB in their ISO flavour, PostGIS
EWKT and EWKB with an SRID, GeoJSON geometry objects, Esri JSON geometries,
and Shapely geometries or anything with a ``__geo_interface__``.
:meth:`~geodetic_engine.geodesy.Transformation.transform_geometry` and
:meth:`~geodetic_engine.geodesy.Transformation.transform_geometries` transform
them with the guarantees points have, since every coordinate goes through
:meth:`~geodetic_engine.geodesy.Transformation.transform_arrays`.

"WKT" here is geometry WKT (OGC Simple Features), such as ``POINT (10 60)``,
not the CRS WKT
:meth:`~geodetic_engine.geodesy.CoordinateReferenceSystem.from_user_input` reads.

Coordinates are ``xy``, longitude or easting first, as WKT and WKB are in
practice. ``axis_order="crs"`` reads and writes a CRS's declared order
instead, for data written latitude first. An SRID is a bare integer, so
``srid_authority`` says which authority it is a code of; SRID 0 is unknown.

Rounding works on the coordinate values, not in the writer, so every
encoding holds the same numbers: ``decimals`` rounds half up by each value's
shortest decimal form, and ``grid_size`` snaps to a grid keeping polygons
valid.

Shapely refuses curved geometries, and so does this module. M values are
read, carried through a transformation unchanged and written, except to
GeoJSON, which has no place for them.

Example:
    >>> from geodetic_engine.geodesy import Transformation
    >>> tfm = Transformation("EPSG:4230", "EPSG:32631", operation="EPSG:1612")
    >>> result = tfm.transform_geometry("SRID=4230;POINT (2.5 63.5)")
    >>> result.wkt(decimals=2)
    'POINT (475017.58 7041354.6)'
    >>> result.ewkt(decimals=2)
    'SRID=32631;POINT (475017.58 7041354.6)'
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, Any, Final, Literal, cast, overload

import numpy as np
from numpy.typing import NDArray

from geodetic_engine.geodesy._antimeridian import (
    ANTIMERIDIANS,
    Antimeridian,
    crossings,
    cut,
    direct_crossings,
    middles,
    turns,
)
from geodetic_engine.geodesy._crs_tools import (
    axis_permutation,
    integer_code,
    label,
    matches_source_crs,
    prefer_bound_crs,
)
from geodetic_engine.geodesy._esri import (
    _HELMERT_HEIGHT_LIMIT,
    _WKB_LINE_STRING,
    _WKB_POLYGON,
    ESRI_RINGS,
    Containment,
    EsriBatch,
    EsriKind,
    EsriRings,
    GeographicCoverage,
    GeographicEdges,
    _empty_geometry,
    _geographic_axis_info,
    _offsets,
    _polyline_geometry,
    _projection_seam,
    _projection_window,
    _seam_adjustment,
    _sheet_offsets,
    _source_vertex,
    _SpatialReferences,
    _split_unwrapped_path,
    _split_unwrapped_polygon,
    _swap_xy_coords,
    _validate_policies,
    esri_reference,
    from_esri,
    read_esri_batch,
    to_esri,
    to_esri_points,
)
from geodetic_engine.geodesy._extent import _geographic_horizontal_axes
from geodetic_engine.geodesy._failures import (
    probe,
    relocated,
)
from geodetic_engine.geodesy._geojson_objects import geojson_object
from geodetic_engine.geodesy._rounding import axis_decimals, round_half_up
from geodetic_engine.geodesy._segments import (
    SEGMENTS,
    VERTEX_CHUNK,
    ErrorMetric,
    Refinement,
    Segments,
    densify_rows,
    recover_edge_depths,
    require_length,
    vertex_batches,
)
from geodetic_engine.geodesy._wkb import replace_coordinates
from geodetic_engine.geodesy.crs import CoordinateReferenceSystem
from geodetic_engine.geodesy.errors import (
    GeodesyError,
    GeometryError,
    GeometryValidityWarning,
    TransformationFailedError,
)
from geodetic_engine.geodesy.operation import AppliedOperation, GridUsage
from geodetic_engine.geodesy.result import ArrayTransformationResult
from geodetic_engine.geodesy.transformation import _require_in_range

if TYPE_CHECKING:
    import shapely
    from shapely.geometry.base import BaseGeometry, BaseMultipartGeometry

    from geodetic_engine.geodesy.transformation import Transformation
else:
    from geodetic_engine.geodesy import _shapely as shapely

__all__ = [
    "FORMATS",
    "Containment",
    "ErrorMetric",
    "EsriBatch",
    "EsriKind",
    "EsriRings",
    "GeographicCoverage",
    "GeographicEdges",
    "GeometryError",
    "GeometryResult",
    "GeometryResults",
    "GeometryValidityWarning",
    "cut_antimeridian",
    "read_esri_batch",
    "read_geometry",
    "round_geometry",
    "write_geometry",
]

type Format = Literal[
    "wkt", "wkb", "wkb_hex", "ewkt", "ewkb", "ewkb_hex", "geojson", "esrijson"
]
type AxisOrder = Literal["xy", "crs"]
type Orientation = Literal["ccw", "cw"]
type Validate = Literal["off", "warn", "raise"]
type ByteOrder = Literal["little", "big"]
type Decimals = int | Sequence[int | None] | None
type ObjectArray = NDArray[np.object_]
type FloatArray = NDArray[np.float64]
# Python 3.15 dataclasses resolve dotted field annotations at class creation.
type _OptionalGeometry = shapely.Geometry | None

FORMATS: Final = (
    "wkt",
    "wkb",
    "wkb_hex",
    "ewkt",
    "ewkb",
    "ewkb_hex",
    "geojson",
    "esrijson",
)
"""The encodings :func:`write_geometry` writes and :func:`read_geometry` reads."""

_AXIS_ORDERS: Final = ("xy", "crs")
_ORIENTATIONS: Final = ("ccw", "cw")
_VALIDATIONS: Final = ("off", "warn", "raise")
_BYTE_ORDERS: Final = {"little": 1, "big": 0}
_EWKT: Final = re.compile(r"\s*SRID\s*=\s*(-?\d+)\s*;(.*)\Z", re.IGNORECASE | re.DOTALL)
_HEX: Final = re.compile(r"[0-9A-Fa-f]+\Z")
# What repr writes and WKT here does not: a whole number's ".0", and an
# exponent's sign and leading zeros, "1e+20" and "1.5e-05".
_WHOLE: Final = re.compile(r"\.0(?=[ ,]|\Z)")
_WHOLE_LINES: Final = re.compile(r"\.0(?=[ ,\n]|\Z)")
_EXPONENT: Final = re.compile(r"e\+?(-?)0*(\d)")
_GEOJSON_TYPES: Final = frozenset(
    {
        "Point",
        "MultiPoint",
        "LineString",
        "MultiLineString",
        "Polygon",
        "MultiPolygon",
        "GeometryCollection",
    }
)
_ESRI_KEYS: Final = (
    "x",
    "points",
    "paths",
    "rings",
    "xmin",
    "curvePaths",
    "curveRings",
)
_AXIS_NAMES: Final = ("x", "y", "z", "m")
_ESRI_OPTIONS: Final = "Esri topology options require Esri JSON in xy order"
# The types Shapely reads into ragged arrays and builds back from them, whose
# lines and rings are runs of coordinates: LineString, Polygon,
# MultiLineString and MultiPolygon.
_RAGGED: Final = (1, 3, 5, 6)
# Warnings name the caller's line, outside the package.
_PACKAGE: Final = os.path.join(os.path.dirname(os.path.dirname(__file__)), "")


@overload
def read_geometry(
    value: object,
    *,
    format: Format | None = None,
    srid_authority: str = "EPSG",
    axis_order: AxisOrder = "xy",
    crs: object = None,
    esri_rings: EsriRings = "strict",
    preserve: Literal[False] = False,
    containment: Containment = "covers",
    edges: GeographicEdges = "auto",
) -> tuple[_OptionalGeometry, CoordinateReferenceSystem | None]: ...


@overload
def read_geometry(
    value: object,
    *,
    format: Format | None = None,
    srid_authority: str = "EPSG",
    axis_order: AxisOrder = "xy",
    crs: object = None,
    esri_rings: EsriRings = "strict",
    preserve: Literal[True],
    containment: Containment = "covers",
    edges: GeographicEdges = "auto",
) -> tuple[EsriBatch, CoordinateReferenceSystem | None]: ...


@overload
def read_geometry(
    value: object,
    *,
    format: Format | None = None,
    srid_authority: str = "EPSG",
    axis_order: AxisOrder = "xy",
    crs: object = None,
    esri_rings: EsriRings = "strict",
    preserve: bool,
    containment: Containment = "covers",
    edges: GeographicEdges = "auto",
) -> tuple[shapely.Geometry | EsriBatch | None, CoordinateReferenceSystem | None]: ...


def read_geometry(
    value: object,
    *,
    format: Format | None = None,
    srid_authority: str = "EPSG",
    axis_order: AxisOrder = "xy",
    crs: object = None,
    esri_rings: EsriRings = "strict",
    preserve: bool = False,
    containment: Containment = "covers",
    edges: GeographicEdges = "auto",
) -> tuple[shapely.Geometry | EsriBatch | None, CoordinateReferenceSystem | None]:
    """Read a geometry, and the CRS it states, from any encoding in :data:`FORMATS`.

    Args:
        value: WKT or EWKT text; WKB or EWKB as bytes or hex text in either
            case; a GeoJSON geometry object or Esri JSON geometry, as a
            mapping or JSON text; a Shapely geometry; or an object with a
            ``__geo_interface__``. None reads as None.
        format: The encoding ``value`` is in, or None to tell from ``value``.
        srid_authority: The authority an SRID is a code of: ``"EPSG"``, or
            any other in the active proj.db, such as ``"ESRI"``.
        axis_order: ``"xy"`` when the coordinates are longitude or easting
            first, ``"crs"`` when they are in the CRS's declared order.
        crs: The CRS ``value`` is in, when it does not say. Needed for
            ``axis_order="crs"`` then, and used for geographic-degree Esri
            polygon unwrapping when the geometry omits ``spatialReference``.
        esri_rings: How Esri JSON polygon rings are classified: ``"strict"``
            (default) raises :class:`~geodetic_engine.geodesy.GeometryError` on
            unenclosed counterclockwise rings or degenerate rings/paths;
            ``"lenient"`` treats unenclosed counterclockwise rings as outer
            rings and drops degenerate rings/paths. Both modes skip empty
            rings and paths.
        preserve: For Esri JSON points, multipoints, polylines, or polygons in
            xy order, return a one-feature :class:`EsriBatch` instead of
            letting Shapely close the rings. Leave ``preserve=False`` for Esri
            envelopes (``xmin``/``ymin``/``xmax``/``ymax``), which the batch
            reader does not support.
        containment: Esri polygon ownership as in :func:`read_esri_batch`.
        edges: Esri geographic interpolation as in :func:`read_esri_batch`.
            Split multi-turn parts that would exceed the longitude range
            before returning a Shapely geometry.

    Returns:
        The geometry, ``xy``, and the CRS it is in: the one it states (an
        SRID, an Esri ``spatialReference``), else ``crs``, else None.

    Raises:
        TypeError: If ``value`` is none of the above.
        GeometryError: If it cannot be read, is curved, or states a CRS other
            than ``crs``.
        UnresolvableCRSError: If the CRS it states cannot be resolved.
        ValueError: If ``axis_order="crs"`` and no CRS is known, or an option
            is invalid.

    Example:
        >>> geometry, crs = read_geometry(
        ...     "0101000020E6100000C7726EBA353F24405B39F0746B7E4E40"
        ... )
        >>> geometry.wkt, crs.authority_code
        ('POINT (10.123456789 60.987654321)', 'EPSG:4326')
    """
    _require_choice("axis_order", axis_order, _AXIS_ORDERS)
    _require_choice("esri_rings", esri_rings, ESRI_RINGS)
    if preserve is not False or containment != "covers" or edges != "auto":
        if format not in (None, "esrijson") or axis_order != "xy":
            raise ValueError(_ESRI_OPTIONS)
        _validate_policies(esri_rings, containment, edges)
        if value is not None:
            if format is None:
                value = _detected_esri(value)
            elif isinstance(value, str | bytes | bytearray):
                value = _json(value)
            if not isinstance(value, Mapping):
                raise TypeError(
                    f"esrijson is a JSON object, not {type(value).__name__}"
                )
        if preserve is not False or (
            value is not None and ("paths" in value or "rings" in value)
        ):
            batch = read_esri_batch(
                [value],
                crs=crs,
                rings=esri_rings,
                preserve=preserve,
                containment=containment,
                edges=edges,
            )
            if preserve:
                return batch, batch.crs
            batch = batch._split_extended()
            if batch.vertex_count:
                return batch.to_shapely()[0], batch.crs
            kind = _WKB_POLYGON if batch.kind == "polygon" else _WKB_LINE_STRING
            return _empty_geometry(
                kind, has_z=batch.has_z, has_m=batch.has_m
            ), batch.crs
        format = "esrijson"
    given = None if crs is None else CoordinateReferenceSystem.from_user_input(crs)
    geometry, stated, already_xy = _read(
        value,
        format,
        _Srids(srid_authority),
        crs=given,
        esri_rings=esri_rings,
        axis_order=axis_order,
    )
    if (
        stated is not None
        and given is not None
        and not matches_source_crs(stated, given)
    ):
        raise GeometryError(
            f"the geometry states {label(stated)}, not crs, {label(given)}"
        )
    known = prefer_bound_crs(stated, given)
    if edges == "shortest":
        if known is None or _geographic_axis_info(known) is None:
            raise GeometryError("shortest edges require a geographic CRS")
        if geometry is not None:
            _require_in_range(known, tuple(shapely.get_coordinates(geometry).T))
    if (
        containment == "valid"
        and geometry is not None
        and isinstance(geometry, shapely.Polygon | shapely.MultiPolygon)
        and not shapely.is_valid(geometry)
    ):
        raise GeometryError(
            f"geometry 0: invalid polygon: {shapely.is_valid_reason(geometry)}"
        )
    if axis_order == "crs" and geometry is not None and not already_xy:
        geometry = _permute(_objects([geometry]), _require_crs(known), True)[0]
    return geometry, known


def write_geometry(
    geometry: shapely.Geometry | None,
    format: Format,
    *,
    crs: object = None,
    decimals: Decimals = None,
    grid_size: float | None = None,
    axis_order: AxisOrder = "xy",
    byte_order: ByteOrder = "little",
    validate: Validate = "warn",
) -> Any:
    """Write a geometry in an encoding from :data:`FORMATS`.

    WKT is written at full precision, trimmed, so ``1.50`` is ``1.5`` and
    nothing is cut. ``"wkb"`` is ISO WKB, the OGC standard; ``"ewkb"`` is
    PostGIS's extended WKB, the only flavour with an SRID.

    Args:
        geometry: The geometry, ``xy``, or None, which is written as None.
        format: The encoding: ``"wkt"``, ``"wkb"`` (bytes), ``"wkb_hex"``,
            ``"ewkt"``, ``"ewkb"``, ``"ewkb_hex"``, ``"geojson"`` (a GeoJSON
            geometry object) or ``"esrijson"`` (an Esri JSON geometry).
        crs: The CRS the geometry is in. Needed for the SRID of EWKT and EWKB,
            for ``axis_order="crs"``, and for Esri's ``spatialReference``.
        decimals: Round to this many decimals first, half up: one number for
            every axis, or one per axis in the order x, y, z, m (None keeps
            that axis).
        grid_size: Snap to a grid of this size first instead, keeping
            polygons valid.
        axis_order: ``"xy"``, or ``"crs"`` to write the CRS's declared order.
        byte_order: ``"little"`` or ``"big"``, for WKB.
        validate: What to do when rounding to ``decimals`` makes a valid
            geometry invalid: ``"off"``, ``"warn"`` or ``"raise"``.

    Returns:
        The encoding: text, bytes or a mapping, or None for None.

    Raises:
        GeometryError: If the geometry cannot be written in ``format``: an
            SRID or ``spatialReference`` without a code to write, M values in
            GeoJSON, a geometry collection in Esri JSON; or if
            ``validate="raise"`` and rounding made it invalid.
        ValueError: If an option is not one of those above.

    Example:
        >>> point = shapely.Point(10.123456789, 60.987654321)
        >>> write_geometry(point, "ewkb_hex", crs="EPSG:4326")
        '0101000020E6100000C7726EBA353F24405B39F0746B7E4E40'
        >>> write_geometry(point, "wkt", decimals=3)
        'POINT (10.123 60.988)'
    """
    array = _objects([geometry])
    _reject_curved(array)
    return _encode(
        array,
        format,
        crs=None if crs is None else CoordinateReferenceSystem.from_user_input(crs),
        decimals=decimals,
        grid_size=grid_size,
        axis_order=axis_order,
        byte_order=byte_order,
        validate=validate,
    )[0]


def round_geometry(
    geometry: Any,
    decimals: Decimals = None,
    *,
    grid_size: float | None = None,
    validate: Validate = "warn",
) -> Any:
    """Round a geometry's coordinates, or those of an array of geometries.

    ``decimals`` rounds every coordinate half up, by its shortest decimal
    form: with 2 decimals, ``2.675`` is ``2.68`` and ``-0.125`` is ``-0.13``.
    ``-0.0`` becomes ``0.0``. Every vertex is kept, which can make a polygon
    invalid. ``grid_size`` snaps to a grid instead, with
    ``shapely.set_precision``, which keeps polygons valid but can remove
    vertices. Rounding twice gives what rounding once does.

    Args:
        geometry: A Shapely geometry or None, or a sequence or array of them.
        decimals: One number for every axis, or one per axis in the order x,
            y, z, m, None keeping that axis.
        grid_size: The grid to snap to, instead of ``decimals``.
        validate: What to do when rounding to ``decimals`` makes a valid
            geometry invalid: ``"off"``, ``"warn"`` (a
            :class:`~geodetic_engine.geodesy.GeometryValidityWarning`) or ``"raise"``.

    Returns:
        The rounded geometry, or a numpy array of them.

    Raises:
        GeometryError: If ``validate="raise"`` and a geometry became invalid,
            or ``grid_size`` is asked for geometries with M values.
        ValueError: If both ``decimals`` and ``grid_size`` are given, or
            either is not valid.

    Example:
        >>> round_geometry(shapely.Point(2.675, -0.125), 2).wkt
        'POINT (2.68 -0.13)'
    """
    single = geometry is None or isinstance(geometry, shapely.Geometry)
    array = _objects([geometry] if single else list(geometry))
    _reject_curved(array)
    rounded = _round(array, decimals, grid_size, validate)
    return rounded[0] if single else rounded


def cut_antimeridian(
    geometry: Any,
    *,
    mode: Antimeridian = "split",
    orient: Orientation | None = "ccw",
    crs: object = None,
) -> Any:
    """Cut geographic geometries at the antimeridian, close poles, and orient rings.

    For callers that already hold geographic geometries (for example from
    :meth:`~geodetic_engine.geodesy.Transformation.transform_arrays` or direct
    spherical construction) and want RFC 7946 antimeridian splitting, polar
    closure, hole handling, and ring winding without running a redundant
    :class:`~geodetic_engine.geodesy.Transformation`.

    Handles both wrapped ``[-180, 180]`` geometries with antimeridian jumps
    (``|Δlon| > 180°``) and already-unwrapped geometries whose longitudes
    extend outside ``[-180, 180]``. Planar full-world bands
    (``[-180, 180]``) are preserved rather than collapsed. A valid polygon
    inside that window with holes is treated as planar unless its shell
    spans the whole world, where holes may cross the seam.

    Args:
        geometry: A Shapely geometry or ``None``, or a sequence or 1D array of
            them, in CRS value order (normally longitude, latitude).
        mode: ``"split"`` (default) cuts parts crossing the antimeridian into
            parts within ``[-half, half]`` (RFC 7946 §3.1.9); ``"unwrap"``
            carries longitudes past the antimeridian so parts remain whole.
        orient: Ring orientation applied to polygons after cutting: ``"ccw"``
            (default, RFC 7946 right-hand rule: exterior counterclockwise,
            holes clockwise), ``"cw"`` (Esri convention), or ``None`` to keep
            each polygon's existing winding.
        crs: Optional geographic CRS to read the longitude half-turn and pole
            latitude from (for example a CRS in grads or radians). Defaults to
            ``None`` (decimal degrees: ``±180°`` and ``±90°``).

    Returns:
        The cut/oriented geometry (or ``None``), or a 1D NumPy object array
        when a sequence or array was given.

    Raises:
        TypeError: If an element is neither a Shapely geometry nor ``None``.
        GeometryError: If a geometry crossing the antimeridian has M values.
        ValueError: If ``mode`` or ``orient`` is invalid, or ``crs`` is not a
            geographic CRS with longitude and latitude axes.

    Example:
        >>> import shapely
        >>> line = shapely.LineString([(175.0, 10.0), (-175.0, 10.0)])
        >>> cut_antimeridian(line).wkt
        'MULTILINESTRING ((175 10, 180 10), (-180 10, -175 10))'
    """
    _require_choice("mode", mode, ANTIMERIDIANS)
    if orient is not None:
        _require_choice("orient", orient, _ORIENTATIONS)
    if crs is None:
        col, half, pole = 0, 180.0, 90.0
    else:
        resolved = CoordinateReferenceSystem.from_user_input(crs)
        bounds = _geographic_axis_info(resolved)
        if bounds is None:
            raise ValueError(
                f"{label(resolved)} is not a geographic CRS with longitude and "
                "latitude axes"
            )
        col, half, pole = bounds

    single = geometry is None or isinstance(geometry, shapely.Geometry)
    array = _objects([geometry] if single else list(geometry))
    _reject_curved(array)
    srids = shapely.get_srid(array)
    if col:
        array = _swap_axes(array)
    out = _cut_direct(array, mode, half, pole)
    if mode == "split":
        out = _normalize_split_points(out, half)
    if col:
        out = _swap_axes(out)
    if orient is not None:
        out = shapely.orient_polygons(out, exterior_cw=orient == "cw")
    if np.any(srids):
        out = shapely.set_srid(out, srids)
    return out[0] if single else out


def _swap_axes(group: ObjectArray) -> ObjectArray:
    return _map_coordinates(group, lambda rows, _z, _m: _swap_xy_coords(rows))


def _wrap_lon_coords(coordinates: FloatArray, half: float) -> FloatArray:
    """Fold x coordinates (column 0) into ``[-half, half]``, keeping ``+half``."""
    full = 2.0 * half
    out = coordinates.copy()
    lon = coordinates[:, 0]
    wrapped = (lon + half) % full - half
    out[:, 0] = np.where((wrapped == -half) & (lon > 0.0), half, wrapped)
    return out


def _normalize_split_points(geometries: ObjectArray, half: float) -> ObjectArray:
    """Fold out-of-range Point and MultiPoint longitudes into ``[-half, half]``."""
    kinds = shapely.get_type_id(geometries)
    point_like = np.flatnonzero(
        ((kinds == 0) | (kinds == 4)) & ~shapely.is_empty(geometries)
    )
    collections = np.flatnonzero((kinds == 7) & ~shapely.is_empty(geometries))
    out = geometries
    copied = False

    if len(point_like):
        coords, owner = shapely.get_coordinates(
            geometries[point_like], return_index=True
        )
        outside = (coords[:, 0] < -half) | (coords[:, 0] > half)
        if outside.any():
            targets = point_like[np.unique(owner[outside])]
            out = geometries.copy()
            copied = True
            out[targets] = _map_coordinates(
                out[targets],
                lambda c, _z, _m: _wrap_lon_coords(c, half),
            )

    if len(collections):
        for idx in collections.tolist():
            geom = out[idx]
            assert isinstance(geom, shapely.GeometryCollection)
            parts = _objects(list(geom.geoms))
            normalized = _normalize_split_points(parts, half)
            if normalized is not parts:
                if not copied:
                    out = geometries.copy()
                    copied = True
                out[idx] = shapely.GeometryCollection(list(normalized))
    return out


def _cut_direct(
    geometries: ObjectArray,
    mode: Antimeridian,
    half: float,
    pole: float,
) -> ObjectArray:
    """Cut geographic geometries at ``±half`` without a source transformation."""
    kinds = shapely.get_type_id(geometries)
    lined = np.flatnonzero((kinds > 0) & (kinds != 4) & ~shapely.is_empty(geometries))
    if not len(lined):
        return geometries
    rows, owner = shapely.get_coordinates(geometries[lined], return_index=True)
    if not len(rows):
        return geometries
    suspect_mask = np.zeros(len(lined), dtype=np.bool_)
    if len(rows) > 1:
        jumps = (owner[1:] == owner[:-1]) & (np.abs(np.diff(rows[:, 0])) > half)
        suspect_mask[owner[1:][jumps]] = True
    if mode == "split":
        outside = (rows[:, 0] < -half) | (rows[:, 0] > half)
        if outside.any():
            suspect_mask[owner[outside]] = True
    suspects = lined[np.flatnonzero(suspect_mask)]
    if not len(suspects):
        return geometries

    lines: list[shapely.Geometry] = []
    owners: list[int] = []
    closed_flags: list[bool] = []
    planar_flags: list[bool] = []
    for local_idx, geom in enumerate(geometries[suspects]):
        for part in _polygon_or_line_parts(geom):
            # A full-world band can enclose either side of a seam hole.
            # Otherwise planar validity establishes containment even for wide holes.
            planar = (
                isinstance(part, shapely.Polygon)
                and bool(part.interiors)
                and part.is_valid
                and (limits := part.bounds)[0] >= -half
                and limits[2] <= half
                and limits[2] - limits[0] < 2 * half
            )
            for line in _lines(part):
                lines.append(line)
                owners.append(local_idx)
                closed_flags.append(isinstance(line, shapely.LinearRing))
                planar_flags.append(planar)
    if not lines:
        return geometries

    line_array = _objects(lines)
    l_rows, parts = shapely.get_coordinates(
        line_array, include_z=True, return_index=True
    )
    closed = np.asarray(closed_flags, dtype=np.bool_)
    crossing = direct_crossings(l_rows[:, 0], parts, closed, half, lat=l_rows[:, 1])
    crossing[np.asarray(planar_flags)[parts]] = False
    turned = turns(l_rows[:, 0], parts, crossing)

    bounds = np.searchsorted(parts, np.arange(len(lines) + 1))
    has_z = shapely.has_z(line_array)
    per_line = [
        (
            l_rows[bounds[n] : bounds[n + 1], : 3 if has_z[n] else 2],
            turned[bounds[n] : bounds[n + 1]],
        )
        for n in range(len(lines))
    ]
    counts = np.bincount(np.asarray(owners, dtype=np.intp), minlength=len(suspects))
    out = geometries.copy()
    start = 0
    for local_idx, count in enumerate(counts.tolist()):
        mine = per_line[start : start + count]
        start += count
        needs_cut = any(line_turns.any() for _, line_turns in mine) or (
            mode == "split"
            and any(
                bool((r[:, 0].min() < -half) or (r[:, 0].max() > half)) for r, _ in mine
            )
        )
        if not needs_cut:
            continue
        orig_idx = int(suspects[local_idx])
        out[orig_idx] = cut(
            out[orig_idx], iter(mine), mode, half, pole, location=f"geometry {orig_idx}"
        )
    return out


@dataclass(frozen=True, slots=True, eq=False)
class GeometryResult:
    """A transformed geometry, its provenance, and its encodings.

    Attributes:
        geometry: The geometry in the target CRS, ``xy``, at full precision;
            None when None was transformed.
        source_crs: The CRS it was transformed from.
        target_crs: The CRS it is in.
        operation: The coordinate operation that was applied.
        grids: Grid files the applied operation depended on.
        coordinate_epoch: Decimal year supplied with the input, if any.
        pipeline: The applied PROJ pipeline definition, or None when it cannot
            be written as a single pipeline.
        transformation: The provenance: CRSs, operation, grids, epoch and
            pipeline, as
            :meth:`~geodetic_engine.geodesy.ArrayTransformationResult.metadata_json_dict`
            gives it, written out each time it is read.
        axis_order: The axis order the encodings below are written in.
    """

    geometry: _OptionalGeometry
    source_crs: CoordinateReferenceSystem
    target_crs: CoordinateReferenceSystem
    _provenance: ArrayTransformationResult = field(repr=False)
    axis_order: AxisOrder = "xy"

    @property
    def operation(self) -> AppliedOperation:
        """The coordinate operation that was applied."""
        return self._provenance.operation

    @property
    def grids(self) -> tuple[GridUsage, ...]:
        """Grid files the applied operation depended on."""
        return self._provenance.grids

    @property
    def coordinate_epoch(self) -> float | None:
        """Decimal year supplied with the input, if any."""
        return self._provenance.coordinate_epoch

    @property
    def pipeline(self) -> str | None:
        """The applied PROJ pipeline definition, or None."""
        return self._provenance.pipeline

    @property
    def transformation(self) -> dict[str, Any]:
        """The provenance, written out now: it takes longer than a point does."""
        return self._provenance.metadata_json_dict()

    def wkt(self, decimals: Decimals = None, **options: Any) -> str | None:
        """WKT, as :func:`write_geometry` writes it."""
        return cast("str | None", self._write("wkt", decimals, options))

    def wkb(self, decimals: Decimals = None, **options: Any) -> bytes | None:
        """ISO WKB, as :func:`write_geometry` writes it."""
        return cast("bytes | None", self._write("wkb", decimals, options))

    def wkb_hex(self, decimals: Decimals = None, **options: Any) -> str | None:
        """ISO WKB as upper-case hex, as :func:`write_geometry` writes it."""
        return cast("str | None", self._write("wkb_hex", decimals, options))

    def ewkt(self, decimals: Decimals = None, **options: Any) -> str | None:
        """EWKT with the target CRS's SRID, as :func:`write_geometry` writes it."""
        return cast("str | None", self._write("ewkt", decimals, options))

    def ewkb(self, decimals: Decimals = None, **options: Any) -> bytes | None:
        """Extended WKB with the target CRS's SRID."""
        return cast("bytes | None", self._write("ewkb", decimals, options))

    def ewkb_hex(self, decimals: Decimals = None, **options: Any) -> str | None:
        """Extended WKB with the target CRS's SRID, as hex, as PostGIS prints it."""
        return cast("str | None", self._write("ewkb_hex", decimals, options))

    def geojson(self, decimals: Decimals = None, **options: Any) -> Any:
        """A GeoJSON geometry object."""
        return self._write("geojson", decimals, options)

    def esrijson(self, decimals: Decimals = None, **options: Any) -> Any:
        """An Esri JSON geometry with the target CRS as its ``spatialReference``."""
        return self._write("esrijson", decimals, options)

    def _write(self, format: Format, decimals: Decimals, options: Any) -> Any:
        return _encode(
            _objects([self.geometry]),
            format,
            crs=self.target_crs,
            decimals=decimals,
            axis_order=self.axis_order,
            **options,
        )[0]


@dataclass(frozen=True, slots=True, eq=False)
class GeometryResults:
    """Transformed geometries, their provenance, and their encodings.

    Indexing or iterating gives a :class:`GeometryResult` per geometry. The
    encodings are returned in the container the geometries came in: a list
    for a sequence, a numpy array for an array, and a pandas Series with the
    same index for a Series or GeoSeries.

    Attributes:
        geometries: The geometries in the target CRS, ``xy``, in the input's
            container. A GeoSeries comes back as one, with the target CRS set.
        source_crs: The CRS they were transformed from.
        target_crs: The CRS they are in.
        operation: The coordinate operation that was applied.
        grids: Grid files the applied operation depended on.
        coordinate_epoch: Decimal year supplied with the input, if any.
        pipeline: The applied PROJ pipeline definition, or None when it cannot
            be written as a single pipeline.
        transformation: The provenance, shared by every geometry, written out
            each time it is read.
        axis_order: The axis order the encodings are written in.
    """

    geometries: Any
    source_crs: CoordinateReferenceSystem
    target_crs: CoordinateReferenceSystem
    _provenance: ArrayTransformationResult = field(repr=False)
    axis_order: AxisOrder = "xy"
    _array: ObjectArray = field(default_factory=lambda: _objects([]), repr=False)
    _container: _Container | None = field(default=None, repr=False)

    @property
    def operation(self) -> AppliedOperation:
        """The coordinate operation that was applied."""
        return self._provenance.operation

    @property
    def grids(self) -> tuple[GridUsage, ...]:
        """Grid files the applied operation depended on."""
        return self._provenance.grids

    @property
    def coordinate_epoch(self) -> float | None:
        """Decimal year supplied with the input, if any."""
        return self._provenance.coordinate_epoch

    @property
    def pipeline(self) -> str | None:
        """The applied PROJ pipeline definition, or None."""
        return self._provenance.pipeline

    @property
    def transformation(self) -> dict[str, Any]:
        """The provenance, written out now: it takes longer than a point does."""
        return self._provenance.metadata_json_dict()

    def __len__(self) -> int:
        return len(self._array)

    def __iter__(self) -> Iterator[GeometryResult]:
        return (self[index] for index in range(len(self)))

    def __getitem__(self, index: int) -> GeometryResult:
        return GeometryResult(
            self._array[index],
            self.source_crs,
            self.target_crs,
            self._provenance,
            self.axis_order,
        )

    def wkt(self, decimals: Decimals = None, **options: Any) -> Any:
        """WKT for each geometry."""
        return self._write("wkt", decimals, options)

    def wkb(self, decimals: Decimals = None, **options: Any) -> Any:
        """ISO WKB for each geometry."""
        return self._write("wkb", decimals, options)

    def wkb_hex(self, decimals: Decimals = None, **options: Any) -> Any:
        """ISO WKB as hex for each geometry."""
        return self._write("wkb_hex", decimals, options)

    def ewkt(self, decimals: Decimals = None, **options: Any) -> Any:
        """EWKT with the target CRS's SRID for each geometry."""
        return self._write("ewkt", decimals, options)

    def ewkb(self, decimals: Decimals = None, **options: Any) -> Any:
        """Extended WKB with the target CRS's SRID for each geometry."""
        return self._write("ewkb", decimals, options)

    def ewkb_hex(self, decimals: Decimals = None, **options: Any) -> Any:
        """Extended WKB as hex with the target CRS's SRID for each geometry."""
        return self._write("ewkb_hex", decimals, options)

    def geojson(self, decimals: Decimals = None, **options: Any) -> Any:
        """A GeoJSON geometry object for each geometry."""
        return self._write("geojson", decimals, options)

    def esrijson(self, decimals: Decimals = None, **options: Any) -> Any:
        """An Esri JSON geometry for each geometry."""
        return self._write("esrijson", decimals, options)

    def _write(self, format: Format, decimals: Decimals, options: Any) -> Any:
        written = _encode(
            self._array,
            format,
            crs=self.target_crs,
            decimals=decimals,
            axis_order=self.axis_order,
            **options,
        )
        if self._container is None:
            return written
        return self._container.wrap(written, geometries=False, crs=None)


@dataclass(frozen=True, slots=True)
class _Container:
    """What a batch of geometries came in, to give results back in it."""

    kind: Literal["list", "array", "series", "geoseries"]
    index: Any = None
    name: Any = None
    series_type: Any = None

    def wrap(self, values: Sequence[Any], *, geometries: bool, crs: Any) -> Any:
        if self.kind == "list":
            return list(values)
        array = np.empty(len(values), dtype=object)
        for index, value in enumerate(values):
            array[index] = value
        if self.kind == "array":
            return array
        if self.kind == "geoseries" and geometries:
            return self.series_type(array, index=self.index, crs=crs, name=self.name)
        import pandas as pd

        return pd.Series(array, index=self.index, name=self.name, dtype=object)


def _transform(
    transformation: Transformation,
    values: object,
    *,
    single: bool,
    coordinate_epoch: float | None,
    axis_order: AxisOrder,
    densify: float | None,
    max_source_step: float | None,
    max_target_step: float | None,
    max_longitude_step: float | None,
    max_latitude_step: float | None,
    error_metric: ErrorMetric,
    max_error: float | None,
    max_vertices: int | None,
    max_refinements: int,
    segments: Segments,
    antimeridian: Antimeridian | None,
    orient: Orientation | None,
    srid_authority: str,
    esri_rings: EsriRings = "strict",
) -> GeometryResult | GeometryResults:
    """Transform one geometry or a batch, for the methods of ``Transformation``."""
    _require_choice("axis_order", axis_order, _AXIS_ORDERS)
    _require_choice("segments", segments, SEGMENTS)
    _require_choice("esri_rings", esri_rings, ESRI_RINGS)
    budget = Refinement(
        max_error,
        max_vertices,
        max_refinements,
        wrap_longitude=antimeridian is not None,
        max_source_step=max_source_step,
        max_target_step=max_target_step,
        max_longitude_step=max_longitude_step,
        max_latitude_step=max_latitude_step,
        error_metric=error_metric,
    )
    budget.validate_target(transformation.target_crs)
    if (budget.adaptive or max_source_step is not None) and segments != "straight":
        raise ValueError("max_error and step limits require segments='straight'")
    if max_source_step is not None:
        if densify is not None:
            raise ValueError("specify only one of max_source_step and densify")
        densify = max_source_step
    if antimeridian is not None:
        _require_choice("antimeridian", antimeridian, ANTIMERIDIANS)
    if orient is not None:
        _require_choice("orient", orient, _ORIENTATIONS)
    if segments == "geodesic" and densify is None:
        raise ValueError(
            "segments='geodesic' draws geodesics with densify, the longest "
            "segment in metres along the ellipsoid"
        )
    source = transformation.source_crs
    target = transformation.target_crs
    container: _Container | None = None
    stated_all: CoordinateReferenceSystem | None = None
    if single:
        items: list[object] = [values]
    else:
        items, container, stated_all = _items(values)
    geometries, stated, already_xy = _read_all(
        items,
        srid_authority,
        crs=source,
        esri_rings=esri_rings,
        axis_order=axis_order,
        order_crs=source if axis_order == "crs" else None,
    )
    _require_source(stated, source)
    if stated_all is not None and not matches_source_crs(stated_all, source):
        raise GeometryError(
            f"the GeoSeries is in {label(stated_all)}, but the transformation "
            f"is from {label(source)}"
        )
    if axis_order == "crs":
        need_perm = np.flatnonzero(~already_xy)
        if len(need_perm):
            geometries[need_perm] = _permute(geometries[need_perm], source, True)
    projected: list[tuple[NDArray[np.intp], FloatArray, ArrayTransformationResult]] = []
    originals: dict[int, shapely.Geometry] = {}
    if max_vertices is not None or budget.adaptive or max_source_step is not None:
        budget.reserve_input(int(shapely.get_num_coordinates(geometries).sum()))
    if antimeridian == "split" and target.crs.is_projected and source.is_geographic:
        info = _geographic_axis_info(source)
        if info is not None:
            before = geometries
            if segments == "geodesic":
                # A planar cut first would pin the geodesic to the wrong latitude.
                geometries = _continuous_geodesics(geometries, info, source)
                if geometries is not before and budget.max_vertices is not None:
                    budget.reserve(
                        int(shapely.get_num_coordinates(geometries).sum()) - budget.used
                    )
                geometries = _densify(
                    geometries,
                    densify,
                    segments,
                    transformation,
                    coordinate_epoch,
                    budget,
                    projected,
                    originals,
                )
                densify = None
            _split_projection_seam(
                geometries,
                transformation,
                info,
                coordinate_epoch,
                originals,
                before,
                budget,
            )
    if (
        antimeridian is not None
        and budget.max_vertices is not None
        and _geographic_axis_info(target) is not None
    ):
        budget.set_replaceable(_polygon_duplicate_rows(geometries))
    before_densify = geometries
    if densify is not None or budget.adaptive:
        geometries = _densify(
            geometries,
            densify,
            segments,
            transformation,
            coordinate_epoch,
            budget,
            projected,
            originals,
        )
    if projected:
        moved, provenance = _apply_refined(
            transformation, geometries, coordinate_epoch, projected
        )
    else:
        moved, provenance = _apply(
            transformation, geometries, coordinate_epoch, originals
        )
    if antimeridian is not None:
        moved = _wrap(
            moved,
            geometries,
            before_densify,
            densify,
            transformation,
            coordinate_epoch,
            antimeridian,
            budget,
        )
    budget.set_replaceable(0)
    if budget.max_vertices is not None:
        budget.check(int(shapely.get_num_coordinates(moved).sum()))
    if orient is not None:
        moved = shapely.orient_polygons(moved, exterior_cw=orient == "cw")
    # Kept for what it says of the transformation, not for its positions,
    # which the geometries hold.
    provenance = replace(
        provenance, columns=tuple(np.empty(0) for _ in provenance.columns)
    )
    if single:
        return GeometryResult(moved[0], source, target, provenance, axis_order)
    assert container is not None
    return GeometryResults(
        container.wrap(list(moved), geometries=True, crs=target.crs),
        source,
        target,
        provenance,
        axis_order,
        moved,
        container,
    )


def _validate_source(
    geometries: ObjectArray,
    members: NDArray[np.intp],
    source: CoordinateReferenceSystem,
) -> None:
    """Validate before clipping can remove or relocate an original vertex."""
    rows = shapely.get_coordinates(geometries[members])
    try:
        _require_in_range(source, tuple(rows.T))
    except TransformationFailedError as error:
        if error.point is None:
            raise
        path = _locate(geometries, members, error.point)
        raise relocated(error, path) from error


def _seam_candidates(geometries: ObjectArray) -> NDArray[np.intp]:
    """Lines, polygons and collections that can contain either."""
    return np.flatnonzero(np.isin(shapely.get_type_id(geometries), (1, 3, 5, 6, 7)))


def _continuous_geodesics(
    geometries: ObjectArray,
    info: tuple[int, float, float],
    source: CoordinateReferenceSystem,
) -> ObjectArray:
    """Put line and ring endpoints on the same sheet as their geodesic samples."""
    col, half, pole = info
    members = _seam_candidates(geometries)
    if not len(members):
        return geometries
    bounds = shapely.bounds(geometries[members])
    wide = members[bounds[:, col + 2] - bounds[:, col] > half]
    if not len(wide):
        return geometries

    _validate_source(geometries, wide, source)
    out = geometries.copy()
    group = geometries[wide]
    continuous = _cut_direct(_swap_axes(group) if col else group, "unwrap", half, pole)
    out[wide] = _swap_axes(continuous) if col else continuous
    return out


def _split_projection_seam(
    geometries: ObjectArray,
    transformation: Transformation,
    info: tuple[int, float, float],
    epoch: float | None,
    originals: dict[int, shapely.Geometry],
    before: ObjectArray,
    budget: Refinement,
) -> None:
    """Split unwrapped lines and polygons, probing the operation only once."""
    col, half, _ = info
    indices = _seam_candidates(geometries)
    if not len(indices):
        return
    bounds = shapely.bounds(geometries[indices])
    center, limit, datum = _projection_window(transformation, info, epoch)
    if datum is not None and datum.displacement is not None:
        latitude = np.maximum(np.abs(bounds[:, 1 - col]), np.abs(bounds[:, 3 - col]))
        candidates = datum.candidates(
            bounds[:, col], bounds[:, col + 2], latitude, info[2]
        )
        elevated = np.flatnonzero(~candidates & shapely.has_z(geometries[indices]))
        if len(elevated):
            xyz, owner = shapely.get_coordinates(
                geometries[indices[elevated]], include_z=True, return_index=True
            )
            candidates[elevated[owner[np.abs(xyz[:, 2]) > _HELMERT_HEIGHT_LIMIT]]] = (
                True
            )
        outside = indices[candidates]
    elif datum is not None:
        outside = indices
    else:
        outside = indices[
            (bounds[:, col] < center - limit) | (bounds[:, col + 2] > center + limit)
        ]
    if not len(outside):
        return
    seam: float | None = None
    checked = False

    def split_member(geom: shapely.Geometry) -> shapely.Geometry:
        nonlocal seam, checked
        if isinstance(
            geom,
            shapely.GeometryCollection | shapely.MultiPolygon | shapely.MultiLineString,
        ):
            members = list(geom.geoms)
            updated = [split_member(part) for part in members]
            if all(a is b for a, b in zip(members, updated, strict=True)):
                return geom
            if isinstance(geom, shapely.MultiLineString):
                return cast(
                    "shapely.MultiLineString",
                    shapely.multilinestrings(shapely.get_parts(updated)),
                )
            if isinstance(geom, shapely.MultiPolygon):
                return cast(
                    "shapely.MultiPolygon",
                    shapely.multipolygons(shapely.get_parts(updated)),
                )
            return shapely.GeometryCollection(updated)
        if not isinstance(geom, shapely.Polygon | shapely.LineString) or isinstance(
            geom, shapely.LinearRing
        ):
            return geom
        limits = geom.bounds
        if geom.is_empty:
            return geom
        low, high = limits[col], limits[col + 2]
        relative = None
        if datum is not None:
            vertices = shapely.get_coordinates(
                geom, include_z=bool(shapely.has_z(geom))
            )
            relative = vertices[:, col] - datum.offsets(vertices)
            low, high = relative.min(), relative.max()
        if not (low < center - limit or high > center + limit):
            return geom
        offsets, touches = _sheet_offsets(
            np.array([low - center]), np.array([high - center]), half, limit
        )
        offset = offsets[0]
        has_z = bool(shapely.has_z(geom))
        if not checked and (touches[0] or np.isnan(offset)):
            vertex = shapely.get_coordinates(geom, include_z=has_z)[0]
            seam = _projection_seam(
                transformation, vertex, info, epoch, center, limit, datum
            )
            if seam is not None and datum is not None:
                budget.follow_seam = datum.follow
            checked = True
        if np.isfinite(offset):
            has_m = bool(shapely.has_m(geom))
            rows = shapely.get_coordinates(geom, include_z=has_z, include_m=has_m)
            if touches[0] and seam is not None and seam < half:
                lon = rows[:, col] if relative is None else relative
                rows[:, col] += _seam_adjustment(lon - center - offset, seam)
            rows[:, col] -= offset
            return cast(
                "shapely.Geometry", _replace(_objects([geom]), rows, has_z, has_m)[0]
            )
        if seam is None:
            return geom
        if isinstance(geom, shapely.Polygon):
            return _split_unwrapped_polygon(geom, info, center, seam, datum, budget)
        has_m = bool(shapely.has_m(geom))
        rows = shapely.get_coordinates(geom, include_z=has_z, include_m=has_m)
        pieces = _split_unwrapped_path(
            rows, info, center, seam, datum, budget, has_m=has_m
        )
        return _polyline_geometry(
            np.vstack(pieces),
            _offsets([len(piece) for piece in pieces]),
            has_z=has_z,
            has_m=has_m,
        )

    for index in outside:
        _validate_source(geometries, np.array([index]), transformation.source_crs)
        updated = split_member(geometries[index])
        if updated is not geometries[index]:
            originals[int(index)] = before[index]
            geometries[index] = updated


def _items(
    values: object,
) -> tuple[list[object], _Container, CoordinateReferenceSystem | None]:
    """The values of a batch, the container they came in, and a CRS it states."""
    if isinstance(values, str | bytes | bytearray | Mapping | shapely.Geometry):
        raise TypeError(
            "transform_geometries takes a sequence, array or Series of "
            "geometries; transform one geometry with transform_geometry"
        )
    series = getattr(sys.modules.get("pandas"), "Series", None)
    if series is not None and isinstance(values, series):
        stated = None
        kind: Literal["series", "geoseries"] = "series"
        if type(values).__module__.split(".")[0] == "geopandas":
            kind = "geoseries"
            crs = getattr(values, "crs", None)
            if crs is not None:
                stated = CoordinateReferenceSystem.from_user_input(crs)
        container = _Container(kind, values.index, values.name, type(values))
        items = [
            None if _missing(item) else item for item in values.to_numpy(dtype=object)
        ]
        return items, container, stated
    if isinstance(values, np.ndarray):
        if values.ndim != 1:
            raise ValueError(
                f"an array of geometries is one-dimensional, not {values.ndim}"
            )
        return list(values), _Container("array"), None
    try:
        items = list(cast("Sequence[object]", values))
    except TypeError:
        raise TypeError(
            "transform_geometries takes a sequence, array or Series of "
            f"geometries, not {type(values).__name__}"
        ) from None
    return items, _Container("list"), None


def _missing(value: object) -> bool:
    """Whether a Series holds no geometry here: None, NaN or ``pd.NA``."""
    import pandas as pd

    if value is None or value is pd.NA:
        return True
    return isinstance(value, float) and math.isnan(value)


def _read_all(
    items: Sequence[object],
    srid_authority: str,
    *,
    crs: CoordinateReferenceSystem | None = None,
    esri_rings: EsriRings = "strict",
    axis_order: AxisOrder = "xy",
    order_crs: CoordinateReferenceSystem | None = None,
) -> tuple[ObjectArray, list[tuple[int, CoordinateReferenceSystem]], NDArray[np.bool_]]:
    """Read a batch, each encoding in one Shapely call.

    A batch that fails is read again item by item, which names the first item
    that fails, and how, as reading it alone does.
    """
    srids = _Srids(srid_authority)
    spatial_refs = _SpatialReferences()
    try:
        batch = _read_batch(
            items,
            srids,
            spatial_refs,
            crs=crs,
            esri_rings=esri_rings,
            axis_order=axis_order,
            order_crs=order_crs,
        )
    except Exception:
        # Whatever failed, the item-by-item read below raises it, named.
        batch = None
    if batch is not None:
        return batch
    geometries: list[shapely.Geometry | None] = []
    stated: list[tuple[int, CoordinateReferenceSystem]] = []
    seen_crs: set[int] = set()
    already_xy = np.zeros(len(items), dtype=np.bool_)
    for index, item in enumerate(items):
        try:
            geometry, item_crs, item_xy = _read(
                item,
                None,
                srids,
                crs=crs,
                esri_rings=esri_rings,
                axis_order=axis_order,
                order_crs=order_crs,
                spatial_refs=spatial_refs,
            )
        except (GeometryError, TypeError) as error:
            raise type(error)(f"geometry {index}: {error}") from error
        geometries.append(geometry)
        if item_crs is not None:
            crs_id = id(item_crs)
            if crs_id not in seen_crs:
                seen_crs.add(crs_id)
                stated.append((index, item_crs))
        already_xy[index] = item_xy
    return _objects(geometries), stated, already_xy


def _read_batch(
    items: Sequence[object],
    srids: _Srids,
    spatial_refs: _SpatialReferences,
    *,
    crs: CoordinateReferenceSystem | None = None,
    esri_rings: EsriRings = "strict",
    axis_order: AxisOrder = "xy",
    order_crs: CoordinateReferenceSystem | None = None,
) -> tuple[ObjectArray, list[tuple[int, CoordinateReferenceSystem]], NDArray[np.bool_]]:
    """:func:`_read_all` for a batch: one Shapely call per encoding."""
    count = len(items)
    geometries: ObjectArray | None = None
    # The SRID each item states, by its encoding or its geometry; 0 for none.
    srid: NDArray[np.int64] | NDArray[np.int32] = np.zeros(count, dtype=np.int64)
    already_xy = np.zeros(count, dtype=np.bool_)
    from_geometry: list[int] = []
    wkb_at: list[int] = []
    wkb: list[bytes | str] = []
    wkt_at: list[int] = []
    wkt: list[str] = []
    pt2_at: list[int] = []
    pt2: list[tuple[float, float]] = []
    pt3_at: list[int] = []
    pt3: list[tuple[float, float, float]] = []
    stated: list[tuple[int, CoordinateReferenceSystem]] = []
    seen_crs: set[int] = set()
    xy_order = axis_order == "xy"
    isfinite = math.isfinite
    geometry_type = shapely.Geometry

    def _slot(index: int, value: shapely.Geometry | None) -> None:
        nonlocal geometries
        if geometries is None:
            geometries = np.empty(count, dtype=object)
        geometries[index] = value

    for index, item in enumerate(items):
        if item is None:
            continue
        item_type = type(item)
        if item_type is bytes:
            wkb_at.append(index)
            wkb.append(item)  # type: ignore[arg-type]
        elif item_type is dict:
            data: dict[str, Any] = item  # type: ignore[assignment]
            if data.get("type") == "Point":
                coords: Any = data.get("coordinates")
                coords_type = type(coords)
                if coords_type is list or coords_type is tuple:
                    n = len(coords)
                    if n == 2:
                        c0, c1 = coords
                        if (
                            (type(c0) is float or type(c0) is int)
                            and (type(c1) is float or type(c1) is int)
                            and c0 == c0
                            and c1 == c1
                        ):
                            pt2_at.append(index)
                            pt2.append((c0, c1))
                            continue
                    elif n == 3:
                        c0, c1, c2 = coords
                        if (
                            (type(c0) is float or type(c0) is int)
                            and (type(c1) is float or type(c1) is int)
                            and (type(c2) is float or type(c2) is int)
                            and c0 == c0
                            and c1 == c1
                            and c2 == c2
                        ):
                            pt3_at.append(index)
                            pt3.append((c0, c1, c2))
                            continue
                    elif n == 0:
                        _slot(index, shapely.Point())
                        continue
            elif (
                xy_order
                and "x" in data
                and "type" not in data
                and "curvePaths" not in data
                and "curveRings" not in data
                and data.get("m") is None
            ):
                x = data.get("x")
                y = data.get("y")
                if (type(x) is float or type(x) is int) and (
                    type(y) is float or type(y) is int
                ):
                    z = data.get("z")
                    if z is None:
                        try:
                            finite = isfinite(x) and isfinite(y)
                        except OverflowError:
                            finite = False
                        if finite:
                            sr = data.get("spatialReference")
                            if sr is not None:
                                item_crs = spatial_refs(sr)
                                if item_crs is not None:
                                    crs_id = id(item_crs)
                                    if crs_id not in seen_crs:
                                        seen_crs.add(crs_id)
                                        stated.append((index, item_crs))
                            pt2_at.append(index)
                            pt2.append((x, y))
                            continue
                    elif type(z) is float or type(z) is int:
                        try:
                            finite = isfinite(x) and isfinite(y) and isfinite(z)
                        except OverflowError:
                            finite = False
                        if finite:
                            sr = data.get("spatialReference")
                            if sr is not None:
                                item_crs = spatial_refs(sr)
                                if item_crs is not None:
                                    crs_id = id(item_crs)
                                    if crs_id not in seen_crs:
                                        seen_crs.add(crs_id)
                                        stated.append((index, item_crs))
                            pt3_at.append(index)
                            pt3.append((x, y, z))
                            continue
            geom, item_crs, item_xy = _from_json(
                data,
                crs=crs,
                esri_rings=esri_rings,
                axis_order=axis_order,
                order_crs=order_crs,
                spatial_refs=spatial_refs,
            )
            _slot(index, geom)
            if item_crs is not None:
                crs_id = id(item_crs)
                if crs_id not in seen_crs:
                    seen_crs.add(crs_id)
                    stated.append((index, item_crs))
            already_xy[index] = item_xy
        elif item_type is str:
            text_item: str = item  # type: ignore[assignment]
            text = text_item.strip()
            if (match := _EWKT.match(text)) is not None:
                srid[index] = int(match.group(1))
                if srid[index] < 0:
                    raise GeometryError(f"an SRID is not negative: {srid[index]}")
                wkt_at.append(index)
                wkt.append(match.group(2))
            elif text.startswith("{"):
                geom, item_crs, item_xy = _detect(
                    item,
                    srids,
                    crs=crs,
                    esri_rings=esri_rings,
                    axis_order=axis_order,
                    order_crs=order_crs,
                    spatial_refs=spatial_refs,
                )
                _slot(index, geom)
                if item_crs is not None:
                    crs_id = id(item_crs)
                    if crs_id not in seen_crs:
                        seen_crs.add(crs_id)
                        stated.append((index, item_crs))
                already_xy[index] = item_xy
            elif _HEX.match(text) and not len(text) % 2:
                wkb_at.append(index)
                wkb.append(text)
            else:
                wkt_at.append(index)
                wkt.append(text)
        elif isinstance(item, geometry_type):
            _slot(index, item)
            from_geometry.append(index)
        elif isinstance(item, bytes | bytearray | memoryview):
            wkb_at.append(index)
            wkb.append(bytes(item))
        else:
            geom, item_crs, item_xy = _detect(
                item,
                srids,
                crs=crs,
                esri_rings=esri_rings,
                axis_order=axis_order,
                order_crs=order_crs,
                spatial_refs=spatial_refs,
            )
            _slot(index, geom)
            if item_crs is not None:
                crs_id = id(item_crs)
                if crs_id not in seen_crs:
                    seen_crs.add(crs_id)
                    stated.append((index, item_crs))
            already_xy[index] = item_xy

    if from_geometry:
        assert geometries is not None
        _reject_curved(geometries[from_geometry])
    if wkb:
        parsed_wkb = shapely.from_wkb(np.array(wkb, dtype=object))
        _reject_curved(parsed_wkb)
        if len(wkb) == count:
            geometries = parsed_wkb
            srid = shapely.get_srid(geometries)
        else:
            if geometries is None:
                geometries = np.empty(count, dtype=object)
            geometries[wkb_at] = parsed_wkb
            from_geometry.extend(wkb_at)
    if wkt:
        parsed_wkt = shapely.from_wkt(np.array(wkt, dtype=object))
        _reject_curved(parsed_wkt)
        if len(wkt) == count:
            geometries = parsed_wkt
        else:
            if geometries is None:
                geometries = np.empty(count, dtype=object)
            geometries[wkt_at] = parsed_wkt
    if pt2:
        try:
            built_pt2 = cast(
                "ObjectArray", shapely.points(np.asarray(pt2, dtype=np.float64))
            )
        except OverflowError as error:
            raise GeometryError(f"not a GeoJSON geometry: {error}") from error
        if len(pt2) == count:
            geometries = built_pt2
        else:
            if geometries is None:
                geometries = np.empty(count, dtype=object)
            geometries[pt2_at] = built_pt2
    if pt3:
        try:
            built_pt3 = cast(
                "ObjectArray", shapely.points(np.asarray(pt3, dtype=np.float64))
            )
        except OverflowError as error:
            raise GeometryError(f"not a GeoJSON geometry: {error}") from error
        if len(pt3) == count:
            geometries = built_pt3
        else:
            if geometries is None:
                geometries = np.empty(count, dtype=object)
            geometries[pt3_at] = built_pt3
    if geometries is None:
        geometries = np.empty(count, dtype=object)
    if from_geometry:
        if len(from_geometry) == count:
            srid = shapely.get_srid(geometries)
        else:
            srid[from_geometry] = shapely.get_srid(geometries[from_geometry])
    if srid.any():
        for code in np.unique(srid).tolist():
            if code:
                item_crs = srids(int(code))
                if item_crs is not None:
                    first = int(np.argmax(srid == code))
                    stated.append((first, item_crs))
        if len(stated) > 1:
            stated.sort(key=lambda pair: pair[0])
    return geometries, stated, already_xy


def _require_source(
    stated: Sequence[tuple[int, CoordinateReferenceSystem]],
    source: CoordinateReferenceSystem,
) -> None:
    """Refuse a geometry stating a CRS other than the transformation's source."""
    checked: dict[int, bool] = {}
    for index, crs in stated:
        same = checked.get(id(crs))
        if same is None:
            same = checked[id(crs)] = matches_source_crs(crs, source)
        if not same:
            raise GeometryError(
                f"geometry {index} is in {label(crs)}, but the transformation "
                f"is from {label(source)}"
            )


def _apply(
    transformation: Transformation,
    geometries: ObjectArray,
    coordinate_epoch: float | None,
    originals: dict[int, shapely.Geometry] | None = None,
    parents: _Origins | None = None,
) -> tuple[ObjectArray, ArrayTransformationResult]:
    """Transform each group in the private coordinate buffer returned by Shapely."""
    units, origins = _split(geometries)
    locations = origins
    if parents is not None:
        locations = (
            parents
            if origins is None
            else [(parents[i][0], parents[i][1] + path) for i, path in origins]
        )
    moved = units.copy()
    provenance: ArrayTransformationResult | None = None
    for has_z, has_m, members in _groups(units):
        group = units[members]
        coordinates = shapely.get_coordinates(group, include_z=has_z, include_m=has_m)
        if not len(coordinates):
            continue
        width = 3 if has_z else 2
        result = _transform_rows(
            transformation,
            coordinates[:, :width],
            coordinate_epoch,
            units,
            members,
            locations,
            originals,
        )
        moved[members] = _replace(group, coordinates, has_z, has_m)
        provenance = provenance or result
    if provenance is None:
        provenance = _provenance(transformation, coordinate_epoch)
    return shapely.set_srid(_join(geometries, moved, origins), 0), provenance


def _provenance(
    transformation: Transformation, coordinate_epoch: float | None
) -> ArrayTransformationResult:
    """The provenance of geometries without a position to transform.

    That of an empty batch of positions of two values or of three, whichever
    the transformation takes, the source CRS's own number first: a target with
    a height refuses positions of two values, but there are none to refuse.

    Raises:
        What an empty batch of the source CRS's own number of values raises,
        if neither is taken; a missing epoch, say, at once.
    """
    dimension = transformation.source_crs.dimension
    natural = 3 if dimension == 1 else dimension
    errors: list[Exception] = []
    for width in (natural, 2 if natural == 3 else 3):
        try:
            return probe(transformation, width, coordinate_epoch)
        except (TransformationFailedError, ValueError) as error:
            errors.append(error)
    raise errors[0]


def _transform_rows(
    transformation: Transformation,
    rows: FloatArray,
    coordinate_epoch: float | None,
    geometries: ObjectArray,
    members: NDArray[np.intp],
    origins: _Origins | None = None,
    originals: dict[int, shapely.Geometry] | None = None,
) -> ArrayTransformationResult:
    """Transform rows in place, resolving geometry ownership only on failure."""
    start = 0
    try:
        for result in vertex_batches(
            transformation,
            rows,
            coordinate_epoch,
            lambda row: _locate(
                geometries, members, row, origins, originals, transformation.source_crs
            ),
        ):
            stop = start + result.count
            for axis, column in enumerate(result.columns):
                rows[start:stop, axis] = column
            start = stop
        return result
    except ValueError as error:
        if isinstance(error, GeodesyError):
            raise
        first = int(members[0]) if origins is None else origins[int(members[0])][0]
        raise ValueError(f"geometry {first}: {error}") from error


def _locate(
    geometries: ObjectArray,
    members: NDArray[np.intp],
    row: int,
    origins: _Origins | None = None,
    originals: dict[int, shapely.Geometry] | None = None,
    crs: CoordinateReferenceSystem | None = None,
) -> str:
    """Where position ``row`` is: its geometry, part, ring and vertex."""
    ends = np.cumsum(shapely.get_num_coordinates(geometries[members]), dtype=np.intp)
    member = int(np.searchsorted(ends, row, side="right"))
    owner = int(members[member])
    local = row - (int(ends[member - 1]) if member else 0)
    steps = _steps(geometries[owner], local)
    index, path = (owner, ()) if origins is None else origins[owner]
    if originals and index in originals:
        leaf = geometries[owner]
        for name, number in steps:
            if name == "part":
                leaf = leaf.geoms[number]
        if isinstance(leaf, shapely.LineString | shapely.Polygon):
            position = shapely.get_coordinates(geometries[owner])[local]
            return _seam_path(originals[index], index, position, crs, False)
    return ", ".join(
        [
            f"geometry {index}",
            *(f"part {number}" for number in path),
            *(f"{name} {n}" for name, n in steps),
        ]
    )


def _seam_path(
    geometry: shapely.Geometry,
    index: int,
    position: FloatArray,
    crs: CoordinateReferenceSystem | None,
    midpoint: bool,
) -> str:
    """Recover original ring ownership only on failure, before any GEOS reordering."""
    info = _geographic_axis_info(crs)
    assert info is not None
    lines = _objects(list(_lines(geometry)))
    offsets = np.cumsum(shapely.get_num_coordinates(lines), dtype=np.int64)
    row, inserted = _source_vertex(
        shapely.get_coordinates(lines), offsets[:-1], position, info
    )
    line = int(np.searchsorted(offsets, row, side="right"))
    vertex = row - (int(offsets[line - 1]) if line else 0)
    path = list(_line_paths(geometry, f"geometry {index}"))[line]
    return f"{path}, vertex {vertex}" + (
        ", inserted seam position" if inserted and not midpoint else ""
    )


def _steps(geometry: shapely.Geometry, index: int) -> list[tuple[str, int]]:
    """The part, ring and vertex position ``index`` of ``geometry`` is."""
    if isinstance(geometry, shapely.Polygon):
        rings = [geometry.exterior, *geometry.interiors]
        for number, ring in enumerate(rings):
            count = shapely.get_num_coordinates(ring)
            if index < count:
                return [("ring", number), ("vertex", index)]
            index -= count
    elif isinstance(geometry, shapely.geometry.base.BaseMultipartGeometry):
        for number, part in enumerate(geometry.geoms):
            count = shapely.get_num_coordinates(part)
            if index < count:
                return [("part", number), *_steps(part, index)]
            index -= count
    return [("vertex", index)]


def _groups(
    geometries: ObjectArray,
) -> Iterator[tuple[bool, bool, NDArray[np.intp]]]:
    """Indices of the geometries with and without z and m, group by group."""
    present = ~shapely.is_missing(geometries)
    with_z = shapely.has_z(geometries)
    with_m = shapely.has_m(geometries)
    for has_z in (False, True):
        for has_m in (False, True):
            members = np.flatnonzero(present & (with_z == has_z) & (with_m == has_m))
            if len(members):
                yield has_z, has_m, members


def _replace(
    geometries: ObjectArray, coordinates: FloatArray, has_z: bool, has_m: bool
) -> ObjectArray:
    """``geometries`` with new coordinates: x, y, then z and m as they have them."""
    if not has_m:
        replaced = geometries.copy()
        shapely.set_coordinates(replaced, coordinates)
        return replaced
    out: list[shapely.Geometry] = []
    start = 0
    for geometry in geometries:
        count = int(shapely.get_num_coordinates(geometry))
        wkb = shapely.to_wkb(geometry, flavor="iso", output_dimension=4, byte_order=1)
        rewritten = replace_coordinates(
            wkb, coordinates[start : start + count], has_z=has_z, has_m=has_m
        )
        out.append(shapely.from_wkb(rewritten))
        start += count
    return shapely.set_srid(_objects(out), shapely.get_srid(geometries))


def _map_coordinates(geometries: ObjectArray, change: Any) -> ObjectArray:
    """``geometries`` with ``change(coordinates, has_z, has_m)`` applied."""
    units, origins = _split(geometries)
    out = units.copy()
    for has_z, has_m, members in _groups(units):
        coordinates = shapely.get_coordinates(
            units[members], include_z=has_z, include_m=has_m
        )
        if len(coordinates):
            out[members] = _replace(
                units[members], change(coordinates, has_z, has_m), has_z, has_m
            )
    return _join(geometries, out, origins)


# For each unit _split gives: the geometry it belongs to, and its part path there.
type _Origins = list[tuple[int, tuple[int, ...]]]


def _uniform(geometry: shapely.Geometry | None) -> bool:
    """Whether every member of a collection has z and m alike, at any depth."""
    if not isinstance(geometry, shapely.geometry.base.BaseMultipartGeometry):
        return True
    parts = [part for part in geometry.geoms if not part.is_empty]
    kinds = {(bool(shapely.has_z(part)), bool(shapely.has_m(part))) for part in parts}
    return len(kinds) <= 1 and all(_uniform(part) for part in parts)


def _all_uniform(multipart: ObjectArray) -> bool:
    """:func:`_uniform` for every geometry of ``multipart``, all of them multipart.

    The members of a multipoint, multilinestring or multipolygon are not
    multipart, so theirs are compared in one pass; a geometry collection's
    members may be, and are walked.
    """
    collections = shapely.get_type_id(multipart) == 7
    parts, owners = shapely.get_parts(multipart[~collections], return_index=True)
    filled = ~shapely.is_empty(parts)
    parts, owners = parts[filled], owners[filled]
    key = 2 * shapely.has_z(parts).astype(np.intp) + shapely.has_m(parts)
    # A geometry's parts are consecutive, so alike when each is like the next.
    if (key[1:] != key[:-1])[owners[1:] == owners[:-1]].any():
        return False
    return all(_uniform(geometry) for geometry in multipart[collections])


def _units(
    geometry: shapely.Geometry, path: tuple[int, ...] = ()
) -> Iterator[tuple[tuple[int, ...], shapely.Geometry]]:
    if not isinstance(
        geometry, shapely.geometry.base.BaseMultipartGeometry
    ) or _uniform(geometry):
        yield path, geometry
        return
    for number, part in enumerate(geometry.geoms):
        yield from _units(part, (*path, number))


def _split(geometries: ObjectArray) -> tuple[ObjectArray, _Origins | None]:
    """Geometries whose members differ in z or m, split into members that do not.

    GEOS lets a collection hold, say, a 2D point beside a 3D one, but a
    geometry's coordinates are read and written with one width throughout.
    """
    multipart = np.flatnonzero(shapely.get_type_id(geometries) >= 4)
    if _all_uniform(geometries[multipart]):
        return geometries, None
    units: list[shapely.Geometry | None] = []
    origins: _Origins = []
    for index, geometry in enumerate(geometries):
        for path, unit in _units(geometry) if geometry is not None else [((), None)]:
            units.append(unit)
            origins.append((index, path))
    return _objects(units), origins


def _multipart(
    geometry: BaseMultipartGeometry, parts: list[shapely.Geometry | None]
) -> shapely.Geometry:
    """Shapely's vector constructors retain empty members that classes refuse."""
    if isinstance(geometry, shapely.MultiPoint):
        return cast("shapely.Geometry", shapely.multipoints(parts))
    if isinstance(geometry, shapely.MultiPolygon):
        return cast("shapely.Geometry", shapely.multipolygons(parts))
    if isinstance(geometry, shapely.MultiLineString):
        return cast("shapely.Geometry", shapely.multilinestrings(parts))
    return shapely.geometrycollections(parts)


def _join(
    geometries: ObjectArray, units: ObjectArray, origins: _Origins | None
) -> ObjectArray:
    """The geometries :func:`_split` split, rebuilt from their changed units."""
    if origins is None:
        return units
    parts = iter(units)

    def rebuilt(geometry: shapely.Geometry | None) -> shapely.Geometry | None:
        if not isinstance(
            geometry, shapely.geometry.base.BaseMultipartGeometry
        ) or _uniform(geometry):
            return cast("shapely.Geometry | None", next(parts))
        members = [rebuilt(part) for part in geometry.geoms]
        return _multipart(geometry, members)

    out = [rebuilt(geometry) for geometry in geometries]
    return shapely.set_srid(_objects(out), shapely.get_srid(geometries))


def _permute(
    geometries: ObjectArray, crs: CoordinateReferenceSystem, to_values: bool
) -> ObjectArray:
    """Reorder coordinates between a CRS's declared order and value order."""

    def change(coordinates: FloatArray, has_z: bool, has_m: bool) -> FloatArray:
        width = 3 if has_z else 2
        columns = axis_permutation(crs, width, to_values=to_values)
        # An M value stays last.
        columns += range(width, coordinates.shape[1])
        return np.ascontiguousarray(coordinates[:, columns])

    return _map_coordinates(geometries, change)


def _apply_refined(
    transformation: Transformation,
    geometries: ObjectArray,
    epoch: float | None,
    projected: list[tuple[NDArray[np.intp], FloatArray, ArrayTransformationResult]],
) -> tuple[ObjectArray, ArrayTransformationResult]:
    """Reuse refined line and ring coordinates; only points still need projection."""
    remaining = geometries.copy()
    for members, _, _ in projected:
        remaining[members] = None
    provenance = projected[0][2]
    if shapely.get_num_coordinates(remaining).any():
        moved, _ = _apply(transformation, remaining, epoch)
    else:
        moved = remaining
    for members, rows, _ in projected:
        group = geometries[members]
        if not np.any(shapely.get_type_id(group) == 7) and not (
            rows.shape[1] == 3 and np.isnan(rows[:, 2]).any()
        ):
            moved[members] = _replace(group, rows, rows.shape[1] == 3, False)
            continue
        # Collections can interleave measured points and lines of different widths.
        points = _project_points(transformation, group, members, epoch)
        cursor = 0
        for index in members:
            pieces = []
            for line in _lines(geometries[index]):
                stop = cursor + int(shapely.get_num_coordinates(line))
                pieces.append(rows[cursor:stop, : 3 if shapely.has_z(line) else 2])
                cursor = stop

            moved[index] = _rebuilt(
                geometries[index],
                iter(pieces),
                points,
            )
    return shapely.set_srid(moved, 0), provenance


def _project_points(
    transformation: Transformation,
    group: ObjectArray,
    members: NDArray[np.intp],
    epoch: float | None,
) -> Iterator[shapely.Geometry]:
    """Project point members in reconstruction order, preserving failure paths."""

    def points(
        geom: shapely.Geometry, path: tuple[int, ...]
    ) -> Iterator[tuple[shapely.Geometry, tuple[int, ...]]]:
        if isinstance(geom, shapely.GeometryCollection):
            for i, part in enumerate(geom.geoms):
                yield from points(part, (*path, i))
        elif isinstance(geom, shapely.Point | shapely.MultiPoint) and not geom.is_empty:
            yield geom, path

    items = (
        (point, (int(index), path))
        for index, geom in zip(members, group, strict=True)
        for point, path in points(geom, ())
    )
    for block in batched(items, VERTEX_CHUNK, strict=False):
        values, parents = zip(*block, strict=True)
        moved, _ = _apply(
            transformation, _objects(values), epoch, parents=list(parents)
        )
        yield from moved


def _densify(
    geometries: ObjectArray,
    length: float | None,
    segments: Segments,
    transformation: Transformation,
    coordinate_epoch: float | None,
    budget: Refinement,
    projected: list[tuple[NDArray[np.intp], FloatArray, ArrayTransformationResult]],
    originals: dict[int, shapely.Geometry],
) -> ObjectArray:
    """``geometries`` with vertices inserted along their segments.

    Straight segments too go through :func:`densify_rows`, as a GeoJSON
    document's do, so either gets the same vertices. GEOS's own segmentize
    buffers an invalid polygon into another geometry, and crashes on a
    multipart geometry with an empty part.
    """
    if length is not None:
        require_length(length)
    measured = shapely.has_m(geometries)
    if measured.any():
        kinds = shapely.get_type_id(geometries)
        candidates = geometries[measured & (kinds != 0) & (kinds != 4)]
        if any(shapely.has_m(line) for geom in candidates for line in _lines(geom)):
            raise GeometryError("lines and rings with M values cannot be densified")

    def change(
        members: NDArray[np.intp],
        rows: FloatArray,
        parts: NDArray[np.intp],
        part_has_z: NDArray[np.bool_] | None,
    ) -> tuple[FloatArray, NDArray[np.intp]]:
        original_parts = parts
        origins = None
        if length is not None:
            try:
                rows, parts, origins = densify_rows(
                    rows, parts, transformation.source_crs, length, segments, budget
                )
            except ValueError as error:
                raise GeometryError(str(error)) from error
        if not budget.adaptive:
            return rows, parts

        def locate(row: int, midpoint: bool) -> str:
            original = row if origins is None else int(origins[row])
            line = int(original_parts[original])
            vertex = original - int(np.searchsorted(original_parts, line))
            paths = (
                (int(i), path)
                for i in members
                for path in _line_paths(geometries[i], f"geometry {i}")
            )
            index, path = next(
                item for number, item in enumerate(paths) if number == line
            )
            if index in originals:
                position = rows[row, :2]
                if midpoint:
                    position = (position + rows[row + 1, :2]) / 2
                return _seam_path(
                    originals[index],
                    index,
                    position,
                    transformation.source_crs,
                    midpoint,
                )
            inserted = origins is not None and row > 0 and origins[row - 1] == original
            return f"{path}, vertex {vertex}" + (
                ", inserted position" if inserted else ""
            )

        refined, owners, moved, provenance = budget.refine(
            rows, parts, transformation, coordinate_epoch, locate, part_has_z
        )
        projected.append((members, moved, provenance))
        return refined, owners

    return _with_lines(geometries, change)


def _line_paths(geometry: shapely.Geometry, path: str) -> Iterator[str]:
    """Paths in the same order as _lines, computed only on a failed projection."""
    if shapely.is_empty(geometry):
        return
    if isinstance(geometry, shapely.LineString):
        yield path
    elif isinstance(geometry, shapely.Polygon):
        for ring in range(1 + len(geometry.interiors)):
            yield f"{path}, ring {ring}"
    elif isinstance(geometry, shapely.geometry.base.BaseMultipartGeometry):
        for index, part in enumerate(geometry.geoms):
            yield from _line_paths(part, f"{path}, part {index}")


def _with_lines(
    geometries: ObjectArray,
    change: Callable[
        [NDArray[np.intp], FloatArray, NDArray[np.intp], NDArray[np.bool_] | None],
        tuple[FloatArray, Any],
    ],
) -> ObjectArray:
    """``geometries`` with the positions of each line and ring changed by ``change``.

    ``change`` takes the geometry indices, the positions of lines and rings, and the
    part each is on, and gives them back, with positions inserted or not. The
    geometries of one type and dimension go through it together, as Shapely's
    ragged arrays; a linear ring, a geometry collection and a multipart
    geometry with an empty part, which Shapely cannot build back from one,
    one by one.
    """
    kinds = shapely.get_type_id(geometries)
    has_z = shapely.has_z(geometries)
    if len(geometries) == 1 and kinds[0] == shapely.GeometryType.LINESTRING:
        coords = shapely.get_coordinates(geometries, include_z=bool(has_z[0]))
        if not len(coords):
            return geometries
        dense, _ = change(
            np.zeros(1, dtype=np.intp),
            coords,
            np.zeros(len(coords), dtype=np.intp),
            None,
        )
        if len(dense) == len(coords):
            return geometries
        return shapely.set_srid(
            _objects([shapely.linestrings(dense)]), shapely.get_srid(geometries)
        )
    # Not None, which is -1, a point or a multipoint, or empty.
    lined = (kinds > 0) & (kinds != 4) & ~shapely.is_empty(geometries)
    ragged = lined & np.isin(kinds, _RAGGED)
    multipart = np.flatnonzero(ragged & (kinds >= 5))
    if len(multipart):
        parts, owners = shapely.get_parts(geometries[multipart], return_index=True)
        separate = shapely.is_empty(parts) | (
            shapely.has_z(parts) != has_z[multipart][owners]
        )
        ragged[multipart[np.unique(owners[separate])]] = False
    out = geometries

    def update(members: NDArray[np.intp], z: bool | None) -> None:
        nonlocal out
        group = geometries[members]
        change_group = partial(change, members)
        changed = (
            _changed_one_by_one(group, change_group)
            if z is None
            else _changed_lines(group, z, change_group)
        )
        if changed is group:
            return
        if out is geometries:
            out = geometries.copy()
        out[members] = shapely.set_srid(changed, shapely.get_srid(group))

    for kind in _RAGGED:
        for z in (False, True):
            members = np.flatnonzero(ragged & (kinds == kind) & (has_z == z))
            if len(members):
                update(members, z)
    rest = np.flatnonzero(lined & ~ragged)
    if len(rest):
        update(rest, None)
    return out


def _changed_lines(
    geometries: ObjectArray,
    has_z: bool,
    change: Callable[
        [FloatArray, NDArray[np.intp], NDArray[np.bool_] | None], tuple[FloatArray, Any]
    ],
) -> ObjectArray:
    """:func:`_with_lines` for geometries of one ragged type and dimension."""
    kind, coordinates, offsets = shapely.to_ragged_array(geometries, include_z=has_z)
    lines = offsets[0]
    parts = np.repeat(np.arange(len(lines) - 1, dtype=np.intp), np.diff(lines))
    rows, changed_parts = change(np.ascontiguousarray(coordinates), parts, None)
    if len(rows) == len(coordinates):
        return geometries
    sizes = np.bincount(changed_parts, minlength=len(lines) - 1)
    starts = np.concatenate([[0], np.cumsum(sizes)])
    return shapely.from_ragged_array(kind, rows, (starts, *offsets[1:]))


def _changed_one_by_one(
    geometries: ObjectArray,
    change: Callable[
        [FloatArray, NDArray[np.intp], NDArray[np.bool_] | None], tuple[FloatArray, Any]
    ],
) -> ObjectArray:
    """:func:`_with_lines` taking each geometry apart and building it again."""
    lines = [line for geometry in geometries for line in _lines(geometry)]
    if not lines:
        return geometries
    array = _objects(lines)
    has_z = shapely.has_z(array)
    rows, parts = shapely.get_coordinates(array, include_z=True, return_index=True)
    changed, changed_parts = change(rows, parts, None if has_z.all() else has_z)
    if len(changed) == len(rows):
        return geometries
    bounds = np.searchsorted(changed_parts, np.arange(len(lines) + 1))
    pieces = iter(
        [
            changed[bounds[n] : bounds[n + 1], : 3 if has_z[n] else 2]
            for n in range(len(lines))
        ]
    )
    return _objects([_rebuilt(geometry, pieces) for geometry in geometries])


def _polygon_or_line_parts(geometry: shapely.Geometry) -> Iterator[shapely.Geometry]:
    if isinstance(geometry, shapely.geometry.base.BaseMultipartGeometry):
        for part in geometry.geoms:
            yield from _polygon_or_line_parts(part)
    elif isinstance(geometry, shapely.Polygon | shapely.LineString):
        yield geometry


def _polygon_duplicate_rows(geometries: ObjectArray) -> int:
    """Consecutive duplicate XY vertices on polygon rings (dropped by polar overlay)."""
    kinds = shapely.get_type_id(geometries)
    total = 0
    poly_mask = (kinds == 3) | (kinds == 6)
    if poly_mask.any():
        rings = shapely.get_rings(shapely.get_parts(geometries[poly_mask]))
        if len(rings):
            coords, owners = shapely.get_coordinates(rings, return_index=True)
            if len(coords) >= 2:
                same = (
                    (owners[1:] == owners[:-1])
                    & (coords[1:, 0] == coords[:-1, 0])
                    & (coords[1:, 1] == coords[:-1, 1])
                )
                total += int(same.sum())
    coll_mask = kinds == 7
    if coll_mask.any():
        parts = shapely.get_parts(geometries[coll_mask])
        if len(parts):
            total += _polygon_duplicate_rows(parts)
    return total


def _lines(geometry: shapely.Geometry | None) -> Iterator[shapely.Geometry]:
    """The lines and rings of a geometry, in order, but for empty ones."""
    if geometry is None or shapely.is_empty(geometry):
        return
    if isinstance(geometry, shapely.LineString):
        yield geometry
    elif isinstance(geometry, shapely.Polygon):
        yield geometry.exterior
        yield from geometry.interiors
    elif isinstance(geometry, shapely.geometry.base.BaseMultipartGeometry):
        for part in geometry.geoms:
            yield from _lines(part)


def _rebuilt(
    geometry: shapely.Geometry | None,
    pieces: Iterator[FloatArray],
    points: Iterator[shapely.Geometry] | None = None,
) -> shapely.Geometry | None:
    """``geometry`` with its lines and rings, in order, taken from ``pieces``."""
    if geometry is None or shapely.is_empty(geometry):
        return geometry
    if isinstance(geometry, shapely.LinearRing):
        return shapely.LinearRing(next(pieces))
    if isinstance(geometry, shapely.LineString):
        return shapely.LineString(next(pieces))
    if isinstance(geometry, shapely.Polygon):
        shell = next(pieces)
        return shapely.Polygon(shell, [next(pieces) for _ in geometry.interiors])
    if isinstance(
        geometry, shapely.geometry.base.BaseMultipartGeometry
    ) and not isinstance(geometry, shapely.MultiPoint):
        parts = [_rebuilt(part, pieces, points) for part in geometry.geoms]
        return _multipart(geometry, parts)
    return next(points) if points is not None else geometry


def _polygon_closure_seams(
    geometry: shapely.Geometry | None,
    lines: Iterator[tuple[FloatArray, NDArray[np.intp]]],
    mode: Antimeridian,
    half: float,
    full: float,
    seams: set[float],
) -> None:
    """Collect seam longitudes generated by polygon cutting or polar closure."""
    if geometry is None or shapely.is_empty(geometry):
        return
    if isinstance(geometry, shapely.LineString):
        next(lines)
        return
    if isinstance(geometry, shapely.Polygon):
        rings = [next(lines) for _ in range(1 + len(geometry.interiors))]
        outside = mode == "split" and any(
            bool((r[:, 0].min() < -half) or (r[:, 0].max() > half)) for r, _ in rings
        )
        if not outside and not any(t.any() for _, t in rings):
            return
        if mode == "split":
            seams.add(-half)
            seams.add(half)
        elif any(int(t[-1] - t[0]) != 0 for _, t in rings):
            shell_rows, shell_turns = rings[0]
            shell_lon = shell_rows[:, 0] + full * shell_turns
            s_low = float(shell_lon.min())
            s_high = (
                s_low + full
                if int(shell_turns[-1] - shell_turns[0]) != 0
                else float(shell_lon.max())
            )
            seams.add(s_low)
            seams.add(s_high)
        return
    if isinstance(
        geometry, shapely.geometry.base.BaseMultipartGeometry
    ) and not isinstance(geometry, shapely.MultiPoint):
        for part in geometry.geoms:
            _polygon_closure_seams(part, lines, mode, half, full, seams)


def _repair_shifted_lines(
    rows: FloatArray,
    source_rows: FloatArray,
    parts: NDArray[np.intp],
    turned: NDArray[np.intp],
    bounds: NDArray[np.intp],
    has_z: NDArray[np.bool_],
    owners: NDArray[np.intp],
    indices: NDArray[np.intp],
    before_refinement: ObjectArray,
    densify: float | None,
    transformation: Transformation,
    coordinate_epoch: float | None,
    mode: Antimeridian,
    extent: tuple[int, float, float],
    budget: Refinement,
) -> tuple[FloatArray, NDArray[np.intp], NDArray[np.intp]]:
    """Bisect and reproject input edges that exceeded step limits after shifting."""
    col, half, _ = extent
    full = 2 * half
    unwrapped = rows[:, :2].copy()
    unwrapped[:, 0] += full * turned
    if mode == "unwrap":
        edges = budget.failing_target_steps(unwrapped, bounds, 0)
    else:
        round_trip = rows[:, :2].copy()
        round_trip[:, 0] = unwrapped[:, 0] - full * turned
        candidates = budget.failing_target_steps(round_trip, bounds, 0)
        edges = candidates[
            (turned[candidates] == turned[candidates + 1]) & (turned[candidates] != 0)
        ]
    if not len(edges):
        return rows, turned, bounds

    before_lines = _objects(
        [line for geometry in before_refinement for line in _lines(geometry)]
    )
    before_rows, before_parts = shapely.get_coordinates(
        before_lines, include_z=True, return_index=True
    )
    before_bounds = np.searchsorted(before_parts, np.arange(len(before_lines) + 1))
    edge_parts = parts[edges]
    depths, _ = recover_edge_depths(
        edges,
        edge_parts,
        source_rows,
        bounds,
        before_rows,
        before_bounds,
        transformation.source_crs,
        densify,
        strict_source_step=budget.max_source_step is not None,
        max_refinements=budget.max_refinements,
        part_has_z=has_z,
    )
    axes = None
    if budget.max_error is not None:
        raw_axes = _geographic_horizontal_axes(transformation.target_crs)
        assert raw_axes is not None
        axes = (0, raw_axes[1], 1, raw_axes[3])

    pairs = np.column_stack((edges, edges + 1)).ravel()
    work_src = source_rows[pairs].copy()
    work_dst = np.column_stack((unwrapped[pairs], rows[pairs, 2]))
    work_raw = rows[pairs].copy()
    work_turn = turned[pairs].copy()
    owners_arr = np.repeat(np.arange(len(edges), dtype=np.intp), 2)
    edge_has_z = has_z[edge_parts]
    edge_geom = indices[owners[edge_parts]]
    left = np.arange(0, 2 * len(edges), 2, dtype=np.intp)
    levels = depths

    def project_midpoints(
        at: NDArray[np.intp],
        z_flags: NDArray[np.bool_],
        geom_ids: NDArray[np.intp],
    ) -> tuple[FloatArray, FloatArray, FloatArray, NDArray[np.intp]]:
        mid_src = 0.5 * work_src[at] + 0.5 * work_src[at + 1]
        mid_raw = np.full((len(at), 3), np.nan, dtype=np.float64)
        for selection, width in (
            (np.flatnonzero(~z_flags), 2),
            (np.flatnonzero(z_flags), 3),
        ):
            if not len(selection):
                continue
            cursor = 0

            def locate_mid(
                row: int,
                sel: NDArray[np.intp] = selection,
                gids: NDArray[np.intp] = geom_ids,
            ) -> str:
                return f"geometry {int(gids[sel[row]])}, midpoint on outgoing segment"

            for block in vertex_batches(
                transformation,
                mid_src[selection, :width],
                coordinate_epoch,
                locate_mid,
            ):
                stop = cursor + block.count
                dest = selection[cursor:stop]
                mid_raw[dest, 0] = block.columns[col]
                mid_raw[dest, 1] = block.columns[1 - col]
                if width == 3:
                    mid_raw[dest, 2] = block.columns[2]
                cursor = stop
        avg_lon = 0.5 * work_dst[at, 0] + 0.5 * work_dst[at + 1, 0]
        mid_turn = np.rint((avg_lon - mid_raw[:, 0]) / full).astype(np.intp)
        mid_dst = mid_raw.copy()
        mid_dst[:, 0] = mid_raw[:, 0] + mid_turn * full
        return mid_src, mid_dst, mid_raw, mid_turn

    cached_mid: tuple[FloatArray, FloatArray, FloatArray, NDArray[np.intp]] | None = (
        None
    )
    while len(left):
        budget.check_depth(int(levels.max()))
        budget.reserve(len(left))
        if cached_mid is not None:
            mid_src, mid_dst, mid_raw, mid_turn = cached_mid
            cached_mid = None
        else:
            mid_src, mid_dst, mid_raw, mid_turn = project_midpoints(
                left, edge_has_z, edge_geom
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
        work_turn = np.insert(work_turn, left + 1, mid_turn)
        owners_arr = np.insert(owners_arr, left + 1, owners_arr[left])
        left += np.arange(len(left))
        children = np.column_stack((left, left + 1)).ravel()
        child_levels = np.repeat(levels + 1, 2)
        child_z = np.repeat(edge_has_z, 2)
        child_geom = np.repeat(edge_geom, 2)
        if mode == "unwrap":
            delta = work_dst[children + 1, :2] - work_dst[children, :2]
        else:
            same_sheet = work_turn[children] == work_turn[children + 1]
            unw_dx = work_dst[children + 1, 0] - work_dst[children, 0]
            rt_dx = (work_dst[children + 1, 0] - full * work_turn[children + 1]) - (
                work_dst[children, 0] - full * work_turn[children]
            )
            delta = np.column_stack(
                (
                    np.where(same_sheet, rt_dx, unw_dx),
                    work_dst[children + 1, 1] - work_dst[children, 1],
                )
            )
        failed = budget.long_steps(delta, 0)
        if budget.max_error is not None:
            c_src, c_dst, c_raw, c_turn = project_midpoints(
                children, child_z, child_geom
            )
            unw_delta = work_dst[children + 1, :2] - work_dst[children, :2]
            error = c_dst[:, :2] - work_dst[children, :2] - 0.5 * unw_delta
            failed |= budget.exceeds_error(error, c_dst, axes)
            if failed.any():
                cached_mid = (
                    c_src[failed],
                    c_dst[failed],
                    c_raw[failed],
                    c_turn[failed],
                )
        left = children[failed]
        levels = child_levels[failed]
        edge_has_z = child_z[failed]
        edge_geom = child_geom[failed]

    within = owners_arr[1:] == owners_arr[:-1]
    interior = within[1:] & within[:-1]
    at = edges[owners_arr[1:-1][interior]]
    rows = np.insert(rows, at + 1, work_raw[1:-1][interior], axis=0)
    turned = np.insert(turned, at + 1, work_turn[1:-1][interior])
    added = np.bincount(parts[at], minlength=len(bounds) - 1)
    bounds = bounds.copy()
    bounds[1:] += np.cumsum(added)
    return rows, turned, bounds


def _wrap(
    moved: ObjectArray,
    geometries: ObjectArray,
    before_refinement: ObjectArray,
    densify: float | None,
    transformation: Transformation,
    coordinate_epoch: float | None,
    mode: Antimeridian,
    budget: Refinement,
) -> ObjectArray:
    """``moved`` cut at the target CRS's antimeridian where it crosses it, or unwrapped.

    ``geometries`` are the same geometries in the source CRS, which tell a
    segment that crosses the antimeridian from one going the long way round.
    """
    kinds = shapely.get_type_id(moved)
    lined = np.flatnonzero((kinds > 0) & (kinds != 4))
    if not len(lined):
        return moved
    bounds = _geographic_axis_info(transformation.target_crs)
    if bounds is None:
        return moved
    col, half, pole = bounds
    # A geometry may cross the antimeridian via a > half jump, or in split mode
    # carry already-unwrapped longitudes outside [-half, half] (e.g. a same-CRS
    # transformation of an unwrapped Esri dateline polygon).
    rows, owner = shapely.get_coordinates(moved[lined], return_index=True)
    suspect_mask = np.zeros(len(lined), dtype=np.bool_)
    if len(rows) > 1:
        jumps = (owner[1:] == owner[:-1]) & (np.abs(np.diff(rows[:, col])) > half)
        suspect_mask[owner[1:][jumps]] = True
    if mode == "split" and len(rows):
        outside = (rows[:, col] < -half) | (rows[:, col] > half)
        if outside.any():
            suspect_mask[owner[outside]] = True
    suspects = lined[np.flatnonzero(suspect_mask)]
    if not len(suspects):
        return moved
    out = moved.copy()
    active_budget = budget if budget.max_vertices is not None else None
    wrapped, closure_seams = _wrapped(
        moved[suspects],
        geometries[suspects],
        before_refinement[suspects],
        densify,
        suspects,
        transformation,
        coordinate_epoch,
        mode,
        bounds,
        active_budget,
    )
    out[suspects] = wrapped
    budget.set_replaceable(0)
    if budget.max_vertices is not None:
        budget.reserve(int(shapely.get_num_coordinates(out).sum()) - budget.used)
    if budget.has_step_limits and closure_seams:
        for local_idx, seam_xs in closure_seams.items():
            target_slice = suspects[local_idx : local_idx + 1]

            def refine_closure(
                members: NDArray[np.intp],
                positions: FloatArray,
                parts: NDArray[np.intp],
                part_has_z: NDArray[np.bool_] | None,
                seam_xs: tuple[float, ...] = seam_xs,
            ) -> tuple[FloatArray, NDArray[np.intp]]:
                x = positions[:, col]
                y = positions[:, 1 - col]
                allowed = ((y[:-1] == -pole) & (y[1:] == -pole)) | (
                    (y[:-1] == pole) & (y[1:] == pole)
                )
                for sx in seam_xs:
                    allowed |= (x[:-1] == sx) & (x[1:] == sx)
                return budget.refine_closure(positions, parts, col, allowed=allowed)

            out[target_slice] = _with_lines(out[target_slice], refine_closure)
    return out


def _wrapped(
    moved: ObjectArray,
    geometries: ObjectArray,
    before_refinement: ObjectArray,
    densify: float | None,
    indices: NDArray[np.intp],
    transformation: Transformation,
    coordinate_epoch: float | None,
    mode: Antimeridian,
    extent: tuple[int, float, float],
    budget: Refinement | None = None,
) -> tuple[ObjectArray, dict[int, tuple[float, ...]]]:
    """:func:`_wrap` for the geometries at ``indices`` needing antimeridian handling."""
    col, half, pole = extent
    lines, owners = [], []
    for index, geometry in enumerate(moved):
        for line in _lines(geometry):
            lines.append(line)
            owners.append(index)
    array = _objects(lines)
    rows, parts = shapely.get_coordinates(array, include_z=True, return_index=True)
    if col:
        rows[:, [0, 1]] = rows[:, [1, 0]]
    source = _objects([line for geometry in geometries for line in _lines(geometry)])
    source_rows = shapely.get_coordinates(source, include_z=True)
    crossing = crossings(
        rows[:, 0],
        parts,
        half,
        lambda at: middles(
            transformation, source_rows, at, coordinate_epoch, longitude_column=col
        ),
    )
    has_outside = mode == "split" and bool(
        len(rows) and ((rows[:, 0].min() < -half) or (rows[:, 0].max() > half))
    )
    if not crossing.any() and not has_outside:
        return moved, {}
    turned = turns(rows[:, 0], parts, crossing)
    bounds = np.searchsorted(parts, np.arange(len(lines) + 1))
    has_z = shapely.has_z(array)
    owner_ids = np.asarray(owners, dtype=np.intp)
    if budget is not None and budget.has_step_limits:
        rows, turned, bounds = _repair_shifted_lines(
            rows,
            source_rows,
            parts,
            turned,
            bounds,
            has_z,
            owner_ids,
            indices,
            before_refinement,
            densify,
            transformation,
            coordinate_epoch,
            mode,
            extent,
            budget,
        )
    per_line = [
        (
            rows[bounds[n] : bounds[n + 1], : 3 if has_z[n] else 2],
            turned[bounds[n] : bounds[n + 1]],
        )
        for n in range(len(lines))
    ]
    counts = np.bincount(owner_ids, minlength=len(moved))
    out = moved.copy()
    closure_seams: dict[int, tuple[float, ...]] = {}
    full = 2 * half
    start = 0
    for index, count in enumerate(counts.tolist()):
        mine = per_line[start : start + count]
        start += count
        needs_cut = any(line_turns.any() for _, line_turns in mine) or (
            mode == "split"
            and any(
                bool((r[:, 0].min() < -half) or (r[:, 0].max() > half)) for r, _ in mine
            )
        )
        if not needs_cut:
            continue
        geom = _swap_axes(moved[index : index + 1])[0] if col else moved[index]
        seams: set[float] = set()
        _polygon_closure_seams(geom, iter(mine), mode, half, full, seams)
        if seams:
            closure_seams[index] = tuple(sorted(seams))
        result = cut(
            geom,
            iter(mine),
            mode,
            half,
            pole,
            location=f"geometry {int(indices[index])}",
            budget=budget,
        )
        assert result is not None
        out[index] = _swap_axes(_objects([result]))[0] if col else result
    return out, closure_seams


def _round(
    geometries: ObjectArray,
    decimals: Decimals,
    grid_size: float | None,
    validate: Validate,
) -> ObjectArray:
    _require_choice("validate", validate, _VALIDATIONS)
    if decimals is None and grid_size is None:
        return geometries
    if decimals is not None and grid_size is not None:
        raise ValueError("give decimals or grid_size, not both")
    if grid_size is not None:
        if (
            isinstance(grid_size, bool)
            or not isinstance(grid_size, int | float)
            or not math.isfinite(grid_size)
            or grid_size <= 0
        ):
            raise ValueError(f"grid_size is a positive number, not {grid_size!r}")
        if shapely.has_m(geometries).any():
            raise GeometryError("geometries with M values cannot be snapped to a grid")
        return shapely.set_precision(geometries, grid_size, mode="valid_output")

    parsed_decimals = _validate_geometry_decimals(decimals)

    def change(coordinates: FloatArray, has_z: bool, has_m: bool) -> FloatArray:
        places = _geometry_decimals(parsed_decimals, has_z, has_m)
        rounded = coordinates.copy()
        for column, number in enumerate(places):
            if number is not None:
                rounded[:, column] = round_half_up(coordinates[:, column], number)
        return rounded

    before = shapely.is_valid(geometries)
    rounded = _map_coordinates(geometries, change)
    broken = np.flatnonzero(before & ~shapely.is_valid(rounded))
    if len(broken) and validate != "off":
        index = int(broken[0])
        reason = shapely.is_valid_reason(rounded[index])
        message = (
            f"rounding to {decimals!r} decimals made {len(broken)} geometr"
            f"{'y' if len(broken) == 1 else 'ies'} invalid, the first at index "
            f"{index}: {reason}; snap with grid_size to keep them valid"
        )
        if validate == "raise":
            raise GeometryError(message)
        warnings.warn(message, GeometryValidityWarning, skip_file_prefixes=(_PACKAGE,))
    return rounded


def _validate_geometry_decimals(decimals: Decimals) -> tuple[int | None, ...]:
    """Validate ``decimals`` eagerly for geometry rounding.

    Returns 2 to 4 per-axis values in ``(x, y, z, m)`` order. A single integer
    applies to all four axes.
    """
    if isinstance(decimals, int):
        return axis_decimals(decimals, 4)
    if isinstance(decimals, str | bytes) or not isinstance(decimals, Sequence):
        raise ValueError(
            "decimals is a number, one per axis, or None, not "
            f"{type(decimals).__name__}"
        )
    if not 2 <= len(decimals) <= 4:
        raise ValueError(
            f"decimals gives {len(decimals)} numbers; give between 2 and 4 "
            "(for x, y, z, m), or one number for every axis"
        )
    return axis_decimals(decimals, len(decimals))


def _geometry_decimals(
    given: tuple[int | None, ...], has_z: bool, has_m: bool
) -> tuple[int | None, ...]:
    """Decimals per coordinate column: x, y, then z and m where present."""
    axes = [0, 1] + ([2] if has_z else []) + ([3] if has_m else [])
    places = []
    for axis in axes:
        if axis >= len(given):
            raise ValueError(
                f"decimals gives {len(given)} numbers, but the geometry has an "
                f"{_AXIS_NAMES[axis]} value; give one for it, or None to keep it"
            )
        places.append(given[axis])
    return tuple(places)


def _encode(
    geometries: ObjectArray,
    format: Format,
    *,
    crs: CoordinateReferenceSystem | None,
    decimals: Decimals = None,
    grid_size: float | None = None,
    axis_order: AxisOrder = "xy",
    byte_order: ByteOrder = "little",
    validate: Validate = "warn",
) -> list[Any]:
    _require_choice("format", format, FORMATS)
    _require_choice("axis_order", axis_order, _AXIS_ORDERS)
    _require_choice("byte_order", byte_order, tuple(_BYTE_ORDERS))
    geometries = _round(geometries, decimals, grid_size, validate)
    if format == "esrijson":
        resolved_crs = _require_crs(crs) if axis_order == "crs" else crs
        reference = None if resolved_crs is None else esri_reference(resolved_crs)
        if len(geometries) > 1 and _all_points_or_none(geometries):
            return to_esri_points(
                geometries,
                reference,
                crs=resolved_crs,
                axis_order=axis_order,
            )
        return [
            to_esri(
                geometry,
                reference,
                crs=resolved_crs,
                axis_order=axis_order,
            )
            for geometry in geometries
        ]
    if axis_order == "crs":
        geometries = _permute(geometries, _require_crs(crs), False)
    order = _BYTE_ORDERS[byte_order]
    if format == "wkt":
        if len(geometries) > 1 and _all_points_or_none(geometries):
            return _wkt_points(geometries)
        return list(_wkt(geometries))
    if format == "ewkt":
        srid = _srid(crs, format)
        if len(geometries) > 1 and _all_points_or_none(geometries):
            return _wkt_points(geometries, prefix=f"SRID={srid};")
        return [
            None if text is None else f"SRID={srid};{text}" for text in _wkt(geometries)
        ]
    if format in ("wkb", "wkb_hex"):
        return list(
            shapely.to_wkb(
                geometries,
                hex=format == "wkb_hex",
                output_dimension=4,
                byte_order=order,
                flavor="iso",
            )
        )
    if format in ("ewkb", "ewkb_hex"):
        srid = _srid(crs, format)
        return list(
            shapely.to_wkb(
                shapely.set_srid(geometries, srid),
                hex=format == "ewkb_hex",
                output_dimension=4,
                byte_order=order,
                flavor="extended",
                include_srid=True,
            )
        )
    if len(geometries) > 1 and _all_points_or_none(geometries):
        return _geojson_points(geometries)
    return [geojson_object(geometry) for geometry in geometries]


def _all_points_or_none(geometries: ObjectArray) -> bool:
    """Whether every element is a Shapely Point (type id 0) or None (type id -1)."""
    kinds = shapely.get_type_id(geometries)
    return bool(((kinds == 0) | (kinds == -1)).all())


def _geojson_points(geometries: ObjectArray) -> list[dict[str, Any] | None]:
    """Vectorized GeoJSON encoding for batches containing only Points and None."""
    if shapely.has_m(geometries).any():
        raise GeometryError(
            "GeoJSON positions have no place for M values; write wkt or wkb"
        )
    present = ~shapely.is_missing(geometries)
    empty = shapely.is_empty(geometries)
    has_z = shapely.has_z(geometries)
    filled = present & ~empty
    if bool((filled & ~has_z).all()):
        return [
            {"type": "Point", "coordinates": row}
            for row in shapely.get_coordinates(geometries).tolist()
        ]
    if bool((filled & has_z).all()):
        return [
            {"type": "Point", "coordinates": row}
            for row in shapely.get_coordinates(geometries, include_z=True).tolist()
        ]
    out: list[dict[str, Any] | None] = [None] * len(geometries)
    for idx in np.flatnonzero(present & empty).tolist():
        out[idx] = {"type": "Point", "coordinates": []}
    pts_2d = np.flatnonzero(filled & ~has_z)
    if len(pts_2d):
        for idx, row in zip(
            pts_2d.tolist(),
            shapely.get_coordinates(geometries[pts_2d]).tolist(),
            strict=True,
        ):
            out[idx] = {"type": "Point", "coordinates": row}
    pts_3d = np.flatnonzero(filled & has_z)
    if len(pts_3d):
        for idx, row in zip(
            pts_3d.tolist(),
            shapely.get_coordinates(geometries[pts_3d], include_z=True).tolist(),
            strict=True,
        ):
            out[idx] = {"type": "Point", "coordinates": row}
    return out


def _wkt_points(geometries: ObjectArray, *, prefix: str = "") -> list[str | None]:
    """Vectorized WKT/EWKT encoding for batches containing only Points and None."""
    out: list[str | None] = [None] * len(geometries)
    present = ~shapely.is_missing(geometries)
    empty = shapely.is_empty(geometries)
    has_z = shapely.has_z(geometries)
    has_m = shapely.has_m(geometries)

    empty_indices = np.flatnonzero(present & empty)
    if len(empty_indices):
        for idx in empty_indices.tolist():
            out[idx] = f"{prefix}POINT{_tag(bool(has_z[idx]), bool(has_m[idx]))} EMPTY"

    filled = present & ~empty
    for z in (False, True):
        for m in (False, True):
            members = np.flatnonzero(filled & (has_z == z) & (has_m == m))
            if not len(members):
                continue
            rows = shapely.get_coordinates(
                geometries[members], include_z=z, include_m=m
            )
            width = rows.shape[1]
            values = iter(map(repr, rows.ravel().tolist()))
            joined = "\n".join(map(" ".join, zip(*[values] * width, strict=True)))
            if "e" in joined:
                joined = _EXPONENT.sub(r"e\1\2", joined)
            joined = _WHOLE_LINES.sub("", joined)
            head = f"{prefix}POINT{_tag(z, m)} ("
            for idx, line in zip(members.tolist(), joined.split("\n"), strict=True):
                out[idx] = f"{head}{line})"
    return out


def _wkt(geometries: ObjectArray) -> list[str | None]:
    """WKT with each number as its shortest round-trip form.

    GEOS's own writer gives at most 16 significant digits, so a value such as
    0.017453292519943295 would not read back as written.
    """
    has_z = shapely.has_z(geometries).tolist()
    has_m = shapely.has_m(geometries).tolist()
    return [
        None if geometry is None else _wkt_text(geometry, z, m)
        for geometry, z, m in zip(geometries, has_z, has_m, strict=True)
    ]


def _wkt_text(geometry: BaseGeometry, has_z: bool, has_m: bool) -> str:
    name = type(geometry).__name__.upper()
    tag = _tag(has_z, has_m)
    if _without_parts(geometry):
        return f"{name}{tag} EMPTY"
    return f"{name}{tag} {_wkt_body(geometry, has_z, has_m)}"


def _without_parts(geometry: BaseGeometry) -> bool:
    """Whether WKT writes ``geometry`` as EMPTY: a collection only without members."""
    if isinstance(geometry, shapely.geometry.base.BaseMultipartGeometry):
        return len(geometry.geoms) == 0
    return bool(geometry.is_empty)


def _wkt_body(geometry: BaseGeometry, has_z: bool, has_m: bool) -> str:
    if _without_parts(geometry):
        return "EMPTY"
    if isinstance(geometry, shapely.GeometryCollection) and not isinstance(
        geometry, shapely.MultiPoint | shapely.MultiLineString | shapely.MultiPolygon
    ):
        members = (
            _wkt_text(part, bool(shapely.has_z(part)), bool(shapely.has_m(part)))
            for part in geometry.geoms
        )
        return f"({', '.join(members)})"
    if isinstance(geometry, shapely.geometry.base.BaseMultipartGeometry):
        parts = (_wkt_body(part, has_z, has_m) for part in geometry.geoms)
        return f"({', '.join(parts)})"
    if isinstance(geometry, shapely.Polygon):
        rings = [geometry.exterior, *geometry.interiors]
        return f"({', '.join(_wkt_body(ring, has_z, has_m) for ring in rings)})"
    coordinates = shapely.get_coordinates(geometry, include_z=has_z, include_m=has_m)
    return f"({_positions_text(coordinates)})"


def _positions_text(coordinates: FloatArray) -> str:
    """Positions as WKT writes them, each number as :func:`repr` gives it.

    Formatted all at once and trimmed after: ``1.0`` as ``1``, ``1e+20`` as
    ``1e20`` and ``1.5e-05`` as ``1.5e-5``.
    """
    values = iter(map(repr, coordinates.ravel().tolist()))
    text = ", ".join(map(" ".join, zip(*[values] * coordinates.shape[1], strict=True)))
    if "e" in text:
        text = _EXPONENT.sub(r"e\1\2", text)
    return _WHOLE.sub("", text)


def _srid(crs: CoordinateReferenceSystem | None, format: str) -> int:
    """The SRID to write: the CRS's integer code in its own authority."""
    if crs is None:
        raise GeometryError(f"{format} states an SRID; give the crs to take it from")
    code = integer_code(crs)
    if code is None:
        raise GeometryError(
            f"{label(crs)} has no integer code to write as an SRID; write wkt "
            "or wkb, which state none"
        )
    return code[1]


def _read(
    value: object,
    format: Format | None,
    srids: _Srids,
    *,
    crs: CoordinateReferenceSystem | None = None,
    esri_rings: EsriRings = "strict",
    axis_order: AxisOrder = "xy",
    order_crs: CoordinateReferenceSystem | None = None,
    spatial_refs: _SpatialReferences | None = None,
) -> tuple[shapely.Geometry | None, CoordinateReferenceSystem | None, bool]:
    """A geometry, the CRS it states, and whether ``axis_order`` was already applied."""
    if value is None:
        return None, None, False
    if format is None:
        return _detect(
            value,
            srids,
            crs=crs,
            esri_rings=esri_rings,
            axis_order=axis_order,
            order_crs=order_crs,
            spatial_refs=spatial_refs,
        )
    _require_choice("format", format, FORMATS)
    if format in ("wkt", "ewkt"):
        text = _text(value, format)
        match = _EWKT.match(text)
        if match is not None:
            if format == "wkt":
                raise GeometryError(
                    "the text starts with an SRID, which makes it EWKT; read "
                    "it with format='ewkt'"
                )
            geom, stated = _from_ewkt(match, srids)
            return geom, stated, False
        if format == "ewkt":
            raise GeometryError("EWKT starts with SRID=<code>;")
        return _from_wkt(text), None, False
    if format in ("wkb", "ewkb"):
        if not isinstance(value, bytes | bytearray | memoryview):
            raise TypeError(f"{format} is bytes, not {type(value).__name__}")
        geom, stated = _from_wkb(bytes(value), srids)
        return geom, stated, False
    if format in ("wkb_hex", "ewkb_hex"):
        text = _text(value, format)
        if not _HEX.match(text) or len(text) % 2:
            raise GeometryError(f"{format} is an even number of hex digits")
        geom, stated = _from_wkb(text, srids)
        return geom, stated, False
    data = _json(value) if isinstance(value, str | bytes | bytearray) else value
    if not isinstance(data, Mapping):
        raise TypeError(f"{format} is a JSON object, not {type(data).__name__}")
    if format == "geojson":
        return _from_geojson(data), None, False
    geom, stated = from_esri(
        data,
        crs=crs,
        rings=esri_rings,
        axis_order=axis_order,
        order_crs=order_crs,
        spatial_refs=spatial_refs,
    )
    return geom, stated, axis_order == "crs"


def _detect(
    value: object,
    srids: _Srids,
    *,
    crs: CoordinateReferenceSystem | None = None,
    esri_rings: EsriRings = "strict",
    axis_order: AxisOrder = "xy",
    order_crs: CoordinateReferenceSystem | None = None,
    spatial_refs: _SpatialReferences | None = None,
) -> tuple[shapely.Geometry | None, CoordinateReferenceSystem | None, bool]:
    if isinstance(value, shapely.Geometry):
        return _reject_curved_one(value), srids(int(shapely.get_srid(value))), False
    if isinstance(value, bytes | bytearray | memoryview):
        geom, stated = _from_wkb(bytes(value), srids)
        return geom, stated, False
    if isinstance(value, str):
        text = value.strip()
        if (match := _EWKT.match(text)) is not None:
            geom, stated = _from_ewkt(match, srids)
            return geom, stated, False
        if text.startswith("{"):
            return _from_json(
                _json(text),
                crs=crs,
                esri_rings=esri_rings,
                axis_order=axis_order,
                order_crs=order_crs,
                spatial_refs=spatial_refs,
            )
        if _HEX.match(text) and not len(text) % 2:
            geom, stated = _from_wkb(text, srids)
            return geom, stated, False
        return _from_wkt(text), None, False
    if isinstance(value, Mapping):
        return _from_json(
            value,
            crs=crs,
            esri_rings=esri_rings,
            axis_order=axis_order,
            order_crs=order_crs,
            spatial_refs=spatial_refs,
        )
    interface = getattr(value, "__geo_interface__", None)
    if isinstance(interface, Mapping):
        return _from_geojson(interface), None, False
    raise TypeError(
        "a geometry is WKT, WKB, GeoJSON, Esri JSON, a Shapely geometry or "
        f"has a __geo_interface__, not {type(value).__name__}"
    )


def _from_json(
    data: Mapping[str, Any],
    *,
    crs: CoordinateReferenceSystem | None = None,
    esri_rings: EsriRings = "strict",
    axis_order: AxisOrder = "xy",
    order_crs: CoordinateReferenceSystem | None = None,
    spatial_refs: _SpatialReferences | None = None,
) -> tuple[shapely.Geometry | None, CoordinateReferenceSystem | None, bool]:
    if "type" in data:
        return _from_geojson(data), None, False
    if any(key in data for key in _ESRI_KEYS):
        geom, stated = from_esri(
            data,
            crs=crs,
            rings=esri_rings,
            axis_order=axis_order,
            order_crs=order_crs,
            spatial_refs=spatial_refs,
        )
        return geom, stated, axis_order == "crs"
    raise GeometryError(
        "a JSON geometry is a GeoJSON geometry object, with a type, or an Esri "
        "JSON geometry, with x, points, paths or rings"
    )


def _reject_curved(geometries: ObjectArray) -> None:
    """Refuse GeometryCollections holding nonlinear sub-geometries.

    GEOS 3.14 parses nonlinear members inside a ``GEOMETRYCOLLECTION`` without
    error, deferring Shapely's ``NotImplementedError`` until parts are accessed
    and raising an empty ``GEOSException`` on coordinate extraction.
    """
    collections = geometries[shapely.get_type_id(geometries) == 7]
    while len(collections):
        try:
            parts = shapely.get_parts(collections)
        except NotImplementedError as error:
            raise GeometryError(
                f"curved geometries are not supported: {error}"
            ) from error
        collections = parts[shapely.get_type_id(parts) == 7]


def _reject_curved_one(geometry: shapely.Geometry) -> shapely.Geometry:
    """Refuse a GeometryCollection holding nonlinear sub-geometries."""
    if shapely.get_type_id(geometry) == 7:
        _reject_curved(_objects([geometry]))
    return geometry


def _from_wkt(text: str) -> shapely.Geometry:
    try:
        geometry = shapely.from_wkt(text)
    except NotImplementedError as error:
        raise GeometryError(f"curved geometries are not supported: {error}") from error
    except shapely.errors.ShapelyError as error:
        raise GeometryError(f"not WKT: {error}") from error
    return _reject_curved_one(geometry)


def _from_wkb(
    data: bytes | str, srids: _Srids
) -> tuple[shapely.Geometry, CoordinateReferenceSystem | None]:
    try:
        geometry = shapely.from_wkb(data)
    except NotImplementedError as error:
        raise GeometryError(f"curved geometries are not supported: {error}") from error
    except shapely.errors.ShapelyError as error:
        raise GeometryError(f"not WKB: {error}") from error
    return _reject_curved_one(geometry), srids(int(shapely.get_srid(geometry)))


def _from_ewkt(
    match: re.Match[str], srids: _Srids
) -> tuple[shapely.Geometry, CoordinateReferenceSystem | None]:
    try:
        srid = int(match.group(1))
    except ValueError as error:
        raise GeometryError(f"not an SRID: {error}") from error
    if srid < 0:
        raise GeometryError(f"an SRID is not negative: {srid}")
    return _from_wkt(match.group(2)), srids(srid)


class _Srids:
    """The CRS each SRID names in an authority, each SRID read once.

    The geometries of a batch commonly all state the same SRID, and reading
    it costs a look at the files of the active database each time.
    """

    def __init__(self, authority: str) -> None:
        self._authority = authority
        self._crss: dict[int, CoordinateReferenceSystem | None] = {}

    def __call__(self, srid: int) -> CoordinateReferenceSystem | None:
        if srid not in self._crss:
            self._crss[srid] = _srid_crs(srid, self._authority)
        return self._crss[srid]


def _srid_crs(srid: int, authority: str) -> CoordinateReferenceSystem | None:
    """The CRS an SRID names in ``authority``; None for 0, which is unknown."""
    if srid == 0:
        return None
    if not isinstance(authority, str) or not authority.strip():
        raise ValueError(f"srid_authority is an authority name, not {authority!r}")
    return CoordinateReferenceSystem.from_user_input(f"{authority.strip()}:{srid}")


def _shown(value: object) -> str:
    try:
        text = repr(value)
    except ValueError:
        if isinstance(value, int):
            return "a number too long to show"
        return "a value that cannot be shown"
    return text if len(text) <= 40 else f"{text[:37]}..."


def _from_geojson(data: Mapping[str, Any]) -> shapely.Geometry:
    kind = data.get("type")
    if not isinstance(kind, str) or kind not in _GEOJSON_TYPES:
        hint = ""
        if isinstance(kind, str) and (
            kind.startswith("AnyCrs") or kind in ("Feature", "FeatureCollection")
        ):
            hint = "; convert documents with geodetic_engine.geojson.convert_geojson"
        raise GeometryError(f"{_shown(kind)} is not a GeoJSON geometry type{hint}")
    if kind == "GeometryCollection":
        try:
            return _from_geojson_collection(data)
        except RecursionError:
            raise GeometryError("not a GeoJSON geometry: nests too deeply") from None
    try:
        return shapely.geometry.shape(dict(data))
    except (
        shapely.errors.ShapelyError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        OverflowError,
        RecursionError,
    ) as error:
        raise GeometryError(f"not a GeoJSON geometry: {error}") from error


def _from_geojson_collection(data: Mapping[str, Any]) -> shapely.Geometry:
    if "geometries" not in data:
        raise GeometryError(
            "not a GeoJSON geometry: GeometryCollection has no geometries"
        )
    raw = data["geometries"]
    if not isinstance(raw, list | tuple):
        raise GeometryError(
            "not a GeoJSON geometry: GeometryCollection geometries must be a "
            f"list, not {type(raw).__name__}"
        )
    parts: list[shapely.Geometry] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise GeometryError(
                "not a GeoJSON geometry: GeometryCollection member must be a "
                f"JSON object, not {type(item).__name__}"
            )
        parts.append(_from_geojson(item))
    try:
        return shapely.GeometryCollection(parts)
    except (shapely.errors.ShapelyError, ValueError, TypeError) as error:
        raise GeometryError(f"not a GeoJSON geometry: {error}") from error


def _tag(has_z: bool, has_m: bool) -> str:
    return {(False, False): "", (True, False): " Z", (False, True): " M"}.get(
        (has_z, has_m), " ZM"
    )


def _text(value: object, format: str) -> str:
    if isinstance(value, bytes | bytearray):
        value = bytes(value).decode("ascii", errors="strict")
    if not isinstance(value, str):
        raise TypeError(f"{format} is text, not {type(value).__name__}")
    return value.strip()


def _json(value: str | bytes | bytearray) -> Any:
    try:
        return json.loads(value)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as error:
        raise GeometryError(f"not JSON: {error}") from error


def _detected_esri(value: object) -> object:
    """``value`` decoded as format detection reads it, if that finds Esri JSON.

    Input detection reads as WKT, WKB, GeoJSON or a geometry object raises
    :class:`ValueError`, as an explicit non-Esri ``format`` does.
    """
    if isinstance(value, str) and value.strip().startswith("{"):
        value = _json(value)
    elif isinstance(value, str | bytes | bytearray | memoryview) or isinstance(
        getattr(value, "__geo_interface__", None), Mapping
    ):
        raise ValueError(_ESRI_OPTIONS)
    if isinstance(value, Mapping) and "type" in value:
        raise ValueError(_ESRI_OPTIONS)
    return value


def _objects(items: Sequence[Any]) -> ObjectArray:
    """A one-dimensional object array holding ``items`` as they are."""
    array = np.empty(len(items), dtype=object)
    for index, item in enumerate(items):
        if item is not None and not isinstance(item, shapely.Geometry):
            raise TypeError(
                f"a geometry is a Shapely geometry, not {type(item).__name__}"
            )
        array[index] = item
    return array


def _require_crs(crs: CoordinateReferenceSystem | None) -> CoordinateReferenceSystem:
    if crs is None:
        raise ValueError("axis_order='crs' needs the CRS whose declared order it is")
    return crs


def _require_choice(name: str, value: object, choices: Sequence[str]) -> None:
    if value not in choices:
        raise ValueError(f"{name} must be one of {tuple(choices)}, not {value!r}")
