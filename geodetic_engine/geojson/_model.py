"""Read a GeoJSON document: its structure, its geometries and their positions.

Private to :mod:`geodetic_engine.geojson`. A document is read once, into a copy
that a conversion then writes into, so the caller's input is never modified.
Reading collects everything a conversion needs: each geometry's positions as
one ``float64`` array, in document order, with the nesting needed to write
them back; the objects that carry a ``bbox``, and the geometries each covers;
and the objects whose ``type`` is renamed between flavours. Every other member
is copied unchanged and in its place, so ``id``, ``properties`` and foreign
members survive, and so does key order.

Three flavours are read: RFC 7946 GeoJSON, whose positions are WGS 84
longitude and latitude; OGC JSON-FG, which is GeoJSON with a ``place`` beside
the ``geometry`` of a feature, in the CRS its ``coordRefSys`` states; and
OSDU AnyCrs GeoJSON, whose types are prefixed ``AnyCrs`` and whose
collection states the CRS. A document is one flavour throughout, as the OSDU
schema requires, because a plain object in an AnyCrs document, or the
reverse, leaves the CRS of its positions a guess. A document is JSON-FG when
its ``conformsTo`` names JSON-FG, or when it has a ``place`` or a
``coordRefSys``.

The reading is strict where a conversion would otherwise produce something
wrong without saying so:

* a position is two or three finite numbers, and a boolean is not a number;
* an integer anywhere has no more digits than Python's json reads
  (``sys.get_int_max_str_digits()``), in a mapping as in JSON text, so either
  reads the same and the result can be written out;
* a line has at least two positions, and a linear ring at least four, the last
  equal to the first (RFC 7946, section 3.1);
* all positions of one geometry have as many values;
* what this package cannot convert yet is refused rather than copied
  unconverted: JSON-FG ``measures`` and geometry types, positions with a
  fourth value, CRS members anywhere but the root, and a ``coordRefSys`` in
  a feature's ``geometry``, which is WGS 84 whatever it says.

It is lenient where nothing is at stake: a feature without ``properties`` or
``geometry`` is read as it is, and an empty ``coordinates`` array is an empty
geometry, which RFC 7946 allows.
"""

from __future__ import annotations

import copy
import json
import math
import numbers
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from itertools import chain
from typing import Any, Final, cast

import numpy as np
from numpy.typing import NDArray

from geodetic_engine.geojson.errors import (
    InvalidGeoJsonError,
    UnsupportedGeoJsonError,
)

type FloatArray = NDArray[np.float64]
type Position = list[float]
# How a geometry's positions nest in its coordinates: None for a point's single
# position, the number of positions in an array of them, or a tuple of those
# for an array of arrays. An empty tuple is an empty coordinates array.
type Shape = int | tuple[Shape, ...] | None

ANYCRS_PREFIX: Final = "AnyCrs"
ANYCRS_MEMBERS: Final = (
    "CoordinateReferenceSystemID",
    "persistableReferenceCrs",
    "VerticalCoordinateReferenceSystemID",
    "persistableReferenceVerticalCrs",
    "VerticalUnitID",
    "persistableReferenceUnitZ",
)
"""The members an OSDU AnyCrs feature collection states its CRS and units in."""
LEGACY_CRS: Final = "crs"
"""The GeoJSON 2008 member that named a CRS, removed by RFC 7946."""
COORD_REF_SYS: Final = "coordRefSys"
"""The JSON-FG member that states the CRS of a place and the geometries in it."""
JSONFG_CORE: Final = "http://www.opengis.net/spec/json-fg-1/1.0/conf/core"
"""The conformance class every JSON-FG document states in ``conformsTo``."""

_JSONFG_CONFORMANCE: Final = (
    "http://www.opengis.net/spec/json-fg-1/",
    "https://www.opengis.net/spec/json-fg-1/",
)
_JSONFG_TYPES: Final = frozenset(
    {
        "CircularString",
        "CompoundCurve",
        "CurvePolygon",
        "MultiCurve",
        "MultiSurface",
        "Polyhedron",
        "MultiPolyhedron",
        "Prism",
        "MultiPrism",
    }
)
_EMPTY: Final = np.empty((0, 0), dtype=np.float64)
_SHOWN = 40
# The arrays and numbers JSON text reads to, which positions are read from
# without a call per value; values of other types are read one by one.
_ARRAYS: Final = frozenset({list, tuple})
_NUMBERS: Final = frozenset({float, int})


class Flavour(StrEnum):
    """Which family of ``type`` names a document is written in."""

    GEOJSON = "geojson"
    """RFC 7946: ``Point``, ``Feature``, ``FeatureCollection``, ..."""
    JSONFG = "jsonfg"
    """OGC JSON-FG: RFC 7946's types, with ``place`` and ``coordRefSys``."""
    ANYCRS = "anycrs"
    """OSDU AnyCrs: ``AnyCrsPoint``, ``AnyCrsFeature``, ..."""


class Kind(StrEnum):
    """What a GeoJSON object is, whatever its flavour."""

    POINT = "Point"
    MULTI_POINT = "MultiPoint"
    LINE_STRING = "LineString"
    MULTI_LINE_STRING = "MultiLineString"
    POLYGON = "Polygon"
    MULTI_POLYGON = "MultiPolygon"
    GEOMETRY_COLLECTION = "GeometryCollection"
    FEATURE = "Feature"
    FEATURE_COLLECTION = "FeatureCollection"

    def name_in(self, flavour: Flavour) -> str:
        """The ``type`` this object has in ``flavour``."""
        return ANYCRS_PREFIX + self.value if flavour is Flavour.ANYCRS else self.value


_GEOMETRIES: Final = frozenset(Kind) - {Kind.FEATURE, Kind.FEATURE_COLLECTION}
_FEATURE_KINDS: Final = frozenset({Kind.FEATURE})
_FAST_FEATURE_KEYS: Final = frozenset({"type", "geometry", "properties", "id"})
_TYPE_MAP: Final[dict[str, tuple[Kind, Flavour]]] = {
    **{kind.value: (kind, Flavour.GEOJSON) for kind in Kind},
    **{ANYCRS_PREFIX + kind.value: (kind, Flavour.ANYCRS) for kind in Kind},
}
_FLAVOUR_TYPE_NAMES: Final[dict[Flavour, dict[Kind, str]]] = {
    flavour: {kind: kind.name_in(flavour) for kind in Kind} for flavour in Flavour
}
_SENTINEL: Final = object()
_FLAVOUR_NAMES: Final = {
    Flavour.GEOJSON: "a plain GeoJSON document",
    Flavour.JSONFG: "a JSON-FG document",
    Flavour.ANYCRS: "an AnyCrs GeoJSON document",
}
# Arrays of positions that coordinates nest down to, and what each array is.
_DEPTHS: Final = {
    Kind.POINT: 0,
    Kind.MULTI_POINT: 1,
    Kind.LINE_STRING: 1,
    Kind.MULTI_LINE_STRING: 2,
    Kind.POLYGON: 2,
    Kind.MULTI_POLYGON: 3,
}
_LINES: Final = frozenset({Kind.LINE_STRING, Kind.MULTI_LINE_STRING})
_RINGS: Final = frozenset({Kind.POLYGON, Kind.MULTI_POLYGON})


@dataclass(frozen=True, slots=True, eq=False)
class Geometry:
    """One geometry with coordinates, as it sits in the document being written.

    Attributes:
        path: JSON path of the geometry object.
        kind: What it is. Never :attr:`Kind.GEOMETRY_COLLECTION`, whose members
            are geometries of their own.
        target: The geometry object in the document being written.
        positions: Its positions, one row each in document order, with one
            column per value. Shape ``(0, 0)`` when it is empty.
        shape: How the positions nest in ``coordinates``.
        feature: Index into :attr:`Document.features` of the feature holding
            it, directly or in a geometry collection. None when the document
            is a geometry.
        placed: Whether a JSON-FG ``coordRefSys`` applies to it: it is in a
            feature's ``place``, or is the document's root geometry, rather
            than in a feature's ``geometry``, which is always WGS 84.
        scope: The nearest ``coordRefSys`` around it, as the path of the
            object stating it and its value, or None.
        count: Number of positions.
        dimension: Values per position: 2 or 3, or 0 for an empty geometry.

    ``positions`` is held as an array, or, for a point read on the fast path,
    as the tuple of its values, so that a layer of points makes one array, not
    one each. Whoever builds one gives ``count`` and ``dimension`` to match.
    """

    path: str
    kind: Kind
    target: dict[str, Any]
    _positions: FloatArray | None
    shape: Shape
    feature: int | None
    placed: bool = False
    scope: tuple[str, Any] | None = None
    _point: tuple[float, ...] | None = None
    count: int = 0
    dimension: int = 0

    @property
    def positions(self) -> FloatArray:
        """Positions as a 2D float64 array."""
        if self._positions is not None:
            return self._positions
        if self._point is not None:
            return np.array([self._point], dtype=np.float64)
        return _EMPTY

    def position_path(self, index: int) -> str:
        """JSON path of position ``index``, counted in document order."""
        if not 0 <= index < self.count:
            raise IndexError(f"{self.path} has no position {index}")
        nesting = "".join(f"[{number}]" for number in _locate(self.shape, index))
        return f"{self.path}.coordinates{nesting}"

    def write(self, rows: Sequence[Position]) -> None:
        """Replace the coordinates with ``rows``, one per position, nested as read.

        Every row is a position: GeoJSON has no null position. A feature whose
        positions cannot all be written is withdrawn instead, with
        :meth:`Document.withdraw`.
        """
        if len(rows) != self.count:
            raise ValueError(
                f"{self.path} has {self.count} positions, but {len(rows)} were given"
            )
        for index, row in enumerate(rows):
            if row is None:
                raise ValueError(f"{self.position_path(index)} cannot be null")
        self.target["coordinates"] = _nested(rows, self.shape, 0)[0]


@dataclass(frozen=True, slots=True, eq=False)
class Feature:
    """A feature, as it sits in the document being written.

    Attributes:
        path: JSON path of the feature.
        target: The feature in the document being written.
        geometries: Indices into :attr:`Document.geometries` of the geometries
            in it, consecutive as those of a :class:`BoundingBox` are.
    """

    path: str
    target: dict[str, Any]
    geometries: range


@dataclass(frozen=True, slots=True, eq=False)
class BoundingBox:
    """An object that carries a ``bbox``.

    Attributes:
        path: JSON path of the object.
        target: The object in the document being written.
        geometries: Indices into :attr:`Document.geometries` of the geometries
            it contains. They are consecutive, since geometries are collected
            in document order.
    """

    path: str
    target: dict[str, Any]
    geometries: range


@dataclass(frozen=True, slots=True, eq=False)
class Document:
    """A GeoJSON document, read into a copy to be written into.

    Attributes:
        root: The document being written. Until a conversion writes into it,
            it is the input with numbers as floats and arrays as lists; each
            geometry's coordinates are None if read without writing them.
        kind: What the root is.
        flavour: The flavour of every ``type`` in it.
        geometries: Every geometry with coordinates, in document order,
            including those inside geometry collections.
        features: Every feature, in document order.
        bounding_boxes: Every object carrying a ``bbox``, each listed after
            those it contains.
        typed: Every object with a ``type``, and what it is.
    """

    root: dict[str, Any]
    kind: Kind
    flavour: Flavour
    geometries: tuple[Geometry, ...]
    features: tuple[Feature, ...]
    bounding_boxes: tuple[BoundingBox, ...]
    typed: tuple[tuple[dict[str, Any], Kind], ...]
    has_geometry_collection: bool = False
    _withdrawn: set[int] = field(default_factory=set, init=False, repr=False)
    _kinds: dict[int, Kind] = field(default_factory=dict, init=False, repr=False)
    _type_flavour: list[Flavour] = field(default_factory=list, init=False, repr=False)

    @property
    def count(self) -> int:
        """Number of positions in the document."""
        return sum(geometry.count for geometry in self.geometries)

    @property
    def dimensions(self) -> frozenset[int]:
        """The numbers of values its positions have: 2, 3 or both."""
        return frozenset(g.dimension for g in self.geometries if g.count)

    @property
    def withdrawn(self) -> frozenset[int]:
        """Indices into :attr:`geometries` of those withdrawn with their feature."""
        return frozenset(self._withdrawn)

    def retype(self, flavour: Flavour) -> None:
        """Rename every ``type`` to its name in ``flavour``."""
        target_flavour = (
            Flavour.ANYCRS if flavour is Flavour.ANYCRS else Flavour.GEOJSON
        )
        current = (
            self._type_flavour[0]
            if self._type_flavour
            else (Flavour.ANYCRS if self.flavour is Flavour.ANYCRS else Flavour.GEOJSON)
        )
        names = _FLAVOUR_TYPE_NAMES[target_flavour]
        kinds = self._kinds
        if current is target_flavour:
            if not kinds:
                return
            for target, _ in self.typed:
                rekinded = kinds.get(id(target))
                if rekinded is not None:
                    target["type"] = names[rekinded]
            return
        if not kinds:
            for target, kind in self.typed:
                target["type"] = names[kind]
        else:
            for target, kind in self.typed:
                target["type"] = names[kinds.get(id(target), kind)]
        self._type_flavour[:] = [target_flavour]

    def rekind(self, target: dict[str, Any], kind: Kind) -> None:
        """Make ``target`` a ``kind``, as cutting a polygon makes a multipolygon."""
        self._kinds[id(target)] = kind

    def withdraw(self, feature: Feature) -> None:
        """Write ``feature`` with a null geometry, as when a position fails.

        A position cannot be null in GeoJSON, and a geometry without one of its
        positions is another geometry, so the feature loses all of it: RFC 7946
        allows a feature without a geometry. A JSON-FG ``place`` goes too. Its
        ``bbox`` goes as well, as there
        is nothing left to bound. A ``bbox`` around it is to be computed
        without the geometries :attr:`withdrawn` lists, and one bounding only
        those is not to be written.
        """
        feature.target["geometry"] = None
        if feature.target.get("place") is not None:
            feature.target["place"] = None
        feature.target.pop("bbox", None)
        self._withdrawn.update(feature.geometries)


def read_document(value: object, *, write_coordinates: bool = True) -> Document:
    """Read a GeoJSON document into a copy to be written into.

    Args:
        value: A mapping, JSON text as ``str`` or ``bytes``, or an object with
            a ``__geo_interface__``. Its root is a ``FeatureCollection``, a
            ``Feature`` or a geometry, plain or AnyCrs.
        write_coordinates: Whether to write each geometry's coordinates into
            the copy as they are read. A conversion that writes them itself
            passes False, and leaves them None until it does.

    Raises:
        TypeError: If ``value`` is none of these.
        InvalidGeoJsonError: If the document is not GeoJSON as described in
            the module docstring, or nests too deeply to be read.
        UnsupportedGeoJsonError: If it states something not converted yet.
    """
    try:
        return _read(value, write_coordinates)
    except RecursionError:
        raise InvalidGeoJsonError("$", "nests too deeply to be read") from None


def _read(value: object, write_coordinates: bool) -> Document:
    data, owned = _load(value)
    kind, flavour = _type(data, "$")
    reader = _Reader(flavour, owned=owned, write_coordinates=write_coordinates)
    if kind is Kind.FEATURE_COLLECTION:
        root = reader.collection(data, "$")
    elif kind is Kind.FEATURE:
        root = reader.feature(data, "$")
    else:
        root = reader.geometry(data, "$", kind)
    if reader.jsonfg:
        flavour = Flavour.JSONFG
    return Document(
        root=root,
        kind=kind,
        flavour=flavour,
        geometries=tuple(reader.geometries),
        features=tuple(reader.features),
        bounding_boxes=tuple(reader.bounding_boxes),
        typed=tuple(reader.typed),
        has_geometry_collection=reader.has_geometry_collection,
    )


class _Reader:
    """Reads one document, collecting its geometries as it goes."""

    def __init__(
        self, flavour: Flavour, *, owned: bool, write_coordinates: bool
    ) -> None:
        self._flavour = flavour
        # Parsed from JSON text here, so its member values need no copy.
        self._owned = owned
        self._write_coordinates = write_coordinates
        limit = sys.get_int_max_str_digits()
        self._int_bits = (limit * 3321928 // 1000000) if limit else 0
        # The feature being read, which holds the geometries read meanwhile.
        self._feature: int | None = None
        # Whether the geometry being read is in a feature's geometry member.
        self._in_geometry = False
        # The coordRefSys members around the object being read, innermost last.
        self._scopes: list[tuple[str, Any]] = []
        # Whether a JSON-FG member has been read.
        self.jsonfg = False
        self.has_geometry_collection = False
        self.geometries: list[Geometry] = []
        self.features: list[Feature] = []
        self.bounding_boxes: list[BoundingBox] = []
        self.typed: list[tuple[dict[str, Any], Kind]] = []

    def collection(self, data: Mapping[str, Any], path: str) -> dict[str, Any]:
        if "features" not in data:
            raise InvalidGeoJsonError(path, "a FeatureCollection has no features")
        first = len(self.geometries)
        scoped = self._enter(data, path)
        out: dict[str, Any] = {}
        for key, value in data.items():
            if key == "features":
                if not _is_array(value):
                    raise InvalidGeoJsonError(
                        f"{path}.features", f"must be an array, not {_shown(value)}"
                    )
                out[key] = self._features_in(value, path)
            else:
                out[key] = self._member(key, value, path, root=path == "$")
        self._leave(scoped)
        self._record(out, Kind.FEATURE_COLLECTION, path, first)
        return out

    def _features_in(self, items: Sequence[object], path: str) -> list[dict[str, Any]]:
        """Read a FeatureCollection's features, fast-pathing plain Point features."""
        feature_type = _FLAVOUR_TYPE_NAMES[self._flavour][Kind.FEATURE]
        point_type = _FLAVOUR_TYPE_NAMES[self._flavour][Kind.POINT]
        owned = self._owned
        write_coords = self._write_coordinates
        int_bits = self._int_bits
        scope = self._scopes[-1] if self._scopes else None
        geometries = self.geometries
        features = self.features
        typed = self.typed
        prefix = f"{path}.features["
        result: list[dict[str, Any]] = []
        append_result = result.append
        append_geom = geometries.append
        append_feat = features.append
        append_typed = typed.append

        for index, item in enumerate(items):
            if type(item) is dict:
                feat_dict: dict[str, Any] = item
                if feat_dict.get("type") == feature_type:
                    geom = feat_dict.get("geometry")
                    if (
                        type(geom) is dict
                        and len(geom) == 2
                        and geom.get("type") == point_type
                        and "coordinates" in geom
                    ):
                        pt = _read_point_fast(geom["coordinates"])
                        if pt is not None and _FAST_FEATURE_KEYS.issuperset(feat_dict):
                            feat_out: dict[str, Any] = {}
                            coord_val = list(pt) if write_coords else None
                            geom_out: dict[str, Any] = (
                                {"type": point_type, "coordinates": coord_val}
                                if next(iter(geom)) == "type"
                                else {"coordinates": coord_val, "type": point_type}
                            )
                            ok = True
                            for k, v in feat_dict.items():
                                if k == "type":
                                    feat_out[k] = v
                                elif k == "geometry":
                                    feat_out[k] = geom_out
                                elif owned:
                                    feat_out[k] = v
                                else:
                                    copied = _fast_copy_json(v, int_bits)
                                    if copied is _SENTINEL:
                                        ok = False
                                        break
                                    feat_out[k] = copied
                            if ok:
                                feat_path = f"{prefix}{index}]"
                                geom_idx = len(geometries)
                                feat_idx = len(features)
                                append_geom(
                                    Geometry(
                                        f"{feat_path}.geometry",
                                        Kind.POINT,
                                        geom_out,
                                        None,
                                        None,
                                        feat_idx,
                                        placed=False,
                                        scope=scope,
                                        _point=pt,
                                        count=1,
                                        dimension=len(pt),
                                    )
                                )
                                append_typed((geom_out, Kind.POINT))
                                append_feat(
                                    Feature(
                                        feat_path,
                                        feat_out,
                                        range(geom_idx, geom_idx + 1),
                                    )
                                )
                                append_typed((feat_out, Kind.FEATURE))
                                append_result(feat_out)
                                continue
            append_result(self._feature_in(item, f"{prefix}{index}]"))
        return result

    def feature(self, data: Mapping[str, Any], path: str) -> dict[str, Any]:
        first = len(self.geometries)
        self._feature = len(self.features)
        scoped = self._enter(data, path)
        out: dict[str, Any] = {}
        for key, value in data.items():
            if key == "geometry":
                self._in_geometry = True
                out[key] = (
                    None
                    if value is None
                    else self._geometry_in(value, f"{path}.geometry")
                )
                self._in_geometry = False
            elif key == "place" and value is not None:
                self._jsonfg(f"{path}.place")
                out[key] = self._geometry_in(value, f"{path}.place")
            else:
                out[key] = self._member(key, value, path, root=path == "$")
        self._leave(scoped)
        self._feature = None
        self.features.append(Feature(path, out, range(first, len(self.geometries))))
        self._record(out, Kind.FEATURE, path, first)
        return out

    def geometry(
        self, data: Mapping[str, Any], path: str, kind: Kind
    ) -> dict[str, Any]:
        if kind is Kind.GEOMETRY_COLLECTION:
            return self._geometry_collection(data, path)
        if "coordinates" not in data:
            raise InvalidGeoJsonError(path, f"a {kind.value} has no coordinates")
        raw_coords = data["coordinates"]
        point: tuple[float, ...] | None = None
        positions: FloatArray | None = None
        shape: Shape
        if kind is Kind.POINT:
            point = _read_point_fast(raw_coords)
            if point is not None:
                shape = None
                count = 1
                dimension = len(point)
            else:
                positions, shape = _read_coordinates(
                    raw_coords, f"{path}.coordinates", kind
                )
                count = int(positions.shape[0])
                dimension = int(positions.shape[1]) if count else 0
        else:
            positions, shape = _read_coordinates(
                raw_coords, f"{path}.coordinates", kind
            )
            count = int(positions.shape[0])
            dimension = int(positions.shape[1]) if count else 0
        first = len(self.geometries)
        scoped = self._enter(data, path)
        out: dict[str, Any] = {}
        for key, value in data.items():
            if key == "coordinates":
                out[key] = None
            elif key == "measures" and value is not None:
                raise UnsupportedGeoJsonError(
                    f"{path}.measures", "JSON-FG measures are not supported yet"
                )
            else:
                out[key] = self._member(key, value, path, root=path == "$")
        geometry = Geometry(
            path,
            kind,
            out,
            positions,
            shape,
            self._feature,
            placed=not self._in_geometry,
            scope=self._scopes[-1] if self._scopes else None,
            _point=point,
            count=count,
            dimension=dimension,
        )
        self._leave(scoped)
        if self._write_coordinates:
            if point is not None:
                out["coordinates"] = list(point)
            else:
                geometry.write(geometry.positions.tolist() if geometry.count else [])
        self.geometries.append(geometry)
        self._record(out, kind, path, first)
        return out

    def _geometry_collection(
        self, data: Mapping[str, Any], path: str
    ) -> dict[str, Any]:
        self.has_geometry_collection = True
        if "geometries" not in data:
            raise InvalidGeoJsonError(path, "a GeometryCollection has no geometries")
        first = len(self.geometries)
        scoped = self._enter(data, path)
        out: dict[str, Any] = {}
        for key, value in data.items():
            if key == "geometries":
                if not _is_array(value):
                    raise InvalidGeoJsonError(
                        f"{path}.geometries", f"must be an array, not {_shown(value)}"
                    )
                out[key] = [
                    self._geometry_in(item, f"{path}.geometries[{index}]")
                    for index, item in enumerate(value)
                ]
            else:
                out[key] = self._member(key, value, path, root=path == "$")
        self._leave(scoped)
        self._record(out, Kind.GEOMETRY_COLLECTION, path, first)
        return out

    def _feature_in(self, data: object, path: str) -> dict[str, Any]:
        self._expect(data, path, _FEATURE_KINDS, "a feature")
        return self.feature(cast("Mapping[str, Any]", data), path)

    def _geometry_in(self, data: object, path: str) -> dict[str, Any]:
        kind = self._expect(data, path, _GEOMETRIES, "a geometry")
        return self.geometry(cast("Mapping[str, Any]", data), path, kind)

    def _expect(
        self, data: object, path: str, allowed: frozenset[Kind], role: str
    ) -> Kind:
        """What ``data`` is, refusing anything but ``allowed`` in this flavour."""
        if type(data) is not dict and not isinstance(data, Mapping):
            raise InvalidGeoJsonError(
                path, f"{role} must be a JSON object, not {_shown(data)}"
            )
        kind, flavour = _type(cast("Mapping[str, Any]", data), path)
        if kind not in allowed:
            raise InvalidGeoJsonError(
                f"{path}.type", f"{role} cannot be a {data['type']!r}"
            )
        if flavour is not self._flavour:
            raise InvalidGeoJsonError(
                f"{path}.type",
                f"{data['type']!r} does not belong in {_FLAVOUR_NAMES[self._flavour]}; "
                f"it would be {kind.name_in(self._flavour)!r}. A document mixing "
                "plain and AnyCrs types leaves the CRS of its positions a guess",
            )
        return kind

    def _member(self, key: str, value: object, path: str, *, root: bool) -> object:
        """Copy a member, refusing those that would be wrong left unconverted."""
        if key == "type":
            return value
        if key == "bbox":
            # Refuses any integer too long to be a float, so any too long to read.
            return None if value is None else _read_bbox(value, f"{path}.{key}")
        if self._owned:
            copied: object = value
        else:
            copied = _fast_copy_json(value, self._int_bits)
            if copied is _SENTINEL:
                _refuse_long_integers({key: value}, path)
                copied = copy.deepcopy(value)
        if key != "properties" and key != "id":
            if key == COORD_REF_SYS and value is not None:
                member = f"{path}.{key}"
                self._jsonfg(member)
                if self._in_geometry:
                    raise InvalidGeoJsonError(
                        member,
                        "a coordRefSys does not apply to a feature's geometry, which "
                        "is WGS 84 longitude and latitude; JSON-FG states other CRSs "
                        "for the feature's place",
                    )
            elif key == "conformsTo" and _is_array(value):
                conformance = cast("Sequence[object]", value)
                if any(
                    isinstance(uri, str) and uri.startswith(_JSONFG_CONFORMANCE)
                    for uri in conformance
                ):
                    self._jsonfg(f"{path}.{key}")
            elif not root and (key in ANYCRS_MEMBERS or key == LEGACY_CRS):
                if value is not None and value != "":
                    raise UnsupportedGeoJsonError(
                        f"{path}.{key}",
                        f"{key} is read only on the document's root, which states "
                        "the CRS of every position in it",
                    )
        return copied

    def _record(self, out: dict[str, Any], kind: Kind, path: str, first: int) -> None:
        self.typed.append((out, kind))
        if out.get("bbox") is not None:
            self.bounding_boxes.append(
                BoundingBox(path, out, range(first, len(self.geometries)))
            )

    def _jsonfg(self, path: str) -> None:
        """Note a JSON-FG member, which an AnyCrs document cannot have."""
        if self._flavour is Flavour.ANYCRS:
            raise InvalidGeoJsonError(
                path,
                "an AnyCrs document states its CRS in its own members, not in "
                "JSON-FG's",
            )
        self.jsonfg = True

    def _enter(self, data: Mapping[str, Any], path: str) -> bool:
        """Open the scope of an object's coordRefSys, if it has one."""
        value = data.get(COORD_REF_SYS)
        if value is None:
            return False
        self._scopes.append((f"{path}.{COORD_REF_SYS}", value))
        return True

    def _leave(self, scoped: bool) -> None:
        if scoped:
            self._scopes.pop()


def _load(value: object) -> tuple[Mapping[str, Any], bool]:
    """The document as a mapping, and whether it was parsed here."""
    owned = False
    data: object
    if isinstance(value, str | bytes | bytearray):
        try:
            data = json.loads(value)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise InvalidGeoJsonError(
                "$", f"the document is not JSON: {error}"
            ) from error
        except ValueError as error:
            # An integer longer than sys.get_int_max_str_digits() digits.
            raise InvalidGeoJsonError(
                "$", f"the document cannot be read: {error}"
            ) from error
        owned = True
    elif isinstance(value, Mapping):
        data = value
    elif hasattr(value, "__geo_interface__"):
        data = value.__geo_interface__
    else:
        raise TypeError(
            "a GeoJSON document is a mapping, JSON text or an object with a "
            f"__geo_interface__, not {type(value).__name__}"
        )
    if not isinstance(data, Mapping):
        raise InvalidGeoJsonError("$", f"must be a JSON object, not {_shown(data)}")
    return data, owned


def _type(data: Mapping[str, Any], path: str) -> tuple[Kind, Flavour]:
    """What an object is, and the flavour its ``type`` is written in."""
    name = data.get("type")
    if type(name) is str:
        found = _TYPE_MAP.get(name)
        if found is not None:
            return found
    if "type" not in data:
        raise InvalidGeoJsonError(path, "has no type")
    if not isinstance(name, str):
        raise InvalidGeoJsonError(
            f"{path}.type", f"must be a string, not {_shown(name)}"
        )
    plain = name.removeprefix(ANYCRS_PREFIX) if name.startswith(ANYCRS_PREFIX) else name
    if plain in _JSONFG_TYPES:
        raise UnsupportedGeoJsonError(
            f"{path}.type",
            f"{name!r} is a JSON-FG geometry type, which is not supported yet",
        )
    raise InvalidGeoJsonError(f"{path}.type", f"{name!r} is not a GeoJSON type")


def _read_point_fast(value: object) -> tuple[float, ...] | None:
    """Fast path for a plain 2D/3D GeoJSON Point coordinate array."""
    vt = type(value)
    if vt is list or vt is tuple:
        items: Any = value
        n = len(items)
        try:
            if n == 2:
                c0, c1 = items
                if (
                    (type(c0) is float or type(c0) is int)
                    and (type(c1) is float or type(c1) is int)
                    and math.isfinite(c0)
                    and math.isfinite(c1)
                ):
                    return (float(c0), float(c1))
            elif n == 3:
                c0, c1, c2 = items
                if (
                    (type(c0) is float or type(c0) is int)
                    and (type(c1) is float or type(c1) is int)
                    and (type(c2) is float or type(c2) is int)
                    and math.isfinite(c0)
                    and math.isfinite(c1)
                    and math.isfinite(c2)
                ):
                    return (float(c0), float(c1), float(c2))
        except OverflowError:
            return None
    return None


def _fast_copy_json(value: object, bits: int, depth: int = 0) -> object:
    """Copy plain JSON values in one pass while checking for long integers.

    Returns ``_SENTINEL`` when ``value`` holds an integer exceeding ``bits``,
    a non-plain container or object, or nesting past the recursion guard, so
    the caller falls back to :func:`_refuse_long_integers` and
    :func:`copy.deepcopy`.
    """
    t = type(value)
    if t is str or t is float or value is None or t is bool:
        return value
    if t is int:
        if bits and cast("int", value).bit_length() > bits:
            return _SENTINEL
        return value
    if depth >= 16:
        return _SENTINEL
    if t is dict:
        out_dict: dict[Any, Any] = {}
        d: dict[Any, Any] = value  # type: ignore[assignment]
        for k, v in d.items():
            kt = type(k)
            if kt is str or kt is float or k is None or kt is bool:
                pass
            elif kt is int:
                if bits and k.bit_length() > bits:
                    return _SENTINEL
            else:
                return _SENTINEL
            vt = type(v)
            if vt is str or vt is float or v is None or vt is bool:
                out_dict[k] = v
            elif vt is int:
                if bits and v.bit_length() > bits:
                    return _SENTINEL
                out_dict[k] = v
            else:
                copied = _fast_copy_json(v, bits, depth + 1)
                if copied is _SENTINEL:
                    return _SENTINEL
                out_dict[k] = copied
        return out_dict
    if t is list:
        out_list: list[Any] = []
        lst: list[Any] = value  # type: ignore[assignment]
        for item in lst:
            it = type(item)
            if it is str or it is float or item is None or it is bool:
                out_list.append(item)
            elif it is int:
                if bits and item.bit_length() > bits:
                    return _SENTINEL
                out_list.append(item)
            else:
                copied = _fast_copy_json(item, bits, depth + 1)
                if copied is _SENTINEL:
                    return _SENTINEL
                out_list.append(copied)
        return out_list
    return _SENTINEL


def _read_coordinates(value: object, path: str, kind: Kind) -> tuple[FloatArray, Shape]:
    """A geometry's positions, one row each, and how they nest."""
    plain = _read_plain(value, kind)
    if plain is not None:
        return plain
    return _read_values(value, path, kind)


def _read_values(value: object, path: str, kind: Kind) -> tuple[FloatArray, Shape]:
    """:func:`_read_coordinates` value by value, naming any that is wrong."""
    if not _is_array(value):
        raise InvalidGeoJsonError(path, f"must be an array, not {_shown(value)}")
    items = cast("Sequence[object]", value)
    if not len(items):
        return _EMPTY, ()
    flat: list[Position] = []
    shape: Shape
    depth = _DEPTHS[kind]
    if depth == 0:
        flat.append(_position(items, path))
        shape = None
    else:
        shape = _walk(items, path, depth, kind, flat)
    width = len(flat[0])
    for index, position in enumerate(flat):
        if len(position) != width:
            nesting = "".join(f"[{number}]" for number in _locate(shape, index))
            raise InvalidGeoJsonError(
                f"{path}{nesting}",
                f"has {len(position)} values, but the geometry's first position "
                f"has {width}; all positions of a geometry have as many",
            )
    return np.array(flat, dtype=np.float64), shape


def _read_plain(value: object, kind: Kind) -> tuple[FloatArray, Shape] | None:
    """A geometry's positions and how they nest, if they are as JSON text reads.

    Arrays of finite numbers, two or three to a position, nested as ``kind``
    nests them, every line of two positions or more and every ring closed:
    the common case, read without a Python call for each value. None for
    anything else, which :func:`_walk` reads value by value, to name what is
    wrong or to read numbers of other types.
    """
    if type(value) not in _ARRAYS or not value:
        return None
    depth = _DEPTHS[kind]
    items = cast("Sequence[Any]", value)
    nested = ([items], None) if depth == 0 else _plain_nesting(items, depth, kind)
    if nested is None:
        return None
    flat, shape = nested
    if not set(map(type, flat)) <= _ARRAYS:
        return None
    widths = set(map(len, flat))
    if len(widths) != 1 or not widths <= {2, 3}:
        return None
    if not set(map(type, chain.from_iterable(flat))) <= _NUMBERS:
        return None
    if kind in _RINGS and not _closed(flat, shape):
        return None
    try:
        positions = np.array(flat, dtype=np.float64)
    except OverflowError:
        return None
    if not np.isfinite(positions).all():
        return None
    return positions, shape


def _closed(flat: Sequence[Sequence[Any]], shape: Shape) -> bool:
    """Whether each ring of positions ``flat``, nested as ``shape``, is closed.

    Compared as read, which is cheaper than as floats for the few positions
    there are to compare; numbers equal only as floats, or a ring that ends
    in a tuple where it starts in a list, are left to :func:`_walk`.
    """
    end = 0
    for size in _sizes(shape):
        start, end = end, end + size
        if flat[start] != flat[end - 1]:
            return False
    return True


def _plain_nesting(
    items: Sequence[Any], depth: int, kind: Kind
) -> tuple[Sequence[Any], Shape] | None:
    """The positions an array nests ``depth`` deep, and how; None if not plain."""
    if depth == 1:
        count = len(items)
        if (kind in _LINES and count < 2) or (kind in _RINGS and count < 4):
            return None
        return items, count
    flat: list[Any] = []
    shape: list[Shape] = []
    for item in items:
        if type(item) not in _ARRAYS or (depth == 3 and not item):
            return None
        nested = _plain_nesting(item, depth - 1, kind)
        if nested is None:
            return None
        flat.extend(nested[0])
        shape.append(nested[1])
    return flat, tuple(shape)


def _sizes(shape: Shape) -> list[int]:
    """The number of positions in each innermost array, in document order."""
    if isinstance(shape, int):
        return [shape]
    if shape is None:
        return []
    return [size for part in shape for size in _sizes(part)]


def _walk(
    items: Sequence[object], path: str, depth: int, kind: Kind, flat: list[Position]
) -> Shape:
    """Collect the positions an array nests ``depth`` levels deep, checking it."""
    if depth == 1:
        start = len(flat)
        flat.extend(
            _position(item, f"{path}[{index}]") for index, item in enumerate(items)
        )
        count = len(items)
        if kind in _LINES and count < 2:
            raise InvalidGeoJsonError(
                path, f"a line has at least two positions, not {count}"
            )
        if kind in _RINGS:
            if count < 4:
                raise InvalidGeoJsonError(
                    path, f"a linear ring has at least four positions, not {count}"
                )
            if flat[start] != flat[-1]:
                raise InvalidGeoJsonError(
                    path, "a linear ring ends at the position it starts at"
                )
        return count
    parts: list[Shape] = []
    for index, item in enumerate(items):
        part = f"{path}[{index}]"
        if not _is_array(item):
            raise InvalidGeoJsonError(part, f"must be an array, not {_shown(item)}")
        members = cast("Sequence[object]", item)
        if depth == 3 and not len(members):
            raise InvalidGeoJsonError(part, "a polygon has at least one linear ring")
        parts.append(_walk(members, part, depth - 1, kind, flat))
    return tuple(parts)


def _position(value: object, path: str) -> Position:
    if not _is_array(value):
        raise InvalidGeoJsonError(
            path, f"a position is an array of numbers, not {_shown(value)}"
        )
    items = cast("Sequence[object]", value)
    count = len(items)
    if count < 2:
        raise InvalidGeoJsonError(
            path, f"a position has at least two numbers, not {count}"
        )
    if count > 3:
        raise UnsupportedGeoJsonError(
            path,
            f"positions of {count} numbers are not supported: RFC 7946 leaves "
            "what follows the third undefined",
        )
    return [_number(item, f"{path}[{index}]") for index, item in enumerate(items)]


def _read_bbox(value: object, path: str) -> list[float]:
    if not _is_array(value) or len(cast("Sequence[object]", value)) % 2:
        raise InvalidGeoJsonError(
            path, f"a bbox is an array of 2n numbers, not {_shown(value)}"
        )
    items = cast("Sequence[object]", value)
    if len(items) < 4:
        raise InvalidGeoJsonError(
            path, f"a bbox has at least four numbers, not {len(items)}"
        )
    return [_number(item, f"{path}[{index}]") for index, item in enumerate(items)]


def _number(value: object, path: str) -> float:
    """A finite number as a float. A boolean is not a number, though Python's is."""
    kind = type(value)
    if kind is float:
        number = cast("float", value)
    elif kind is int or (
        isinstance(value, numbers.Real | Decimal)
        and not isinstance(value, bool | np.bool_)
    ):
        try:
            number = float(cast("float", value))
        except (OverflowError, ValueError) as error:
            raise InvalidGeoJsonError(
                path, f"{_shown(value)} cannot be held as a 64-bit float"
            ) from error
    else:
        raise InvalidGeoJsonError(path, f"{_shown(value)} is not a number")
    if not math.isfinite(number):
        raise InvalidGeoJsonError(path, f"{number!r} is not a finite number")
    return number


def _is_array(value: object) -> bool:
    return isinstance(value, list | tuple) or (
        isinstance(value, np.ndarray) and value.ndim > 0
    )


def _refuse_long_integers(value: Mapping[Any, Any], path: str) -> None:
    """Refuse an integer in ``value``, or a key, that Python's json would not read.

    JSON text holding one is refused as it is parsed, so a mapping holding one
    is refused too: either way the same document is read, and can be written.
    """
    limit = sys.get_int_max_str_digits()
    # No more bits than this is fewer than limit + 1 digits, as 3.321928 < log2(10),
    # so 10**limit, slow for a large limit, is computed only for an integer as long.
    bits = limit * 3321928 // 1000000
    if not limit or not _may_hold_long_integer(value, bits):
        return

    def too_long(number: object) -> bool:
        return (
            isinstance(number, int)
            and number.bit_length() > bits
            and abs(number) >= _power_of_ten(limit)
        )

    reason = f"an integer of more than {limit} digits, which Python's json won't read"
    # Holding each container keeps its id from being reused by another one.
    seen: dict[int, object] = {}
    pending: list[tuple[object, str]] = [(value, path)]
    while pending:
        item, where = pending.pop()
        if too_long(item):
            raise InvalidGeoJsonError(where, reason)
        if isinstance(item, list | tuple | Mapping) and id(item) not in seen:
            seen[id(item)] = item
            members: list[tuple[object, str]] = []
            if isinstance(item, Mapping):
                for key, member in item.items():
                    if too_long(key):
                        raise InvalidGeoJsonError(where, f"has a key that is {reason}")
                    step = key if isinstance(key, str) else _shown(key)
                    members.append((member, f"{where}.{step}"))
            else:
                members = [(member, f"{where}[{i}]") for i, member in enumerate(item)]
            # Reversed, so that the first one too long is the one named.
            pending.extend(reversed(members))


def _may_hold_long_integer(value: Mapping[Any, Any], bits: int) -> bool:
    """Whether ``value`` holds an integer, or a key, of more than ``bits`` bits.

    The walk that names the path costs a string per value, so this one,
    without paths, keeps the common case cheap. Each container is walked
    once, so one that holds itself, which ``copy.deepcopy`` copies, ends; and
    held meanwhile, so a Mapping that makes a new one each time it is read
    cannot pass one off as another, freed one with the same id.
    """
    seen: dict[int, object] = {}
    pending: list[Any] = [value]
    while pending:
        container = pending.pop()
        if id(container) in seen:
            continue
        seen[id(container)] = container
        members = container
        if isinstance(container, Mapping):
            # By items(), as copy.deepcopy copies a mapping.
            members = []
            for key, member in container.items():
                if isinstance(key, int) and key.bit_length() > bits:
                    return True
                members.append(member)
        for member in members:
            if isinstance(member, int):
                if member.bit_length() > bits:
                    return True
            elif not isinstance(member, _SCALARS) and isinstance(
                member, list | tuple | Mapping
            ):
                pending.append(member)
    return False


# What JSON text reads to besides integers and containers, tested first as the
# test for a Mapping is slower.
_SCALARS: Final = (str, float, type(None))


@lru_cache(maxsize=1)
def _power_of_ten(exponent: int) -> int:
    return int(10**exponent)


def _nested(rows: Sequence[Position], shape: Shape, start: int) -> tuple[Any, int]:
    """``rows`` from ``start`` nested as ``shape``, and where they end."""
    if shape is None:
        return rows[start], start + 1
    if isinstance(shape, int):
        return list(rows[start : start + shape]), start + shape
    parts = []
    for part in shape:
        nested, start = _nested(rows, part, start)
        parts.append(nested)
    return parts, start


def _locate(shape: Shape, index: int) -> tuple[int, ...]:
    """The array indices of position ``index`` in coordinates nested as ``shape``."""
    if shape is None:
        return ()
    if isinstance(shape, int):
        return (index,)
    for number, part in enumerate(shape):
        size = _size(part)
        if index < size:
            return (number, *_locate(part, index))
        index -= size
    raise IndexError(index)


def _size(shape: Shape) -> int:
    if shape is None:
        return 1
    if isinstance(shape, int):
        return shape
    return sum(_size(part) for part in shape)


def _shown(value: object) -> str:
    try:
        text = repr(value)
    except ValueError:
        # More than sys.get_int_max_str_digits() digits, possibly nested in value.
        if isinstance(value, int):
            return "a number too long to show"
        return "a value that cannot be shown"
    return text if len(text) <= _SHOWN else f"{text[: _SHOWN - 3]}..."
