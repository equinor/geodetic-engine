"""Writing a CRS or a coordinate operation as WKT, in any version.

PROJ writes WKT 2 and WKT 1, and ESRI WKT 1 of a CRS from its own definition.
Two things are added here:

* ``WKT1_ESRI`` of a transformation, which PROJ does not write, assembled as
  this package assembles a ``GEOGTRAN`` for a persistableReference; and a
  refusal of ``WKT1_ESRI`` for a bound CRS, of which PROJ silently writes the
  base CRS alone.
* ``WKT1_ESRI_PE`` and ``WKT2_ESRI_PE``: the ESRI WKT 1 and WKT 2 that Esri's
  Projection Engine states for the object's code, as Esri publishes them in
  `projection-engine-db-doc <https://github.com/Esri/projection-engine-db-doc>`_
  under the Apache License 2.0, read from a proj.db ``geodetic-osdudb``
  recorded them in; see :mod:`geodetic_engine.osdudb.esri`. That text is
  Esri's, names and definition: for some codes Esri's definition is not
  EPSG's, and its WKT 2 names methods and parameters as Esri does, so PROJ
  reads a projected CRS or a transformation stated in it with a method it does
  not know.
"""

from __future__ import annotations

import sqlite3
from typing import Final, Literal, NoReturn

from pyproj import CRS
from pyproj.crs import CoordinateOperation
from pyproj.enums import WktVersion
from pyproj.exceptions import CRSError

from geodetic_engine._referencing.database import (
    CRS_OBJECT_TABLES,
    OPERATION_OBJECT_TABLES,
    DatabaseFile,
    database_identity,
    esri_definition_rows,
    esri_definitions_recorded,
    object_tables,
    registered_authority,
    required_database_file,
    stored_bound_definition,
    stored_code,
)
from geodetic_engine._referencing.projjson import (
    has_inverted_step,
    stated_authority_code,
)
from geodetic_engine.geodesy.errors import (
    EsriDataUnavailableError,
    NoEsriDefinitionError,
    UnsupportedCRSError,
    UnsupportedEsriObjectError,
)
from geodetic_engine.persistablereference import esriwkt
from geodetic_engine.persistablereference.emit import geogtran
from geodetic_engine.persistablereference.errors import PersistableReferenceError
from geodetic_engine.persistablereference.stored import ResolvedCrs

type WktVersionName = Literal[
    "WKT2_2015",
    "WKT2_2015_SIMPLIFIED",
    "WKT2_2018",
    "WKT2_2018_SIMPLIFIED",
    "WKT2_2019",
    "WKT2_2019_SIMPLIFIED",
    "WKT1_GDAL",
    "WKT1_ESRI",
    "WKT1_ESRI_PE",
    "WKT2_ESRI_PE",
]
"""A WKT version to export in: one of PROJ's, as :class:`pyproj.enums.WktVersion`
names them, or ``WKT1_ESRI_PE`` and ``WKT2_ESRI_PE`` for the ESRI WKT 1 and WKT 2
Esri's Projection Engine states for the object."""

# The Esri versions, by the column of geodetic_engine_esri_definition they read.
_ESRI_PE: Final = {"WKT1_ESRI_PE": "wkt", "WKT2_ESRI_PE": "wkt2"}
_PROJ: Final = tuple(version.value for version in WktVersion)
_BOUND: Final = (
    "is a CRS bound to a transformation, which ESRI WKT cannot state as one "
    "object: PROJ would write the CRS alone. Export the CRS and the "
    "transformation each, or the persistableReference of the pair"
)
_BOUND_PE: Final = (
    "is a CRS bound to a transformation, which Esri's data defines no WKT for. "
    "Export the CRS and the transformation each, or the persistableReference "
    "of the pair"
)
# The proj.db tables Esri's lists hold objects of, as a build records them.
_ESRI_TABLES: Final = frozenset(
    {
        "geodetic_crs",
        "projected_crs",
        "vertical_crs",
        "compound_crs",
        "helmert_transformation",
        "grid_transformation",
        "other_transformation",
        "concatenated_operation",
    }
)
# Tables object_view lists that no one names an object by: an extent shares
# the code of many a transformation.
_UNNAMED: Final = frozenset({"extent", "axis"})
_KINDS: Final = {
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


def version_name(version: WktVersionName | WktVersion | str) -> str:
    """A WKT version as its name, in capitals as pyproj spells it.

    Raises:
        ValueError: If it is none of the versions.
    """
    name = (
        version.value
        if isinstance(version, WktVersion)
        else str(version).strip().upper()
    )
    if name not in _PROJ and name not in _ESRI_PE:
        raise ValueError(
            f"{version!r} is not a WKT version; give one of "
            f"{', '.join((*_PROJ, *_ESRI_PE))}"
        )
    return name


def crs_wkt(
    value: ResolvedCrs, version: WktVersionName | WktVersion | str, *, pretty: bool
) -> str:
    """A CRS as WKT; see ``CoordinateReferenceSystem.to_wkt``."""
    name = version_name(version)
    crs = value.crs
    if crs.is_bound and (name == "WKT1_ESRI" or name in _ESRI_PE):
        raise UnsupportedEsriObjectError(
            f"{crs.name!r} {_BOUND if name == 'WKT1_ESRI' else _BOUND_PE}"
        )
    if name in _ESRI_PE:
        named = _crs_named(value, name)
        return _esri_pe(_database(), *named, name, pretty)
    try:
        return str(crs.to_wkt(name, pretty=pretty))
    except CRSError as error:
        raise UnsupportedCRSError(
            f"PROJ cannot write {crs.name!r} as {name}: {error}"
        ) from error


def operation_wkt(
    operation: CoordinateOperation,
    stated: str | None,
    version: WktVersionName | WktVersion | str,
    *,
    pretty: bool,
    registered: bool = False,
) -> str:
    """An operation as WKT; see ``Operation.to_wkt``.

    ``registered`` says the operation was looked up by ``stated``, and so is
    the operation registered under it.
    """
    name = version_name(version)
    if name in _ESRI_PE:
        named = _operation_named(operation, stated, registered=registered)
        return _esri_pe(_database(), *named, name, pretty)
    if has_inverted_step(operation.to_json_dict()):
        # PROJJSON and WKT keep the forward parameters (OSGeo/PROJ#4866).
        raise ValueError(
            f"{operation.name!r} applies a datum transformation inverted, which "
            f"{name} states with its forward parameters, so the WKT would read "
            "back as the transformation the other way round"
        )
    if name == "WKT1_ESRI":
        try:
            node = geogtran(operation)
        except PersistableReferenceError as error:
            raise UnsupportedEsriObjectError(
                f"{operation.name!r} cannot be written as ESRI WKT 1: {error}"
            ) from error
        last = node.children[-1]
        if isinstance(last, esriwkt.Node) and last.keyword == "AUTHORITY":
            # Written as PROJ writes a CRS and ArcGIS writes either: without it.
            node = esriwkt.Node(node.keyword, node.children[:-1])
        text = esriwkt.write(node)
        return esriwkt.pretty(text) if pretty else text
    written = operation.to_wkt(name, pretty=pretty)
    if written is None:
        raise ValueError(
            f"{name} cannot state a coordinate operation; give a WKT 2 version "
            "or an ESRI one"
        )
    return str(written)


def _database() -> DatabaseFile:
    """The database PROJ reads, which has to record Esri's data."""
    try:
        found = required_database_file(None)
        recorded = esri_definitions_recorded(found)
    except (FileNotFoundError, sqlite3.Error) as error:
        raise EsriDataUnavailableError(
            f"cannot read Esri's projection engine data: {error}"
        ) from error
    if not recorded:
        raise EsriDataUnavailableError(
            f"{found[0]} records no WKT from Esri's projection engine data; it "
            "was not built with a release of it (geodetic-osdudb build --esri)"
        )
    return found


def _esri_pe(
    found: DatabaseFile,
    described: str,
    auth_name: str,
    code: str,
    table: str | None,
    allowed: frozenset[str],
    name: str,
    pretty: bool,
) -> str:
    """Esri's text of one object, or the error saying why there is none."""
    code = stored_code(code)
    try:
        for row in esri_definition_rows(found, auth_name, code):
            if row.table_name in allowed and table in (None, row.table_name):
                text = row.wkt if _ESRI_PE[name] == "wkt" else row.wkt2
                if text is None and name == "WKT1_ESRI_PE":
                    raise NoEsriDefinitionError(
                        "Esri's data recorded in the database states no ESRI WKT "
                        f"1 for {described}, only WKT 2: ask for WKT2_ESRI_PE"
                    )
                if text is None:
                    raise NoEsriDefinitionError(
                        f"Esri's data recorded in the database states no WKT 2 "
                        f"for {described}; a database built before WKT 2 was "
                        "recorded has none, and is built again with "
                        "geodetic-osdudb build"
                    )
                return esriwkt.pretty(text) if pretty else text
        _refuse(found, described, auth_name, code, table, allowed)
    except sqlite3.Error as error:
        raise EsriDataUnavailableError(f"cannot read {found[0]}: {error}") from error


def _refuse(
    found: DatabaseFile,
    described: str,
    auth_name: str,
    code: str,
    table: str | None,
    allowed: frozenset[str],
) -> NoReturn:
    """Raise the error for an object Esri's data has no definition of."""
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
    registered = registered_authority(auth_name, database_identity())
    for name in relevant:
        if stored_bound_definition(found, name, registered, code) is not None:
            raise UnsupportedEsriObjectError(f"{described} {_BOUND_PE}")
    if any(name in _ESRI_TABLES for name in relevant):
        raise NoEsriDefinitionError(
            "Esri's projection engine data recorded in the database defines no "
            f"{described} ({_kinds(relevant)})"
        )
    raise UnsupportedEsriObjectError(
        f"{described} is {_kinds(relevant or list(named))}; Esri's data defines "
        "WKT for geographic, geocentric, projected, vertical and compound CRSs "
        "and for transformations only"
    )


def _crs_named(
    value: ResolvedCrs, name: str
) -> tuple[str, str, str, None, frozenset[str]]:
    """The code a CRS states, when it is the CRS registered under that code.

    The code is the one the CRS was looked up by, or that its definition
    states, never one PROJ finds by comparing definitions: PROJ takes a CRS
    for a registered one it does not equal. It has to equal the registered
    CRS, axis order aside for ESRI WKT 1, which states none.
    """
    crs = value.crs
    stated = getattr(value, "stated_authority_code", None) or stated_authority_code(
        crs.to_json_dict()
    )
    if stated is None:
        raise UnsupportedEsriObjectError(
            f"{crs.name!r} states no code: it was neither looked up by a code or "
            "an OSDU id nor defined with one, so it is no registered CRS Esri's "
            "data could define"
        )
    auth_name, _, code = stated.partition(":")
    try:
        registered: CRS | None = CRS.from_authority(auth_name, code)
    except CRSError:
        registered = None
    if registered is None or not crs.equals(
        registered, ignore_axis_order=name == "WKT1_ESRI_PE"
    ):
        raise UnsupportedEsriObjectError(
            f"{crs.name!r} states {stated}, but is not the CRS registered as {stated}"
        )
    return stated, auth_name, code, None, CRS_OBJECT_TABLES


def _operation_named(
    operation: CoordinateOperation, stated: str | None, *, registered: bool
) -> tuple[str, str, str, None, frozenset[str]]:
    """The code an operation states, when it is that code's registered operation.

    One looked up by the code is that operation, and is not compared. One
    stated outright is compared with it strictly, as pyproj's ``==`` cannot
    be trusted to: it reads the other side back from its PROJJSON, and PROJ
    reads an inverted step from PROJJSON as a step of its own, which it does
    not take for the inverted one, so a chain with one is not ``==`` to
    itself. That PROJJSON is the operation with the step reversed
    (OSGeo/PROJ#4866), so it is rightly not the registered one.
    """
    stated = stated or stated_authority_code(operation.to_json_dict())
    if stated is None:
        raise UnsupportedEsriObjectError(
            f"the operation {operation.name!r} states no authority code, so it "
            "is no registered operation Esri's data could define"
        )
    auth_name, _, code = stated.partition(":")
    if registered:
        return stated, auth_name, code, None, OPERATION_OBJECT_TABLES
    try:
        found: CoordinateOperation | None = CoordinateOperation.from_authority(
            auth_name, code
        )
    except CRSError:
        found = None
    if found is None or not (found.is_exact_same(operation) or found == operation):
        raise UnsupportedEsriObjectError(
            f"the operation {operation.name!r} states {stated}, but is not the "
            f"operation registered as {stated}"
        )
    return stated, auth_name, code, None, OPERATION_OBJECT_TABLES


def _kinds(tables: tuple[str, ...] | list[str]) -> str:
    """The kinds of object some tables hold, in words."""
    kinds = sorted({_KINDS.get(table, table.replace("_", " ")) for table in tables})
    return " and ".join(
        f"{'an' if kind[0] in 'aeiou' else 'a'} {kind}" for kind in kinds
    )
