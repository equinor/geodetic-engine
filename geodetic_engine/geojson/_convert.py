"""Convert every position of a GeoJSON document to another CRS.

Private to :mod:`geodetic_engine.geojson`, which exports
:func:`convert_geojson`. The positions of each source CRS, with and without
a height, are transformed in one call to
:meth:`~geodetic_engine.geodesy.Transformation.transform_arrays`, so the
operation, grids, epoch and range checks are those of points; they are then
rounded, written back in the order the output flavour wants, and every
``bbox`` there was is computed again.
"""

from __future__ import annotations

import copy
import itertools
import math
from collections.abc import Container, Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, Literal, cast

import numpy as np
from numpy.typing import NDArray

from geodetic_engine.geodesy import (
    ArrayTransformationResult,
    CoordinateReferenceSystem,
    Transformation,
    TransformationFailedError,
)
from geodetic_engine.geodesy._antimeridian import (
    ANTIMERIDIANS,
    Antimeridian,
    crossings,
    cut,
    middles,
    turns,
)
from geodetic_engine.geodesy._crs_tools import (
    axis_permutation,
    compound,
    label,
    longitude,
)
from geodetic_engine.geodesy._failures import (
    failing_rows,
    first_failure,
    isolate,
    probe,
    relocated,
)
from geodetic_engine.geodesy._geojson_objects import geojson_object
from geodetic_engine.geodesy._rounding import Decimals, round_columns
from geodetic_engine.geodesy._segments import (
    SEGMENTS,
    Segments,
    densify_rows,
    require_length,
)
from geodetic_engine.geodesy._shared import shared_transformation
from geodetic_engine.geojson._model import (
    ANYCRS_MEMBERS,
    ANYCRS_PREFIX,
    COORD_REF_SYS,
    JSONFG_CORE,
    LEGACY_CRS,
    Document,
    Flavour,
    Geometry,
    Kind,
    Shape,
    _sizes,
    read_document,
)
from geodetic_engine.geojson._scope import (
    CRS84,
    CRS84H,
    METRE,
    Output,
    Source,
    Target,
    crs_parts,
    crs_reference,
    read_sources,
    read_target,
    vertical_members_stating,
)
from geodetic_engine.geojson.errors import GeoJsonCrsError
from geodetic_engine.units import Unit

if TYPE_CHECKING:
    import shapely
    from shapely.geometry.base import BaseGeometry

type FloatArray = NDArray[np.float64]
type OnError = Literal["raise", "withdraw", "nan"]
type Orientation = Literal["ccw", "cw"]

ON_ERRORS: Final = ("raise", "withdraw", "nan")
_ORIENTATIONS: Final = ("ccw", "cw")
_JSONFG_PREFIXES: Final = (
    "http://www.opengis.net/spec/json-fg-1/",
    "https://www.opengis.net/spec/json-fg-1/",
)
_HEIGHT_DIRECTIONS: Final = frozenset({"up", "down"})
# The geometries with segments between positions, which densify divides.
_SEGMENTED: Final = frozenset(
    {Kind.LINE_STRING, Kind.MULTI_LINE_STRING, Kind.POLYGON, Kind.MULTI_POLYGON}
)
# Half a turn of WGS 84 longitude, which RFC 7946 positions are in.
_HALF_TURN: Final = 180.0


@dataclass(frozen=True, slots=True, eq=False)
class GeoJsonResult:
    """A converted GeoJSON document and how it was converted.

    Attributes:
        document: The converted document, a new ``dict``: the input is never
            modified. With ``on_error="nan"``, a failed position holds NaN,
            which JSON cannot represent; :func:`json.dumps` writes it as
            ``NaN``, as the OSDU service does.
        success_count: Positions converted and written.
        total_count: Positions there were to convert.
        transformations: The provenance of each transformation applied, one
            per source CRS and number of values per position, as
            :meth:`~geodetic_engine.geodesy.ArrayTransformationResult.metadata_json_dict`
            gives it.
        operations_applied: A line of text per transformation and unit
            conversion, as the OSDU service reports them.
        failures: Each position that failed, by JSON path, with its error.
    """

    document: dict[str, Any]
    success_count: int
    total_count: int
    transformations: tuple[dict[str, Any], ...] = field(repr=False)
    operations_applied: tuple[str, ...]
    failures: tuple[tuple[str, TransformationFailedError], ...] = ()


def convert_geojson(
    document: object,
    target_crs: object,
    *,
    source_crs: object = None,
    operation: Any = None,
    target_unit_z: str | None = None,
    coordinate_epoch: float | None = None,
    output: Output = "auto",
    on_error: OnError = "raise",
    decimals: Decimals = None,
    densify: float | None = None,
    segments: Segments = "straight",
    antimeridian: Antimeridian | None = "split",
    orient: Orientation | None = None,
    fallback_operation: Any = None,
) -> GeoJsonResult:
    """Convert every position of a GeoJSON document to another CRS.

    The document is RFC 7946 GeoJSON, OSDU AnyCrs GeoJSON or OGC JSON-FG, with
    a ``FeatureCollection``, a ``Feature`` or a geometry at its root. Its
    structure, ``id``, ``properties``, foreign members and key order are
    kept; positions are converted, each ``bbox`` is computed again, and the
    members stating the CRS are written for the target.

    Where the positions are comes from the document: RFC 7946 is WGS 84
    (CRS84, or CRS84h with heights), AnyCrs states its CRS on its collection,
    a GeoJSON 2008 ``crs`` member names one, and a JSON-FG ``place`` is in the
    CRS of its nearest ``coordRefSys``, in that CRS's axis order.

    Args:
        document: The document: a mapping, JSON text, or an object with a
            ``__geo_interface__``.
        target_crs: The CRS to convert to, as anything
            :meth:`~geodetic_engine.geodesy.CoordinateReferenceSystem.from_user_input`
            accepts, an OSDU record id or persistableReference included. A
            compound CRS converts heights between vertical datums.
        source_crs: The CRS agreed with whoever wrote the document, for one
            that does not state its own (RFC 7946's \"prior arrangement\"). One
            that does must state the same.
        operation: The operation to apply, as for
            :class:`~geodetic_engine.geodesy.Transformation`; required for a
            datum change. The OSDU service's ``transformation``.
        target_unit_z: The unit to write heights in, as
            :func:`~geodetic_engine.units.length_unit` reads it: a symbol, an
            OSDU ``UnitOfMeasure`` id or a unit persistableReference. The
            OSDU service's ``toUnitZ``.
        coordinate_epoch: As for
            :meth:`~geodetic_engine.geodesy.Transformation.transform`; a
            JSON-FG ``coordRefSys`` may state it instead.
        output: ``\"auto\"`` keeps the document's family: AnyCrs stays AnyCrs,
            and plain GeoJSON is written as JSON-FG unless the target is WGS
            84 longitude and latitude. ``\"geojson\"``, ``\"anycrs\"``,
            ``\"jsonfg\"`` and ``\"jsonfg-plus\"`` choose one; ``\"jsonfg-plus\"``
            also gives each feature a ``geometry`` in WGS 84.
        on_error: What a position that cannot be transformed does:
            ``\"raise\"`` the error, naming the position by its JSON path;
            ``\"withdraw\"`` its feature's geometry, writing it as null; or
            write ``\"nan\"`` in its place, as the OSDU service does.
        decimals: Round converted values half up to this many decimals, one
            number for all, or one per value in ``xy`` order then height.
        densify: Insert vertices into each line and ring first, so that no
            segment is longer than this: RFC 7946 draws a segment straight in
            longitude and latitude, and it is not straight in another CRS.
            In source CRS units for straight segments, in metres along the
            ellipsoid for geodesics. The positions inserted are converted
            and counted with the others.
        segments: What a segment is in the source CRS: ``\"straight\"``, as
            GeoJSON has it, or ``\"geodesic\"``, the shortest line on the
            source CRS's ellipsoid, as boundaries are commonly defined.
            Geodesics need ``densify``.
        antimeridian: Positions written in a geographic CRS whose part crosses
            its antimeridian: ``\"split\"`` cuts the part there, into parts of
            a multipart geometry, as RFC 7946 (3.1.9) has it, closing a ring
            round a pole through the pole, and a ``bbox`` crosses it, its west
            bound east of its east one, as RFC 7946 (5.2) has it, where that
            box is the narrower and no wider than half a turn of longitude;
            ``\"unwrap\"`` carries the longitudes on past the antimeridian; and
            None keeps them as transformed, a segment going the long way round.
        orient: None keeps the vertex order as transformed; ``\"ccw\"`` winds
            exterior rings counterclockwise and holes clockwise (RFC 7946's
            right-hand rule), and ``\"cw\"`` the other way.
        fallback_operation: For ``\"jsonfg-plus\"``, the operation from the
            source CRS to WGS 84, if one is needed for the fallback geometry.

    Returns:
        The converted document, the counts of positions converted, and the
        provenance of every transformation applied.

    Raises:
        TypeError: If ``document`` is not a mapping, JSON text or an object
            with a ``__geo_interface__``.
        GeoJsonError: If the document is not GeoJSON this reads, or its CRS
            is not stated or contradicts ``source_crs``.
        ValueError: If an option is not valid for the document or the
            target, for example heights converted to a unit the output cannot
            state; if heights of no stated unit would become heights of a
            three-dimensional CRS; or if JSON-FG would state one epoch for
            positions at different epochs of a dynamic target.
        GeodesyError: If the transformation is refused: an operation must
            be named, a grid is missing, an epoch is needed.
        TransformationFailedError: With ``on_error=\"raise\"``, if a position
            cannot be transformed, naming it by its JSON path.

    Example:
        >>> result = convert_geojson(
        ...     {\"type\": \"Point\", \"coordinates\": [2.5, 63.5]},
        ...     \"EPSG:32631\",
        ...     decimals=2,
        ... )
        >>> result.document[\"coordinates\"], result.document[\"coordRefSys\"]
        ([475108.05, 7041396.93], 'http://www.opengis.net/def/crs/EPSG/0/32631')
    """
    if on_error not in ON_ERRORS:
        raise ValueError(f"on_error must be one of {ON_ERRORS}, not {on_error!r}")
    if orient is not None and orient not in _ORIENTATIONS:
        raise ValueError(f"orient must be one of {_ORIENTATIONS}, not {orient!r}")
    if segments not in SEGMENTS:
        raise ValueError(f"segments must be one of {SEGMENTS}, not {segments!r}")
    if antimeridian is not None and antimeridian not in ANTIMERIDIANS:
        raise ValueError(
            f"antimeridian must be one of {ANTIMERIDIANS} or None, not {antimeridian!r}"
        )
    if densify is not None:
        require_length(densify)
    elif segments == "geodesic":
        raise ValueError(
            "segments='geodesic' draws geodesics with densify, the longest "
            "segment in metres along the ellipsoid"
        )
    return _convert(
        document,
        target_crs,
        source_crs=source_crs,
        operation=operation,
        target_unit_z=target_unit_z,
        coordinate_epoch=coordinate_epoch,
        output=output,
        on_error=on_error,
        decimals=decimals,
        densify=densify,
        segments=segments,
        antimeridian=antimeridian,
        orient=orient,
        fallback_operation=fallback_operation,
        reasons=True,
    )


def _convert(
    document: object,
    target_crs: object,
    *,
    source_crs: object,
    operation: Any,
    target_unit_z: str | None,
    coordinate_epoch: float | None,
    output: Output,
    on_error: OnError,
    decimals: Decimals,
    densify: float | None,
    segments: Segments,
    antimeridian: Antimeridian | None,
    orient: Orientation | None,
    fallback_operation: Any,
    reasons: bool,
) -> GeoJsonResult:
    """:func:`convert_geojson`, with each failed position's reason or without.

    A reason costs a call per failed position, so with ``on_error="nan"`` and
    ``reasons`` false, the failed positions are only written as NaN and
    counted, in a fixed number of passes however many fail, and
    :attr:`GeoJsonResult.failures` is empty.
    """
    read = read_document(document, write_coordinates=False)
    target = read_target(
        target_crs, source=read.flavour, output=output, target_unit_z=target_unit_z
    )
    converter = _Converter(
        read,
        target,
        read_sources(read, source_crs),
        operation=operation,
        fallback_operation=fallback_operation,
        coordinate_epoch=coordinate_epoch,
        on_error=on_error,
        decimals=decimals,
        orient=orient,
        reasons=reasons,
        densify=densify,
        segments=segments,
        antimeridian=antimeridian,
    )
    return converter.run()


@dataclass(slots=True)
class _Group:
    """The positions of one source CRS with one number of values."""

    source: Source
    dimension: int
    crs: CoordinateReferenceSystem
    members: list[int]
    rows: FloatArray = field(init=False)
    starts: NDArray[np.intp] = field(init=False)
    owners: NDArray[np.intp] = field(init=False)
    # Members cut at the target CRS's antimeridian, as transformed, by geometry.
    cuts: dict[int, shapely.Geometry] = field(init=False, default_factory=dict)


class _Converter:
    def __init__(
        self,
        document: Document,
        target: Target,
        sources: Sequence[Source],
        *,
        operation: Any,
        fallback_operation: Any,
        coordinate_epoch: float | None,
        on_error: OnError,
        decimals: Decimals,
        orient: Orientation | None,
        reasons: bool = True,
        densify: float | None = None,
        segments: Segments = "straight",
        antimeridian: Antimeridian | None = None,
    ) -> None:
        self._document = document
        self._target = target
        self._sources = sources
        self._operation = operation
        self._fallback_operation = fallback_operation
        self._epoch = coordinate_epoch
        self._on_error: OnError = on_error
        self._decimals = decimals
        self._orient = orient
        self._densify = densify
        self._segments: Segments = segments
        self._antimeridian: Antimeridian | None = antimeridian
        # Fallback geometries cut at the antimeridian, by geometry.
        self._fallback_cuts: dict[int, shapely.Geometry] = {}
        # A densified geometry as it was read, and the position each of its
        # positions is or follows there, to name a failed one by its path.
        self._origins: dict[int, tuple[Geometry, NDArray[np.intp]]] = {}
        # Without reasons, a failed position written as NaN costs no call.
        self._reasons = reasons or on_error != "nan"
        self._transformations: dict[tuple[int, int, bool], Transformation] = {}
        self._provenance: list[dict[str, Any]] = []
        self._operations: list[str] = []
        self._failures: list[tuple[str, TransformationFailedError]] = []
        # Failed positions, by geometry: a position failing in the WGS 84
        # fallback as well counts once.
        self._failed: dict[int, set[int]] = {}
        self._written: dict[int, FloatArray] = {}
        self._fallback: dict[int, FloatArray] = {}
        self._z_unit: Unit | None = None
        self._z_written = False
        # The vertical CRS of each group of heights a 2D target carries through,
        # with the geometries of the group.
        self._carried: list[tuple[CoordinateReferenceSystem | None, list[int]]] = []
        self._epochs: dict[int, float | None] = {}
        self._place = target.flavour is Flavour.JSONFG and not target.lonlat
        self._primary = self._primaries()
        # Where a bbox finds the longitude of written positions, and half a
        # turn of it, to cross the antimeridian: in the target CRS, or WGS 84.
        self._target_longitude = self._longitude_column(target.crs)
        self._wgs84_longitude = (
            (0, _HALF_TURN) if self._antimeridian == "split" else None
        )
        # Geometries cut at the antimeridian, as written, by geometry.
        self._written_cuts: dict[int, shapely.Geometry] = {}

    def run(self) -> GeoJsonResult:
        if (
            self._target.flavour is Flavour.JSONFG
            and self._document.has_geometry_collection
        ):
            _refuse_nested_collections(self._document.root, "$")
        self._densified()
        document = self._document
        groups = self._groups()
        self._write_unconverted(groups)
        converted: list[tuple[_Group, FloatArray]] = []
        for group in groups:
            converted.append((group, self._convert(group)))
            if self._needs_fallback(group):
                self._convert_fallback(group)
        fallbacks = self._fallback_objects()
        for group, rows in converted:
            self._write(group, rows)
        self._place_features(fallbacks)
        self._withdraw()
        self._write_bounding_boxes()
        self._write_members()
        withdrawn = document.withdrawn
        if not withdrawn and not self._failed:
            total = success = sum(
                document.geometries[index].count for index in self._primary
            )
        else:
            total = success = 0
            for index in self._primary:
                count = document.geometries[index].count
                total += count
                if index not in withdrawn:
                    success += count - len(self._failed.get(index, ()))
        return GeoJsonResult(
            document=document.root,
            success_count=success,
            total_count=total,
            transformations=tuple(self._provenance),
            operations_applied=tuple(self._operations),
            failures=tuple(self._failures),
        )

    def _densified(self) -> None:
        """Insert vertices into each line and ring to convert, as densify asks."""
        if self._densify is None:
            return
        geometries = list(self._document.geometries)
        crss: dict[tuple[int, int], CoordinateReferenceSystem] = {}
        for index in sorted(self._primary):
            geometry = geometries[index]
            if not geometry.count or geometry.kind not in _SEGMENTED:
                continue
            source = self._sources[index]
            key = (id(source), geometry.dimension)
            if key not in crss:
                crss[key] = source.crs_for(geometry.dimension)
            crs = crss[key]
            width = geometry.dimension
            order = (
                list(range(width))
                if source.axis_order == "xy"
                else axis_permutation(crs, width, to_values=True)
            )
            sizes = _sizes(geometry.shape)
            parts = np.repeat(np.arange(len(sizes), dtype=np.intp), sizes)
            try:
                rows, dense_parts, origins = densify_rows(
                    np.ascontiguousarray(geometry.positions[:, order]),
                    parts,
                    crs,
                    self._densify,
                    self._segments,
                )
            except ValueError as error:
                raise GeoJsonCrsError(source.stated_by, str(error)) from error
            if len(rows) == geometry.count:
                continue
            counts = np.bincount(dense_parts, minlength=len(sizes)).tolist()
            reordered = rows[:, np.argsort(order)]
            geometries[index] = replace(
                geometry,
                _positions=reordered,
                _point=None,
                count=int(reordered.shape[0]),
                dimension=int(reordered.shape[1]) if len(reordered) else 0,
                shape=_resized(geometry.shape, iter(counts)),
            )
            self._origins[index] = (geometry, origins)
        self._document = replace(self._document, geometries=tuple(geometries))

    def _write_unconverted(self, groups: list[_Group]) -> None:
        """Write the coordinates of each geometry no group converts, as read.

        The others are written once converted. These are written first, as a
        place is copied for ``jsonfg-plus`` before it is.
        """
        if sum(len(group.members) for group in groups) == len(
            self._document.geometries
        ):
            return
        converted = {index for group in groups for index in group.members}
        for index, geometry in enumerate(self._document.geometries):
            if index not in converted:
                geometry.write(geometry.positions.tolist() if geometry.count else [])

    def _primaries(self) -> frozenset[int]:
        """The geometries to convert: each feature's place, else its geometry."""
        document = self._document
        if document.flavour is not Flavour.JSONFG:
            return frozenset(range(len(document.geometries)))
        primary = set()
        for index, geometry in enumerate(document.geometries):
            if geometry.feature is None:
                primary.add(index)
                continue
            has_place = document.features[geometry.feature].target.get("place")
            if geometry.placed == (has_place is not None):
                primary.add(index)
        return frozenset(primary)

    def _groups(self) -> list[_Group]:
        groups: dict[tuple[Any, ...], _Group] = {}
        definitions: dict[int, str] = {}

        def definition(crs: CoordinateReferenceSystem | None) -> str | None:
            if crs is None:
                return None
            if id(crs) not in definitions:
                definitions[id(crs)] = crs.crs.to_wkt()
            return definitions[id(crs)]

        geoms = self._document.geometries
        sources = self._sources
        indices: Sequence[int] = (
            range(len(geoms))
            if len(self._primary) == len(geoms)
            else sorted(self._primary)
        )
        prev_source: Source | None = None
        prev_dim = -1
        prev_group: _Group | None = None
        for index in indices:
            geometry = geoms[index]
            if not geometry.count:
                continue
            source = sources[index]
            dim = geometry.dimension
            if source is prev_source and dim == prev_dim and prev_group is not None:
                prev_group.members.append(index)
                continue
            # Scopes stating the same CRS, order, epoch and unit are one batch.
            key = (
                definition(source.crs),
                definition(source.vertical),
                source.axis_order,
                source.epoch,
                source.z_unit,
                dim,
            )
            group = groups.get(key)
            if group is None:
                crs = source.crs_for(dim)
                group = _Group(source, dim, crs, [])
                groups[key] = group
            group.members.append(index)
            prev_source, prev_dim, prev_group = source, dim, group
        for group in groups.values():
            geometries = [geoms[i] for i in group.members]
            if all(g._point is not None for g in geometries):
                group.rows = np.array([g._point for g in geometries], dtype=np.float64)
                group.starts = np.arange(len(geometries), dtype=np.intp)
                group.owners = group.starts
            else:
                counts = np.array([g.count for g in geometries], dtype=np.intp)
                group.rows = np.concatenate([g.positions for g in geometries])
                group.starts = np.concatenate([[0], np.cumsum(counts)[:-1]]).astype(
                    np.intp
                )
                group.owners = np.repeat(np.arange(len(geometries)), counts)
        return list(groups.values())

    def _convert(self, group: _Group) -> FloatArray:
        """The group's positions in the target CRS, in value order."""
        source, crs = group.source, group.crs
        rows = self._value_order(group.rows, crs, source.axis_order)
        transformation = self._transformation(crs, group.dimension, fallback=False)
        if group.dimension == 3:
            rows[:, 2] = _height_input(
                rows[:, 2], source, crs, transformation.target_crs
            )
            if self._target.crs.dimension == 2:
                self._carried.append((crs_parts(crs)[1], group.members))
        epoch = self._epoch_for(source)
        self._epochs.update(dict.fromkeys(group.members, epoch))
        columns = self._run(transformation, rows, epoch, group)
        if len(columns) != group.dimension:
            raise ValueError(
                f"{label(transformation.target_crs)} gives {len(columns)} values "
                f"per position for {group.dimension}, which is not a GeoJSON position"
            )
        out = np.column_stack(columns)
        if group.dimension == 3:
            out[:, 2] = self._heights(out[:, 2], source, crs, transformation)
        group.cuts = self._cuts(group, out, rows, transformation, epoch)
        return _rounded(out, self._decimals)

    def _convert_fallback(self, group: _Group) -> None:
        """WGS 84 positions for the fallback geometry of ``jsonfg-plus``."""
        source, crs = group.source, group.crs
        rows = self._value_order(group.rows, crs, source.axis_order)
        cuts: dict[int, shapely.Geometry] = {}
        if source.crs is not None:
            if group.dimension == 3:
                # RFC 7946 heights are metres, whatever the source CRS carries.
                rows[:, 2] = _height_input(
                    rows[:, 2],
                    source,
                    crs,
                    CoordinateReferenceSystem.from_user_input(CRS84H),
                )
            transformation = self._transformation(crs, group.dimension, fallback=True)
            epoch = self._epoch_for(source)
            columns = self._run(transformation, rows, epoch, group)
            moved = np.column_stack(columns)
            cuts = self._cuts(group, moved, rows, transformation, epoch)
            rows = moved
        rows = _rounded(rows, self._decimals)
        if self._orient is not None:
            rows = _wound(rows, *self._rings(group, cuts), self._orient)
        for position, index in enumerate(group.members):
            if self._feature_lacks_geometry(index):
                if index in cuts:
                    shape = self._finished(cuts[index], None)
                    self._fallback_cuts[index] = shape
                    self._fallback[index] = _positions(shape)
                    continue
                geometry = self._document.geometries[index]
                start = int(group.starts[position])
                self._fallback[index] = rows[start : start + geometry.count]

    def _rings(
        self, group: _Group, cut: Container[int]
    ) -> tuple[NDArray[np.intp], NDArray[np.intp], NDArray[np.bool_]]:
        """Where each polygon ring of the group is, for :func:`_wound`.

        Its first row, its number of rows, and whether it is a shell; but for
        the members in ``cut``, which are wound as they are cut.
        """
        starts: list[int] = []
        sizes: list[int] = []
        shells: list[bool] = []
        for position, index in enumerate(group.members):
            if index in cut:
                continue
            start = int(group.starts[position])
            for polygon in _ring_sizes(self._document.geometries[index]):
                for number, size in enumerate(polygon):
                    starts.append(start)
                    sizes.append(size)
                    shells.append(number == 0)
                    start += size
        return (
            np.array(starts, dtype=np.intp),
            np.array(sizes, dtype=np.intp),
            np.array(shells, dtype=np.bool_),
        )

    def _cuts(
        self,
        group: _Group,
        moved: FloatArray,
        rows: FloatArray,
        transformation: Transformation,
        epoch: float | None,
    ) -> dict[int, shapely.Geometry]:
        """The members of ``group`` that cross the target CRS's antimeridian, cut.

        ``moved`` are the group's positions as transformed, and ``rows`` as
        given to the transformation, in value order. Where the middle of a
        source segment goes tells one that crosses from one that goes the long
        way round. A member with a position that failed is kept as it is.
        """
        mode = self._antimeridian
        if mode is None or len(moved) < 2:
            return {}
        bounds = longitude(transformation.target_crs)
        if bounds is None:
            return {}
        half, pole = bounds
        # Only a line or polygon with two positions half a turn apart can
        # cross it, which is seldom: the others cost no more than this.
        jumps = np.flatnonzero(np.abs(np.diff(moved[:, 0])) > half)
        owners = group.owners
        within = jumps[owners[jumps] == owners[jumps + 1]]
        suspects = [
            position
            for position in np.unique(owners[within]).tolist()
            if self._document.geometries[group.members[position]].kind in _SEGMENTED
        ]
        if not suspects:
            return {}
        geometries = [self._document.geometries[group.members[p]] for p in suspects]
        at = np.concatenate(
            [
                np.arange(int(group.starts[p]), int(group.starts[p]) + g.count)
                for p, g in zip(suspects, geometries, strict=True)
            ]
        )
        sizes = [size for geometry in geometries for size in _sizes(geometry.shape)]
        parts = np.repeat(np.arange(len(sizes), dtype=np.intp), sizes)
        lon = moved[at, 0]
        # A segment is within a part, so its end is the row after its start.
        crossing = crossings(
            lon,
            parts,
            half,
            lambda some: middles(transformation, rows, at[some], epoch),
        )
        if not crossing.any():
            return {}
        turned = turns(lon, parts, crossing)
        cuts: dict[int, shapely.Geometry] = {}
        start = 0
        for position, geometry in zip(suspects, geometries, strict=True):
            stop = start + geometry.count
            values = moved[at[start:stop]]
            if turned[start:stop].any() and np.isfinite(values).all():
                cuts[group.members[position]] = _cut(
                    geometry, values, turned[start:stop], mode, half, pole
                )
            start = stop
        return cuts

    def _finished(
        self, shape: shapely.Geometry, crs: CoordinateReferenceSystem | None
    ) -> shapely.Geometry:
        """A cut geometry rounded and wound as asked, in ``crs``'s declared order.

        In value order for a ``crs`` of None.
        """
        import shapely

        finished = shapely.set_coordinates(
            shape, _rounded(_positions(shape), self._decimals)
        )
        if self._orient is not None:
            # Wound in value order, as an uncut geometry is.
            finished = shapely.orient_polygons(
                finished, exterior_cw=self._orient == "cw"
            )
        if crs is not None:
            rows = _positions(finished)
            finished = shapely.set_coordinates(
                finished, rows[:, axis_permutation(crs, rows.shape[1], to_values=False)]
            )
        return finished

    def _needs_fallback(self, group: _Group) -> bool:
        if not (self._place and self._target.plus):
            return False
        return any(self._feature_lacks_geometry(index) for index in group.members)

    def _feature_lacks_geometry(self, index: int) -> bool:
        feature = self._document.geometries[index].feature
        if feature is None:
            return False
        target = self._document.features[feature].target
        return target.get("place") is None or target.get("geometry") is None

    def _transformation(
        self, crs: CoordinateReferenceSystem, dimension: int, *, fallback: bool
    ) -> Transformation:
        key = (id(crs), dimension, fallback)
        if key not in self._transformations:
            if fallback:
                wgs84 = CoordinateReferenceSystem.from_user_input(
                    CRS84H if crs.dimension == 3 else CRS84
                )
                self._transformations[key] = shared_transformation(
                    crs, wgs84, self._fallback_operation
                )
            else:
                self._transformations[key] = shared_transformation(
                    crs, self._target_for(dimension, crs), self._operation
                )
        return self._transformations[key]

    def _target_for(
        self, dimension: int, crs: CoordinateReferenceSystem
    ) -> CoordinateReferenceSystem:
        """The target CRS for positions of ``dimension`` values in ``crs``.

        Without its height axis for positions without one. With one for
        RFC 7946 positions from a 3D CRS, whose heights RFC 7946 states are
        ellipsoidal, so they are transformed rather than carried through. For
        AnyCrs output to a 2D target, compound with the source's vertical CRS
        when it states one, so heights are carried in that vertical CRS.
        """
        target = self._target.crs
        if dimension == 2 and target.dimension == 3:
            if self._place:
                raise ValueError(
                    f"JSON-FG positions have as many values as their CRS has axes, "
                    f"and these have two where {label(target)} has three; give a "
                    "two-dimensional target CRS, or write output='anycrs'"
                )
            return CoordinateReferenceSystem.from_user_input(target.crs.to_2d())
        if dimension == 3 and target.dimension == 2 and self._place:
            raise ValueError(
                f"JSON-FG positions have as many values as their CRS has axes, and "
                f"{label(target)} has no height; give a three-dimensional target "
                "CRS, such as a compound one, or write output='anycrs'"
            )
        rfc_7946 = self._target.flavour is not Flavour.ANYCRS
        if dimension == 3 and target.dimension == 2:
            if rfc_7946 and crs.dimension == 3:
                return CoordinateReferenceSystem.from_user_input(target.crs.to_3d())
            if not rfc_7946 and (vertical := crs_parts(crs)[1]) is not None:
                return compound(target, vertical)
        return target

    def _epoch_for(self, source: Source) -> float | None:
        if source.epoch is None:
            epoch = self._epoch
        elif self._epoch is None or math.isclose(self._epoch, source.epoch):
            epoch = source.epoch
        else:
            raise GeoJsonCrsError(
                source.stated_by,
                f"the document states the coordinate epoch {source.epoch}, not "
                f"coordinate_epoch, {self._epoch}",
            )
        return epoch

    def _run(
        self,
        transformation: Transformation,
        rows: FloatArray,
        epoch: float | None,
        group: _Group,
    ) -> tuple[FloatArray, ...]:
        """Transformed columns; a failed row is NaN unless that raises."""
        provenance = probe(transformation, rows.shape[1], epoch)
        failed = 0
        if self._on_error == "raise":
            try:
                result = transformation.transform_arrays(rows, coordinate_epoch=epoch)
            except TransformationFailedError as error:
                row, failing = error.point, error
                if row is None or not 0 <= row < len(rows):
                    failure = first_failure(transformation, rows, epoch)
                    if failure is None:
                        raise
                    row, failing = failure.index, failure.error
                raise relocated(failing, self._path(group, row)) from error
            columns = result.columns
        elif not self._reasons:
            columns, marked = failing_rows(transformation, rows, epoch)
            failed = self._count_failed(group, np.flatnonzero(marked))
        else:
            isolated = isolate(transformation, rows, epoch)
            columns = isolated.columns
            failed = len(isolated.failures)
            for failure in isolated.failures:
                path = self._path(group, failure.index)
                located = relocated(failure.error, path)
                position = int(group.owners[failure.index])
                index = group.members[position]
                if (
                    self._on_error == "withdraw"
                    and self._document.geometries[index].feature is None
                ):
                    # A geometry outside any feature has no feature to withdraw.
                    raise located from failure.error
                failed_here = self._failed.setdefault(index, set())
                local = failure.index - int(group.starts[position])
                if local not in failed_here:
                    failed_here.add(local)
                    self._failures.append((path, located))
        self._record(transformation, provenance, len(rows), failed)
        return columns

    def _count_failed(self, group: _Group, rows: NDArray[np.intp]) -> int:
        """Count failed rows against their geometries, without their reasons."""
        positions = group.owners[rows]
        local = rows - group.starts[positions]
        for position, index in zip(positions.tolist(), local.tolist(), strict=True):
            self._failed.setdefault(group.members[position], set()).add(index)
        return len(rows)

    def _record(
        self,
        transformation: Transformation,
        provenance: ArrayTransformationResult,
        count: int,
        failed: int,
    ) -> None:
        self._provenance.append(provenance.metadata_json_dict())
        operation = transformation.operation
        name = operation.name
        if operation.authority_code:
            name = f"{name} ({operation.authority_code})"
        line = (
            f"{count} positions from {label(transformation.source_crs)} to "
            f"{label(transformation.target_crs)} using {name}"
        )
        if failed:
            line += f"; {failed} failed"
        self._operations.append(line)

    def _path(self, group: _Group, row: int) -> str:
        position = int(group.owners[row])
        index = group.members[position]
        local = row - int(group.starts[position])
        if index not in self._origins:
            return self._document.geometries[index].position_path(local)
        read, origins = self._origins[index]
        path = read.position_path(int(origins[local]))
        first = int(np.searchsorted(origins, origins[local]))
        if local > first:
            return f"{path} (vertex {local - first} densify inserted after it)"
        return path

    def _value_order(
        self, rows: FloatArray, crs: CoordinateReferenceSystem, axis_order: str
    ) -> FloatArray:
        if axis_order == "xy":
            return rows.copy()
        return rows[:, axis_permutation(crs, rows.shape[1], to_values=True)]

    def _heights(
        self,
        heights: FloatArray,
        source: Source,
        crs: CoordinateReferenceSystem,
        transformation: Transformation,
    ) -> FloatArray:
        """Heights in the unit to write them in, noting that unit."""
        produced = transformation.target_crs
        unit: Unit | None
        if produced.dimension == 3:
            unit = _third_unit(produced)
        elif _height_axis(crs) is not None or crs.dimension == 3:
            unit = _third_unit(crs)
        else:
            unit = source.z_unit
        wanted = self._target.z_unit
        if wanted is not None:
            if unit is None:
                raise ValueError(
                    f"{source.stated_by} does not state the unit of its heights, "
                    f"so they cannot be written in {wanted.symbol!r}"
                )
            if unit.scale != wanted.scale:
                heights = heights * (unit.scale / wanted.scale)
                line = f"heights converted from {unit.symbol} to {wanted.symbol}"
                if line not in self._operations:
                    self._operations.append(line)
            unit = wanted
        elif self._z_written and unit != self._z_unit:
            # An AnyCrs document states one unit for all its heights.
            first = self._z_unit
            if first is None or unit is None:
                raise ValueError(
                    "the document's heights are in more than one unit, not all "
                    "stated, and it can state only one; give target_unit_z for "
                    "heights whose units are all stated"
                )
            if unit.scale != first.scale:
                heights = heights * (unit.scale / first.scale)
                line = f"heights converted from {unit.symbol} to {first.symbol}"
                if line not in self._operations:
                    self._operations.append(line)
            unit = first
        if not self._z_written:
            self._z_unit, self._z_written = unit, True
        return heights

    def _fallback_objects(self) -> dict[int, Any]:
        """For ``jsonfg-plus``, each feature's WGS 84 geometry, by feature."""
        objects: dict[int, Any] = {}
        for index, rows in self._fallback.items():
            geometry = self._document.geometries[index]
            shape = self._fallback_cuts.get(index)
            if shape is None:
                geometry.write(rows.tolist())
            else:
                geometry.target["coordinates"] = geojson_object(shape)["coordinates"]
                # The copy keeps this type; the place is given its own back
                # when every type is renamed.
                geometry.target["type"] = _kind(shape).value
        for index in self._fallback:
            feature = self._document.geometries[index].feature
            if feature is None or feature in objects:
                continue
            target = self._document.features[feature].target
            place = target.get("place")
            copied = copy.deepcopy(
                place if place is not None else target.get("geometry")
            )
            _as_fallback(copied)
            _rebox(copied, _HALF_TURN if self._antimeridian == "split" else None)
            objects[feature] = copied
        for index in self._fallback_cuts:
            geometry = self._document.geometries[index]
            geometry.target["type"] = geometry.kind.name_in(self._document.flavour)
        return objects

    def _write(self, group: _Group, rows: FloatArray) -> None:
        crs = self._transformation(
            group.crs, group.dimension, fallback=False
        ).target_crs
        if self._orient is not None:
            rows = _wound(rows, *self._rings(group, group.cuts), self._orient)
        if self._place and len(rows):
            rows = rows[:, axis_permutation(crs, rows.shape[1], to_values=False)]
        all_lists = (
            rows.tolist() if rows.size and len(group.cuts) < len(group.members) else []
        )
        need_written = bool(self._document.bounding_boxes)
        cuts = group.cuts
        geoms = self._document.geometries
        starts = group.starts.tolist()
        for position, index in enumerate(group.members):
            geometry = geoms[index]
            if cuts and index in cuts:
                shape = self._finished(cuts[index], crs if self._place else None)
                geometry.target["coordinates"] = geojson_object(shape)["coordinates"]
                self._document.rekind(geometry.target, _kind(shape))
                if need_written:
                    self._written[index] = _positions(shape)
                self._written_cuts[index] = shape
                continue
            start = starts[position]
            count = geometry.count
            if need_written:
                self._written[index] = rows[start : start + count]
            if geometry.shape is None and count == 1:
                geometry.target["coordinates"] = all_lists[start]
            else:
                geometry.write(all_lists[start : start + count])

    def _place_features(self, fallbacks: dict[int, Any]) -> None:
        """Put each feature's converted geometry where the output flavour wants it."""
        if not self._place and self._document.flavour is not Flavour.JSONFG:
            # Outside JSON-FG a place can only be null, so the geometry stays.
            for feature in self._document.features:
                target = feature.target
                target.setdefault("geometry", None)
                target.pop("place", None)
            return
        for number, feature in enumerate(self._document.features):
            target = feature.target
            place = target.get("place")
            primary = place if place is not None else target.get("geometry")
            secondary = target.get("geometry") if place is not None else None
            if self._place:
                if primary is None:
                    continue
                if secondary is None:
                    secondary = fallbacks.get(number)
                _put(target, "geometry", secondary)
                _put(target, "place", primary, after="geometry")
            else:
                _put(target, "geometry", primary)
                target.pop("place", None)

    def _withdraw(self) -> None:
        if self._on_error != "withdraw":
            return
        for index in sorted(self._failed):
            feature = self._document.geometries[index].feature
            if feature is not None:
                self._document.withdraw(self._document.features[feature])

    def _write_bounding_boxes(self) -> None:
        document = self._document
        if not document.bounding_boxes:
            return
        withdrawn = document.withdrawn
        # A feature's or collection's bbox; one inside a geometry object
        # bounds that object's own positions.
        containers = {id(feature.target) for feature in document.features}
        if document.kind is Kind.FEATURE_COLLECTION:
            containers.add(id(document.root))
        for box in document.bounding_boxes:
            if box.target.get("bbox") is None:
                continue
            indices = [i for i in box.geometries if i not in withdrawn]
            if id(box.target) in containers:
                fallback = [i for i in indices if i in self._fallback or self._kept(i)]
                # WGS 84 positions, beside places, or the target's.
                wgs84 = self._place and bool(fallback)
                chosen = fallback if wgs84 else indices
                rows = [self._bbox_rows(i) for i in chosen]
            else:
                # A geometry object is all in a place, or all beside it.
                wgs84 = bool(indices) and self._is_kept(indices[0])
                chosen = indices
                rows = [self._own_rows(i) for i in indices]
            axes = len(box.target["bbox"]) // 2
            bounds = _box(rows, axes)
            if bounds is None:
                box.target.pop("bbox", None)
                continue
            self._cross(bounds, axes, chosen, rows, wgs84=wgs84)
            box.target["bbox"] = bounds

    def _is_kept(self, index: int) -> bool:
        """Whether a geometry is written with its WGS 84 positions as read."""
        return self._place and self._kept(index)

    def _longitude_column(
        self, crs: CoordinateReferenceSystem
    ) -> tuple[int, float] | None:
        """The column of the longitude of positions written in ``crs``, and half a turn.

        None for a CRS without one, or positions not cut at its antimeridian.
        """
        if self._antimeridian != "split":
            return None
        bounds = longitude(crs)
        if bounds is None:
            return None
        return (crs.value_axis_order[0] if self._place else 0), bounds[0]

    def _cross(
        self,
        bounds: list[float],
        axes: int,
        indices: Sequence[int],
        rows: Sequence[FloatArray | None],
        *,
        wgs84: bool,
    ) -> None:
        """Make ``bounds`` cross the antimeridian where that box is the smaller.

        Only where the box spans half a turn of longitude or more: a gap that
        wide between parts is left out, as RFC 7946 (5.2) has it. ``rows`` are
        WGS 84 positions, or the target's.
        """
        place = self._wgs84_longitude if wgs84 else self._target_longitude
        if place is None:
            return
        column, half = place
        if column >= axes or bounds[axes + column] - bounds[column] < half:
            return
        # One pass over the positions of the geometries as read, and one per
        # geometry cut, which has parts of its own.
        lon: list[FloatArray] = []
        sizes: list[int] = []
        spans: list[FloatArray] = []
        for index, values in zip(indices, rows, strict=True):
            if values is None or not len(values):
                continue
            shape = (self._fallback_cuts if wgs84 else self._written_cuts).get(index)
            if shape is not None:
                spans.append(_shape_spans(shape, column))
            else:
                lon.append(values[:, column])
                sizes.extend(_part_sizes(self._document.geometries[index]))
        if lon:
            spans.append(_part_spans(np.concatenate(lon), sizes))
        if not spans:
            return
        across = _across(np.concatenate(spans), half)
        if across is not None:
            bounds[column], bounds[axes + column] = across

    def _kept(self, index: int) -> bool:
        """Whether a geometry is a feature's WGS 84 geometry kept beside its place."""
        return index not in self._primary

    def _bbox_rows(self, index: int) -> FloatArray | None:
        if index in self._fallback:
            return self._fallback[index]
        return self._own_rows(index)

    def _own_rows(self, index: int) -> FloatArray | None:
        """The positions a geometry is written with."""
        if index in self._written:
            return self._written[index]
        if self._place and self._kept(index):
            return self._document.geometries[index].positions
        return None

    def _write_members(self) -> None:
        """Write the members that state the CRS, as the output flavour does."""
        document = self._document
        root = document.root
        flavour = self._target.flavour
        document.retype(
            Flavour.ANYCRS if flavour is Flavour.ANYCRS else Flavour.GEOJSON
        )
        root.pop(LEGACY_CRS, None)
        # Every document: a null coordRefSys does not make one JSON-FG.
        for target, _ in document.typed:
            if target is not root:
                target.pop(COORD_REF_SYS, None)
        if flavour is not Flavour.JSONFG:
            _drop_jsonfg_conformance(root)
            root.pop(COORD_REF_SYS, None)
        if flavour is Flavour.ANYCRS:
            self._write_anycrs(root)
            return
        for key in ANYCRS_MEMBERS:
            root.pop(key, None)
        if flavour is Flavour.GEOJSON:
            return
        conformance = root.get("conformsTo")
        uris = list(conformance) if isinstance(conformance, list) else []
        if JSONFG_CORE not in uris:
            uris.insert(0, JSONFG_CORE)
        _put(root, "conformsTo", uris)
        if self._place:
            self._write_coord_ref_sys(root)
        else:
            root.pop(COORD_REF_SYS, None)

    def _write_coord_ref_sys(self, root: dict[str, Any]) -> None:
        """The target's ``coordRefSys``, with the epoch of a dynamic target.

        JSON-FG states one ``coordRefSys`` for a feature collection, on the
        collection, so positions at different epochs cannot be written in one.
        """
        if not self._target.crs.is_dynamic:
            _put(root, COORD_REF_SYS, self._target.coord_ref_sys(None))
            return
        distinct = set(self._epochs.values())
        if len(distinct) > 1:
            stated = ", ".join(sorted(str(epoch) for epoch in distinct))
            raise ValueError(
                f"JSON-FG states one coordinate epoch for a document, and these "
                f"positions in the dynamic CRS {label(self._target.crs)} are at "
                f"epochs {stated}; convert them separately, or to a static CRS"
            )
        epoch = next(iter(distinct), None)
        _put(root, COORD_REF_SYS, self._target.coord_ref_sys(epoch))

    def _write_anycrs(self, root: dict[str, Any]) -> None:
        target = self._target
        if target.record_id is None:
            root.pop("CoordinateReferenceSystemID", None)
        else:
            _put(root, "CoordinateReferenceSystemID", target.record_id)
        _put(root, "persistableReferenceCrs", target.crs_reference())
        heights = 3 in self._document.dimensions
        vertical = target.vertical_reference()
        carried = None
        if vertical is None and heights and self._target.crs.dimension == 2:
            carried = self._carried_vertical()
        if carried is not None:
            # A member is kept only if it states the carried CRS here: a record
            # id this proj.db cannot resolve may name another one elsewhere.
            stating = vertical_members_stating(root, carried)
            if "VerticalCoordinateReferenceSystemID" not in stating:
                root.pop("VerticalCoordinateReferenceSystemID", None)
            if "persistableReferenceVerticalCrs" not in stating:
                _put(root, "persistableReferenceVerticalCrs", crs_reference(carried))
        else:
            root.pop("VerticalCoordinateReferenceSystemID", None)
            if vertical is None:
                root.pop("persistableReferenceVerticalCrs", None)
            else:
                _put(root, "persistableReferenceVerticalCrs", vertical)
        root.pop("VerticalUnitID", None)
        if heights and self._z_unit is not None:
            _put(root, "persistableReferenceUnitZ", self._z_unit.reference())
        else:
            root.pop("persistableReferenceUnitZ", None)

    def _carried_vertical(self) -> CoordinateReferenceSystem | None:
        """The vertical CRS of the heights a 2D target carries through and writes."""
        withdrawn = self._document.withdrawn
        distinct: list[CoordinateReferenceSystem | None] = []
        for vertical, members in self._carried:
            if vertical not in distinct and not withdrawn.issuperset(members):
                distinct.append(vertical)
        if len(distinct) > 1:
            raise ValueError(
                f"heights carried through to {label(self._target.crs)} are in "
                "different vertical CRSs, and an AnyCrs document states one; give "
                "a compound target CRS, or convert them separately"
            )
        return distinct[0] if distinct else None


def _put(
    target: dict[str, Any], key: str, value: Any, *, after: str | None = None
) -> None:
    """Set a member, in its place if it has one, else after ``after`` or last."""
    if key in target or after is None or after not in target:
        target[key] = value
        return
    items = list(target.items())
    target.clear()
    for name, item in items:
        target[name] = item
        if name == after:
            target[key] = value


def _drop_jsonfg_conformance(root: dict[str, Any]) -> None:
    conformance = root.get("conformsTo")
    if not isinstance(conformance, list):
        return
    kept = [
        uri
        for uri in conformance
        if not (isinstance(uri, str) and uri.startswith(_JSONFG_PREFIXES))
    ]
    if kept:
        root["conformsTo"] = kept
    else:
        root.pop("conformsTo")


def _height_axis(crs: CoordinateReferenceSystem) -> int | None:
    for index, axis in enumerate(crs.axes):
        if axis.direction.lower() in _HEIGHT_DIRECTIONS:
            return index
    return None


def _to_axis_unit(
    heights: FloatArray, unit: Unit | None, crs: CoordinateReferenceSystem
) -> FloatArray:
    """Third values in the unit of the CRS's height axis, or its third axis."""
    if unit is None or (_height_axis(crs) is None and crs.dimension != 3):
        return heights
    axis = _third_unit(crs)
    if axis.scale == unit.scale:
        return heights
    return heights * (unit.scale / axis.scale)


def _height_input(
    heights: FloatArray,
    source: Source,
    crs: CoordinateReferenceSystem,
    produced: CoordinateReferenceSystem,
) -> FloatArray:
    """Third values in the unit of the axis that takes them.

    That of the source CRS when it has three axes. A third value a 2D source
    CRS lacks is carried through to a 2D target, and read by PROJ as the third
    axis of a 3D one, so it is put in that axis's unit.
    """
    if crs.dimension == 3 or produced.dimension != 3:
        return _to_axis_unit(heights, source.z_unit, crs)
    if source.z_unit is None:
        raise ValueError(
            f"{source.stated_by} does not state the unit of its heights, so they "
            f"cannot be written as heights of {label(produced)}"
        )
    unit = _third_unit(produced)
    if unit.scale == source.z_unit.scale:
        return heights
    return heights * (source.z_unit.scale / unit.scale)


def _third_unit(crs: CoordinateReferenceSystem) -> Unit:
    """The unit of a 3D CRS's height axis, or of its third axis without one."""
    index = _height_axis(crs)
    axis = crs.axes[2 if index is None else index]
    if axis.unit_conversion_factor == 1.0:
        return METRE
    return Unit(axis.unit_name, "length", axis.unit_conversion_factor)


def _box(rows: Sequence[FloatArray | None], axes: int) -> list[float] | None:
    """The bbox of the finite positions in ``rows``, or None for none."""
    present = [r[np.isfinite(r).all(axis=1)] for r in rows if r is not None]
    low: list[float] = []
    high: list[float] = []
    for axis in range(axes):
        values = [r[:, axis] for r in present if r.shape[1] > axis and len(r)]
        if not values:
            break
        joined = np.concatenate(values)
        low.append(float(joined.min()))
        high.append(float(joined.max()))
    return None if len(low) < 2 else low + high


def _rebox(value: Any, half: float | None = None) -> None:
    """Compute again the ``bbox`` of a WGS 84 geometry object and of its members.

    Across the antimeridian where that box is the smaller, given ``half`` a
    turn of longitude, as :meth:`_Converter._cross` does.
    """
    if not isinstance(value, dict):
        return
    for member in value.get("geometries") or ():
        _rebox(member, half)
    if value.get("bbox") is None:
        return
    axes = len(value["bbox"]) // 2
    bounds = _box(_object_rows(value), axes)
    if bounds is None:
        value.pop("bbox")
        return
    if half is not None and bounds[axes] - bounds[0] >= half:
        across = _across(_object_spans(value), half)
        if across is not None:
            bounds[0], bounds[axes] = across
    value["bbox"] = bounds


def _across(spans: FloatArray, half: float) -> tuple[float, float] | None:
    """West and east bounds across the antimeridian, if that box is the smaller.

    ``spans`` are each part's least and greatest longitude, within half a
    turn of the prime meridian. A box across it, its west bound east of its
    east one, leaves out the widest gap between parts: it is chosen where
    that gap is half a turn or more and wider than the one at the
    antimeridian, so positions all round the world keep the box between the
    least and greatest longitude.
    """
    if len(spans) < 2:
        return None
    order = np.argsort(spans[:, 0], kind="stable")
    low, high = spans[order, 0], spans[order, 1]
    if low[0] < -half or high.max() > half:
        return None
    reach = np.maximum.accumulate(high)
    gaps = low[1:] - reach[:-1]
    at = int(np.argmax(gaps))
    widest = float(gaps[at])
    if widest >= half and widest > 2 * half - (float(reach[-1]) - float(low[0])):
        return float(low[at + 1]), float(reach[at])
    return None


def _part_sizes(geometry: Geometry) -> list[int]:
    """The positions in each of a geometry's parts: a point, a line or a polygon."""
    if geometry.kind in (Kind.POINT, Kind.MULTI_POINT):
        return [1] * geometry.count
    if geometry.kind in (Kind.POLYGON, Kind.MULTI_POLYGON):
        return [sum(rings) for rings in _ring_sizes(geometry)]
    return _sizes(geometry.shape)


def _part_spans(lon: FloatArray, sizes: Sequence[int]) -> FloatArray:
    """Each part's least and greatest finite longitude.

    ``sizes`` are the number of positions in each part, in order.
    """
    counts = [size for size in sizes if size]
    if not counts:
        return np.empty((0, 2))
    starts = np.cumsum([0, *counts[:-1]])
    spans = np.column_stack(
        [np.fmin.reduceat(lon, starts), np.fmax.reduceat(lon, starts)]
    )
    finite: FloatArray = spans[np.isfinite(spans).all(axis=1)]
    return finite


def _shape_spans(shape: shapely.Geometry, column: int) -> FloatArray:
    """Each part of a cut geometry's least and greatest longitude."""
    import shapely

    parts = shapely.get_parts(shape)
    rows, owners = shapely.get_coordinates(
        parts, include_z=bool(shapely.has_z(shape)), return_index=True
    )
    sizes = np.bincount(owners, minlength=len(parts)).tolist()
    return _part_spans(rows[:, column], sizes)


def _object_spans(value: Any) -> FloatArray:
    """Each part of a WGS 84 geometry object's least and greatest longitude."""
    spans: list[tuple[float, float]] = []

    def add(positions: list[list[float]]) -> None:
        lon = [p[0] for p in positions if math.isfinite(p[0])]
        if lon:
            spans.append((min(lon), max(lon)))

    def walk(item: Any) -> None:
        if not isinstance(item, dict):
            return
        for member in item.get("geometries") or ():
            walk(member)
        kind, coordinates = item.get("type"), item.get("coordinates")
        if not isinstance(kind, str) or not isinstance(coordinates, list):
            return
        kind = kind.removeprefix(ANYCRS_PREFIX)
        if kind in (Kind.POINT, Kind.LINE_STRING, Kind.POLYGON):
            add(_json_positions(coordinates))
        elif kind in (Kind.MULTI_POINT, Kind.MULTI_LINE_STRING, Kind.MULTI_POLYGON):
            for part in coordinates:
                add(_json_positions(part))

    walk(value)
    return np.array(spans, dtype=np.float64).reshape(-1, 2)


def _object_rows(value: Any) -> list[FloatArray]:
    """The positions of a geometry object, one array per geometry."""
    if not isinstance(value, dict):
        return []
    if "geometries" in value:
        return [
            rows
            for member in value["geometries"] or ()
            for rows in _object_rows(member)
        ]
    positions = _json_positions(value.get("coordinates"))
    return [np.array(positions, dtype=np.float64)] if positions else []


def _json_positions(value: Any) -> list[list[float]]:
    if not isinstance(value, list) or not value:
        return []
    if isinstance(value[0], int | float):
        return [value]
    return [position for item in value for position in _json_positions(item)]


def _refuse_nested_collections(value: Any, path: str, *, inside: bool = False) -> None:
    """Refuse a GeometryCollection in another, which JSON-FG 1.0 does not allow."""
    if not isinstance(value, dict):
        return
    kind = value.get("type")
    if (
        isinstance(kind, str)
        and kind.removeprefix(ANYCRS_PREFIX) == Kind.GEOMETRY_COLLECTION
    ):
        if inside:
            raise ValueError(
                f"{path} is a GeometryCollection in a GeometryCollection, which "
                "JSON-FG 1.0 does not allow; write output='anycrs', or "
                "output='geojson' for a WGS 84 target"
            )
        for number, member in enumerate(value.get("geometries") or ()):
            _refuse_nested_collections(
                member, f"{path}.geometries[{number}]", inside=True
            )
        return
    for key in ("geometry", "place"):
        _refuse_nested_collections(value.get(key), f"{path}.{key}")
    for number, feature in enumerate(value.get("features") or ()):
        _refuse_nested_collections(feature, f"{path}.features[{number}]")


def _as_fallback(value: Any) -> None:
    """A copied place as a WGS 84 geometry: GeoJSON types, and no coordRefSys."""
    if not isinstance(value, dict):
        return
    kind = value.get("type")
    if isinstance(kind, str):
        value["type"] = kind.removeprefix(ANYCRS_PREFIX)
    value.pop(COORD_REF_SYS, None)
    for member in value.get("geometries") or ():
        _as_fallback(member)


def _rounded(rows: FloatArray, decimals: Decimals) -> FloatArray:
    if decimals is None:
        return rows
    columns = round_columns([rows[:, axis] for axis in range(rows.shape[1])], decimals)
    return np.column_stack(columns)


def _wound(
    rows: FloatArray,
    starts: NDArray[np.intp],
    sizes: NDArray[np.intp],
    shells: NDArray[np.bool_],
    orient: Orientation,
) -> FloatArray:
    """``rows`` with each polygon ring wound as ``orient`` asks, holes the other way.

    Ring ``i`` is the ``sizes[i]`` rows from ``starts[i]``, a polygon's shell
    where ``shells[i]``. A ring is wound by the positions that were
    transformed: one that failed is NaN and does not count, and a ring with
    fewer than three others is kept as it is.
    """
    if not len(starts):
        return rows
    ring = np.repeat(np.arange(len(starts)), sizes)
    offset = np.arange(len(ring)) - np.repeat(np.cumsum(sizes) - sizes, sizes)
    at = starts[ring] + offset
    plane = rows[at, :2]
    finite = np.isfinite(plane).all(axis=1)
    kept, kept_ring = plane[finite], ring[finite]
    # Relative to a vertex, as absolute coordinates cancel at UTM sizes. That
    # vertex's edges add nothing, so the sum is that of the closed ring even
    # where a failed position opened it.
    first = np.searchsorted(kept_ring, np.arange(len(starts)))
    local = kept - kept[first[kept_ring]]
    pair = kept_ring[1:] == kept_ring[:-1]
    owner = kept_ring[1:][pair]
    forward = (local[:-1, 0] * local[1:, 1])[pair]
    backward = (local[1:, 0] * local[:-1, 1])[pair]
    area = np.bincount(owner, forward, len(starts)) - np.bincount(
        owner, backward, len(starts)
    )
    counts = np.bincount(kept_ring, minlength=len(starts))
    flip = (counts >= 3) & ((area > 0) != (shells == (orient == "ccw")))
    if not flip.any():
        return rows
    out = rows.copy()
    turned = flip[ring]
    reversed_ring = ring[turned]
    out[at[turned]] = rows[
        starts[reversed_ring] + sizes[reversed_ring] - 1 - offset[turned]
    ]
    return out


def _resized(shape: Shape, sizes: Iterator[int]) -> Shape:
    """``shape`` with the number of positions in each innermost array from ``sizes``."""
    if shape is None:
        return None
    if isinstance(shape, int):
        return next(sizes)
    return tuple(_resized(part, sizes) for part in shape)


def _ring_sizes(geometry: Geometry) -> list[list[int]]:
    """The number of positions in each ring, polygon by polygon."""
    shape = geometry.shape
    if geometry.kind not in (Kind.POLYGON, Kind.MULTI_POLYGON) or not isinstance(
        shape, tuple
    ):
        return []
    polygons = [shape] if geometry.kind is Kind.POLYGON else list(shape)
    return [
        [size for size in polygon if isinstance(size, int)]
        for polygon in polygons
        if isinstance(polygon, tuple)
    ]


def _cut(
    geometry: Geometry,
    values: FloatArray,
    turned: NDArray[np.intp],
    mode: Antimeridian,
    half: float,
    pole: float,
) -> shapely.Geometry:
    """A line or polygon geometry with positions ``values``, cut at the antimeridian."""
    import shapely

    ends = np.cumsum([0, *_sizes(geometry.shape)]).tolist()
    lines = [
        (values[start:stop], turned[start:stop])
        for start, stop in itertools.pairwise(ends)
    ]
    pieces = [rows for rows, _ in lines]
    shape: shapely.Geometry
    if geometry.kind is Kind.LINE_STRING:
        shape = shapely.LineString(pieces[0])
    elif geometry.kind is Kind.MULTI_LINE_STRING:
        shape = shapely.MultiLineString(pieces)
    else:
        polygons = []
        start = 0
        for rings in _ring_sizes(geometry):
            stop = start + len(rings)
            polygons.append(shapely.Polygon(pieces[start], pieces[start + 1 : stop]))
            start = stop
        shape = (
            polygons[0]
            if geometry.kind is Kind.POLYGON
            else shapely.MultiPolygon(polygons)
        )
    return cast("shapely.Geometry", cut(shape, iter(lines), mode, half, pole))


def _positions(shape: shapely.Geometry) -> FloatArray:
    """The positions of ``shape``, with its heights if it has them."""
    import shapely

    rows: FloatArray = shapely.get_coordinates(
        shape, include_z=bool(shapely.has_z(shape))
    )
    return rows


def _kind(shape: shapely.Geometry) -> Kind:
    """What a cut geometry is."""
    return Kind(cast("BaseGeometry", shape).geom_type)
