"""The persistableReference of a CRS bound to a transformation, both named by id.

An OSDU record that pins its datum shift names a CRS together with the
transformation that ties it to WGS 84: an early bound CRS, ``EBC``.
:func:`bound_persistable_reference` gives its persistable reference:

* the string of the catalogue's own record, verbatim, when the OSDU catalogue
  a proj.db was built from publishes a bound record for the pair;
* otherwise one generated from PROJ's definitions, but only for a pair that can
  be bound: the transformation has to start from the CRS's geodetic CRS, and a
  chain has to collapse into the one step a bound CRS carries.

A generated one states no ``authCode`` and no ``ver``, as
:func:`~geodetic_engine.persistablereference.to_persistable_reference` writes
it, and is read back before it is returned, so one that does not read back is
never handed out.

Example:
    >>> from geodetic_engine.persistablereference import bound_persistable_reference
    >>> reference = bound_persistable_reference("EPSG:23031", "EPSG:1612")  # doctest: +SKIP
    >>> reference.record.identifier  # doctest: +SKIP
    'reference-data--CoordinateReferenceSystem:BoundProjected:EPSG::23031_EPSG::1612'
    >>> bound_persistable_reference("EPSG:23029", "EPSG:1612").record is None  # doctest: +SKIP
    True
"""  # noqa: E501

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from pyproj import CRS
from pyproj.crs import BoundCRS, CoordinateOperation
from pyproj.exceptions import CRSError

from geodetic_engine._referencing.abridged import scale_in_parts_per_million
from geodetic_engine._referencing.database import (
    DatabaseFile,
    DatabaseIdentity,
    bound_definition,
    database_file,
    database_identity,
    registered_authority,
    stored_code,
)
from geodetic_engine._referencing.errors import UnembeddableOperationError
from geodetic_engine._referencing.helmert import collapse_concatenated
from geodetic_engine.persistablereference._binding import (
    binding_mismatch,
    operation_label,
)
from geodetic_engine.persistablereference.emit import to_persistable_reference
from geodetic_engine.persistablereference.errors import (
    BindingError,
    CatalogDatabaseError,
    UnsupportedReferenceError,
)
from geodetic_engine.persistablereference.reference import (
    CrsReference,
    parse_persistable_reference,
)
from geodetic_engine.persistablereference.stored import (
    _SNAPSHOT_ATTEMPTS,
    CatalogPersistableReference,
    _bound_lookup,
    pretty_persistable_reference,
)

__all__ = ["BoundPersistableReference", "bound_persistable_reference"]

_TRANSFORMATION_TYPES = frozenset({"Transformation", "ConcatenatedOperation"})


@dataclass(frozen=True, slots=True, repr=False)
class BoundPersistableReference:
    """The persistableReference of a CRS bound to a transformation.

    Attributes:
        persistable_reference: The ``EBC`` string to write into OSDU data: the
            catalogue's verbatim, or one generated from PROJ's definitions.
        record: The OSDU catalogue record the persistable reference was read
            from, or None when it was generated.
    """

    persistable_reference: str
    record: CatalogPersistableReference | None

    @property
    def is_generated(self) -> bool:
        """Whether it was generated rather than read from a catalogue record."""
        return self.record is None

    def pretty(self, *, indent: int = 2, wkt: bool = False) -> str:
        """The persistable reference laid out for reading, published or generated.

        Args:
            indent: Spaces per level of nesting.
            wkt: Also lay each embedded ESRI WKT out over indented lines. The
                result is then for reading only and is not JSON.

        Returns:
            See
            :func:`~geodetic_engine.persistablereference.pretty_persistable_reference`.
        """
        return pretty_persistable_reference(
            self.persistable_reference, indent=indent, wkt=wkt
        )

    def parse(self) -> CrsReference:
        """Read the persistable reference, to build the bound CRS it states.

        Returns:
            The reference, as
            :func:`~geodetic_engine.persistablereference.parse_persistable_reference`
            reads it.

        Raises:
            UnsupportedReferenceError: If it states something other than a CRS.
        """
        reference = parse_persistable_reference(self.persistable_reference)
        if not isinstance(reference, CrsReference):
            raise UnsupportedReferenceError(
                f"the persistable reference states a "
                f"{reference.kind.name.lower()}, not a CRS"
            )
        return reference

    def __repr__(self) -> str:
        # The string itself is a couple of kilobytes; where it came from is
        # what tells two of these apart.
        record = None if self.record is None else self.record.identifier
        return (
            f"{type(self).__name__}(record={record!r}, generated={self.is_generated})"
        )


def bound_persistable_reference(
    crs: str, transformation: str, *, database: Path | None = None
) -> BoundPersistableReference:
    """The persistableReference of a CRS bound to a transformation.

    The catalogue's bound record for the pair comes first, found by
    :func:`~geodetic_engine.persistablereference.bound_persistable_reference_from_catalog`,
    and its string is returned verbatim. Otherwise the pair is checked and an
    ``EBC`` generated from PROJ's definitions of the two:

    * The transformation has to start from the CRS's geodetic CRS, ignoring
      axis order.
    * One stated from the hub to the CRS, such as EPSG:9690 (WGS 84 to
      GDA2020), is refused: it would have to be applied in reverse.
    * A concatenated transformation is collapsed into one equivalent step, as
      a catalogue build does, and refused when it does not collapse.
    * A method ESRI WKT cannot state exactly is refused, as
      :func:`~geodetic_engine.persistablereference.to_persistable_reference`
      refuses it.

    Args:
        crs: The CRS to bind, as ``"AUTH:CODE"`` or the OSDU id of the record
            publishing it, with or without its data partition or a version
            separator. The authority is taken in any case and the code as
            proj.db stores one, so ``"epsg:023031"`` is ``"EPSG:23031"``. A
            bound CRS is refused: it already carries a transformation.
        transformation: The transformation, named the same ways.
        database: The proj.db to look the bound record and OSDU ids up in; the
            first on PROJ's data path by default. Definitions are always read
            from the database PROJ reads.

    Returns:
        The persistable reference, with the catalogue record it was read
        from when it was.

    Raises:
        BindingError: If the pair cannot be bound: the CRS is already bound or
            is neither geographic nor projected, the operation is not a
            transformation, does not start from the CRS's geodetic CRS, or is a
            chain that does not collapse into one step.
        UnsupportedMethodError: If ESRI WKT cannot state the transformation's
            method or a parameter.
        UnsupportedReferenceError: If ESRI WKT cannot state the CRS or the
            transformation otherwise.
        MalformedReferenceError: If the generated reference, read back before
            it is returned, does not read as PROJ reads it.
        UnresolvableGridError: If the transformation is grid-based and the
            grid the generated reference names resolves, read back, to no PROJ
            grid or to more than one.
        CatalogDatabaseError: If the database cannot say whether the
            catalogue publishes a bound record for the pair, or has no early
            bound reference for the one it does, rather than generate where
            the catalogue may publish one; also if it, or the database PROJ
            reads definitions from, is replaced every time. See
            :func:`~geodetic_engine.persistablereference.bound_persistable_reference_from_catalog`.
        AmbiguousCatalogReferenceError: If more than one active bound record
            binds the pair, with different references.
        FileNotFoundError: If ``database`` is given and is not a file, or none
            is given and no proj.db is on PROJ's data path.
        ValueError: If either is not an identifier, names no object, or names
            the other kind of object.

    Example:
        >>> reference = bound_persistable_reference("EPSG:23029", "EPSG:1612")  # doctest: +SKIP
        >>> reference.is_generated, reference.parse().to_crs().is_bound  # doctest: +SKIP
        (True, True)
    """  # noqa: E501
    # The pair is looked up in one database and generated from the one PROJ
    # reads, by default the same file. Either replaced in between, the answer
    # would be the lookup of one and the definitions of another, so it is
    # worked out again.
    for _ in range(_SNAPSHOT_ATTEMPTS):
        read = _read(database)
        # Answered from one database, or refused, by the lookup itself.
        found = _bound_lookup(crs, transformation, database)
        if found.reference is not None:
            answer = BoundPersistableReference(found.reference.payload, found.reference)
        else:
            try:
                generated = _generated(
                    crs,
                    transformation,
                    _named(crs, found.base, database),
                    _named(transformation, found.operation, database),
                    read[0],
                )
            except Exception:
                # What the lookup resolved may name nothing in the database
                # that has replaced it since: that is no refusal of the pair.
                if _read(database) == read:
                    raise
                _forget_generated()
                continue
            answer = BoundPersistableReference(generated, None)
        if _read(database) == read:
            return answer
        # What was kept while it was read may be of either database.
        _forget_generated()
    where = "the active proj.db" if database is None else f"{database} or PROJ's"
    raise CatalogDatabaseError(
        f"{where} was replaced each of the {_SNAPSHOT_ATTEMPTS} times the pair was "
        "looked up and bound, so the two cannot be told to agree. Ask again once "
        "it is no longer being written"
    )


def _read(database: Path | None) -> tuple[DatabaseIdentity, DatabaseFile | None]:
    """The databases a call reads: PROJ's, and the one given if one is.

    By default the pair is looked up in the first of PROJ's, which its
    identity already covers, write-ahead log included, as it does for the
    definitions a reference is generated from.
    """
    return database_identity(), None if database is None else database_file(database)


class _Kept:
    """Generated references kept per pair and database, the most recent first."""

    def __init__(self, size: int) -> None:
        self._size = size
        self._kept: OrderedDict[tuple[object, ...], str] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[object, ...]) -> str | None:
        with self._lock:
            found = self._kept.get(key)
            if found is not None:
                self._kept.move_to_end(key)
            return found

    def put(self, key: tuple[object, ...], value: str) -> None:
        with self._lock:
            self._kept[key] = value
            self._kept.move_to_end(key)
            while len(self._kept) > self._size:
                self._kept.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._kept.clear()


_KEPT = _Kept(256)


def _forget_generated() -> None:
    """Drop what generating keeps, for a call that found PROJ's database changed.

    What was worked out while it changed may be of either database, kept under
    the identity read before.
    """
    _KEPT.clear()
    registered_authority.cache_clear()


def _generated(
    crs: str,
    transformation: str,
    base_code: tuple[str, str],
    operation_code: tuple[str, str],
    identity: DatabaseIdentity,
) -> str:
    """The generated persistable reference of a pair, worked out once.

    Kept per pair and per database PROJ reads definitions from (``identity``):
    collapsing a chain verifies it against PROJ's own rendering of the chain,
    hundreds of transformations each time. A pair is kept as PROJ spells it,
    so ``"epsg:023031"`` and ``"EPSG:23031"`` are one. A refusal is raised
    again on every call, naming the pair as the caller did, since an exception
    is not kept.
    """
    key = (
        registered_authority(base_code[0], identity),
        stored_code(base_code[1]),
        registered_authority(operation_code[0], identity),
        stored_code(operation_code[1]),
        identity,
    )
    if (kept := _KEPT.get(key)) is not None:
        return kept
    generated = _generate(crs, transformation, base_code, operation_code, identity)
    _KEPT.put(key, generated)
    return generated


def _generate(
    crs: str,
    transformation: str,
    base_code: tuple[str, str],
    operation_code: tuple[str, str],
    identity: DatabaseIdentity,
) -> str:
    """Generate, check and read back the persistable reference of a pair."""
    base = _crs(crs, base_code, identity)
    operation = _operation(transformation, operation_code, identity)
    if (mismatch := binding_mismatch(base, operation)) is not None:
        raise BindingError(f"cannot bind {transformation} to {crs}: {mismatch}")
    single = _single_step(operation, crs)
    target = single.to_json_dict().get("target_crs")
    if not isinstance(target, dict):
        raise BindingError(
            f"cannot bind {operation_label(operation)} to {base.name}: PROJ states "
            "no target CRS for it"
        )
    try:
        hub = CRS.from_json_dict(target)
        bound = CRS(BoundCRS(base, hub, single).to_json_dict())
    except CRSError as error:
        raise BindingError(
            f"PROJ will not bind {operation_label(operation)} to {base.name}: {error}"
        ) from error
    generated = to_persistable_reference(bound)
    try:
        read = BoundPersistableReference(generated, None).parse().to_crs()
    except UnembeddableOperationError as error:
        raise BindingError(
            f"the persistable reference binding {operation_label(operation)} to "
            f"{base.name} does not read back: {error}"
        ) from error
    if not read.is_bound:
        raise BindingError(
            f"the persistable reference binding {operation_label(operation)} to "
            f"{base.name} reads back as a CRS that is not bound"
        )
    return generated


def _crs(value: str, code: tuple[str, str], identity: DatabaseIdentity) -> CRS:
    """The CRS a caller named, refused when it cannot be bound."""
    auth_name, number = registered_authority(code[0], identity), code[1]
    if (stored := bound_definition(auth_name, number)) is not None:
        operation = CRS.from_wkt(stored).coordinate_operation
        raise BindingError(
            f"{value} is a bound CRS already, binding "
            f"{operation_label(operation) if operation else 'a transformation'}; "
            "name the CRS it binds instead"
        )
    try:
        crs = CRS.from_authority(auth_name, number)
    except CRSError as error:
        raise ValueError(f"{value} names no CRS PROJ knows: {error}") from error
    if crs.is_bound:
        raise BindingError(
            f"{value} is a bound CRS already; name the CRS it binds instead"
        )
    if not (crs.is_geographic or crs.is_projected) or crs.is_compound:
        raise BindingError(
            f"{value} is a {crs.type_name}; an early bound CRS binds a "
            "geographic or projected CRS"
        )
    return crs


def _operation(
    value: str, code: tuple[str, str], identity: DatabaseIdentity
) -> CoordinateOperation:
    """The transformation a caller named, refused when it is not one.

    PROJ looks an operation up under the authority exactly as given, where a
    catalogue lookup matches it without case, so it is given the spelling the
    database registers: ``"ignf"`` finds what ``"IGNF"`` does.
    """
    try:
        operation = CoordinateOperation.from_authority(
            registered_authority(code[0], identity), code[1]
        )
    except CRSError as error:
        raise ValueError(
            f"{value} names no coordinate operation PROJ knows: {error}"
        ) from error
    stated = operation.to_json_dict().get("type")
    if stated not in _TRANSFORMATION_TYPES:
        raise BindingError(
            f"{value} is a {stated}, not a transformation, so there is no datum "
            "shift to bind"
        )
    return operation


def _named(
    value: str, code: tuple[str, str] | None, database: Path | None
) -> tuple[str, str]:
    """The authority and code an identifier named, or a ValueError for none."""
    if code is None:
        where = "the active proj.db" if database is None else str(database)
        raise ValueError(
            f"{value!r} is neither AUTH:CODE nor an OSDU id {where} records"
        )
    return code


def _single_step(operation: CoordinateOperation, crs: str) -> CoordinateOperation:
    """The one step a bound CRS carries, a chain collapsed into it."""
    try:
        if operation.to_json_dict().get("type") == "ConcatenatedOperation":
            return collapse_concatenated(operation)
        return scale_in_parts_per_million(operation)
    except UnembeddableOperationError as error:
        raise BindingError(
            f"cannot bind {operation_label(operation)} to {crs}: {error}"
        ) from error
