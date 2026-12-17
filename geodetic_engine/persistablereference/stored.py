"""The persistableReference strings an OSDU catalogue publishes, read from proj.db.

A proj.db built by :mod:`geodetic_engine.osdudb` records, against the id of
every catalogue record, the ``PersistableReference`` that record publishes,
exactly as published. That includes the EPSG records the base proj.db already
defines, which are most of what OSDU data names. This module reads them back:
for one object, as a listing, or as an export file.

A stored reference is the catalogue's own string, so it is what to write into
an OSDU record that names the object. It is not generated:
:func:`~geodetic_engine.persistablereference.to_persistable_reference` builds a
payload from PROJ's definition instead, which describes the same CRS but is not
byte-for-byte the string the catalogue publishes, and is never substituted for
a reference the catalogue does not state.

An object is named the way the rest of the package names one:

* by the OSDU id of the record that publishes it, with or without its data
  partition or a version separator,
* by ``"AUTH:CODE"``, which finds the reference of every record naming that
  object,
* or by a :class:`~geodetic_engine.geodesy.CoordinateReferenceSystem` or
  :class:`pyproj.CRS`, by the id or code it was resolved from.

A bound CRS record is also found by the CRS and the transformation it binds,
with :func:`bound_persistable_reference_from_catalog`, and
:func:`bound_pair` gives that pair for a bound record named by id or code.

When there is no reference, lookups return None and
:func:`missing_reference_reason` says why: the database records none at all,
no catalogue record names the object, or the record names it but states none,
or states one the build could not use.

Lookups read the first proj.db on PROJ's data path, the same one PROJ resolves
codes against, unless a ``database`` is given.

Example:
    >>> from geodetic_engine.persistablereference import persistable_reference_from_catalog
    >>> reference = persistable_reference_from_catalog("EPSG:23031")  # doctest: +SKIP
    >>> reference.kind, reference.identifier  # doctest: +SKIP
    (<Kind.LATE_BOUND_CRS: 'LBC'>, 'reference-data--CoordinateReferenceSystem:Projected:EPSG::23031')
    >>> print(reference.pretty())  # doctest: +SKIP
    {
      "authCode": {
        "auth": "EPSG",
        "code": "23031"
      },
      ...
"""  # noqa: E501

from __future__ import annotations

import csv
import json
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Literal, Protocol, runtime_checkable

from pyproj import CRS

from geodetic_engine._referencing.database import (
    CRS_OBJECT_TABLES,
    OPERATION_OBJECT_TABLES,
    BoundBinding,
    BoundRecord,
    DatabaseFile,
    StoredReferenceRow,
    bound_binding,
    bound_bindings,
    bound_records,
    database_file,
    forget_bound_lookups,
    persistable_references_present,
    recorded_identifiers,
    recorded_object,
    required_database_file,
    restated_bound_records,
    stored_bound_definition,
    stored_code,
    stored_reference_rows,
    unidentified_bound_records,
    unpaired_bound_records,
    unrecorded_reference_reasons,
)
from geodetic_engine._referencing.osdu_id import (
    CRS_ENTITY,
    SCHEME,
    TRANSFORMATION_ENTITY,
    OsduId,
    parse_osdu_id,
    unresolved_reason,
)
from geodetic_engine.persistablereference import esriwkt
from geodetic_engine.persistablereference.envelope import (
    AuthorityCode,
    Kind,
    json_object,
)
from geodetic_engine.persistablereference.errors import (
    AmbiguousCatalogReferenceError,
    CatalogDatabaseError,
    MalformedReferenceError,
)
from geodetic_engine.persistablereference.reference import (
    AnyReference,
    parse_persistable_reference,
)

__all__ = [
    "BoundPair",
    "CatalogPersistableReference",
    "Entity",
    "ExportFormat",
    "bound_pair",
    "bound_persistable_reference_from_catalog",
    "export_persistable_references_from_catalog",
    "missing_reference_reason",
    "persistable_reference_from_catalog",
    "persistable_references_from_catalog",
    "pretty_persistable_reference",
]

type Entity = Literal["crs", "operation"]
"""Which kind of object to look in: a CRS or a coordinate operation."""

type ExportFormat = Literal["json", "jsonl", "csv"]
"""The file formats :func:`export_persistable_references_from_catalog` writes."""


@runtime_checkable
class ResolvedCrs(Protocol):
    """A CRS that keeps the input it was resolved from.

    :class:`~geodetic_engine.geodesy.CoordinateReferenceSystem` is one. The
    input, an OSDU id or ``"AUTH:CODE"``, names the record to look up, which
    the CRS itself may no longer say: a bound CRS PROJ read from proj.db
    reports no code of its own. Structural, so that this package need not
    import ``geodesy``.
    """

    @property
    def definition(self) -> str:
        """The input the CRS was resolved from."""
        ...

    @property
    def crs(self) -> CRS:
        """The resolved CRS."""
        ...


_ENTITY_TABLES: dict[str, frozenset[str]] = {
    "crs": CRS_OBJECT_TABLES,
    "operation": OPERATION_OBJECT_TABLES,
}
_ENTITY_OF_ID = {CRS_ENTITY: "crs", TRANSFORMATION_ENTITY: "operation"}

# An authority code as a caller writes one: an authority, one colon, a code. A
# code may hold brackets and slashes, as PROJ's own operation codes do
# (``ETRS89_TO_ETRS89-DEU[ETRS89/DREF91/2016]``), but no colon, which is what
# keeps a bare OSDU ``data.ID`` such as ``Projected:EPSG::23031`` apart.
_AUTHORITY_CODE = re.compile(
    r"\s*(?P<auth>[A-Za-z][\w.\-]*)\s*:\s*(?P<code>[^\s:]+)\s*"
)

# Columns of a CSV export and of each JSON entry, in order.
_FIELDS = (
    "identifier",
    "table_name",
    "auth_name",
    "code",
    "deprecated",
    "kind",
    "name",
    "stated_authority",
    "version",
    "sha256",
    "source",
    "persistable_reference",
)


@dataclass(frozen=True, slots=True)
class CatalogPersistableReference:
    """A persistableReference a catalogue publishes, as proj.db recorded it.

    Attributes:
        identifier: The OSDU id of the record that publishes it, without the
            data partition, for example
            ``reference-data--CoordinateReferenceSystem:Projected:EPSG::23031``.
        table_name: The table of the object the id names, in the vocabulary of
            PROJ's ``object_view``, for example ``"projected_crs"``.
        auth_name: The object's authority, for example ``"EPSG"``.
        code: The object's code.
        deprecated: Whether the catalogue marks the record inactive.
        kind: The kind of definition the reference states.
        name: The name the reference states, which is ESRI's or the
            catalogue's, not necessarily the object's name in proj.db.
        stated_authority: The ``authCode`` the reference states. Provenance:
            it can disagree with ``auth_name`` and ``code``, and the build
            reports where it does.
        version: The producer version the reference states, such as
            ``"PE_10_9_1"``.
        sha256: Hex SHA-256 of :attr:`payload`, encoded as UTF-8.
        source: The catalogue the build read it from.
        payload: The reference, exactly as the catalogue published it.
    """

    identifier: str
    table_name: str
    auth_name: str
    code: str
    deprecated: bool
    kind: Kind
    name: str | None
    stated_authority: AuthorityCode | None
    version: str | None
    sha256: str
    source: str | None
    payload: str = field(repr=False)

    @property
    def authority_code(self) -> str:
        """The object's ``"AUTH:CODE"``, as PROJ resolves it."""
        return f"{self.auth_name}:{self.code}"

    @property
    def is_crs(self) -> bool:
        """Whether the object is a coordinate reference system."""
        return self.table_name in CRS_OBJECT_TABLES

    @property
    def is_operation(self) -> bool:
        """Whether the object is a coordinate operation."""
        return self.table_name in OPERATION_OBJECT_TABLES

    def pretty(self, *, indent: int = 2, wkt: bool = False) -> str:
        """The reference laid out for reading.

        Args:
            indent: Spaces per level of nesting.
            wkt: Also lay the embedded ESRI WKT out over indented lines. The
                result is then for reading only and is not JSON.

        Returns:
            See :func:`pretty_persistable_reference`.
        """
        return pretty_persistable_reference(self.payload, indent=indent, wkt=wkt)

    def parse(self) -> AnyReference:
        """Read the reference, to build the CRS or operation it states.

        Returns:
            The reference, as
            :func:`~geodetic_engine.persistablereference.parse_persistable_reference`
            reads it.
        """
        return parse_persistable_reference(self.payload)

    def as_dict(self, *, pretty: bool = False) -> dict[str, Any]:
        """The reference and what is recorded about it, as an export entry.

        Args:
            pretty: Give the reference as its decoded JSON object rather than
                the string, so a JSON document embedding it reads naturally.

        Returns:
            A JSON-serialisable mapping with the keys of a CSV export.
        """
        return {
            "identifier": self.identifier,
            "table_name": self.table_name,
            "auth_name": self.auth_name,
            "code": self.code,
            "deprecated": self.deprecated,
            "kind": self.kind.value,
            "name": self.name,
            "stated_authority": (
                None if self.stated_authority is None else str(self.stated_authority)
            ),
            "version": self.version,
            "sha256": self.sha256,
            "source": self.source,
            "persistable_reference": (
                json_object(self.payload) if pretty else self.payload
            ),
        }


def pretty_persistable_reference(
    payload: str, *, indent: int = 2, wkt: bool = False
) -> str:
    """Lay a persistableReference out for reading.

    By default the result is the reference's JSON, indented, with its members
    in the order the payload states them and each WKT a single string, so it
    is still JSON. With ``wkt`` each embedded ESRI WKT is laid out over
    indented lines beneath its key as well. Only whitespace changes either way,
    but the second is no longer JSON: it is for reading, and the verbatim
    payload is what to store or send.

    A legacy payload is laid out under its own member names, with the nested
    members it holds as URL-encoded text decoded.

    Args:
        payload: The reference, plain or URL-encoded JSON.
        indent: Spaces per level of nesting, of the JSON and the WKT alike.
        wkt: Lay the embedded WKT out over indented lines. A WKT that does not
            parse is left as the string it is.

    Returns:
        The laid-out text.

    Raises:
        MalformedReferenceError: If the payload is not a JSON object.

    Example:
        >>> print(pretty_persistable_reference(
        ...     '{"type":"LBC","wkt":"GEOGCS[\\\\"a\\\\",DATUM[\\\\"b\\\\",'
        ...     'SPHEROID[\\\\"c\\\\",1.0,2.0]]]"}',
        ...     wkt=True,
        ... ))
        {
          "type": "LBC",
          "wkt":
            GEOGCS["a",
              DATUM["b",
                SPHEROID["c",1.0,2.0]]]
        }
    """
    data = json_object(payload)
    return _display(data, indent) if wkt else _json(data, indent)


def persistable_reference_from_catalog(
    value: str | ResolvedCrs | CRS,
    *,
    entity: Entity | None = None,
    database: Path | None = None,
) -> CatalogPersistableReference | None:
    """The persistableReference recorded for one object.

    Args:
        value: An OSDU record id, with or without its data partition or a
            version separator; ``"AUTH:CODE"``; or a CRS, looked up by the id
            or code it was resolved from. A record's bare ``data.ID``, such as
            ``"Projected:EPSG::23031"``, is taken when ``entity`` says what
            kind of record it is.
        entity: Look only among CRSs or only among operations, for a code
            that names one of each.
        database: The proj.db to read; the first on PROJ's data path by
            default.

    Returns:
        The reference, or None when none is recorded; see
        :func:`missing_reference_reason`.

    Raises:
        AmbiguousCatalogReferenceError: If ``"AUTH:CODE"`` names an object more
            than one active catalogue record publishes, with different
            references. Name the record by its OSDU id instead.
        ValueError: If ``value`` is neither an OSDU id nor ``"AUTH:CODE"``, or
            ``entity`` is not ``"crs"`` or ``"operation"``.

    Example:
        >>> persistable_reference_from_catalog(
        ...     "opendes:reference-data--CoordinateReferenceSystem:"
        ...     "BoundProjected:EPSG::23031_EPSG::1612"
        ... ).kind  # doctest: +SKIP
        <Kind.EARLY_BOUND_CRS: 'EBC'>
    """
    target = _target(value, entity)
    if target is None:
        return None
    if target.osdu is not None:
        if not _entity_matches(target.osdu, target.tables):
            return None
        for identifier in target.osdu.candidates():
            rows = stored_reference_rows(
                SCHEME, identifiers=(identifier,), database=database
            )
            if rows:
                return _reference(rows[0])
        return None
    rows = stored_reference_rows(
        SCHEME,
        table_names=target.tables,
        auth_name=target.auth_name,
        code=target.code,
        database=database,
    )
    return _single(rows, target.described)


def bound_persistable_reference_from_catalog(
    crs: str,
    transformation: str,
    *,
    database: Path | None = None,
) -> CatalogPersistableReference | None:
    """The persistableReference of the catalogue's bound CRS binding a pair.

    An OSDU catalogue publishes a CRS bound to a transformation as a record of
    its own. This finds that record by the CRS and the transformation it binds,
    as the record states them, rather than by its own id or code, and returns
    its reference: the catalogue's string, verbatim.

    Args:
        crs: The CRS being bound, as ``"AUTH:CODE"`` or the OSDU id of the
            record publishing it, with or without its data partition or a
            version separator, or its bare ``data.ID``. The authority is
            matched without case, and the code as proj.db stores one, so
            ``"epsg:023031"`` is ``"EPSG:23031"``.
        transformation: The transformation, named the same ways.
        database: The proj.db to read; the first on PROJ's data path by
            default. An OSDU id is resolved against it too.

    Returns:
        The bound CRS record's reference, always an early bound one, or None
        when the database can tell that no bound record binds the pair: it
        records no OSDU catalogue, or the pair of every bound record and none
        of them is this one, or an OSDU id given names no record in it.

    Raises:
        FileNotFoundError: If ``database`` is given and is not a file, or none
            is given and no proj.db is on PROJ's data path. Looking the pair
            up nowhere would read as the catalogue not publishing it.
        CatalogDatabaseError: If the database cannot answer, so that a
            generated reference is never handed out where the catalogue may
            publish one. That is when it cannot be read, or is replaced
            every time it is read; when it records bound CRS records without
            their pair, being built before pairs were recorded and perhaps
            appended to since (import the catalogue again with
            ``geodetic-osdudb``); when it holds a bound CRS of the catalogue
            with a bound record under no recorded OSDU id, because the record
            states none, shares one with a record binding another pair, or
            shares its code with another bound record, or the database was
            built before ids were recorded, so that its pair is recorded
            nowhere; for that pair alone, when a bound record restates a
            recorded id binding it, but the build could not write the bound
            CRS it states, so that the id keeps the pair recorded before; and
            when an active bound record binds the pair but no early bound
            reference is recorded for it, because the record states none or
            an unusable one, references were not recorded, or the one it
            publishes is not early bound.
        AmbiguousCatalogReferenceError: If more than one active bound record
            binds the pair, with different references.
        ValueError: If either is neither an OSDU id nor ``"AUTH:CODE"``, or is
            the OSDU id of the other kind of record.

    Example:
        >>> bound_persistable_reference_from_catalog(
        ...     "EPSG:23031", "EPSG:1612"
        ... ).identifier  # doctest: +SKIP
        'reference-data--CoordinateReferenceSystem:BoundProjected:EPSG::23031_EPSG::1612'
    """
    return _bound_lookup(crs, transformation, database).reference


@dataclass(frozen=True, slots=True)
class _BoundLookup:
    """What one database says of a pair.

    Attributes:
        reference: The reference of the catalogue's bound record for the pair,
            or None when the database can tell it publishes none.
        base: The authority and code of the CRS named, or None for an OSDU id
            the database records no object for.
        operation: The same of the transformation named.
        definition: The ``BOUNDCRS`` WKT the database stores for the record
            of ``reference``, or None when there is no such record or the
            database stores none for it.
    """

    reference: CatalogPersistableReference | None
    base: tuple[str, str] | None
    operation: tuple[str, str] | None
    definition: str | None = None


@dataclass(frozen=True, slots=True)
class _BoundRecords:
    """The catalogue's bound records of a pair, as one database holds them.

    Attributes:
        base: The authority and code of the CRS named, or None for an OSDU id
            the database records no object for.
        operation: The same of the transformation named.
        active: The bound records binding the pair: the active ones, or every
            one when none is active. Empty when the catalogue publishes none.
        definitions: The ``BOUNDCRS`` WKT the database stores for each
            record's bound CRS, by the record's id; None for one it stores
            none for.
    """

    base: tuple[str, str] | None
    operation: tuple[str, str] | None
    active: tuple[BoundRecord, ...]
    definitions: Mapping[str, str | None]


# How often a lookup starts over when the database is replaced under it.
_SNAPSHOT_ATTEMPTS = 3


def _bound_lookup(crs: str, transformation: str, database: Path | None) -> _BoundLookup:
    """The catalogue's reference of a pair, as one database records it.

    It raises what :func:`bound_persistable_reference_from_catalog` documents:
    those of :func:`_bound_records_of`, and a refusal for a bound record
    binding the pair without a usable early bound reference.
    """
    where = "the active proj.db" if database is None else str(database)
    found = _bound_records_of(crs, transformation, database)
    for record in found.active:
        if (problem := _unusable(record, database)) is not None:
            raise CatalogDatabaseError(
                f"{where} records {record.identifier!r} as the catalogue's bound "
                f"record of {crs} and {transformation}, but {problem}. A "
                "generated reference is not substituted for the catalogue's"
            )
    reference = _single(
        [record.reference for record in found.active if record.reference is not None],
        f"the bound CRS of {crs} and {transformation}",
    )
    return _BoundLookup(
        reference=reference,
        base=found.base,
        operation=found.operation,
        definition=(
            None if reference is None else found.definitions.get(reference.identifier)
        ),
    )


def _bound_records_of(
    crs: str, transformation: str, database: Path | None
) -> _BoundRecords:
    """Look a pair up in one database, the same one from the first read to the last.

    What the ids name, whether every bound record has its pair, and the pair
    itself are separate reads. A build replacing the database between them
    would have the pair looked up in a database whose completeness was never
    checked. So the file is identified before the reads and again after them,
    and the lookup starts over when it is no longer the same file.

    Whether the records publish a usable reference is not asked here: a
    caller after the bound CRS of the pair needs none.

    Raises:
        CatalogDatabaseError: If the database cannot say whether a bound
            record binds the pair, as
            :func:`bound_persistable_reference_from_catalog` documents.
        FileNotFoundError: If there is no such database.
        ValueError: If either is not an identifier, or is the OSDU id of the
            other kind of record.
    """
    where = "the active proj.db" if database is None else str(database)
    for _ in range(_SNAPSHOT_ATTEMPTS):
        found = required_database_file(database)
        try:
            base = _object_code(crs, "crs", found)
            operation = _object_code(transformation, "operation", found)
            unpaired = unpaired_bound_records(SCHEME, found)
            unidentified = unidentified_bound_records(SCHEME, found)
            asked = (
                None
                if unpaired or unidentified or base is None or operation is None
                else {
                    "base_auth_name": base[0],
                    "base_code": base[1],
                    "transformation_auth_name": operation[0],
                    "transformation_code": operation[1],
                }
            )
            restated = (
                () if asked is None else restated_bound_records(SCHEME, found, **asked)
            )
            records = (
                ()
                if asked is None or restated
                else bound_records(SCHEME, found, **asked)
            )
            # Read with the records, so that both are of one database.
            definitions = {
                record.identifier: stored_bound_definition(
                    found, record.table_name, record.auth_name, record.code
                )
                for record in records
            }
        except sqlite3.Error as error:
            if database_file(database) == found:
                raise _unreadable(where, error) from error
        else:
            if database_file(database) == found:
                break
        # Replaced while it was read: what was read may be of either file.
        forget_bound_lookups()
    else:
        raise CatalogDatabaseError(
            f"{where} was replaced each of the {_SNAPSHOT_ATTEMPTS} times it was "
            "read, so what the catalogue it was built from publishes cannot be "
            "told. Ask again once it is no longer being written"
        )
    if unpaired:
        named = ", ".join(repr(identifier) for identifier in unpaired[:3])
        raise CatalogDatabaseError(
            f"{where} records {len(unpaired)} bound CRS record(s) without the CRS "
            f"and transformation they bind ({named}"
            f"{', ...' if len(unpaired) > 3 else ''}), so whether a bound record "
            f"binds {crs} and {transformation} cannot be told: it was built "
            "before those were recorded, perhaps since appended to, or a record "
            "does not state them. Import the catalogue again with "
            "geodetic-osdudb"
        )
    if unidentified:
        named = "; ".join(f"{code}: {reason}" for code, reason in unidentified[:3])
        raise CatalogDatabaseError(
            f"{where} holds {len(unidentified)} bound CRS(s) of the catalogue it "
            f"was built from with a bound record under no recorded OSDU id "
            f"({named}{'; ...' if len(unidentified) > 3 else ''}), so the CRS "
            "and transformation such a record binds are not recorded and whether "
            f"one binds {crs} and {transformation} cannot be told. Import the "
            "catalogue again with geodetic-osdudb, once each record has an id "
            "and a code of its own"
        )
    if restated:
        named = "; ".join(
            f"{identifier!r} ({code}): {why}" for code, identifier, why in restated[:3]
        )
        raise CatalogDatabaseError(
            f"{where} was built from a catalogue whose bound record(s) bind "
            f"{crs} and {transformation}, but the build that read them could not "
            f"record that, so each id keeps the pair recorded before ({named}). "
            "A generated reference is not substituted for the catalogue's. "
            "Import the catalogue again with geodetic-osdudb --overwrite-rows to "
            "write the bound CRS each record states"
        )
    # The active records speak for the pair; an inactive one is not preferred
    # to an active one for publishing a reference the active one does not.
    active = [record for record in records if not record.deprecated] or list(records)
    return _BoundRecords(
        base=base,
        operation=operation,
        active=tuple(active),
        definitions=definitions,
    )


def _unusable(record: BoundRecord, database: Path | None) -> str | None:
    """Why a bound record's reference cannot be returned for its pair, if so."""
    if record.reference is None:
        if not persistable_references_present(database):
            return (
                "the database records no persistable references: build it with "
                "osdu_persistable_references on"
            )
        reason = unrecorded_reference_reasons(database).get(record.identifier)
        return "no persistable reference for it" + (f": {reason}" if reason else "")
    if record.reference.kind != Kind.EARLY_BOUND_CRS.value:
        return (
            f"the reference it publishes is not early bound "
            f"({record.reference.kind}), and so states no transformation"
        )
    return None


def _unreadable(where: str, error: Exception) -> CatalogDatabaseError:
    """A database that could not be read, which is not one that records nothing."""
    return CatalogDatabaseError(
        f"{where} cannot be read, so what the catalogue it was built from "
        f"publishes cannot be told: {error}"
    )


@dataclass(frozen=True, slots=True)
class BoundPair:
    """The CRS and the transformation a bound CRS record binds.

    Attributes:
        crs: ``"AUTH:CODE"`` of the CRS bound, as the record states it.
        transformation: ``"AUTH:CODE"`` of the transformation it is bound to,
            as the record states it: a concatenated transformation by its own
            code, where the bound CRS carries the one step it collapsed into,
            which has none.
    """

    crs: str
    transformation: str


def bound_pair(crs: str, *, database: Path | None = None) -> BoundPair | None:
    """The CRS and the transformation a catalogue's bound CRS record binds.

    The other way round from :func:`bound_persistable_reference_from_catalog`:
    that finds the bound record by its pair, this gives the pair of a bound
    record. It is read from what a build recorded of the record, never from
    the spelling of its id nor from the ``BOUNDCRS`` proj.db stores, whose
    transformation has lost its code where a chain was collapsed.

    Args:
        crs: The bound CRS, as ``"AUTH:CODE"`` or the OSDU id of the record
            publishing it, with or without its data partition or a version
            separator, or its bare ``data.ID``. The authority is matched
            without case, and the code as proj.db stores one.
        database: The proj.db to read; the first on PROJ's data path by
            default. An OSDU id is resolved against it too.

    Returns:
        The pair, or None when no bound record publishes the CRS: it is not
        bound, is a bound CRS of another source than an OSDU catalogue, or
        the database records no such id or code.

    Raises:
        FileNotFoundError: If ``database`` is given and is not a file, or none
            is given and no proj.db is on PROJ's data path.
        CatalogDatabaseError: If the database cannot answer: it cannot be
            read, or is replaced every time it is read; it records the bound
            record without its pair, being built before pairs were recorded
            (import the catalogue again with ``geodetic-osdudb``); or the code
            names a bound CRS of the catalogue with a bound record under no
            recorded OSDU id, so that its pair is recorded nowhere.
        AmbiguousCatalogReferenceError: If ``"AUTH:CODE"`` names a bound CRS
            more than one active bound record publishes, binding different
            pairs. Name the record by its OSDU id instead.
        ValueError: If ``crs`` is neither an OSDU id nor ``"AUTH:CODE"``, or
            is the OSDU id of a transformation record.

    Example:
        >>> bound_pair("OSDU:23032015")  # doctest: +SKIP
        BoundPair(crs='EPSG:23032', transformation='EPSG:8047')
        >>> bound_pair("EPSG:23032") is None  # doctest: +SKIP
        True
    """
    where = "the active proj.db" if database is None else str(database)
    for _ in range(_SNAPSHOT_ATTEMPTS):
        found = required_database_file(database)
        try:
            bindings, unidentified = _bindings(crs, found)
        except sqlite3.Error as error:
            if database_file(database) == found:
                raise _unreadable(where, error) from error
        else:
            if database_file(database) == found:
                break
        # Replaced while it was read: what was read may be of either file.
        forget_bound_lookups()
    else:
        raise CatalogDatabaseError(
            f"{where} was replaced each of the {_SNAPSHOT_ATTEMPTS} times it was "
            f"read, so the pair {crs} binds cannot be told. Ask again once it is "
            "no longer being written"
        )
    if unidentified is not None:
        raise CatalogDatabaseError(
            f"{where} {unidentified}. Import the catalogue again with "
            "geodetic-osdudb, once each record has an id and a code of its own"
        )
    # As for a reference: the active records speak for the bound CRS.
    active = [binding for binding in bindings if not binding.deprecated] or list(
        bindings
    )
    if not active:
        return None
    for binding in active:
        if binding.pair is None:
            raise CatalogDatabaseError(
                f"{where} records {binding.identifier!r} as a bound CRS record "
                "without the CRS and transformation it binds: it was built before "
                "those were recorded, perhaps since appended to, or the record "
                "does not state them. Import the catalogue again with "
                "geodetic-osdudb"
            )
    pairs = {binding.pair for binding in active if binding.pair is not None}
    if len(pairs) > 1:
        records = ", ".join(repr(binding.identifier) for binding in active)
        raise AmbiguousCatalogReferenceError(
            f"{crs} is published by {len(active)} bound records binding "
            f"different pairs ({records}); name the record by its OSDU id"
        )
    base_auth_name, base_code, operation_auth_name, operation_code = pairs.pop()
    return BoundPair(
        crs=f"{base_auth_name}:{base_code}",
        transformation=f"{operation_auth_name}:{operation_code}",
    )


def _bindings(
    value: object, found: DatabaseFile
) -> tuple[tuple[BoundBinding, ...], str | None]:
    """The bound records a caller named a bound CRS by, in one database.

    Returns:
        The records: the one an OSDU id names, or every one naming a code.
        Then why the pair cannot be told, when it cannot, as a clause after
        the database: for a code, a bound record of it has its pair recorded
        nowhere, since an id another record of the code has does not say which
        of them the bound CRS under the code was written from; for an id the
        database does not record, a bound record of the catalogue is under no
        recorded id, and the id may be its.

    Raises:
        ValueError: If the value is not an identifier, or is the OSDU id of a
            transformation record.
        sqlite3.Error: If the database cannot be read.
    """
    if not isinstance(value, str):
        raise ValueError(
            "give the bound CRS as an OSDU record id or AUTH:CODE, not "
            f"{type(value).__name__}"
        )
    target = _target(value, "crs")
    if target is None:
        return (), None
    if target.osdu is None:
        auth_name, code = str(target.auth_name), stored_code(str(target.code))
        gap = next(
            (
                f"holds {value} as a bound CRS of the catalogue it was built from "
                f"with a bound record under no recorded OSDU id ({reason}), so "
                "the CRS and transformation it binds are not recorded"
                for held, reason in unidentified_bound_records(SCHEME, found)
                if _same_code(held, auth_name, code)
            ),
            None,
        )
        return bound_bindings(SCHEME, found, auth_name=auth_name, code=code), gap
    if not _entity_matches(target.osdu, target.tables):
        raise ValueError(
            f"{value!r} is the OSDU id of a {target.osdu.described}, not of a CRS"
        )
    for identifier in target.osdu.candidates():
        # The id as given first, as every lookup by id takes it.
        if recorded_object(SCHEME, (identifier,), found) is not None:
            binding = bound_binding(SCHEME, identifier, found)
            return (() if binding is None else (binding,)), None
    # Not recorded: no record publishes it, unless bound records are under no
    # recorded id, as in a database built before ids were recorded.
    unrecorded = unidentified_bound_records(SCHEME, found)
    if unrecorded:
        held, reason = unrecorded[0]
        return (), (
            f"records no OSDU id {target.osdu.identifier!r}, but holds "
            f"{len(unrecorded)} bound CRS(s) of the catalogue it was built from "
            f"whose bound record is under no recorded id ({held}: {reason}), so "
            "whether the id is one of theirs cannot be told"
        )
    return (), None


def _same_code(authority_code: str, auth_name: str, code: str) -> bool:
    """Whether ``"AUTH:CODE"`` is an authority, in any case, and a code."""
    held_auth_name, _, held_code = authority_code.partition(":")
    return held_auth_name.casefold() == auth_name.casefold() and held_code == code


def persistable_references_from_catalog(
    *,
    entity: Entity | None = None,
    kinds: Iterable[Kind | str] | None = None,
    authorities: Iterable[str] | None = None,
    include_deprecated: bool = True,
    database: Path | None = None,
) -> tuple[CatalogPersistableReference, ...]:
    """Every persistableReference recorded, optionally filtered.

    Args:
        entity: Only those for CRSs, or only those for operations.
        kinds: Only those stating these kinds, for example ``[Kind.EARLY_BOUND_CRS]``
            or ``["EBC"]``.
        authorities: Only those for objects of these authorities.
        include_deprecated: Include records the catalogue marks inactive.
        database: The proj.db to read; the first on PROJ's data path by
            default.

    Returns:
        The references, ordered by record id. Empty when the database records
        none.

    Raises:
        ValueError: If a kind or ``entity`` is not one there is.
    """
    rows = stored_reference_rows(
        SCHEME,
        table_names=_tables(entity),
        kinds=None
        if kinds is None
        else frozenset(Kind(str(kind).upper()).value for kind in kinds),
        authorities=None if authorities is None else frozenset(authorities),
        include_deprecated=include_deprecated,
        database=database,
    )
    return tuple(_reference(row) for row in rows)


def missing_reference_reason(
    value: str | ResolvedCrs | CRS,
    *,
    entity: Entity | None = None,
    database: Path | None = None,
) -> str:
    """Why no persistableReference is recorded for an object, in actionable words.

    Args:
        value: What :func:`persistable_reference_from_catalog` was asked for.
        entity: As given to :func:`persistable_reference_from_catalog`.
        database: As given to :func:`persistable_reference_from_catalog`.

    Returns:
        A sentence for a message.

    Raises:
        ValueError: As :func:`persistable_reference_from_catalog` does.
    """
    where = "the active proj.db" if database is None else str(database)
    target = _target(value, entity)
    if target is None:
        return (
            f"{_shown(value)} was not resolved from an identifier or an authority "
            "code, so it names no catalogue record"
        )
    if database_file(database) is None:
        return (
            "no proj.db is on PROJ's data path"
            if database is None
            else f"{where} does not exist"
        )
    if not persistable_references_present(database):
        return (
            f"{where} records no persistable references: build it from an OSDU "
            "catalogue with geodetic-osdudb, with osdu_persistable_references "
            "on"
            + (", and put it first on PROJ's data path" if database is None else "")
        )
    if target.osdu is not None:
        osdu = target.osdu
        if not _entity_matches(osdu, target.tables):
            return (
                f"{_shown(value)} is the OSDU id of a {osdu.described}, not of a "
                f"{_described_entity(entity)}"
            )
        recorded = recorded_identifiers(
            SCHEME, identifiers=osdu.candidates(), database=database
        )
        if not recorded:
            if database is None:
                return unresolved_reason(osdu)
            return (
                f"{where} records no OSDU id {osdu.identifier!r}, so the "
                "catalogue it was built from does not publish that record, or "
                "the build left it out"
            )
        identifiers = tuple(item for item in osdu.candidates() if item in recorded)[:1]
    else:
        identifiers = recorded_identifiers(
            SCHEME,
            table_names=target.tables,
            auth_name=target.auth_name,
            code=target.code,
            database=database,
        )
        if not identifiers:
            return (
                f"no record of the catalogue {where} was built from names "
                f"{target.described}; only an object a catalogue record names has "
                "a persistable reference"
            )
    if stored_reference_rows(SCHEME, identifiers=identifiers, database=database):
        return f"a persistable reference is recorded for {target.described}"
    # Only once no reference is recorded: the history keeps what every build
    # left out, including a reference a later build then recorded.
    gaps = unrecorded_reference_reasons(database)
    if reasons := [gaps[item] for item in identifiers if item in gaps]:
        return "; ".join(reasons)
    return "no persistable reference is recorded for " + ", ".join(
        repr(item) for item in identifiers
    )


def export_persistable_references_from_catalog(
    destination: Path | IO[str],
    *,
    format: ExportFormat = "json",
    pretty: bool = False,
    wkt: bool = False,
    values: Sequence[str] | None = None,
    entity: Entity | None = None,
    kinds: Iterable[Kind | str] | None = None,
    authorities: Iterable[str] | None = None,
    include_deprecated: bool = True,
    database: Path | None = None,
) -> int:
    """Write recorded persistableReferences to a file.

    Each entry carries the reference and what is recorded about it: the record
    id, the object, the kind, the stated authority code, the version, the
    digest and the source. The reference is the verbatim string unless
    ``pretty`` is given.

    With ``values`` the named objects are written, in that order, each entry
    under a ``query`` key as well. An object with no reference still gets an
    entry, with ``persistable_reference`` null and a ``reason``, so a missing
    reference shows up in the file rather than as a gap.

    Args:
        destination: A path, or a text stream to write to.
        format: ``"json"``, a document holding a list of entries;
            ``"jsonl"``, one compact entry per line; or ``"csv"``.
        pretty: JSON only: give each reference as its decoded object, so the
            document reads naturally.
        wkt: JSON only: also lay each embedded ESRI WKT out over indented
            lines. The file is then for reading and is not JSON.
        values: Export these objects, named as
            :func:`persistable_reference_from_catalog` takes them, rather than
            every reference recorded.
        entity: Only CRSs, or only operations.
        kinds: Only references stating these kinds. Not with ``values``.
        authorities: Only objects of these authorities. Not with ``values``.
        include_deprecated: Include inactive records. Not with ``values``.
        database: The proj.db to read; the first on PROJ's data path by
            default.

    Returns:
        How many references were written, not counting entries for objects
        that have none.

    Raises:
        ValueError: If ``pretty`` or ``wkt`` is given for JSONL or CSV, a
            filter is given with ``values``, or a value is neither an OSDU id
            nor ``"AUTH:CODE"``.
    """
    if format not in ("json", "jsonl", "csv"):
        raise ValueError(f"{format!r} is not an export format: json, jsonl or csv")
    if (pretty or wkt) and format != "json":
        raise ValueError("pretty output is only written as json")
    if values is not None and (
        kinds is not None or authorities is not None or not include_deprecated
    ):
        raise ValueError(
            "named values are exported as they are; kinds, authorities and "
            "include_deprecated only filter a full export"
        )
    pretty = pretty or wkt
    entries: list[dict[str, Any]] = []
    found = 0
    if values is None:
        for reference in persistable_references_from_catalog(
            entity=entity,
            kinds=kinds,
            authorities=authorities,
            include_deprecated=include_deprecated,
            database=database,
        ):
            entries.append(reference.as_dict(pretty=pretty))
            found += 1
    else:
        for value in values:
            try:
                named = persistable_reference_from_catalog(
                    value, entity=entity, database=database
                )
            except AmbiguousCatalogReferenceError as error:
                entries.append(_unfound(value, str(error)))
                continue
            if named is None:
                reason = missing_reference_reason(
                    value, entity=entity, database=database
                )
                entries.append(_unfound(value, reason))
                continue
            entries.append({"query": value, **named.as_dict(pretty=pretty)})
            found += 1

    if isinstance(destination, Path):
        with destination.open("w", encoding="utf-8", newline="") as stream:
            _write(stream, entries, format, pretty=pretty, wkt=wkt, named=values)
    else:
        _write(destination, entries, format, pretty=pretty, wkt=wkt, named=values)
    return found


@dataclass(frozen=True, slots=True)
class _Target:
    """What a lookup is for: a record id, or an object's authority and code."""

    described: str
    tables: frozenset[str] | None
    osdu: OsduId | None = None
    auth_name: str | None = None
    code: str | None = None


def _target(value: object, entity: Entity | None) -> _Target | None:
    """Read what a caller named, or None for a CRS that names no record."""
    tables = _tables(entity)
    if isinstance(value, ResolvedCrs | CRS):
        if entity == "operation":
            raise ValueError("a CRS cannot be looked up among operations")
        return _crs_target(value)
    if not isinstance(value, str):
        raise ValueError(
            f"cannot look a persistable reference up from {type(value).__name__}; "
            "give an OSDU record id, AUTH:CODE, or a CRS"
        )
    text = value.strip()
    if (osdu := parse_osdu_id(text)) is not None:
        return _Target(osdu.identifier, tables, osdu=osdu)
    if (match := _AUTHORITY_CODE.fullmatch(text)) is not None:
        return _Target(
            f"{match['auth']}:{match['code']}",
            tables,
            auth_name=match["auth"],
            code=match["code"],
        )
    if entity is not None:
        expected = CRS_ENTITY if entity == "crs" else TRANSFORMATION_ENTITY
        if (osdu := parse_osdu_id(text, entity=expected)) is not None:
            return _Target(osdu.identifier, tables, osdu=osdu)
    raise ValueError(
        f"{value!r} is neither an OSDU record id nor an AUTH:CODE authority code"
    )


def _crs_target(crs: ResolvedCrs | CRS) -> _Target | None:
    """The record id or code a CRS was resolved from.

    A bound CRS PROJ read from the database reports no authority code of its
    own, and the name of the CRS it wraps, so the definition it was resolved
    from comes first. A CRS defined by its WKT is identified only when PROJ is
    certain which object it is.
    """
    tables = CRS_OBJECT_TABLES
    if isinstance(crs, ResolvedCrs):
        definition = crs.definition.strip()
        if (osdu := parse_osdu_id(definition)) is not None:
            return _Target(osdu.identifier, tables, osdu=osdu)
        if (match := _AUTHORITY_CODE.fullmatch(definition)) is not None:
            return _Target(
                f"{match['auth']}:{match['code']}",
                tables,
                auth_name=match["auth"],
                code=match["code"],
            )
        crs = crs.crs
    authority = crs.to_authority(min_confidence=100)
    if authority is None:
        return None
    auth_name, code = authority
    return _Target(f"{auth_name}:{code}", tables, auth_name=auth_name, code=code)


def _object_code(
    value: object, entity: Entity, found: DatabaseFile
) -> tuple[str, str] | None:
    """The authority and code a caller named an object by, ids resolved.

    The code is spelled as proj.db stores one, ``"023031"`` as ``"23031"``:
    PROJ takes the two for one code, and so does a pair recorded for it.

    Args:
        value: What the caller gave.
        entity: Whether a CRS or a coordinate operation is named.
        found: The proj.db an OSDU id is resolved against.

    Returns:
        The object's ``(auth_name, code)``, or None for an OSDU id the
        database records no object for.

    Raises:
        ValueError: If the value is not an identifier, or is the OSDU id of
            the other kind of record.
        sqlite3.Error: If an OSDU id is given and the database cannot be read.
    """
    if not isinstance(value, str):
        raise ValueError(
            f"give the {_described_entity(entity)} as an OSDU record id or "
            f"AUTH:CODE, not {type(value).__name__}"
        )
    target = _target(value, entity)
    if target is None:
        return None
    if target.osdu is None:
        return str(target.auth_name), stored_code(str(target.code))
    if not _entity_matches(target.osdu, target.tables):
        raise ValueError(
            f"{value!r} is the OSDU id of a {target.osdu.described}, not of a "
            f"{_described_entity(entity)}"
        )
    named = recorded_object(SCHEME, target.osdu.candidates(), found)
    if named is None or (target.tables and named.table_name not in target.tables):
        return None
    return named.auth_name, stored_code(named.code)


def _tables(entity: Entity | None) -> frozenset[str] | None:
    """The object tables an entity is looked for in; all of them for None."""
    if entity is None:
        return None
    if entity not in _ENTITY_TABLES:
        raise ValueError(f"{entity!r} is not an entity: crs or operation")
    return _ENTITY_TABLES[entity]


def _entity_matches(osdu: OsduId, tables: frozenset[str] | None) -> bool:
    """Whether an OSDU id names the kind of record a lookup was limited to."""
    if tables is None:
        return True
    return _ENTITY_TABLES[_ENTITY_OF_ID[osdu.entity]] == tables


def _described_entity(entity: Entity | None) -> str:
    """An entity, in words."""
    return "coordinate operation" if entity == "operation" else "CRS"


def _single(
    rows: Sequence[StoredReferenceRow], described: str
) -> CatalogPersistableReference | None:
    """The one reference several rows agree on, preferring active records."""
    if not rows:
        return None
    active = [row for row in rows if not row.deprecated] or list(rows)
    if len({row.sha256 for row in active}) > 1:
        records = ", ".join(repr(row.identifier) for row in active)
        raise AmbiguousCatalogReferenceError(
            f"{described} has {len(active)} different persistable references, "
            f"published by {records}; name the record by its OSDU id"
        )
    return _reference(active[0])


def _reference(row: StoredReferenceRow) -> CatalogPersistableReference:
    """A stored row as the public type."""
    stated = (
        AuthorityCode(row.stated_auth_name, row.stated_code)
        if row.stated_auth_name and row.stated_code
        else None
    )
    return CatalogPersistableReference(
        identifier=row.identifier,
        table_name=row.table_name,
        auth_name=row.auth_name,
        code=row.code,
        deprecated=row.deprecated,
        kind=Kind(row.kind),
        name=row.name,
        stated_authority=stated,
        version=row.version,
        sha256=row.sha256,
        source=row.source,
        payload=row.payload,
    )


def _unfound(value: str, reason: str) -> dict[str, Any]:
    """The entry of an object with no reference to export."""
    return {"query": value, "persistable_reference": None, "reason": reason}


def _shown(value: object) -> str:
    """A looked-up value, in a message."""
    return repr(value) if isinstance(value, str) else f"the {type(value).__name__}"


def _write(
    stream: IO[str],
    entries: list[dict[str, Any]],
    format: ExportFormat,
    *,
    pretty: bool,
    wkt: bool,
    named: Sequence[str] | None,
) -> None:
    """Write export entries to a stream in one format."""
    if format == "json":
        stream.write(_display(entries, 2) if wkt else _json(entries, 2))
        stream.write("\n")
    elif format == "jsonl":
        for entry in entries:
            stream.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
            stream.write("\n")
    else:
        columns = (("query",) if named is not None else ()) + _FIELDS
        if named is not None:
            columns += ("reason",)
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for entry in entries:
            writer.writerow({column: entry.get(column) for column in columns})


def _json(data: Any, indent: int) -> str:
    """Indented JSON keeping non-ASCII text readable."""
    return json.dumps(data, indent=indent, ensure_ascii=False)


def _display(data: Any, indent: int) -> str:
    """Indented JSON with every ESRI WKT laid out beneath its key.

    Each WKT is swapped for a placeholder no JSON string can otherwise contain,
    the JSON is written, and each placeholder is then replaced by the WKT laid
    out over lines indented one level deeper than its key.
    """
    blocks: dict[str, str] = {}

    def swapped(value: Any) -> Any:
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, member in value.items():
                if str(key).casefold() == "wkt" and isinstance(member, str):
                    try:
                        laid_out = esriwkt.pretty(member, indent=indent)
                    except MalformedReferenceError:
                        result[key] = member
                        continue
                    token = f"\x00{len(blocks)}\x00"
                    blocks[json.dumps(token)] = laid_out
                    result[key] = token
                else:
                    result[key] = swapped(member)
            return result
        if isinstance(value, list):
            return [swapped(member) for member in value]
        return value

    text = json.dumps(swapped(data), indent=indent, ensure_ascii=False)
    if not blocks:
        return text
    lines: list[str] = []
    for line in text.split("\n"):
        token = next((token for token in blocks if token in line), None)
        if token is None:
            lines.append(line)
            continue
        before, after = line.split(token, 1)
        margin = " " * (len(line) - len(line.lstrip()) + indent)
        lines.append(before.rstrip())
        laid_out = blocks[token].split("\n")
        lines.extend(margin + part for part in laid_out[:-1])
        lines.append(margin + laid_out[-1] + after)
    return "\n".join(lines)
