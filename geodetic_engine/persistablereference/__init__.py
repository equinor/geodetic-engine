"""Reading and writing OSDU persistableReference definitions.

OSDU identifies the CRS, transformation or unit of a record with a
``persistableReference``: a JSON envelope wrapping ESRI WKT, frequently
URL-encoded, and found as the value of a field in another document -- extract
that string and pass it here as it is (a payload that has itself been
JSON-encoded a second time is not decoded for you). It is
self-contained, carrying the full definition rather than a code to look up, and
this package reads it that way -- the parameters are what is built from, and the
authority code beside them is provenance.

Public entry points:

* :func:`parse_persistable_reference` -- read a payload into the reference it
  states.
* :class:`CrsReference` -- a CRS, on its own or bound to a hub, with
  ``to_crs()``.
* :class:`OperationReference` -- a transformation, single or concatenated, with
  ``to_operation()``.
* :class:`UnitReference` -- a unit, with ``to_si()`` and ``from_si()``.
* :func:`looks_like_reference` -- whether a string is shaped like one, cheap
  enough to run on any CRS definition a caller passes in.
* :func:`persistable_reference_from_catalog`,
  :func:`persistable_references_from_catalog` and
  :func:`export_persistable_references_from_catalog` -- the exact references
  an OSDU catalogue publishes, as a proj.db built by
  :mod:`geodetic_engine.osdudb` recorded them, for one object, as a listing,
  or as a file.
* :func:`bound_persistable_reference_from_catalog` -- the catalogue's bound
  CRS record binding a CRS to a transformation, found by the pair.
* :func:`bound_persistable_reference` -- the early bound payload of a CRS and
  a transformation named by id: the catalogue's string when it publishes one,
  otherwise generated, for a pair that can be bound. It comes with the bound
  CRS and the transformation as PROJ states them.
* :func:`bound_pair` -- the CRS and the transformation a catalogue's bound
  CRS record binds, by code.
* :func:`pretty_persistable_reference` -- any reference laid out for reading,
  its embedded ESRI WKT optionally included.

These hand back pyproj objects.
:meth:`~geodetic_engine.geodesy.crs.CoordinateReferenceSystem.from_persistable_reference`
is the same thing wrapped in this package's own CRS type, and
:func:`~geodetic_engine.geodesy.transformation.transform` accepts a payload
directly wherever it accepts a CRS.

A definition this package cannot translate exactly is refused. ESRI states
several methods that differ from a supported one only by a convention or a
term, so translating a near miss would give coordinates that look right and are
metres out.

Payloads in the legacy format OSDU data still carries, ``Type`` ``LBCRS`` and
its kin, are read wherever a payload is, as the current-format payload stating
the same thing. :func:`to_persistable_reference` writes the current format.

Example:
    >>> from geodetic_engine.persistablereference import parse_persistable_reference
    >>> reference = parse_persistable_reference(payload)  # doctest: +SKIP
    >>> reference.authority_code  # doctest: +SKIP
    AuthorityCode(authority='OSDU', code='23032023')
    >>> reference.to_crs().is_bound  # doctest: +SKIP
    True
"""

from geodetic_engine.persistablereference.bound import (
    BoundPersistableReference,
    bound_persistable_reference,
)
from geodetic_engine.persistablereference.emit import (
    esri_geogtran,
    geogtran,
    to_persistable_reference,
)
from geodetic_engine.persistablereference.envelope import (
    AuthorityCode,
    Kind,
    looks_like_reference,
)
from geodetic_engine.persistablereference.errors import (
    AmbiguousCatalogReferenceError,
    BindingError,
    CatalogDatabaseError,
    MalformedReferenceError,
    PersistableReferenceError,
    UnresolvableGridError,
    UnsupportedMethodError,
    UnsupportedReferenceError,
)
from geodetic_engine.persistablereference.reference import (
    AnyReference,
    CrsReference,
    OperationReference,
    Reference,
    UnitReference,
    operation_from_geogtran,
    parse_persistable_reference,
)
from geodetic_engine.persistablereference.stored import (
    BoundPair,
    CatalogPersistableReference,
    Entity,
    ExportFormat,
    bound_pair,
    bound_persistable_reference_from_catalog,
    export_persistable_references_from_catalog,
    missing_reference_reason,
    persistable_reference_from_catalog,
    persistable_references_from_catalog,
    pretty_persistable_reference,
)

__all__ = [
    "AmbiguousCatalogReferenceError",
    "AnyReference",
    "AuthorityCode",
    "BindingError",
    "BoundPair",
    "BoundPersistableReference",
    "CatalogDatabaseError",
    "CatalogPersistableReference",
    "CrsReference",
    "Entity",
    "ExportFormat",
    "Kind",
    "MalformedReferenceError",
    "OperationReference",
    "PersistableReferenceError",
    "Reference",
    "UnitReference",
    "UnresolvableGridError",
    "UnsupportedMethodError",
    "UnsupportedReferenceError",
    "bound_pair",
    "bound_persistable_reference",
    "bound_persistable_reference_from_catalog",
    "esri_geogtran",
    "export_persistable_references_from_catalog",
    "geogtran",
    "looks_like_reference",
    "missing_reference_reason",
    "operation_from_geogtran",
    "parse_persistable_reference",
    "persistable_reference_from_catalog",
    "persistable_references_from_catalog",
    "pretty_persistable_reference",
    "to_persistable_reference",
]
