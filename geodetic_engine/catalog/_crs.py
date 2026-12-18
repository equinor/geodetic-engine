"""Listing coordinate reference systems."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache
from typing import Any, ClassVar

from pyproj import CRS
from pyproj.database import query_crs_info
from pyproj.exceptions import CRSError

from geodetic_engine._referencing.database import (
    DatabaseIdentity,
    bound_codes,
    bound_definition,
)
from geodetic_engine._referencing.osdu_id import CRS_ENTITY, UNIT_ENTITY
from geodetic_engine.catalog import _filters, _registry
from geodetic_engine.catalog._coordinate_systems import CoordinateSystemKind, direction
from geodetic_engine.catalog._entry import LocatedEntry, ObjectRef, columns, order
from geodetic_engine.catalog._filters import (
    AreaFilter,
    Folded,
    ReferenceFilter,
    TextFilter,
)
from geodetic_engine.catalog._listing import Listing
from geodetic_engine.catalog._registry import Key, TableKey
from geodetic_engine.catalog.errors import InvalidFilterError
from geodetic_engine.geodesy import AreaOfUse, CoordinateReferenceSystem

logger = logging.getLogger(__name__)

_WGS84 = ("epsg", "4326")
_UNIT_TABLES = frozenset({"unit_of_measure"})
# EPSG:9122 differs from EPSG:9102, "degree", only in leaving the value's
# representation to the data supplier, and most geographic CRSs state it.
_SUPPLIER_DEFINED = " (supplier to define representation)"


def _unit_labels(databases: DatabaseIdentity) -> Mapping[Folded, tuple[str, ...]]:
    """Every unit with its names and aliases, a supplier-defined unit also
    under the name of the unit it represents, so that "degree" names both."""
    found = {}
    for key, stated in _filters.registered(_UNIT_TABLES, databases).items():
        plain = [s.removesuffix(_SUPPLIER_DEFINED) for s in stated]
        found[key] = tuple(dict.fromkeys((*stated, *plain)))
    return found


class CrsKind(StrEnum):
    """The kind of a coordinate reference system."""

    GEOGRAPHIC_2D = "geographic_2d"
    """Latitude and longitude on an ellipsoid."""

    GEOGRAPHIC_3D = "geographic_3d"
    """Latitude, longitude and ellipsoidal height."""

    GEOCENTRIC = "geocentric"
    """Earth-centred Cartesian X, Y, Z."""

    GEODETIC = "geodetic"
    """A geodetic CRS that is neither geographic nor geocentric, such as the
    planetocentric CRSs of ``IAU_2015``."""

    PROJECTED = "projected"
    """Easting and northing on a map projection of a geodetic CRS."""

    DERIVED_PROJECTED = "derived_projected"
    """A CRS derived from a projected CRS by a further conversion."""

    VERTICAL = "vertical"
    """Gravity-related height or depth."""

    COMPOUND = "compound"
    """A horizontal CRS and a vertical CRS together."""

    ENGINEERING = "engineering"
    """A local CRS, such as a plant or site grid, not tied to the Earth's shape."""


_PROJJSON_TYPES = {
    CrsKind.GEOGRAPHIC_2D: "GeographicCRS",
    CrsKind.GEOGRAPHIC_3D: "GeographicCRS",
    CrsKind.GEOCENTRIC: "GeodeticCRS",
    CrsKind.GEODETIC: "GeodeticCRS",
    CrsKind.PROJECTED: "ProjectedCRS",
    CrsKind.DERIVED_PROJECTED: "DerivedProjectedCRS",
    CrsKind.VERTICAL: "VerticalCRS",
    CrsKind.COMPOUND: "CompoundCRS",
    CrsKind.ENGINEERING: "EngineeringCRS",
}

# crs_view's (table_name, type) to the kind. pyproj's own type cannot be used:
# it reports an engineering CRS as plain "CRS", and filtering by its engineering
# type finds none.
_KINDS = {
    ("geodetic_crs", "geographic 2D"): CrsKind.GEOGRAPHIC_2D,
    ("geodetic_crs", "geographic 3D"): CrsKind.GEOGRAPHIC_3D,
    ("geodetic_crs", "geocentric"): CrsKind.GEOCENTRIC,
    ("geodetic_crs", "other"): CrsKind.GEODETIC,
    ("projected_crs", "projected"): CrsKind.PROJECTED,
    ("derived_projected_crs", "derived projected"): CrsKind.DERIVED_PROJECTED,
    ("vertical_crs", "vertical"): CrsKind.VERTICAL,
    ("compound_crs", "compound"): CrsKind.COMPOUND,
    ("engineering_crs", "engineering"): CrsKind.ENGINEERING,
}

# For a row pyproj lists that crs_view does not, by pyproj's type name.
_FROM_PJTYPE = {
    "GEOGRAPHIC_2D_CRS": CrsKind.GEOGRAPHIC_2D,
    "GEOGRAPHIC_3D_CRS": CrsKind.GEOGRAPHIC_3D,
    "GEOCENTRIC_CRS": CrsKind.GEOCENTRIC,
    "GEODETIC_CRS": CrsKind.GEODETIC,
    "PROJECTED_CRS": CrsKind.PROJECTED,
    "DERIVED_PROJECTED_CRS": CrsKind.DERIVED_PROJECTED,
    "VERTICAL_CRS": CrsKind.VERTICAL,
    "COMPOUND_CRS": CrsKind.COMPOUND,
    "ENGINEERING_CRS": CrsKind.ENGINEERING,
    "CRS": CrsKind.ENGINEERING,
}

_TABLES = {
    CrsKind.GEOGRAPHIC_2D: "geodetic_crs",
    CrsKind.GEOGRAPHIC_3D: "geodetic_crs",
    CrsKind.GEOCENTRIC: "geodetic_crs",
    CrsKind.GEODETIC: "geodetic_crs",
    CrsKind.PROJECTED: "projected_crs",
    CrsKind.DERIVED_PROJECTED: "derived_projected_crs",
    CrsKind.VERTICAL: "vertical_crs",
    CrsKind.COMPOUND: "compound_crs",
    CrsKind.ENGINEERING: "engineering_crs",
}


@dataclass(frozen=True, slots=True, kw_only=True)
class CrsEntry(LocatedEntry):
    """A coordinate reference system the active database holds.

    Listed by :func:`~geodetic_engine.catalog.crs`. Everything here is read
    from the database without building the CRS;
    :meth:`resolve` builds it, the way
    :class:`~geodetic_engine.geodesy.CoordinateReferenceSystem` resolves the
    same code for a transformation.

    Attributes:
        kind: What kind of CRS it is.
        projection_method: The projection method of a projected CRS, as PROJ
            names it, for example ``"Transverse Mercator"``; None for any
            other kind.
        datums: The datum or datum ensemble the CRS is on. A compound CRS has
            two, horizontal then vertical, and a projected CRS reports its
            base CRS's. Empty for a CRS the database stores only as WKT text,
            as it does some ESRI CRSs, since no datum code is stored for it.
        coordinate_system: The coordinate system, or None for a compound CRS
            and for a CRS stored only as WKT text.
        axis_units: The unit of each axis in declared axis order: for a
            compound CRS, the horizontal axes then the vertical one.
        bound: Whether the database stores the CRS as a bound CRS, carrying
            the transformation to its hub. Only a database built by this
            package does (see :mod:`geodetic_engine.osdudb`); PROJ's own
            holds none.
        osdu_ids: The ids of the OSDU catalogue records that publish this CRS,
            when the database was built from an OSDU catalogue; empty
            otherwise.
        has_persistable_reference: Whether that build also recorded the
            ``persistableReference`` one of those records publishes.
    """

    _COLUMNS: ClassVar[tuple[str, ...]] = (
        "kind",
        "projection_method",
        "datums",
        "coordinate_system",
        "axis_units",
        "area_of_use",
        "bound",
        "osdu_ids",
    )

    kind: CrsKind
    projection_method: str | None = None
    datums: tuple[ObjectRef, ...] = ()
    coordinate_system: ObjectRef | None = field(default=None, repr=False)
    axis_units: tuple[ObjectRef, ...] = field(default=(), repr=False)
    bound: bool = False
    osdu_ids: tuple[str, ...] = field(default=(), repr=False)
    has_persistable_reference: bool = field(default=False, repr=False)

    @property
    def projjson_type(self) -> str:
        """``"ProjectedCRS"``, ``"GeographicCRS"``, ``"BoundCRS"`` and so on."""
        return "BoundCRS" if self.bound else _PROJJSON_TYPES[self.kind]

    def resolve(self) -> CoordinateReferenceSystem:
        """Build the CRS, ready to transform with.

        Resolved the way :mod:`geodetic_engine.geodesy` resolves the code, so
        a bound CRS keeps the transformation the database stores with it.

        Raises:
            UnresolvableCRSError: If PROJ cannot build it.
        """
        return CoordinateReferenceSystem.from_authority(self.auth_name, self.code)

    def _raw_crs(self) -> CRS:
        if self.bound:
            wkt = bound_definition(self.auth_name, self.code)
            if wkt is not None:
                try:
                    rebound = CRS.from_wkt(wkt)
                except CRSError as error:
                    logger.warning(
                        "%s is stored as a bound CRS that could not be read back: %s",
                        self.authority_code,
                        error,
                    )
                else:
                    if rebound.is_bound:
                        return rebound
        return CRS.from_authority(self.auth_name, self.code)

    def to_json_dict(self) -> dict[str, Any]:
        """The CRS's full PROJJSON, exactly as PROJ exports it.

        Example:
            >>> from geodetic_engine import catalog
            >>> catalog.crs(code="EPSG:25832").one().to_json_dict()["type"]
            'ProjectedCRS'
        """
        definition: dict[str, Any] = self._raw_crs().to_json_dict()
        return definition

    def _summary(self) -> dict[str, Any]:
        summary: dict[str, Any] = {"kind": self.kind.value}
        summary.update(super()._summary())
        if self.projection_method:
            summary["projection_method"] = self.projection_method
        if self.datums:
            summary["datums"] = [datum.to_json_dict() for datum in self.datums]
        if self.coordinate_system is not None:
            summary["coordinate_system"] = self.coordinate_system.to_json_dict()
        if self.axis_units:
            summary["axis_units"] = [unit.to_json_dict() for unit in self.axis_units]
        summary["bound"] = self.bound
        if self.osdu_ids:
            summary["osdu_ids"] = list(self.osdu_ids)
            summary["has_persistable_reference"] = self.has_persistable_reference
        return summary


@dataclass(frozen=True, slots=True)
class Structure:
    """What a CRS is built from, as proj.db states it."""

    table: str
    kind: CrsKind
    datums: tuple[TableKey, ...]
    coordinate_system: Key | None
    axis_units: tuple[Key, ...]
    base: Key | None = None
    components: tuple[Key | None, ...] = ()


@lru_cache(maxsize=4)
def structures(databases: DatabaseIdentity) -> Mapping[Key, Structure]:
    """The kind, datums and coordinate system of every CRS in the database."""
    with _registry.reading(databases) as connection:
        kinds = {
            (str(auth), str(code)): (str(table), str(kind))
            for table, auth, code, kind in connection.execute(
                "SELECT table_name, auth_name, code, type FROM crs_view"
            )
        }
        datums: dict[Key, TableKey | None] = {}
        bases: dict[Key, Key | None] = {}
        components: dict[Key, tuple[Key | None, Key | None]] = {}
        systems: dict[Key, Key | None] = {}

        def pair(auth: object, code: object) -> Key | None:
            return None if code is None else (str(auth), str(code))

        for table, datum_table in (
            ("geodetic_crs", "geodetic_datum"),
            ("vertical_crs", "vertical_datum"),
            ("engineering_crs", "engineering_datum"),
        ):
            for auth, code, cs_auth, cs_code, d_auth, d_code in connection.execute(
                "SELECT auth_name, code, coordinate_system_auth_name, "
                f"coordinate_system_code, datum_auth_name, datum_code FROM {table}"
            ):
                key = (str(auth), str(code))
                systems[key] = pair(cs_auth, cs_code)
                datum = pair(d_auth, d_code)
                datums[key] = None if datum is None else (datum_table, *datum)
        for table, base_column in (
            ("projected_crs", "geodetic_crs"),
            ("derived_projected_crs", "base_crs"),
        ):
            if not _registry.has_table(connection, table):
                continue
            for auth, code, cs_auth, cs_code, b_auth, b_code in connection.execute(
                "SELECT auth_name, code, coordinate_system_auth_name, "
                f"coordinate_system_code, {base_column}_auth_name, "
                f"{base_column}_code FROM {table}"
            ):
                key = (str(auth), str(code))
                systems[key] = pair(cs_auth, cs_code)
                bases[key] = pair(b_auth, b_code)
        for auth, code, h_auth, h_code, v_auth, v_code in connection.execute(
            "SELECT auth_name, code, horiz_crs_auth_name, horiz_crs_code, "
            "vertical_crs_auth_name, vertical_crs_code FROM compound_crs"
        ):
            components[(str(auth), str(code))] = (
                pair(h_auth, h_code),
                pair(v_auth, v_code),
            )

    coordinate_systems = _registry.coordinate_system_rows(databases)

    def datums_of(key: Key | None, depth: int = 0) -> tuple[TableKey, ...]:
        if key is None or depth > 4:
            return ()
        if key in components:
            return tuple(
                datum
                for part in components[key]
                for datum in datums_of(part, depth + 1)
            )
        if key in bases:
            return datums_of(bases[key], depth + 1)
        datum = datums.get(key)
        return () if datum is None else (datum,)

    def units_of(key: Key | None) -> tuple[Key, ...]:
        if key is None:
            return ()
        if key in components:
            return tuple(unit for part in components[key] for unit in units_of(part))
        system = coordinate_systems.get(systems.get(key) or ("", ""))
        if system is None:
            return ()
        return tuple(axis.unit for axis in system.axes if axis.unit is not None)

    found = {}
    for key, (table, kind) in kinds.items():
        found[key] = Structure(
            table=table,
            kind=_KINDS.get((table, kind), CrsKind.ENGINEERING),
            datums=datums_of(key),
            coordinate_system=systems.get(key),
            axis_units=units_of(key),
            base=bases.get(key),
            components=components.get(key, ()),
        )
    return found


@lru_cache(maxsize=4)
def entries(databases: DatabaseIdentity) -> tuple[CrsEntry, ...]:
    """Every CRS in the database, built once per database."""
    shapes = structures(databases)
    names = _registry.names(databases)
    aliases = _registry.aliases(databases)
    replacements = _registry.replacements(databases)
    units = _registry.unit_rows(databases)
    osdu = _registry.osdu_identifiers(databases)
    published = _registry.with_persistable_reference(databases)
    bound = bound_codes()
    system_refs = {
        key: ObjectRef(*key, _registry.coordinate_system_name(row, units))
        for key, row in _registry.coordinate_system_rows(databases).items()
    }
    unit_refs = {key: ObjectRef(*key, row.name) for key, row in units.items()}
    refs: dict[TableKey, ObjectRef] = {}

    def datum_ref(datum: TableKey) -> ObjectRef:
        if datum not in refs:
            refs[datum] = ObjectRef(datum[1], datum[2], names.get(datum, ""))
        return refs[datum]

    rows: dict[Key, list[Any]] = {}
    for info in query_crs_info(allow_deprecated=True):
        key = (info.auth_name, info.code)
        found = rows.setdefault(key, [info, []])
        # PROJ lists a CRS once for each of its usages.
        if info.area_of_use is not None:
            area = AreaOfUse(
                west=info.area_of_use.west,
                south=info.area_of_use.south,
                east=info.area_of_use.east,
                north=info.area_of_use.north,
                name=info.area_of_use.name or "",
            )
            if area not in found[1]:
                found[1].append(area)

    built = []
    for key, (info, areas) in rows.items():
        shape = shapes.get(key)
        if shape is None:
            kind = _FROM_PJTYPE.get(info.type.name, CrsKind.ENGINEERING)
            shape = Structure(_TABLES[kind], kind, (), None, ())
        object_key = (shape.table, *key)
        system = shape.coordinate_system
        built.append(
            CrsEntry(
                auth_name=info.auth_name,
                code=info.code,
                name=info.name,
                deprecated=bool(info.deprecated),
                aliases=aliases.get(object_key, ()),
                replaced_by=replacements.get(object_key, ()),
                areas_of_use=tuple(areas),
                kind=shape.kind,
                projection_method=info.projection_method_name or None,
                datums=tuple(datum_ref(datum) for datum in shape.datums),
                coordinate_system=None if system is None else system_refs.get(system),
                axis_units=tuple(
                    unit_refs.get(unit) or ObjectRef(*unit, "")
                    for unit in shape.axis_units
                ),
                bound=(info.auth_name.casefold(), info.code) in bound,
                osdu_ids=osdu.get(object_key, ()),
                has_persistable_reference=object_key in published,
            )
        )
    return tuple(sorted(built, key=lambda e: order(e.auth_name, e.code)))


@lru_cache(maxsize=4096)
def _text_definition(databases: DatabaseIdentity, key: Key) -> CRS | None:
    """Read WKT-only registry metadata only when a filter needs it."""
    del databases
    try:
        wkt = bound_definition(*key)
        return CRS.from_wkt(wkt) if wkt is not None else CRS.from_authority(*key)
    except CRSError as error:
        logger.debug("Cannot read catalog CRS %s:%s: %s", *key, error)
        return None


def _registered_id(definition: CRS | None) -> Key | None:
    """The ID stated by PROJ, not an authority match inferred from equivalence."""
    if definition is None:
        return None
    identifier = definition.to_json_dict().get("id")
    if isinstance(identifier, dict):
        authority, code = identifier.get("authority"), identifier.get("code")
        if isinstance(authority, str) and isinstance(code, (str, int)):
            return authority, str(code)
    return None


def _base(entry: CrsEntry, databases: DatabaseIdentity) -> Folded | None:
    key = (entry.auth_name, entry.code)
    shape = structures(databases).get(key)
    if shape is not None and shape.base is not None:
        return _filters.folded(*shape.base)
    if not entry.bound and entry.kind not in (
        CrsKind.PROJECTED,
        CrsKind.DERIVED_PROJECTED,
    ):
        return None
    definition = _text_definition(databases, key)
    base = _registered_id(None if definition is None else definition.source_crs)
    return None if base is None else _filters.folded(*base)


def _hub(entry: CrsEntry, databases: DatabaseIdentity) -> Folded | None:
    """The registered CRS a bound CRS's transformation targets."""
    if not entry.bound:
        return None
    definition = _text_definition(databases, (entry.auth_name, entry.code))
    hub = _registered_id(None if definition is None else definition.target_crs)
    return None if hub is None else _filters.folded(*hub)


def _based_on_wgs84(entry: CrsEntry, databases: DatabaseIdentity) -> bool:
    if entry.kind not in (CrsKind.PROJECTED, CrsKind.GEOGRAPHIC_2D):
        return False
    key = (entry.auth_name, entry.code)
    if not entry.bound:
        if entry.kind is CrsKind.GEOGRAPHIC_2D:
            return _filters.folded(*key) == _WGS84
        return _base(entry, databases) == _WGS84
    definition = _text_definition(databases, key)
    source = None if definition is None else definition.source_crs
    if source is not None and entry.kind is CrsKind.PROJECTED:
        source = source.source_crs
    identifier = _registered_id(source)
    return identifier is not None and _filters.folded(*identifier) == _WGS84


def _spatial_axis_units(
    key: Key, databases: DatabaseIdentity
) -> Iterator[tuple[str, Folded]]:
    shapes = structures(databases)
    shape = shapes.get(key)
    if shape is not None:
        if shape.components:
            for component in shape.components:
                if component is not None:
                    yield from _spatial_axis_units(component, databases)
            return
        if shape.coordinate_system is not None:
            system = _registry.coordinate_system_rows(databases).get(
                shape.coordinate_system
            )
            if system is not None:
                for axis in system.axes:
                    if axis.unit is not None:
                        yield (
                            direction(axis.orientation)[0],
                            _filters.folded(*axis.unit),
                        )
            return
    definition = _text_definition(databases, key)
    if definition is None:
        return
    if definition.is_bound and definition.source_crs is not None:
        definition = definition.source_crs
        source_id = _registered_id(definition)
        if source_id is not None and source_id != key and source_id in shapes:
            yield from _spatial_axis_units(source_id, databases)
            return
    for stated in definition.axis_info:
        if stated.unit_auth_code and stated.unit_code:
            yield (
                stated.direction,
                _filters.folded(stated.unit_auth_code, stated.unit_code),
            )


def crs(
    *,
    authority: str | Iterable[str] | None = None,
    name: TextFilter | None = None,
    code: ReferenceFilter | None = None,
    kind: str | CrsKind | Iterable[str | CrsKind] | None = None,
    datum: ReferenceFilter | None = None,
    base_crs: ReferenceFilter | None = None,
    hub_crs: ReferenceFilter | None = None,
    unit: ReferenceFilter | None = None,
    horizontal_unit: ReferenceFilter | None = None,
    vertical_unit: ReferenceFilter | None = None,
    coordinate_system_kind: (
        str | CoordinateSystemKind | Iterable[str | CoordinateSystemKind] | None
    ) = None,
    projection_method: TextFilter | None = None,
    area_of_interest: AreaFilter | None = None,
    contains: bool = False,
    area_name: TextFilter | None = None,
    bound: bool | None = None,
    based_on_wgs84: bool | None = None,
    deprecated: bool | None = False,
    limit: int | None = None,
    offset: int = 0,
) -> Listing[CrsEntry]:
    """List the coordinate reference systems the active database holds.

    Every filter given must hold, except that ``bound=True`` together with
    ``based_on_wgs84=True`` matches a CRS bound to ``EPSG:4326`` or one based
    on WGS 84. Rows, names, kinds,
    deprecation and areas come from :func:`pyproj.database.query_crs_info`, and an
    ``area_of_interest`` is tested against those areas exactly as PROJ tests
    it; the datum, coordinate system and units of each CRS are read from
    ``proj.db``.

    Args:
        authority: Only these authorities, for example ``"EPSG"``; see
            :func:`~geodetic_engine.database.authorities`.
        name: Text the name or an alias contains, without case, or a
            :class:`re.Pattern` to search them with.
        code: Only these codes: ``"EPSG:25832"``, a bare code such as
            ``25832`` in any authority, an entry or an :class:`ObjectRef`, or
            an OSDU CRS record ID (with optional partition and version
            suffix), or several. A well-formed unknown ID matches nothing.
        kind: Only these kinds, by :class:`CrsKind` or its value, for example
            ``"projected"``.
        datum: Only CRSs on these datums or datum ensembles, by code, entry or
            name, for example ``"EPSG:6258"`` or ``"ETRS89"``. Matches the
            datum exactly: ETRS89 does not match a CRS on one of its member
            frames, such as ETRF2000.
        base_crs: Only CRSs with one of these registered direct bases, by
            code, entry, exact name or alias, or OSDU CRS record ID. A
            derived CRS uses its immediate base, and a bound CRS uses the
            source CRS it wraps, not its transformation's hub.
        hub_crs: Only bound CRSs whose transformation targets one of these
            registered CRSs, given as ``base_crs`` is, for example
            ``"EPSG:4326"``. Unbound CRSs never match, and neither does a
            bound CRS whose target has no registered ID.
        unit: Only CRSs with an axis in one of these units, by code, entry or
            name, for example ``"US survey foot"``, or a supported OSDU
            UnitOfMeasure record ID. The name ``"degree"`` also matches
            ``EPSG:9122``, the supplier-represented degree most geographic
            CRSs state; a code matches only that unit.
        horizontal_unit: As ``unit``, but only for compass axes, including
            polar easting and northing.
        vertical_unit: As ``unit``, but only for up/down axes, including
            ellipsoidal height. Compound CRSs use their component axes.
            Neither axis-specific filter uses geocentric, temporal, grid
            index or unspecified axes.
        coordinate_system_kind: Only CRSs whose coordinate system is of these
            kinds, for example ``"Cartesian"``.
        projection_method: Text the projection method's name contains, or a
            pattern, for example ``"Transverse Mercator"``.
        area_of_interest: ``(west, south, east, north)`` in degrees, or a
            pyproj or :class:`~geodetic_engine.geodesy.AreaOfUse` box. West
            greater than east crosses the antimeridian.
        contains: With ``area_of_interest``, only CRSs whose area of use
            contains it entirely, rather than intersects it.
        area_name: Text the area of use's description contains, or a pattern,
            for example ``"Norway"``.
        bound: True for bound CRSs, False for unbound CRSs, None for either.
        based_on_wgs84: True for ``EPSG:4326`` and projected CRSs whose direct
            base is ``EPSG:4326``, False for other CRSs, None for either. For a
            bound CRS, this tests the wrapped source, not its transformation
            hub. With both this and ``bound`` set to True, a CRS qualifies
            if it is based on WGS 84 or bound to ``EPSG:4326``; a CRS that
            is not based on WGS 84 and is bound to any other hub does not.
        deprecated: False (default) leaves deprecated CRSs out, True lists
            only them, None lists both.
        limit: At most this many entries.
        offset: Skip this many entries first.

    Returns:
        The CRSs, ordered by authority and code.

    Raises:
        UnknownAuthorityError: If ``authority`` names an authority the
            database does not hold.
        InvalidFilterError: If a filter is malformed or a reference filter
            names nothing of its kind.

    Example:
        >>> from geodetic_engine import catalog
        >>> found = catalog.crs(
        ...     authority="EPSG", kind="projected", datum="ETRS89",
        ...     name="UTM zone 32N", area_of_interest=(10.0, 59.0, 11.0, 60.0),
        ... )
        >>> [entry.name for entry in found]
        ['ETRS89 / UTM zone 32N (N-E)', 'ETRS89 / UTM zone 32N']
    """
    code, kind, datum = (
        _filters.given(code),
        _filters.given(kind),
        _filters.given(datum),
    )
    base_crs, hub_crs = _filters.given(base_crs), _filters.given(hub_crs)
    unit, horizontal_unit, vertical_unit = (
        _filters.given(value) for value in (unit, horizontal_unit, vertical_unit)
    )
    coordinate_system_kind = _filters.given(coordinate_system_kind)
    databases = _registry.identity()
    authorities = _filters.authorities(authority, databases)
    names = _filters.text(name, "name")
    codes = _filters.codes(code, databases, authorities, osdu_entity=CRS_ENTITY)
    kinds = _filters.choices(kind, CrsKind, "CRS kind")
    datums = _filters.references(
        datum,
        "datum",
        _filters.registered(_registry.DATUM_TABLES, databases),
        databases,
    )
    known_crss = _filters.registered(_registry.CRS_TABLES, databases)
    bases, hubs = (
        _filters.references(value, what, known_crss, databases, osdu_entity=CRS_ENTITY)
        for value, what in ((base_crs, "base CRS"), (hub_crs, "hub CRS"))
    )
    known_units = _unit_labels(databases)
    units, horizontal_units, vertical_units = (
        _filters.references(
            value, what, known_units, databases, osdu_entity=UNIT_ENTITY
        )
        for value, what in (
            (unit, "unit"),
            (horizontal_unit, "horizontal unit"),
            (vertical_unit, "vertical unit"),
        )
    )
    systems = _filters.choices(
        coordinate_system_kind, CoordinateSystemKind, "coordinate system kind"
    )
    methods = _filters.text(projection_method, "projection_method")
    bounds = _filters.area_of_interest(area_of_interest)
    whole = _filters.flag(contains, "contains")
    if whole is None:
        raise InvalidFilterError("contains must be True or False")
    areas = _filters.text(area_name, "area_name")
    bound_ = _filters.flag(bound, "bound")
    wgs84 = _filters.flag(based_on_wgs84, "based_on_wgs84")
    either = bound_ is True and wgs84 is True
    required_bound = None if either else bound_
    deprecated_ = _filters.flag(deprecated, "deprecated")
    limit, offset = _filters.paging(limit, offset)
    wanted = None if authorities is None else frozenset(authorities)
    system_rows = _registry.coordinate_system_rows(databases) if systems else {}
    system_kinds = {s.value.casefold() for s in systems or ()}

    def matches_axis_units(entry: CrsEntry) -> bool:
        horizontal, vertical = horizontal_units is None, vertical_units is None
        if horizontal and vertical:
            return True
        crs_key = (entry.auth_name, entry.code)
        for heading, key in _spatial_axis_units(crs_key, databases):
            heading = heading.casefold()
            if horizontal_units is not None and key in horizontal_units:
                horizontal |= heading.endswith(("north", "south", "east", "west"))
            if vertical_units is not None and key in vertical_units:
                vertical |= heading in ("up", "down")
            if horizontal and vertical:
                return True
        return False

    def admits(entry: CrsEntry) -> bool:
        if wanted is not None and entry.auth_name not in wanted:
            return False
        if not _filters.admits_flag(deprecated_, entry.deprecated):
            return False
        if codes is not None and not codes.admits(
            entry.auth_name, entry.code, entry.osdu_ids
        ):
            return False
        if kinds is not None and entry.kind not in kinds:
            return False
        if not _filters.admits_flag(required_bound, entry.bound):
            return False
        if names is not None and not names((entry.name, *entry.aliases)):
            return False
        if datums is not None and not any(
            _filters.folded(d.auth_name, d.code) in datums for d in entry.datums
        ):
            return False
        if units is not None and not any(
            _filters.folded(u.auth_name, u.code) in units for u in entry.axis_units
        ):
            return False
        if systems is not None:
            cs = entry.coordinate_system
            row = None if cs is None else system_rows.get((cs.auth_name, cs.code))
            if row is None or row.kind.casefold() not in system_kinds:
                return False
        if methods is not None and not methods((entry.projection_method or "",)):
            return False
        if areas is not None and not areas(a.name for a in entry.areas_of_use):
            return False
        return (
            _filters.located(entry.areas_of_use, bounds, whole)
            and (bases is None or _base(entry, databases) in bases)
            and (hubs is None or _hub(entry, databases) in hubs)
            and (
                wgs84 is None
                or (either and _hub(entry, databases) == _WGS84)
                or _based_on_wgs84(entry, databases) == wgs84
            )
            and matches_axis_units(entry)
        )

    def produce() -> Iterator[CrsEntry]:
        return _filters.passing(
            entries,
            databases,
            admits,
            filters,
            bounds=bounds,
            codes=codes,
            name=name,
            authority=("auth_name", wanted),
            deprecated=("deprecated", deprecated_),
            kind=("kind", kinds),
            bound=("bound", required_bound),
        )

    filters: Mapping[str, Any] = _filters.echo(
        authority=authorities,
        name=name,
        code=code,
        kind=kind,
        datum=datum,
        base_crs=base_crs,
        hub_crs=hub_crs,
        unit=unit,
        horizontal_unit=horizontal_unit,
        vertical_unit=vertical_unit,
        coordinate_system_kind=coordinate_system_kind,
        projection_method=projection_method,
        area_of_interest=bounds,
        contains=whole if bounds is not None else None,
        area_name=area_name,
        bound=bound_,
        based_on_wgs84=wgs84,
        deprecated=deprecated_,
        limit=limit,
        offset=offset or None,
    )
    return Listing(
        "crs",
        filters,
        produce,
        columns=columns(CrsEntry),
        databases=databases,
        limit=limit,
        offset=offset,
    )
