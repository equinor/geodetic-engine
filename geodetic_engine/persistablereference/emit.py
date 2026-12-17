"""Writing a CRS or a transformation back out as a persistableReference.

PROJ writes ESRI WKT for a coordinate reference system and nothing else. It
will not write a coordinate transformation in that dialect at all, and asking a
bound CRS for its ESRI WKT quietly returns the base CRS alone, with the datum
shift dropped and no error. So the ``GEOGTRAN`` is assembled here, element by
element, through :mod:`geodetic_engine.persistablereference.esriwkt`.

Two things have to be put back that PROJ's own definition does not state in
ESRI's terms:

* **The method and parameter names**, which come from the tables in
  :mod:`geodetic_engine.persistablereference.methods`.
* **The units.** A ``GEOGTRAN`` states none, because ESRI fixes one per
  parameter kind. EPSG states several of the same parameters in other units --
  rotations in microradians, a scale difference in parts per billion -- so
  every value is restated with its own conversion factor before it is written.

Anything that cannot be written exactly is refused. A definition that survives
this and is read back by
:func:`~geodetic_engine.persistablereference.parse_persistable_reference`
describes the same transformation; one that would not is an error rather than a
payload that looks right.

A transformation that the database records Esri's own ``GEOGTRAN`` for, from
Esri's projection engine data (see :mod:`geodetic_engine.osdudb.esri`), is
written in Esri's words instead: Esri's text and name, as the OSDU catalogue
publishes them, provided Esri's definition reads back as the same
transformation. Esri's definition of a code is not always EPSG's; where it is
not, or the database records none, the ``GEOGTRAN`` is assembled as above.

A payload identifies its parts where an OSDU catalogue's do: the ESRI WKT of a
CRS ends with the ``AUTHORITY`` of the CRS's own id, as a ``GEOGTRAN`` ends with
that of the transformation's, and each step of a chain and each part of an
early bound CRS states its own id as its ``authCode``. Those state what the
definition says it is. Only the ``authCode`` of the payload as a whole is a
claim about a register, which the caller makes. Members are written in
alphabetical order, as the catalogue writes them.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from functools import lru_cache
from math import isclose, isfinite, nan

from pyproj import CRS
from pyproj.crs import CoordinateOperation
from pyproj.enums import WktVersion
from pyproj.exceptions import CRSError

from geodetic_engine._referencing.database import (
    DatabaseIdentity,
    database_file,
    database_identity,
    esri_definition_rows,
    esri_definitions_recorded,
    stored_code,
)
from geodetic_engine._referencing.projjson import has_inverted_step
from geodetic_engine.persistablereference import esriwkt, methods
from geodetic_engine.persistablereference._binding import binding_mismatch
from geodetic_engine.persistablereference.envelope import (
    AuthorityCode,
    JsonObject,
    Kind,
)
from geodetic_engine.persistablereference.errors import (
    BindingError,
    MalformedReferenceError,
    PersistableReferenceError,
    UnsupportedMethodError,
    UnsupportedReferenceError,
)
from geodetic_engine.persistablereference.esriwkt import Node
from geodetic_engine.persistablereference.reference import operation_from_geogtran

logger = logging.getLogger(__name__)

_TRANSFORMATION_KEYWORD = "GEOGTRAN"
# The tables of a single transformation, which one GEOGTRAN states; Esri
# states some concatenated operations as one, which is not the chain.
_SINGLE_TRANSFORMATION_TABLES = frozenset(
    {"helmert_transformation", "grid_transformation", "other_transformation"}
)
_OFFSET_METHODS = frozenset({"Longitude_Rotation", "Geographic_2D_Offset"})


def to_persistable_reference(
    value: CRS | CoordinateOperation,
    *,
    name: str = "",
    authority: AuthorityCode | None = None,
    version: str = "",
) -> str:
    """Write a CRS or transformation as a persistableReference payload.

    A transformation, or a step of one, or the transformation of a bound CRS,
    that the active database records Esri's ``GEOGTRAN`` for is written in
    Esri's words, its text and its name, when Esri's definition reads back as
    the same transformation; see :func:`esri_geogtran`.

    The parts of the payload state the codes of the definition, as an OSDU
    catalogue's do: the ESRI WKT of a CRS ends with ``AUTHORITY`` from the CRS's
    own id, as a ``GEOGTRAN`` does from the transformation's, and each step of
    a concatenated transformation, and the CRS and the transformation of a
    bound CRS, states its own id as its ``authCode``. A part with no id, such
    as a chain collapsed into one step or a CRS read from WKT stating no
    ``ID``, states none. Nor does ESRI WKT PROJ writes as two elements, as it
    writes a compound CRS or a projected 3D one: ``AUTHORITY`` would end only
    the second. Nor does a CRS PROJ would read back as another CRS with its
    ``AUTHORITY``, such as EPSG:8352, whose coordinates it would then swap.

    Args:
        value: The CRS to write, bound or not, or the transformation to write.
        name: Name to state, defaulting to the object's own.
        authority: Authority code to stamp on the payload as a whole. Omitted
            by default: the code of what a payload is published as is a claim
            about a register, and this package will not make one on the
            caller's behalf. The codes the definition states are written
            either way.
        version: Producer version to state, on the payload and on each of its
            parts, as the catalogue states one. Omitted by default, because
            the ``PE_`` versions these payloads usually carry name a vendor's
            projection engine release that this package is not.

    Returns:
        The payload, as compact JSON, its members in alphabetical order.

    Raises:
        UnsupportedMethodError: If a transformation states a method or
            parameter ESRI has no equivalent for.
        UnsupportedReferenceError: If the object is one this dialect cannot
            state, such as a chain whose steps do not join.
        MalformedReferenceError: If PROJ will not write the CRS as ESRI WKT.
        BindingError: If a bound CRS's transformation does not start from its
            base CRS's geodetic CRS, so the payload could not be read back.

    Example:
        >>> from geodetic_engine.persistablereference import (
        ...     parse_persistable_reference,
        ... )
        >>> payload = to_persistable_reference(CRS.from_epsg(23032))
        >>> crs = parse_persistable_reference(payload).to_crs()
        >>> crs.equals(CRS.from_epsg(23032), ignore_axis_order=True)
        True
        >>> json.loads(payload)["wkt"].endswith(',AUTHORITY["EPSG",23032]]')
        True
    """
    if isinstance(value, CRS):
        body = _crs_payload(value, name)
    else:
        body = _operation_payload(value, name, stated=False)
    if authority is not None:
        body["authCode"] = {"auth": authority.authority, "code": authority.code}
    if version:
        body = _versioned(body, version)
    return json.dumps(body, separators=(",", ":"), sort_keys=True)


def _versioned(body: JsonObject, version: str) -> JsonObject:
    """A payload with a producer version on it and on every part of it."""
    versioned: JsonObject = {**body, "ver": version}
    for member in ("lateBoundCRS", "singleCT"):
        if isinstance(part := body.get(member), dict):
            versioned[member] = _versioned(part, version)
    if isinstance(steps := body.get("cts"), list):
        versioned["cts"] = [
            _versioned(step, version) if isinstance(step, dict) else step
            for step in steps
        ]
    return versioned


def geogtran(operation: CoordinateOperation, name: str = "") -> Node:
    """State one coordinate transformation as an ESRI ``GEOGTRAN``.

    Args:
        operation: A single step transformation between two geographic CRSs.
        name: Name to state, defaulting to the operation's own.

    Returns:
        The ``GEOGTRAN``, ready to be written by
        :func:`~geodetic_engine.persistablereference.esriwkt.write`.

    Raises:
        UnsupportedMethodError: If ESRI has no equivalent for the method or one
            of its parameters.
        UnsupportedReferenceError: If the operation is not a single step
            between two geographic CRSs, is one PROJ applies inverted, states
            offsets across a prime meridian change that ESRI cannot state
            unambiguously, or states an accuracy that is not one non-negative
            number of metres.
        MalformedReferenceError: If PROJ will not write either CRS as ESRI WKT.

    Example:
        >>> operation = CoordinateOperation.from_authority("EPSG", "1612")
        >>> esriwkt.write(geogtran(operation))[:31]
        'GEOGTRAN["ED50 to WGS 84 (23)",'
    """
    definition = operation.to_json_dict()
    if has_inverted_step(definition):
        # PROJJSON keeps the forward parameters (OSGeo/PROJ#4866).
        raise UnsupportedReferenceError(
            f"{_described(operation.name)} applies a datum transformation "
            "inverted, which PROJJSON states with its forward parameters, so "
            "writing it would state the transformation the wrong way round"
        )
    if definition.get("type") != "Transformation":
        raise UnsupportedReferenceError(
            f"{_described(operation.name)} is a {definition.get('type')}, and a "
            f"{_TRANSFORMATION_KEYWORD} states one transformation"
        )
    # The method is resolved first so that an operation ESRI has no method for
    # is refused by naming the method, which is the actionable half, rather
    # than by naming whichever CRS it happens to go between.
    method = methods.esri_method(_method_code(definition, operation))
    children: list[esriwkt.Child] = [
        name or operation.name or _TRANSFORMATION_KEYWORD,
        _geographic(definition, "source_crs", operation.name),
        _geographic(definition, "target_crs", operation.name),
        Node("METHOD", (method,)),
    ]
    children.extend(_offsets(definition, method, operation.name))
    if isinstance(accuracy := definition.get("accuracy"), str | int | float):
        try:
            metres = float(accuracy)
        except ValueError:
            metres = nan
        if not isfinite(metres) or metres < 0:
            raise UnsupportedReferenceError(
                f"{_described(operation.name)} states accuracy {accuracy!r}, and "
                "OPERATIONACCURACY is one non-negative number of metres"
            )
        children.append(Node("OPERATIONACCURACY", (metres,)))
    if (stamped := _identifier(definition)) is not None:
        children.append(stamped)
    return Node(_TRANSFORMATION_KEYWORD, tuple(children))


def esri_geogtran(
    operation: CoordinateOperation, name: str = ""
) -> tuple[str, str] | None:
    """Esri's own ``GEOGTRAN`` of a transformation, as the database records it.

    A proj.db built with Esri's projection engine data records the ESRI WKT
    Esri states for each transformation it defines. That is taken for a
    transformation with an id when Esri's definition of the id reads back, by
    :func:`~geodetic_engine.persistablereference.operation_from_geogtran`, as
    a transformation PROJ holds equivalent to this one: same method, same
    parameters, between the same CRSs. Esri's names, its accuracy and its
    spelling of the numbers are kept, and ``AUTHORITY`` of the id is added at
    the end, as the OSDU catalogue writes it.

    Args:
        operation: A single step transformation.
        name: Name to state in place of Esri's.

    Returns:
        Esri's ``GEOGTRAN`` and Esri's name for it; None when the operation
        has no id or is one PROJ applies inverted, the active database records
        no Esri definition for it, or Esri's definition is not this
        transformation, as Esri's EPSG:1640 is not EPSG's.

    Example:
        >>> operation = CoordinateOperation.from_authority("EPSG", "1612")
        >>> esri_geogtran(operation)[1]  # doctest: +SKIP
        'ED_1950_To_WGS_1984_23'
    """
    definition = operation.to_json_dict()
    identifier = _identifier(definition)
    found = database_file()
    if identifier is None or found is None or has_inverted_step(definition):
        return None
    auth_name, code = (str(child) for child in identifier.children)
    try:
        rows = (
            esri_definition_rows(found, auth_name, stored_code(code))
            if esri_definitions_recorded(found)
            else ()
        )
    except sqlite3.Error as error:
        logger.debug("could not read Esri's definitions from %s: %s", found[0], error)
        return None
    # A GEOGTRAN, not Esri's VERTTRAN, nor an entry Esri states in WKT 2 only.
    row = next(
        (
            row
            for row in rows
            if row.table_name in _SINGLE_TRANSFORMATION_TABLES
            and row.esri_type == "geogtran"
            and row.wkt is not None
        ),
        None,
    )
    if row is None or row.wkt is None:
        return None
    if not _states_same(row.wkt, operation.to_json(), found):
        return None
    text = row.wkt.rstrip()
    if name:
        # Esri's text starts GEOGTRAN["<its name>", and only the name changes.
        opening = esriwkt.write(Node(_TRANSFORMATION_KEYWORD, (row.name,)))[:-1] + ","
        if not text.startswith(opening):
            return None
        renamed = esriwkt.write(Node(_TRANSFORMATION_KEYWORD, (name,)))[:-1]
        text = f"{renamed},{text[len(opening) :]}"
    return f"{text[:-1]},{esriwkt.write(identifier)}]", row.name


@lru_cache(maxsize=1024)
def _states_same(wkt: str, projjson: str, found: object) -> bool:
    """Whether Esri's ``GEOGTRAN`` reads back as this transformation.

    Reading one costs PROJ some milliseconds, so the answer is kept per
    database file.
    """
    try:
        return bool(
            operation_from_geogtran(wkt) == CoordinateOperation.from_json(projjson)
        )
    except (CRSError, PersistableReferenceError, ValueError):
        return False


def _crs_payload(crs: CRS, name: str) -> JsonObject:
    """State a CRS as an ``LBC``, or as an ``EBC`` when it is bound.

    The parts of an ``EBC`` state their own codes; the ``EBC`` none, since no
    register has a code for a CRS and a transformation together.
    """
    if not crs.is_bound:
        return _late_bound(crs, name, stated=False)
    base, operation = crs.source_crs, crs.coordinate_operation
    if base is None or operation is None:
        raise MalformedReferenceError(
            f"{_described(crs.name)} is a bound CRS PROJ states neither a base "
            f"CRS nor a transformation for"
        )
    late_bound = _late_bound(base, "", stated=True)
    single = _operation_payload(operation, "", stated=True)
    # Last, so a part ESRI cannot state is refused for that first. A payload
    # binding a transformation from another datum would not read back.
    if (mismatch := binding_mismatch(base, operation)) is not None:
        raise BindingError(
            f"{_described(crs.name)} cannot be written as an early bound CRS: "
            f"{mismatch}"
        )
    return {
        "type": Kind.EARLY_BOUND_CRS.value,
        "name": name or crs.name,
        "lateBoundCRS": late_bound,
        "singleCT": single,
    }


def _late_bound(crs: CRS, name: str, *, stated: bool) -> JsonObject:
    """State a CRS on its own, as an ``LBC``.

    Args:
        crs: The CRS.
        name: Name to state, defaulting to the CRS's own.
        stated: Also state the CRS's own id as the ``authCode``, as a part of
            another payload does.
    """
    identifier = _identifier(crs.to_json_dict())
    body: JsonObject = {
        "type": Kind.LATE_BOUND_CRS.value,
        "name": name or crs.name,
        "wkt": _identified(_esri_wkt(crs), identifier),
    }
    return _with_code(body, identifier) if stated else body


def _identified(wkt: str, identifier: Node | None) -> str:
    """End a CRS's ESRI WKT with its ``AUTHORITY``, as the catalogue writes one.

    Inserted as text before the last bracket, so that every number stays
    spelled as PROJ wrote it. The CRS keeps an ``AUTHORITY`` PROJ wrote itself.
    WKT of more than one element is left as it is, and so is WKT that PROJ
    reads back as another CRS once it has the ``AUTHORITY``.
    """
    if identifier is None:
        return wkt
    written = wkt.rstrip()
    try:
        stated = esriwkt.read(written).children
    except MalformedReferenceError:
        # PROJ writes a compound or projected 3D CRS as PROJCS[...],VERTCS[...].
        return wkt
    if stated and isinstance(stated[-1], Node) and stated[-1].keyword == "AUTHORITY":
        return wkt
    identified = f"{written[:-1]},{esriwkt.write(identifier)}]"
    return identified if _reads_alike(identified, written, database_identity()) else wkt


@lru_cache(maxsize=1024)
def _reads_alike(identified: str, written: str, identity: DatabaseIdentity) -> bool:
    """Whether PROJ reads a CRS's ESRI WKT the same with its ``AUTHORITY``.

    PROJ reads the ``AUTHORITY`` as the CRS's id, and on a few CRSs also takes
    the registered coordinate system, so that EPSG:8352 reads back with its
    coordinates swapped. Only the axis order of a geographic CRS may change.
    Reading ESRI WKT costs milliseconds, as PROJ resolves ESRI's names in its
    database, so the answer is kept per database PROJ reads.
    """
    try:
        before = CRS.from_wkt(written)
        return bool(
            CRS.from_wkt(identified).equals(
                before, ignore_axis_order=before.is_geographic
            )
        )
    except CRSError:
        return False


def _with_code(body: JsonObject, identifier: Node | None) -> JsonObject:
    """A part of a payload with its own id stated as its ``authCode``."""
    if identifier is None:
        return body
    authority, code = identifier.children
    return {**body, "authCode": {"auth": str(authority), "code": str(code)}}


def _operation_payload(
    operation: CoordinateOperation, name: str, *, stated: bool
) -> JsonObject:
    """State a transformation as an ``ST``, or a chain as a ``CT``.

    Args:
        operation: The transformation.
        name: Name to state, defaulting to the operation's own.
        stated: Also state the operation's own id as the ``authCode``, as a
            part of another payload does. The steps of a chain always do.
    """
    definition = operation.to_json_dict()
    if has_inverted_step(definition):
        # PROJJSON keeps the forward parameters (OSGeo/PROJ#4866).
        raise UnsupportedReferenceError(
            f"{_described(operation.name)} applies a datum transformation "
            "inverted, which PROJJSON states with its forward parameters, so "
            "writing it would state the transformation the wrong way round"
        )
    identifier = _identifier(definition)
    if definition.get("type") != "ConcatenatedOperation":
        if (esri := esri_geogtran(operation, name)) is not None:
            single: JsonObject = {
                "type": Kind.TRANSFORMATION.value,
                "name": name or esri[1],
                "wkt": esri[0],
            }
        else:
            single = {
                "type": Kind.TRANSFORMATION.value,
                "name": name or operation.name,
                "wkt": esriwkt.write(geogtran(operation, name)),
            }
        return _with_code(single, identifier) if stated else single
    steps = definition.get("steps") or ()
    chain: JsonObject = {
        "type": Kind.CONCATENATED_TRANSFORMATION.value,
        "name": name or operation.name,
        "policy": "Concatenated",
        "cts": [
            _operation_payload(
                CoordinateOperation.from_json_dict(step), "", stated=True
            )
            for step in steps
        ],
    }
    return _with_code(chain, identifier) if stated else chain


def _offsets(definition: JsonObject, method: str, described: str) -> list[Node]:
    """State the parameters, as ESRI reads offsets across a prime meridian."""
    parameters = _parameters(definition, described)
    if method not in _OFFSET_METHODS:
        return parameters
    radians = []
    for end in ("source_crs", "target_crs"):
        meridian = CRS.from_json_dict(definition[end]).prime_meridian
        if meridian is None:
            raise MalformedReferenceError(
                f"{_described(described)} goes between frames PROJ states no "
                "prime meridian for"
            )
        radians.append(meridian.longitude * float(meridian.unit_conversion_factor))
    if not (
        difference := (radians[0] - radians[1]) / methods.factor(methods.ARC_SECOND)
    ):
        return parameters
    stated = parameters[0].children[1]
    if (
        method == "Longitude_Rotation"
        and isinstance(stated, int | float)
        and isclose(stated, difference, abs_tol=1e-6)
    ):
        # ESRI writes a pure prime meridian change with no parameter at all.
        return []
    raise UnsupportedReferenceError(
        f"{_described(described)} states offsets between frames on different "
        "prime meridians, which a GEOGTRAN cannot state unambiguously"
    )


def _parameters(definition: JsonObject, described: str) -> list[Node]:
    """State an operation's parameters in ESRI's names and implicit units."""
    stated = list(definition.get("parameters") or ())
    if not stated:
        raise UnsupportedMethodError(
            f"{_described(described)} states no parameters, so there is nothing "
            f"for a {_TRANSFORMATION_KEYWORD} to carry"
        )
    files = [
        parameter["value"]
        for parameter in stated
        if isinstance(parameter.get("value"), str)
    ]
    if files:
        return [_dataset(files, stated, described)]
    return [_parameter(parameter, described) for parameter in stated]


def _dataset(files: list[str], stated: list[JsonObject], described: str) -> Node:
    """State a grid-based method's files as the one dataset ESRI names.

    EPSG states NADCON as two files, one per direction; ESRI states the pair as
    a single dataset, which only works when they share a name.
    """
    if len(files) != len(stated):
        raise UnsupportedMethodError(
            f"{_described(described)} mixes grid files with numeric parameters, "
            f"which ESRI states no {_TRANSFORMATION_KEYWORD} for"
        )
    stems = {name.rsplit(".", 1)[0] for name in files}
    if len(stems) != 1:
        raise UnsupportedMethodError(
            f"{_described(described)} reads {sorted(stems)}, which ESRI cannot "
            f"name as the single dataset a {_TRANSFORMATION_KEYWORD} carries"
        )
    return Node("PARAMETER", (f"{methods.GRID_PARAMETER_PREFIX}{stems.pop()}", 0.0))


def _parameter(stated: JsonObject, described: str) -> Node:
    """State one numeric parameter, restated in the unit ESRI implies."""
    identifier = stated.get("id")
    if not isinstance(identifier, dict) or identifier.get("authority") != "EPSG":
        raise UnsupportedMethodError(
            f"{_described(described)} states parameter {stated.get('name')!r} "
            f"with no EPSG code"
        )
    parameter = methods.esri_parameter(int(identifier["code"]))
    restated = (
        float(stated["value"])
        * methods.factor(stated.get("unit", "unity"))
        / methods.factor(parameter.unit)
    )
    return Node("PARAMETER", (methods.esri_name(parameter), restated))


def _geographic(definition: JsonObject, end: str, described: str) -> Node:
    """State one end of a transformation as an ESRI ``GEOGCS``."""
    stated = definition.get(end)
    if not isinstance(stated, dict):
        raise UnsupportedReferenceError(
            f"{_described(described)} states no {end.replace('_', ' ')}"
        )
    crs = CRS.from_json_dict(stated)
    node = esriwkt.read(_esri_wkt(crs))
    if node.keyword.casefold() != "geogcs":
        raise UnsupportedReferenceError(
            f"{_described(described)} goes between {node.keyword} definitions, "
            f"and a {_TRANSFORMATION_KEYWORD} goes between geographic ones"
        )
    return node


def _esri_wkt(crs: CRS) -> str:
    """Ask PROJ for a CRS in ESRI's dialect."""
    for component in crs.sub_crs_list or [crs]:
        datum = component.datum
        if datum is not None and datum.type_name.startswith("Dynamic"):
            raise UnsupportedReferenceError(
                f"{_described(crs.name)} has a dynamic datum; ESRI WKT cannot "
                "preserve its frame reference epoch"
            )
    try:
        written = crs.to_wkt(version=WktVersion.WKT1_ESRI)
    except CRSError as error:
        raise MalformedReferenceError(
            f"{_described(crs.name)} is a CRS PROJ will not write as ESRI WKT: {error}"
        ) from error
    if not written:
        raise MalformedReferenceError(
            f"{_described(crs.name)} is a CRS PROJ will not write as ESRI WKT"
        )
    return str(written)


def _method_code(definition: JsonObject, operation: CoordinateOperation) -> int:
    """The EPSG method code of a transformation."""
    method = definition.get("method")
    identifier = method.get("id") if isinstance(method, dict) else None
    if not isinstance(identifier, dict) or identifier.get("authority") != "EPSG":
        raise UnsupportedMethodError(
            f"{_described(operation.name)} states a method with no EPSG code, "
            f"so it has no ESRI equivalent to write"
        )
    return int(identifier["code"])


def _identifier(definition: JsonObject) -> Node | None:
    """State an object's own authority code, when it has one."""
    identifier = definition.get("id")
    if not isinstance(identifier, dict):
        return None
    authority, code = identifier.get("authority"), identifier.get("code")
    if not isinstance(authority, str) or "(" in authority or code is None:
        return None
    written = (
        code if isinstance(code, int) and not isinstance(code, bool) else str(code)
    )
    return Node("AUTHORITY", (authority, written))


def _described(name: str) -> str:
    """Name an object for an error message."""
    return f"{name!r}" if name else "the definition given"
