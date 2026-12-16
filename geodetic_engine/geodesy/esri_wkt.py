"""ESRI WKT 1 of CRSs and coordinate transformations, as Esri states it.

PROJ writes a CRS as ESRI WKT from its own definition, with names it maps to
Esri's, and writes no coordinate transformation as ESRI WKT at all. Esri
publishes the ESRI WKT 1 its Projection Engine states for every CRS and
transformation it defines in `projection-engine-db-doc
<https://github.com/Esri/projection-engine-db-doc>`_, under the Apache License
2.0. A proj.db built by ``geodetic-osdudb`` records it, from the release PROJ
took its ESRI objects from, against the object of the same code; see
:mod:`geodetic_engine.osdudb.esri`. This module reads it back.

The WKT is Esri's, as Esri publishes it: Esri's names, Esri's parameters, and
Esri's definition, which for some codes is not EPSG's. It is what ArcGIS
applies for the code, and it reads back in PROJ as what Esri states. Esri also
states each definition as WKT 2, which is kept beside it. That names methods
and parameters as Esri does, ``METHOD["Transverse_Mercator"]``, so PROJ reads a
projected CRS or a transformation stated in it with a method it does not
know: it is for software that reads Esri's WKT 2, not a WKT 2 PROJ applies.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pyproj import CRS
from pyproj.crs import CoordinateOperation
from pyproj.exceptions import CRSError

from geodetic_engine._referencing.database import (
    CRS_OBJECT_TABLES,
    OPERATION_OBJECT_TABLES,
    DatabaseFile,
    EsriDefinitionRow,
    esri_definition_rows,
    esri_definitions_recorded,
    object_tables,
    recorded_object,
    required_database_file,
    stored_bound_definition,
    stored_code,
)
from geodetic_engine._referencing.osdu_id import SCHEME
from geodetic_engine._referencing.projjson import stated_authority_code
from geodetic_engine.geodesy.errors import (
    EsriDataUnavailableError,
    NoEsriDefinitionError,
    UnsupportedEsriObjectError,
)
from geodetic_engine.geodesy.operation import ResolvedOperation
from geodetic_engine.persistablereference import esriwkt
from geodetic_engine.persistablereference.stored import (
    ResolvedCrs,
    _crs_target,
    _entity_matches,
    _Target,
    _target,
)

type Entity = Literal["crs", "operation"]
"""Which kind of object to look in: a CRS or a coordinate operation."""

# The proj.db tables Esri's lists hold objects of, as a build records them.
_ESRI_TABLES: dict[str, frozenset[str]] = {
    "crs": frozenset({"geodetic_crs", "projected_crs", "vertical_crs", "compound_crs"}),
    "operation": frozenset(
        {
            "helmert_transformation",
            "grid_transformation",
            "other_transformation",
            "concatenated_operation",
        }
    ),
}
_ENTITY_TABLES: dict[str, frozenset[str]] = {
    "crs": CRS_OBJECT_TABLES,
    "operation": OPERATION_OBJECT_TABLES,
}
_KINDS = {
    "geodetic_crs": "geodetic CRS",
    "projected_crs": "projected CRS",
    "vertical_crs": "vertical CRS",
    "compound_crs": "compound CRS",
    "engineering_crs": "engineering CRS",
    "derived_projected_crs": "derived projected CRS",
    "conversion": "conversion",
    "helmert_transformation": "transformation",
    "grid_transformation": "transformation",
    "other_transformation": "transformation",
    "concatenated_operation": "concatenated operation",
    "unit_of_measure": "unit",
    "geodetic_datum": "datum",
    "vertical_datum": "datum",
    "engineering_datum": "datum",
}
# Tables object_view lists that no one names an object by: an extent shares
# the code of many a transformation.
_UNNAMED = frozenset({"extent", "axis"})


@dataclass(frozen=True, slots=True)
class EsriDefinition:
    """The ESRI WKT 1 Esri's projection engine data states for one object.

    Attributes:
        authority_code: ``"AUTH:CODE"`` of the object it is recorded for, as
            the database spells it: ``"EPSG:23031"``.
        entity: ``"crs"`` or ``"operation"``.
        esri_type: The Esri list it is from: ``"geogcs"``, ``"projcs"``,
            ``"vertcs"``, ``"hvcoordsys"`` (compound), ``"gxyzcs"``
            (geocentric), ``"geogtran"`` or ``"verttran"``.
        wkid: The code Esri lists it under, this object's.
        latest_authority_code: ``"AUTH:CODE"`` Esri lists the definition under
            now: the object's own, unless Esri moved it to another code, as it
            moved ``ESRI:102100`` to ``EPSG:3857``.
        name: Esri's name for it.
        wkt: Esri's ESRI WKT 1, verbatim; see :meth:`to_wkt`.
        wkt2: Esri's WKT 2, verbatim, ``ID`` included; None where Esri states
            none, or the database was built before it was recorded. See
            :meth:`to_wkt2`.
        esri_version: The Projection Engine version Esri added it in, as Esri
            writes it: ``"6.7(3.0.1)"``.
        deprecated: Whether Esri marks it deprecated, or superseded by
            another code.
        release: The release of Esri's data it is from: ``"3.6.0"``.
        source: The project and commit that release was read at.
    """

    authority_code: str
    entity: Entity
    esri_type: str
    wkid: int
    latest_authority_code: str
    name: str
    wkt: str = field(repr=False)
    wkt2: str | None = field(repr=False)
    esri_version: str | None
    deprecated: bool
    release: str
    source: str | None

    @property
    def superseded(self) -> bool:
        """Whether Esri lists the definition under another code now."""
        return self.latest_authority_code.casefold() != self.authority_code.casefold()

    def to_wkt(
        self, *, authority: bool = False, pretty: bool = False, indent: int = 4
    ) -> str:
        """Esri's ESRI WKT 1 of the object.

        Args:
            authority: Append ``AUTHORITY["<auth>",<code>]`` of the object
                as the last element, as the OSDU catalogue states it in a
                persistableReference. Esri writes none, and PROJ, reading a
                geographic CRS with one, takes the registered axis order,
                latitude first for ``EPSG:4326``.
            pretty: Lay it out over indented lines, for reading. Only
                whitespace outside quoted strings changes.
            indent: Spaces per level of nesting, when ``pretty``.

        Returns:
            The WKT.

        Example:
            >>> found = esri_definition("EPSG:1612")  # doctest: +SKIP
            >>> found.to_wkt(authority=True)[-46:]  # doctest: +SKIP
            'OPERATIONACCURACY[1.0],AUTHORITY["EPSG",1612]]'
        """
        text = self.wkt
        if authority:
            auth_name, _, code = self.authority_code.partition(":")
            stated = code if code.isdigit() else f'"{code}"'
            text = f'{text[:-1]},AUTHORITY["{auth_name}",{stated}]]'
        return esriwkt.pretty(text, indent=indent) if pretty else text

    def to_wkt2(self, *, pretty: bool = False, indent: int = 4) -> str:
        """Esri's WKT 2 of the object.

        Esri writes WKT 2 with its own method and parameter names and units,
        ``METHOD["Transverse_Mercator"]`` and ``X_Axis_Rotation`` in
        arc-seconds, and with the ``ID`` of the object. PROJ reads a
        geographic CRS stated so as the registered one, but a projected CRS
        or a transformation with a method it does not know. For WKT 2 that
        any reader applies, export PROJ's definition with ``to_wkt()``.

        Args:
            pretty: Lay it out over indented lines, for reading. Only
                whitespace outside quoted strings changes.
            indent: Spaces per level of nesting, when ``pretty``.

        Returns:
            The WKT 2.

        Raises:
            NoEsriDefinitionError: If Esri states none, or the database was
                built before WKT 2 was recorded.

        Example:
            >>> esri_definition("EPSG:23031").to_wkt2()[:24]  # doctest: +SKIP
            'PROJCRS["ED_1950_UTM_Zon'
        """
        if self.wkt2 is None:
            raise NoEsriDefinitionError(
                f"Esri's data recorded in the database states no WKT 2 for "
                f"{self.authority_code}; a database built before WKT 2 was "
                "recorded has none, and is built again with geodetic-osdudb build"
            )
        return esriwkt.pretty(self.wkt2, indent=indent) if pretty else self.wkt2


def esri_definition(
    value: str | ResolvedCrs | CRS | ResolvedOperation | CoordinateOperation,
    *,
    entity: Entity | None = None,
    database: Path | None = None,
) -> EsriDefinition:
    """The ESRI WKT Esri's projection engine data states for a CRS or transformation.

    Read from the proj.db, which records it when a build was given a release
    of Esri's data, as the database the package ships was. The object is the
    one the value names in that database; a definition stated outright, such
    as WKT, is taken only when it is the registered object of a code.

    Args:
        value: ``"AUTH:CODE"``, an OSDU record id, with or without its data
            partition, or, with ``entity``, a record's bare ``data.ID``; a
            :class:`~geodetic_engine.geodesy.CoordinateReferenceSystem` or
            pyproj CRS, by the code or id it was resolved from, or the code
            PROJ is certain it is; or a
            :class:`~geodetic_engine.geodesy.ResolvedOperation` or pyproj
            ``CoordinateOperation`` that is the registered operation of the
            code it states.
        entity: Look only among CRSs, ``"crs"``, or only among coordinate
            operations, ``"operation"``.
        database: The proj.db to read; the first on PROJ's data path by
            default.

    Returns:
        Esri's definition.

    Raises:
        NoEsriDefinitionError: If the value names nothing in the database, or
            a CRS or transformation Esri's data does not list.
        UnsupportedEsriObjectError: If it names a bound CRS, an engineering
            CRS, a conversion or another kind of object Esri's data defines no
            ESRI WKT for, or an object of the other kind than ``entity``; or is
            a definition stated outright that is not a registered object.
        EsriDataUnavailableError: If the database records no Esri data or
            cannot be read.
        ValueError: If ``value`` is a string that is neither an OSDU record id
            nor ``"AUTH:CODE"``, or ``entity`` is not ``"crs"`` or
            ``"operation"``.
        TypeError: If ``value`` is of a type that names no object.

    Example:
        >>> found = esri_definition("EPSG:23031")  # doctest: +SKIP
        >>> found.name, found.to_wkt()[:31]  # doctest: +SKIP
        ('ED_1950_UTM_Zone_31N', 'PROJCS["ED_1950_UTM_Zone_31N",')
    """
    if entity is not None and entity not in _ENTITY_TABLES:
        raise ValueError(f"{entity!r} is not an entity: crs or operation")
    try:
        found = required_database_file(database)
        recorded = esri_definitions_recorded(found)
    except (FileNotFoundError, sqlite3.Error) as error:
        raise EsriDataUnavailableError(
            f"cannot read Esri's projection engine data: {error}"
        ) from error
    if not recorded:
        raise EsriDataUnavailableError(
            f"{found[0]} records no ESRI WKT from Esri's projection engine data; "
            "it was not built with a release of it (geodetic-osdudb build --esri)"
        )
    try:
        return _definition(value, entity, found)
    except sqlite3.Error as error:
        raise EsriDataUnavailableError(f"cannot read {found[0]}: {error}") from error


def _definition(
    value: object, entity: Entity | None, found: DatabaseFile
) -> EsriDefinition:
    described, auth_name, code, table = _named(value, entity, found)
    allowed = (
        _ENTITY_TABLES[entity]
        if entity
        else CRS_OBJECT_TABLES | OPERATION_OBJECT_TABLES
    )
    code = stored_code(code)
    for row in esri_definition_rows(found, auth_name, code):
        if row.table_name in allowed and table in (None, row.table_name):
            return _public(row)

    named = (
        (table,)
        if table
        else tuple(
            name
            for name in object_tables(found, auth_name, code)
            if name not in _UNNAMED
        )
    )
    if not named:
        raise NoEsriDefinitionError(f"{described} names nothing in the database")
    relevant = [name for name in named if name in allowed]
    if not relevant:
        raise UnsupportedEsriObjectError(
            f"{described} names {_kinds(named)}, not a "
            + ("CRS" if entity == "crs" else "coordinate operation")
        )
    for name in relevant:
        if stored_bound_definition(found, name, auth_name, code) is not None:
            raise UnsupportedEsriObjectError(
                f"{described} is a CRS bound to a transformation, which ESRI WKT "
                "1 cannot state as one object; give the CRS and the "
                "transformation each"
            )
    if any(
        name in _ESRI_TABLES["crs"] | _ESRI_TABLES["operation"] for name in relevant
    ):
        raise NoEsriDefinitionError(
            "Esri's projection engine data recorded in the database defines no "
            f"{described} ({_kinds(relevant)})"
        )
    raise UnsupportedEsriObjectError(
        f"{described} is {_kinds(relevant)}; Esri's data defines ESRI WKT for "
        "geographic, geocentric, projected, vertical and compound CRSs and for "
        "transformations only"
    )


def _named(
    value: object, entity: Entity | None, found: DatabaseFile
) -> tuple[str, str, str, str | None]:
    """What a value names: in words, then authority, code and table if known."""
    if isinstance(value, ResolvedOperation | CoordinateOperation):
        if entity == "crs":
            raise UnsupportedEsriObjectError(
                "a coordinate operation was given where a CRS is asked for"
            )
        return (*_registered_operation(value), None)
    if isinstance(value, ResolvedCrs | CRS):
        if entity == "operation":
            raise UnsupportedEsriObjectError(
                "a CRS was given where a coordinate operation is asked for"
            )
        crs = value if isinstance(value, CRS) else value.crs
        if crs.is_bound:
            # PROJ identifies a bound CRS by the code of the CRS it binds.
            raise UnsupportedEsriObjectError(
                f"{crs.name!r} is a CRS bound to a transformation, which ESRI WKT "
                "1 cannot state as one object; give the CRS and the "
                "transformation each"
            )
        target = _crs_target(value)
        if target is None:
            raise UnsupportedEsriObjectError(
                "the CRS was neither resolved from a code or an OSDU id, nor "
                "is one PROJ is certain is a registered CRS"
            )
    elif isinstance(value, str):
        target = _target(value, entity)
        if target is None:  # pragma: no cover - _target names a string always
            raise NoEsriDefinitionError(f"{value!r} names nothing")
    else:
        raise TypeError(
            "Esri's definition is looked up by an authority code, an OSDU record "
            "id, a CRS or a coordinate operation; got "
            f"{type(value).__name__}"
        )
    return _resolved(target, entity, found)


def _resolved(
    target: _Target, entity: Entity | None, found: DatabaseFile
) -> tuple[str, str, str, str | None]:
    """The object a target names, an OSDU id resolved against the database."""
    if target.osdu is None:
        return target.described, str(target.auth_name), str(target.code), None
    if entity is not None and not _entity_matches(target.osdu, _ENTITY_TABLES[entity]):
        raise UnsupportedEsriObjectError(
            f"{target.described!r} is the OSDU id of a {target.osdu.described}, "
            "not of a " + ("CRS" if entity == "crs" else "coordinate operation")
        )
    named = recorded_object(SCHEME, target.osdu.candidates(), found)
    if named is None:
        raise NoEsriDefinitionError(
            f"{target.described!r} names nothing in the database"
        )
    described = f"{target.described!r} ({named.auth_name}:{named.code})"
    return described, named.auth_name, named.code, named.table_name


def _registered_operation(
    value: ResolvedOperation | CoordinateOperation,
) -> tuple[str, str, str]:
    """The code an operation states, when it is that code's registered operation."""
    if isinstance(value, ResolvedOperation):
        operation, stated = value.operation, value.stated_authority_code
    else:
        operation, stated = value, stated_authority_code(value.to_json_dict())
    if stated is None:
        raise UnsupportedEsriObjectError(
            f"the operation {operation.name!r} states no authority code, so it "
            "is no registered operation Esri's data could define"
        )
    auth_name, _, code = stated.partition(":")
    try:
        registered = CoordinateOperation.from_authority(auth_name, code)
    except CRSError:
        registered = None
    if registered is None or registered != operation:
        raise UnsupportedEsriObjectError(
            f"the operation {operation.name!r} states {stated}, but is not the "
            f"operation registered as {stated}"
        )
    return stated, auth_name, code


def _kinds(tables: tuple[str, ...] | list[str]) -> str:
    """The kinds of object some tables hold, in words."""
    kinds = sorted({_KINDS.get(table, table.replace("_", " ")) for table in tables})
    return " and ".join(
        f"{'an' if kind[0] in 'aeiou' else 'a'} {kind}" for kind in kinds
    )


def _public(row: EsriDefinitionRow) -> EsriDefinition:
    """A stored row as the public type."""
    return EsriDefinition(
        authority_code=f"{row.auth_name}:{row.code}",
        entity="crs" if row.table_name in CRS_OBJECT_TABLES else "operation",
        esri_type=row.esri_type,
        wkid=row.wkid,
        latest_authority_code=f"{row.latest_auth_name}:{row.latest_code}",
        name=row.name,
        wkt=row.wkt,
        wkt2=row.wkt2,
        esri_version=row.esri_version,
        deprecated=row.deprecated,
        release=row.release,
        source=row.source,
    )
