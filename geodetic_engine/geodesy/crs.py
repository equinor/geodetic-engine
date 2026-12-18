"""Coordinate reference systems, and the axis and unit contract they declare.

Two different orderings are in play throughout this package, and conflating
them is the single easiest way to ship wrong coordinates:

* The **declared axis order** is what the EPSG dataset says the CRS's axes are,
  in the order EPSG defines them. ``EPSG:4326`` declares ``(Lat, Lon)``. This
  module reports that order faithfully and never reinterprets it.
* The **coordinate value order** is the order this package accepts and returns
  numbers in, which is always ``xy`` (longitude then latitude, easting then
  northing). See :mod:`geodetic_engine.geodesy.transformation`.

So for ``EPSG:4326``, :attr:`CoordinateReferenceSystem.axis_abbreviations` is
``("Lat", "Lon")`` while the coordinate values are ordered ``(lon, lat)``. That
is deliberate: the metadata describes the CRS, not this package's calling
convention.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from pyproj import CRS
from pyproj.enums import WktVersion
from pyproj.exceptions import CRSError

from geodetic_engine._referencing.axes import value_axis_order
from geodetic_engine._referencing.database import (
    CRS_OBJECT_TABLES,
    DatabaseIdentity,
    bound_code_by_name,
    bound_definition,
    bound_definition_by_name,
    database_identity,
    described_objects,
    objects_named,
    registered_authority,
    skip_reason,
    stored_code,
)
from geodetic_engine._referencing.osdu_id import (
    CRS_ENTITY,
    TRANSFORMATION_ENTITY,
    OsduId,
    parse_osdu_id,
    resolve_osdu_id,
    unresolved_reason,
)
from geodetic_engine._referencing.projjson import stated_authority_code
from geodetic_engine.geodesy._wkt import WktVersionName, crs_wkt
from geodetic_engine.geodesy.errors import (
    CRSNotFoundError,
    NotACRSError,
    UnembeddableOperationError,
    UnresolvableCRSError,
)
from geodetic_engine.geodesy.operation import Operation
from geodetic_engine.persistablereference import (
    CatalogPersistableReference,
    CrsReference,
    PersistableReferenceError,
    looks_like_reference,
    parse_persistable_reference,
    persistable_reference_from_catalog,
)

# The pair is found and checked where its persistable reference is, so that
# the two never disagree; only the reference is not written.
from geodetic_engine.persistablereference.bound import _bound_crs as _pair_crs

logger = logging.getLogger(__name__)

# A dynamic reference frame is one whose coordinates move with time, and PROJ
# records that by giving the datum a reference epoch. An ensemble or a static
# datum has no such key.
_DYNAMIC_MARKER = "frame_reference_epoch"

# Strict authority and code tokens for from_authority(), checked before PROJ
# sees them because pyproj.CRS.from_authority concatenates them into a string
# for proj_create, which would otherwise parse trailing text as a PROJ string.
_AUTHORITY = re.compile(r"[A-Za-z][\w.-]*\Z", re.ASCII)
_CODE = re.compile(r"[\w.\-\[\]/]+\Z", re.ASCII)

# An authority code written as such, AUTH:CODE, and nothing else: what PROJ
# looks up in its database rather than reads as a definition. A code may hold
# brackets and slashes, as PROJ's own operation codes do
# (PROJ:ETRS89_TO_ETRS89-DEU[ETRS89/DREF91/2016]), so that one given as a CRS
# is still told apart as not a CRS.
_AUTHORITY_CODE = re.compile(
    r"(?P<auth>[A-Za-z][\w.-]*):(?P<code>[\w.\-\[\]/]+)", re.ASCII
)

# The same code as an OGC URN, urn:ogc:def:crs:AUTH:[VERSION]:CODE.
_CRS_URN = re.compile(
    r"urn:ogc:def:crs:(?P<auth>[A-Za-z][\w.-]*):[\w.]*:(?P<code>[\w.\-\[\]/]+)",
    re.ASCII | re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class AxisSpec:
    """One axis of a CRS, exactly as the EPSG dataset declares it.

    Attributes:
        name: Full axis name, for example ``"Geodetic latitude"``.
        abbrev: Axis abbreviation, for example ``"Lat"``.
        direction: Positive direction, for example ``"north"``.
        unit_name: Name of the axis unit, for example ``"degree"``.
        unit_code: Authority code of the unit, for example ``"9122"``.
        unit_conversion_factor: Multiplier from this unit to the SI unit of the
            same quantity (radians for angles, metres for lengths).
    """

    name: str
    abbrev: str
    direction: str
    unit_name: str
    unit_code: str
    unit_conversion_factor: float


class CoordinateReferenceSystem:
    """A resolved CRS together with the axis roles and units it declares.

    Wraps :class:`pyproj.CRS` so that a caller never has to read PROJ's source
    to find out how many axes a CRS has, what they mean, or what units they are
    in. Construction is cached, since resolving a CRS is expensive relative to
    transforming a point.

    Example:
        >>> crs = CoordinateReferenceSystem.from_user_input("EPSG:4326")
        >>> crs.axis_abbreviations
        ('Lat', 'Lon')
        >>> crs.axis_units
        ('degree', 'degree')
        >>> crs.dimension
        2

        The declared order above is EPSG's. Coordinate *values* for this CRS
        are still ordered ``(lon, lat)`` everywhere in this package.
    """

    __slots__ = ("_axes", "_crs", "_definition", "_stated", "_stated_known")

    def __init__(self, crs: CRS, definition: str) -> None:
        """Wrap an already-resolved :class:`pyproj.CRS`.

        Prefer :meth:`from_user_input`, which caches. This constructor exists
        for the case where a :class:`pyproj.CRS` is already in hand.

        Args:
            crs: The resolved CRS.
            definition: The input it was resolved from, kept for error messages
                and for :func:`repr`.
        """
        self._crs = crs
        self._definition = definition
        # Read from the definition when first asked for, unless the CRS was
        # looked up by a code, which is then recorded.
        self._stated: str | None = None
        self._stated_known = False
        self._axes = tuple(
            AxisSpec(
                name=axis.name,
                abbrev=axis.abbrev,
                direction=axis.direction,
                unit_name=axis.unit_name,
                unit_code=axis.unit_code,
                unit_conversion_factor=axis.unit_conversion_factor,
            )
            for axis in crs.axis_info
        )

    @classmethod
    def from_user_input(cls, value: Any) -> CoordinateReferenceSystem:
        """Resolve a CRS from an EPSG code, WKT, PROJ string or CRS object.

        Args:
            value: An authority code such as ``"EPSG:4326"`` or ``4326``, a WKT
                string, a PROJ string, a PROJJSON string, an OSDU
                ``persistableReference`` payload, an OSDU record id such as
                ``"opendes:reference-data--CoordinateReferenceSystem:Projected:EPSG::23031"``
                (see :meth:`from_osdu_id`), or an existing
                :class:`pyproj.CRS` or :class:`CoordinateReferenceSystem`.

        Returns:
            The resolved CRS.

        Raises:
            UnresolvableCRSError: If PROJ cannot construct a CRS from the input.
                For an authority code or an OSDU record id it is a
                :class:`~geodetic_engine.geodesy.CRSNotFoundError` when the
                identifier names nothing in the active proj.db, and a
                :class:`~geodetic_engine.geodesy.NotACRSError` when it names
                another kind of object, such as a transformation.

        Example:
            >>> CoordinateReferenceSystem.from_user_input(4326).authority_code
            'EPSG:4326'
        """
        if isinstance(value, cls):
            return value
        if isinstance(value, CRS):
            crs, restored = _rebound(value)
            return cls(crs, value.srs)._looked_up_by(restored)
        return _cached(_normalize(value), database_identity())

    @classmethod
    def from_persistable_reference(cls, payload: str) -> CoordinateReferenceSystem:
        """Resolve a CRS from an OSDU ``persistableReference`` payload.

        The payload carries its own definition, so the CRS is built from the
        ESRI WKT it states rather than from the authority code beside it. A
        payload that binds a transformation resolves to a bound CRS, which
        settles the datum shift that would otherwise be a choice. See
        :mod:`geodetic_engine.persistablereference`.

        :meth:`from_user_input` accepts these too, so a payload can be passed
        anywhere a CRS can. This is for when a caller wants the input read as a
        reference and nothing else.

        Args:
            payload: The payload, plain or URL-encoded JSON, in the current
                format or the legacy one.

        Returns:
            The resolved CRS.

        Raises:
            UnresolvableCRSError: If the payload is not a readable
                persistableReference, states something other than a CRS, or
                states a definition this package will not translate.
        """
        return _cached_reference(_normalize(payload), database_identity())

    @classmethod
    def from_osdu_id(cls, value: str) -> CoordinateReferenceSystem:
        """Resolve a CRS from the id of the OSDU record that publishes it.

        The data partition and any version separator are dropped, and what
        remains is looked up exactly in the identifiers the active proj.db
        records. Those are written by :mod:`geodetic_engine.osdudb` from an
        OSDU catalogue, so the database has to have been built with
        ``geodetic-osdudb``. A bound CRS's id resolves to the bound CRS,
        transformation and all.

        The id is never decoded from its spelling and never matched
        approximately, so an id that differs from a recorded one by a single
        character is refused rather than resolved to a near miss. See
        :mod:`geodetic_engine.geodesy.osdu_id`.

        :meth:`from_user_input` recognises full ids too. This also accepts a
        bare ``data.ID`` such as ``"Projected:EPSG::23031"``, since it can
        only mean a CRS here.

        Args:
            value: The record id, with or without its partition, or the
                record's ``data.ID``.

        Returns:
            The resolved CRS.

        Raises:
            UnresolvableCRSError: If ``value`` is not an OSDU CRS record id, or
                the active proj.db records no such id: a
                :class:`~geodetic_engine.geodesy.CRSNotFoundError` for an id
                it does not record, and a
                :class:`~geodetic_engine.geodesy.NotACRSError` for the id of
                a transformation record.

        Example:
            >>> CoordinateReferenceSystem.from_osdu_id(
            ...     "opendes:reference-data--CoordinateReferenceSystem:"
            ...     "BoundProjected:EPSG::23031_EPSG::1133"
            ... ).crs.is_bound  # doctest: +SKIP
            True
        """
        osdu = (
            parse_osdu_id(value, entity=CRS_ENTITY) if isinstance(value, str) else None
        )
        if osdu is None:
            raise UnresolvableCRSError(f"{value!r} is not an OSDU record id")
        definition = value.strip() if parse_osdu_id(value) else osdu.identifier
        return _cached(definition, database_identity())

    @classmethod
    def from_authority(
        cls, auth_name: str, code: str | int
    ) -> CoordinateReferenceSystem:
        """Resolve a CRS strictly by authority name and code.

        Unlike :meth:`from_user_input`, this never accepts WKT, PROJ strings,
        OSDU ids or persistableReferences: both tokens are validated before
        PROJ sees them so trailing text cannot turn an authority lookup into a
        PROJ string.

        Args:
            auth_name: Authority name, for example ``"EPSG"`` or ``"OGC"``.
            code: Code within that authority, for example ``4326`` or
                ``"CRS84"``.

        Returns:
            The resolved CRS.

        Raises:
            UnresolvableCRSError: If either token is malformed or PROJ cannot
                resolve the authority and code as a CRS: a
                :class:`~geodetic_engine.geodesy.CRSNotFoundError` for a code
                that names nothing, and a
                :class:`~geodetic_engine.geodesy.NotACRSError` for one that
                names another kind of object.

        Example:
            >>> CoordinateReferenceSystem.from_authority("EPSG", 4326).authority_code
            'EPSG:4326'
        """
        if not isinstance(auth_name, str):
            raise UnresolvableCRSError(
                f"cannot resolve a CRS from authority {type(auth_name).__name__}; "
                "give an authority name string"
            )
        authority = auth_name.strip()
        if not _AUTHORITY.match(authority):
            raise UnresolvableCRSError(f"{auth_name!r} is not a CRS authority")
        if isinstance(code, bool):
            raise UnresolvableCRSError(f"{code!r} is not a CRS code")
        if isinstance(code, int):
            try:
                code_text = str(code)
            except ValueError:
                raise UnresolvableCRSError(
                    "cannot resolve a CRS from an integer too long to be a CRS code"
                ) from None
        elif isinstance(code, str):
            code_text = code.strip()
        else:
            raise UnresolvableCRSError(
                f"cannot resolve a CRS from code {type(code).__name__}; "
                "give a string or integer code"
            )
        if not _CODE.match(code_text):
            raise UnresolvableCRSError(f"{code!r} is not a CRS code")
        return _cached_authority(authority, code_text, database_identity())

    @property
    def crs(self) -> CRS:
        """The underlying :class:`pyproj.CRS`."""
        return self._crs

    @property
    def definition(self) -> str:
        """The input this CRS was resolved from."""
        return self._definition

    @property
    def name(self) -> str:
        """Human readable CRS name, for example ``"WGS 84"``."""
        return self._crs.name

    @property
    def axes(self) -> tuple[AxisSpec, ...]:
        """The CRS's axes in EPSG-declared order, not in coordinate value order."""
        return self._axes

    @property
    def axis_abbreviations(self) -> tuple[str, ...]:
        """Axis abbreviations in EPSG-declared order, for example ``("Lat", "Lon")``."""
        return tuple(axis.abbrev for axis in self._axes)

    @property
    def axis_units(self) -> tuple[str, ...]:
        """Axis unit names in EPSG-declared order, ``("degree", "degree")`` for 4326."""
        return tuple(axis.unit_name for axis in self._axes)

    @property
    def dimension(self) -> int:
        """Number of axes the CRS declares."""
        return len(self._axes)

    @property
    def is_geographic(self) -> bool:
        """Whether this CRS expresses position as latitude and longitude.

        True through a bound CRS wrapping a geographic one, and through a
        compound CRS whose horizontal part is geographic.
        """
        return bool(self._crs.is_geographic)

    @property
    def authority_code(self) -> str | None:
        """``"AUTH:CODE"`` PROJ identifies the CRS as, else None.

        An identification, not a statement: PROJ compares the definition with
        the registered ones and gives the code of the closest, at 70 %
        confidence. That is the code of the CRS for one looked up by a code
        PROJ still reports, and a label for a CRS that states none. It is not
        a code to store and read the CRS back by:

        * The CRS identified can differ from this one. ESRI WKT of NGO 1948
          (Oslo) / NGO zone VIII is identified as ``EPSG:27398``, which has
          northing first where the ESRI definition has easting first.
        * A bound CRS has no code here, although it was looked up by one.

        :attr:`stated_authority_code` is the code that was asked for or
        stated, and is never identified.
        """
        authority = self._crs.to_authority()
        return None if authority is None else f"{authority[0]}:{authority[1]}"

    @property
    def stated_authority_code(self) -> str | None:
        """``"AUTH:CODE"`` the CRS was looked up by, or that its definition states.

        The code to store beside a definition, so that reading the code back
        gives this CRS again. In order:

        1. The code of the proj.db object the CRS was looked up as, spelled as
           the database spells it: ``"OSDU:23031023"`` for
           ``"osdu:023031023"``, and for the OSDU id of the record that
           publishes that CRS. A bound CRS has its own code here, not that of
           the CRS it wraps.
        2. Else the code its definition states: the ``authCode`` of an OSDU
           persistableReference, or the ``ID`` of the CRS PROJ built, which is
           the one WKT or PROJJSON states at its top level, or the registered
           CRS PROJ took the definition for by its name, as it does a name, a
           URN and ESRI WKT it recognises.
        3. Else None.

        Unlike :attr:`authority_code`, the definition is never compared with
        the registered ones to find a code for it. A persistableReference
        states its ``authCode`` as provenance, so the code can name a
        registered CRS that differs from the definition beside it.

        Example:
            >>> crs = CoordinateReferenceSystem.from_user_input("epsg:04326")
            >>> crs.stated_authority_code
            'EPSG:4326'
            >>> CoordinateReferenceSystem.from_user_input(
            ...     "+proj=utm +zone=31 +ellps=intl"
            ... ).stated_authority_code is None
            True
        """
        if not self._stated_known:
            self._stated = stated_authority_code(self._crs.to_json_dict())
            self._stated_known = True
        return self._stated

    def to_wkt(
        self,
        version: WktVersionName | WktVersion = "WKT2_2019",
        *,
        pretty: bool = False,
    ) -> str:
        """Export the CRS as WKT.

        Every version of PROJ's is PROJ's rendering of the CRS's definition,
        as :meth:`pyproj.crs.CRS.to_wkt` writes it; ``WKT1_ESRI`` among them,
        with names PROJ maps to Esri's. Two versions are Esri's own text:

        * ``WKT1_ESRI_PE``: the ESRI WKT 1 Esri's Projection Engine states for
          the code the CRS was resolved from, verbatim, as ArcGIS writes it.
        * ``WKT2_ESRI_PE``: Esri's WKT 2 of it, with Esri's method and
          parameter names, which PROJ does not read as the registered method
          of a projected CRS.

        Both are read from the database PROJ reads, which records them when
        it was built with Esri's projection engine data, as the database the
        package ships was. Esri's definition of a code is not always EPSG's.

        Args:
            version: The version: a name, case aside, or a
                :class:`pyproj.enums.WktVersion`.
            pretty: Lay the WKT out over indented lines.

        Returns:
            The WKT.

        Raises:
            UnsupportedEsriObjectError: If an ESRI version is asked of a CRS
                bound to a transformation, which ESRI WKT cannot state, and
                of which PROJ would write the base CRS alone; or Esri's text
                of a CRS that was resolved from no code, or of a kind Esri
                defines none for, such as an engineering CRS.
            NoEsriDefinitionError: If Esri's data defines no such CRS, as for
                OSDU's own, or states no WKT 2 of it.
            EsriDataUnavailableError: If Esri's text is asked of a database
                that records no Esri data.
            UnsupportedCRSError: If PROJ cannot write the CRS in that version,
                as it writes no geocentric CRS as ESRI WKT.
            ValueError: If ``version`` is not a WKT version.

        Example:
            >>> crs = CoordinateReferenceSystem.from_user_input("EPSG:23031")
            >>> crs.to_wkt()[:30]
            'PROJCRS["ED50 / UTM zone 31N",'
            >>> crs.to_wkt("WKT1_ESRI_PE")[:31]  # doctest: +SKIP
            'PROJCS["ED_1950_UTM_Zone_31N",'
        """
        return crs_wkt(self, version, pretty=pretty)

    def _looked_up_by(self, code: str | None) -> CoordinateReferenceSystem:
        """Record the code this CRS was looked up by, or states beside its definition.

        None leaves the code to be read from the definition.
        """
        if code is not None:
            self._stated = code
            self._stated_known = True
        return self

    def persistable_reference_from_catalog(
        self, *, database: Path | None = None
    ) -> CatalogPersistableReference | None:
        """The persistableReference an OSDU catalogue publishes for this CRS.

        Read from a proj.db built by :mod:`geodetic_engine.osdudb`, which
        records it verbatim against the id of the record that publishes it,
        for EPSG CRSs the base proj.db defines as much as for those the build
        adds. The CRS is looked up by the OSDU id or authority code it was
        resolved from, so a bound CRS named by its id gets the bound CRS's
        reference rather than that of the CRS it wraps. A CRS defined by WKT or
        PROJJSON is looked up by its authority code only when PROJ is certain
        of it.

        This is the catalogue's own string, to write into an OSDU record that
        names this CRS. To generate one from the definition instead, use
        :func:`~geodetic_engine.persistablereference.to_persistable_reference`.

        Args:
            database: The proj.db to read; the first on PROJ's data path by
                default.

        Returns:
            The reference, or None when none is recorded: see
            :func:`~geodetic_engine.persistablereference.missing_reference_reason`.

        Raises:
            AmbiguousCatalogReferenceError: If records publishing different
                references name this CRS's authority code.

        Example:
            >>> crs = CoordinateReferenceSystem.from_osdu_id(
            ...     "BoundProjected:EPSG::23031_EPSG::1612"
            ... )  # doctest: +SKIP
            >>> crs.persistable_reference_from_catalog().kind  # doctest: +SKIP
            <Kind.EARLY_BOUND_CRS: 'EBC'>
        """
        return persistable_reference_from_catalog(self, database=database)

    @property
    def is_dynamic(self) -> bool:
        """Whether any datum in this CRS is a dynamic reference frame.

        Coordinates in a dynamic frame require a coordinate epoch to be
        meaningful, so this drives the epoch requirement in
        :mod:`geodetic_engine.geodesy.transformation`.
        """
        return _has_dynamic_frame(self._crs.to_json_dict())

    @property
    def value_axis_order(self) -> tuple[int, ...]:
        """Indices of the declared axes, in coordinate value order.

        Element ``i`` is the position, among :attr:`axes`, of the axis whose
        value comes ``i``-th in the ``xy`` ordering this package uses. This is
        the bridge between what the EPSG dataset declares and the order values
        are actually in, and it is the thing a caller needs in order to label a
        coordinate correctly.

        Axes are identified by direction, falling back to the abbreviation for
        polar CRSs whose axes share a direction: ``EPSG:32661`` declares both
        of its axes pointing south, and only the ``N`` and ``E`` abbreviations
        distinguish them.

        Returns:
            A permutation of ``range(self.dimension)``.

        Example:
            >>> crs = CoordinateReferenceSystem.from_user_input("EPSG:4326")
            >>> crs.axis_abbreviations
            ('Lat', 'Lon')
            >>> crs.value_axis_order
            (1, 0)

            So the first coordinate value is the axis at declared index 1,
            longitude.
        """
        return value_axis_order(self._axes)

    @property
    def value_axis_abbreviations(self) -> tuple[str, ...]:
        """Axis abbreviations in coordinate value order, ``("Lon", "Lat")`` for 4326."""
        return tuple(self._axes[index].abbrev for index in self.value_axis_order)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CoordinateReferenceSystem):
            return NotImplemented
        return bool(self._crs == other._crs)

    def __repr__(self) -> str:
        return f"CoordinateReferenceSystem({self.authority_code or self.name!r})"


def bound_crs(crs: str, transformation: str) -> CoordinateReferenceSystem:
    """The CRS bound to a transformation, both named by identifier.

    A bound CRS settles the datum shift that would otherwise be a choice. This
    gives the bound CRS itself, to export as WKT or PROJJSON or to transform
    with:

    * When the OSDU catalogue the active proj.db was built from publishes a
      bound record for the pair, the result is the bound CRS of that record,
      as :meth:`CoordinateReferenceSystem.from_osdu_id` gives it for the
      record's id.
    * Otherwise the pair is checked and bound from PROJ's definitions: the
      transformation has to start from the CRS's geodetic CRS, and a
      concatenated transformation is collapsed into the one step a bound CRS
      carries, or refused.

    The pair is found and checked as
    :func:`~geodetic_engine.persistablereference.bound_persistable_reference`
    finds and checks it, so the two agree on its bound CRS. That one also
    writes the pair as an OSDU persistableReference, and refuses a pair ESRI
    WKT cannot state, such as NTF bound by EPSG:9327, whose method ESRI has no
    equivalent for. This does not: WKT 2 states it.

    Args:
        crs: The CRS to bind, as ``"AUTH:CODE"`` or the OSDU id of the record
            publishing it, with or without its data partition or a version
            separator. A bound CRS is refused: it already carries a
            transformation. A geographic or projected CRS is bound.
        transformation: The transformation, named the same ways.

    Returns:
        The bound CRS. Its :attr:`~CoordinateReferenceSystem.definition` is
        the id of the catalogue's bound record when there is one, and its
        :attr:`~CoordinateReferenceSystem.stated_authority_code` that
        record's code. One bound from PROJ's definitions has its WKT for a
        definition and states no code of its own; its WKT keeps the codes of
        the CRS and the transformation it binds.

    Raises:
        BindingError: If the pair cannot be bound: the CRS is already bound or
            is neither geographic nor projected, the operation is not a
            transformation, does not start from the CRS's geodetic CRS, or is
            a chain that does not collapse into one step.
        CatalogDatabaseError: If the active proj.db cannot say whether the
            catalogue publishes a bound record for the pair, or stores no
            readable bound CRS for the one that does.
        AmbiguousCatalogReferenceError: If active bound records binding the
            pair publish different bound CRSs.
        FileNotFoundError: If no proj.db is on PROJ's data path.
        CRSNotFoundError: If ``crs`` names nothing in the active proj.db.
        NotACRSError: If ``crs`` names another kind of object.
        UnresolvableCRSError: If ``crs`` names a CRS PROJ cannot construct.
        OperationNotFoundError: If ``transformation`` names nothing in the
            active proj.db.
        NotAnOperationError: If ``transformation`` names another kind of
            object.
        ValueError: If either is not an identifier, or ``transformation`` is
            the OSDU id of a CRS record, as :meth:`Operation.from_user_input
            <geodetic_engine.geodesy.Operation.from_user_input>` refuses it.

    Example:
        >>> bound = bound_crs("EPSG:23029", "EPSG:1612")
        >>> bound.crs.is_bound, bound.stated_authority_code
        (True, None)
        >>> 'ID["EPSG",1612]' in bound.to_wkt()
        True
    """
    try:
        bound = _pair_crs(crs, transformation)
    except ValueError:
        _unbindable(crs, transformation)
        raise
    if bound.identifier is None:
        # Its WKT 2 reads back as the same bound CRS, codes and all.
        return CoordinateReferenceSystem(bound.crs, str(bound.crs.to_wkt()))
    return CoordinateReferenceSystem(bound.crs, bound.identifier)._looked_up_by(
        bound.authority_code
    )


def _unbindable(crs: object, transformation: object) -> None:
    """Raise what an identifier of a pair that names nothing to bind names.

    The pair is looked up where its persistable reference is, which says only
    ``ValueError``; looked up again as a CRS and as an operation, each tells a
    code naming nothing apart from one naming the other kind of object, as
    :meth:`CoordinateReferenceSystem.from_user_input` and
    :meth:`Operation.from_user_input` do. Returns when both are fine, or
    either is not an identifier, for the error already raised.
    """
    if isinstance(crs, str):
        text = crs.strip()
        if parse_osdu_id(text) is not None or _AUTHORITY_CODE.fullmatch(text):
            CoordinateReferenceSystem.from_user_input(crs)
        elif parse_osdu_id(text, entity=CRS_ENTITY) is not None:
            CoordinateReferenceSystem.from_osdu_id(crs)
    if isinstance(transformation, str):
        text = transformation.strip()
        if parse_osdu_id(text) is not None or _AUTHORITY_CODE.fullmatch(text):
            Operation.from_user_input(transformation)
        elif parse_osdu_id(text, entity=TRANSFORMATION_ENTITY) is not None:
            Operation.from_osdu_id(transformation)


def _normalize(value: Any) -> str:
    """Render user input as the cache key string PROJ will be given."""
    if isinstance(value, int):
        try:
            return f"EPSG:{value}"
        except ValueError:
            # More digits than sys.get_int_max_str_digits(): no code is that long.
            raise UnresolvableCRSError(
                "cannot resolve a CRS from an integer too long to be an EPSG code"
            ) from None
    if isinstance(value, str):
        return value.strip()
    raise UnresolvableCRSError(
        f"cannot resolve a CRS from {type(value).__name__}; "
        "give an authority code, WKT, a PROJ string or a pyproj.CRS"
    )


@lru_cache(maxsize=256)
def _cached(definition: str, identity: DatabaseIdentity) -> CoordinateReferenceSystem:
    """Resolve and cache a CRS by its textual definition."""
    if (osdu := parse_osdu_id(definition)) is not None:
        # Resolved here, never by PROJ: PROJ would match an unknown id against
        # names approximately, and a near miss is a different object. Checked
        # before payloads, which a {{NAMESPACE}} placeholder would resemble.
        crs, code = _osdu_crs(osdu, definition)
        return CoordinateReferenceSystem(crs, definition)._looked_up_by(code)
    if looks_like_reference(definition):
        return _cached_reference(definition, identity)
    try:
        crs = CRS.from_user_input(definition)
    except CRSError as error:
        raise _unresolved(definition, error) from error
    # A code given as such is the one to restore: going by the name instead
    # could bind it to another CRS that happens to share it.
    named = _AUTHORITY_CODE.fullmatch(definition) or _CRS_URN.fullmatch(definition)
    known = None if named is None else (named["auth"], named["code"])
    crs, restored = _rebound(crs, known=known)
    return CoordinateReferenceSystem(crs, definition)._looked_up_by(restored)


@lru_cache(maxsize=256)
def _cached_reference(
    definition: str, identity: DatabaseIdentity
) -> CoordinateReferenceSystem:
    """Resolve only persistableReferences, shared by both public constructors."""
    crs, stated = _reference(definition)
    return CoordinateReferenceSystem(crs, definition)._looked_up_by(stated)


@lru_cache(maxsize=256)
def _cached_authority(
    auth_name: str, code: str, identity: DatabaseIdentity
) -> CoordinateReferenceSystem:
    """Resolve and cache a CRS strictly by validated authority name and code."""
    definition = f"{auth_name}:{code}"
    try:
        crs = CRS.from_authority(auth_name, code)
    except CRSError as error:
        raise _unresolved(definition, error) from error
    # The code as the database spells it, which PROJ's object states. A bound
    # CRS is restored from its own row, and so has that row's code.
    crs, restored = _rebound(crs, known=(auth_name, code))
    stated = (
        restored
        or stated_authority_code(crs.to_json_dict())
        or f"{registered_authority(auth_name, identity)}:{stored_code(code)}"
    )
    return CoordinateReferenceSystem(crs, definition)._looked_up_by(stated)


def _unresolved(definition: str, error: CRSError) -> UnresolvableCRSError:
    """The error for an input PROJ built no CRS from.

    PROJ says the same of a code that names a transformation as of one that
    names nothing, so the database is asked what an authority code names.
    Anything else PROJ cannot read is not told further.
    """
    # A CRS the build deliberately left out is not an unknown name, and PROJ
    # cannot tell the difference.
    detail = skip_reason(definition) or str(error)
    message = f"could not resolve {definition!r} as a CRS: {detail}"
    named = _AUTHORITY_CODE.fullmatch(definition) or _CRS_URN.fullmatch(definition)
    objects = None if named is None else objects_named(named["auth"], named["code"])
    if objects is None or any(table in CRS_OBJECT_TABLES for table, _ in objects):
        # Not an identifier, a database that cannot say, or a CRS that is
        # there and PROJ could not build.
        return UnresolvableCRSError(message)
    if not objects:
        return CRSNotFoundError(message)
    return NotACRSError(f"{definition!r} names {described_objects(objects)}, not a CRS")


def _osdu_crs(osdu: OsduId, definition: str) -> tuple[CRS, str]:
    """Resolve an OSDU record id through the identifiers proj.db records.

    Returns:
        The CRS, and the ``"AUTH:CODE"`` the id is recorded against.

    Raises:
        NotACRSError: If the id names a transformation rather than a CRS.
        CRSNotFoundError: If it names nothing in the active database.
        UnresolvableCRSError: If it names a CRS PROJ cannot construct.
    """
    if not osdu.is_crs:
        raise NotACRSError(
            f"{definition!r} is the OSDU id of a {osdu.described}, not of a CRS"
        )
    found = resolve_osdu_id(osdu)
    if found is None:
        raise CRSNotFoundError(
            f"could not resolve {definition!r} as a CRS: {unresolved_reason(osdu)}"
        )
    if not found.is_crs:
        raise NotACRSError(
            f"{definition!r} is recorded against {found.table_name} "
            f"{found.authority_code}, which is not a CRS"
        )
    try:
        crs = CRS.from_authority(found.auth_name, found.code)
    except CRSError as error:
        raise UnresolvableCRSError(
            f"{definition!r} names {found.authority_code}, which PROJ could not "
            f"construct: {error}"
        ) from error
    crs, _ = _rebound(crs, known=(found.auth_name, found.code))
    return crs, found.authority_code


def _reference(definition: str) -> tuple[CRS, str | None]:
    """Read an OSDU persistableReference payload as a CRS.

    Returns:
        The CRS, and the ``authCode`` the payload states, None when it states
        none.

    Raises:
        UnresolvableCRSError: If the payload cannot be read, or states
            something other than a CRS. Every way this fails is a statement
            about the input rather than about PROJ, so all of them are reported
            as one failure to resolve.
    """
    try:
        reference = parse_persistable_reference(definition)
        if not isinstance(reference, CrsReference):
            stated = reference.kind.name.lower().replace("_", " ")
            raise UnresolvableCRSError(
                f"the persistableReference given states a {stated}, not a CRS"
            )
        code = reference.authority_code
        return reference.to_crs(), None if code is None else str(code)
    except (PersistableReferenceError, UnembeddableOperationError) as error:
        raise UnresolvableCRSError(
            f"could not resolve a persistableReference as a CRS: {error}"
        ) from error


def _rebound(
    crs: CRS, *, known: tuple[str, str] | None = None
) -> tuple[CRS, str | None]:
    """Restore the bound CRS the database defines, which PROJ unwraps.

    PROJ discards the ``BOUNDCRS`` wrapper when it builds a CRS from a code,
    keeping the binding for operation selection but not on the object. Reading
    the stored definition back gives an object that can say which operation it
    carries. See :mod:`geodetic_engine.geodesy.database`.

    A caller that looked the CRS up by code already knows it and passes it as
    ``known``, so only that code is checked. Otherwise the identified code is
    tried first, then the name: a bound CRS over another authority's base comes
    back identifying itself as that base, so its own code cannot be recovered
    from it, and the name is the only thing that survives the unwrapping.

    Returns:
        The CRS, restored where the database defines it bound, and then the
        ``"AUTH:CODE"`` of the definition it was restored from, as the
        database spells it: the CRS is that object. None for a CRS that was
        not restored, and for one restored by a name two codes share.
    """
    if crs.is_bound:
        return crs, None
    # An exact identification only: a fuzzy match could rebind a CRS onto a
    # different authority's bound definition.
    authority = known or crs.to_authority(min_confidence=100)
    definition = bound_definition(*authority) if authority else None
    described = f"{authority[0]}:{authority[1]}" if authority else crs.name
    code = (
        (
            registered_authority(authority[0], database_identity()),
            stored_code(str(authority[1])),
        )
        if definition is not None and authority
        else None
    )
    if definition is None and known is None and crs.name:
        definition = bound_definition_by_name(crs.name)
        code = bound_code_by_name(crs.name) if definition is not None else None
    if definition is None:
        return crs, None
    try:
        rebound = CRS.from_wkt(definition)
    except CRSError as error:
        logger.warning(
            "%s is stored as a bound CRS that could not be read back: %s",
            described,
            error,
        )
        return crs, None
    if not rebound.is_bound:
        return crs, None
    return rebound, None if code is None else f"{code[0]}:{code[1]}"


def _has_dynamic_frame(definition: object) -> bool:
    """Search a PROJJSON tree for a datum carrying a frame reference epoch."""
    if isinstance(definition, dict):
        if _DYNAMIC_MARKER in definition:
            return True
        return any(_has_dynamic_frame(value) for value in definition.values())
    if isinstance(definition, list):
        return any(_has_dynamic_frame(item) for item in definition)
    return False
