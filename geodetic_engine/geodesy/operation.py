"""Identifying which EPSG coordinate operation is actually being applied.

The point of this module is to make the question "which operation did PROJ
really use?" answerable, rather than assumed. Asking PROJ for a transformation
and asking it for a *particular* transformation are different things, and the
gap between them is where wrong coordinates come from: PROJ will happily build
a working transformer using an operation other than the one that was asked for.

So an operation reference is parsed into a structured request, the operation
tree PROJ built is walked for the identifiers it actually contains, and the two
are compared. Nothing here trusts a name match or a substring.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import numpy as np
from numpy.typing import ArrayLike, NDArray
from pyproj.crs import CoordinateOperation
from pyproj.enums import TransformDirection, WktVersion
from pyproj.exceptions import CRSError, ProjError

from geodetic_engine._referencing.database import (
    OPERATION_OBJECT_TABLES,
    DatabaseIdentity,
    IdentifiedObject,
    database_identity,
    described_objects,
    objects_named,
    recorded_identifiers,
    registered_authority,
    stored_code,
)
from geodetic_engine._referencing.osdu_id import (
    SCHEME,
    TRANSFORMATION_ENTITY,
    OsduId,
    parse_osdu_id,
    resolve_osdu_id,
    unresolved_reason,
)
from geodetic_engine._referencing.projjson import (
    has_inverted_step as has_inverted_step,
)
from geodetic_engine._referencing.projjson import (
    operation_nodes,
    stated_authority_code,
)
from geodetic_engine.geodesy import _datum, _pipeline_opt
from geodetic_engine.geodesy._wkt import WktVersionName, operation_wkt
from geodetic_engine.geodesy.errors import (
    NotAnOperationError,
    OperationNotAvailableError,
    OperationNotFoundError,
)
from geodetic_engine.persistablereference import (
    CatalogPersistableReference,
    PersistableReferenceError,
    looks_like_reference,
    operation_from_geogtran,
    parse_persistable_reference,
    persistable_reference_from_catalog,
)
from geodetic_engine.persistablereference import (
    OperationReference as PayloadOperation,
)

_URN_PREFIX = "urn:ogc:def:coordinateoperation:"

# Parameter names that mean the operation reads the coordinate epoch. EPSG
# names them consistently across the time-dependent Helmert variants.
_TIME_DEPENDENT_PARAMETERS = ("rate of change", "parameter reference epoch")

# What PROJ writes into a pipeline step that reads each coordinate's own time.
# A '+proj=deformation +dt=' step shifts by a fixed interval instead and needs
# no epoch, which is why the marker is the epoch rather than the operation.
_EPOCH_READING_STEP = "t_epoch="

# PROJ wraps the authority of an operation it had to derive rather than look
# up directly. Normalising axis order re-issues an operation as
# DERIVED_FROM(DERIVED_FROM(EPSG)):3858, and building the inverse of a named
# operation re-issues it as INVERSE(EPSG):1612 -- both nestable, both still the
# same EPSG operation, and both must still satisfy a request for it.
_WRAPPED_AUTHORITY = re.compile(r"^(?:DERIVED_FROM|INVERSE)\((.*)\)$", re.IGNORECASE)


def base_authority(authority: str) -> str:
    """Strip PROJ's derived- and inverse-authority wrappers down to the issuer.

    Args:
        authority: An authority name, possibly wrapped, for example
            ``"DERIVED_FROM(DERIVED_FROM(EPSG))"`` or ``"INVERSE(EPSG)"``.

    Returns:
        The underlying authority name, for example ``"EPSG"``.

    Example:
        >>> base_authority("DERIVED_FROM(DERIVED_FROM(EPSG))")
        'EPSG'
        >>> base_authority("INVERSE(EPSG)")
        'EPSG'
    """
    name = authority.strip()
    while (match := _WRAPPED_AUTHORITY.match(name)) is not None:
        name = match.group(1).strip()
    return name


_INVERSE_NAME_PREFIX = re.compile(r"^Inverse of\s+", re.IGNORECASE)

# PROJ joins the names of operations it fuses into one unidentified step with
# this exact separator, each keeping its own "Inverse of" prefix independently.
_FUSED_NAME_SEPARATOR = " + "

_VISUALIZATION_SUFFIX = " (with axis order normalized for visualization)"
"""What PROJ appends when it normalises an operation's axis order.

An annotation on how the operation is presented, not a different operation, so
it is stripped wherever names are compared or reported.
"""

# How PROJ names an operation it makes up for want of a published one:
# "Ballpark geographic offset from X to Y" or "Ballpark geocentric translation
# from X to Y" between two horizontal datums, and "Transformation from X to Y
# (ballpark vertical transformation)" between two heights, where more may
# follow the last word inside the brackets.
_BALLPARK_PREFIX = "ballpark"
_BALLPARK_VERTICAL = "(ballpark vertical transformation"

_ESRI_TRANSFORMATION_KEYWORDS = ("GEOGTRAN", "VERTTRAN")
"""ESRI's transformation keywords, neither of which is standard WKT.

The vertical one is recognised only so that it can be refused as the shape this
package does not model, rather than fall through to being read as a name.
"""


def _base_operation_name(name: str) -> str:
    """Strip PROJ's naming down to the underlying operation's own name.

    Mirrors :func:`base_authority`: building the inverse of a named operation
    renames it, and so does normalising its axis order, but neither changes
    which operation it is.

    Example:
        >>> _base_operation_name("Inverse of ED50 to WGS 84 (1)")
        'ED50 to WGS 84 (1)'
        >>> _base_operation_name(
        ...     "ED50 to WGS 84 (1) (with axis order normalized for visualization)"
        ... )
        'ED50 to WGS 84 (1)'
    """
    stripped = name.strip().removesuffix(_VISUALIZATION_SUFFIX).strip()
    while (match := _INVERSE_NAME_PREFIX.match(stripped)) is not None:
        stripped = stripped[match.end() :].strip()
    return stripped


def _operation_name_matches(node_name: str, expected_name: str) -> bool:
    """Whether a node's name is, or fuses in, the operation named by expected_name.

    A vertical shift folded into a compound target alongside a horizontal
    datum change (each touching only part of it) is fused by PROJ into one
    step whose name joins both operations' own names with " + ", each still
    carrying its own "Inverse of" prefix. So a name is checked whole first,
    and against each fused part in turn if that fails.

    ``expected_name`` is normalised the same way ``node_name`` is: a request
    built directly from a candidate's own name (for example from
    :func:`~geodetic_engine.geodesy.transformation.available_operations`) can
    itself start with "Inverse of" when that candidate was found in the
    reverse direction, and that prefix must not make a fused part with the
    same base name, but not the same direction, fail to match.

    Example:
        >>> _operation_name_matches(
        ...     "Inverse of A (1) + B (2)", "B (2)"
        ... )
        True
    """
    expected = _base_operation_name(expected_name)
    if _base_operation_name(node_name).casefold() == expected.casefold():
        return True
    parts = node_name.split(_FUSED_NAME_SEPARATOR)
    return len(parts) > 1 and any(
        _base_operation_name(part).casefold() == expected.casefold() for part in parts
    )


@lru_cache(maxsize=256)
def _registered_operation_name(
    auth_name: str, code: str, identity: DatabaseIdentity
) -> str | None:
    """The name an authority registers a coordinate operation's code under.

    Args:
        auth_name: Authority, for example ``"EPSG"``.
        code: Code within that authority.

    Returns:
        The registered name, or None if the authority does not know this code.
    """
    try:
        return CoordinateOperation.from_authority(auth_name, code).name
    except CRSError:
        return None


class OperationRoute(StrEnum):
    """How the transformer that will be used was arrived at."""

    TRANSFORMER_GROUP = "transformer_group"
    """Selected from the candidates PROJ offers for the CRS pair."""

    CHAINED = "chained"
    """Built from the requested operation, wrapped in same-datum conversions."""

    BOUND = "bound"
    """Taken from the transformation a bound CRS carries in its own definition."""

    PROJ_DEFAULT = "proj_default"
    """No operation was requested; PROJ chose, and the choice is recorded."""

    ANY_OPERATION = "any_operation"
    """Legacy serialized route; new transformations never use this route."""


@dataclass(frozen=True, slots=True)
class GridUsage:
    """A grid file a transformation depends on.

    The file PROJ reads, which need not go by the name an authority published
    for the grid: for EPSG's ``conus.las`` and ``conus.los`` PROJ reads
    ``us_noaa_conus.tif``.

    Attributes:
        name: Short file name, for example ``"us_noaa_g2012bu0.tif"``.
        full_name: Absolute path if the grid is installed, otherwise empty.
        package_name: Name of the package that distributes the grid, if known.
        url: Where the grid can be obtained, if known.
        available: Whether PROJ can find the grid on this machine.
        open_license: Whether the grid is openly licensed.
        direct_download: Whether the grid can be downloaded without registration.
    """

    name: str
    full_name: str
    package_name: str
    url: str
    available: bool
    open_license: bool
    direct_download: bool


@dataclass(frozen=True, slots=True)
class AppliedOperation:
    """Which coordinate operation was applied, against which was requested.

    Attributes:
        requested: The operation reference the caller asked for, or None.
        auth_name: Authority of the operation applied, for example ``"EPSG"``.
        code: Code of the operation applied, for example ``"15670"``.
        name: Name of the operation applied.
        method_name: Name of the operation method, when it is a single step.
        accuracy: Stated accuracy in metres, or None when PROJ reports none.
        route: How the transformer was arrived at.
        ballpark: Whether the applied operation is a ballpark approximation.
        requires_epoch: Whether the applied operation reads the coordinate epoch.
        steps: Names of the individual steps, for a concatenated operation.
        execution_direction: Direction the raw operation definition is executed
            in, separate from any inversions already embedded by PROJ.
        bound_operations: References of the operations the CRSs themselves
            declared, when the route is
            :attr:`OperationRoute.BOUND`. One entry for a single bound CRS,
            two when both CRSs were bound -- in which case the chain has no
            single code and :attr:`authority_code` is None, but neither
            operation was chosen by PROJ. Empty on every other route. Not
            :attr:`requested`: the caller named neither.
        axis_order_corrected: Whether the pipeline PROJ built from
            :attr:`projjson` transposes coordinates at an engineering CRS or
            an evaluation point, so that this package ran a corrected
            pipeline instead. When True, :meth:`to_wkt` returns None and
            :attr:`projjson` must not be replayed through PROJ; replay
            :attr:`~geodetic_engine.geodesy.result.TransformationResult.pipeline`.
    """

    requested: str | None
    auth_name: str | None
    code: str | None
    name: str
    method_name: str | None
    accuracy: float | None
    route: OperationRoute
    ballpark: bool = False
    """Whether the applied operation is a ballpark approximation.

    Always False on successful transformations; retained for explicit provenance.
    """
    requires_epoch: bool = False
    """Whether the applied operation reads the coordinate epoch.

    Also True when a source or target dynamic CRS requires epoch provenance.
    """
    steps: tuple[str, ...] = ()
    projjson: str = field(default="", repr=False, compare=False)
    """PROJJSON of the operation applied.

    Raw, so it is present even when :meth:`to_wkt` returns None because a step
    is applied inverted or :attr:`axis_order_corrected` is True. Feeding it
    back to PROJ in those cases silently applies that step forwards, or
    reproduces the transposition this package corrected; prefer
    :attr:`~geodetic_engine.geodesy.result.TransformationResult.pipeline`,
    which is what actually ran.
    """

    execution_direction: TransformDirection = TransformDirection.FORWARD
    """Execution direction relative to ``projjson``, not the registry entry.

    A chained fallback may execute its forward core in reverse. Its raw
    definition and step names remain as constructed, so consumers must retain
    this direction with them. A PROJ-built inverse already describes its own
    direction and is executed FORWARD.
    """

    bound_operations: tuple[str, ...] = ()
    """Operations declared by bound CRSs, source end first; see the class docstring."""

    axis_order_corrected: bool = False
    """Whether a corrected pipeline ran in place of PROJ's; see the class docstring."""

    parts: tuple[AppliedOperation, ...] = ()
    """Individual operations applied in order for a multi-operation transformation."""

    area_of_use: AreaOfUse | None = None
    """Bounding box the applied operation is stated to be valid within, or None."""

    @property
    def authority_code(self) -> str | None:
        """``"AUTH:CODE"`` of the applied operation, or None if unidentified."""
        if self.auth_name is None or self.code is None:
            return None
        return f"{self.auth_name}:{self.code}"

    def to_wkt(self, *, pretty: bool = False) -> str | None:
        """Export the operation that was applied as WKT2.

        Rendered from what PROJ built rather than looked up by code, so it also
        works for an operation the EPSG dataset does not define, such as a
        concatenated chain collapsed into one step. The consequence is that the
        registry's descriptive metadata is not present: expect the method,
        parameters and ``ID`` of the operation, but no ``VERSION``, ``USAGE``
        or ``REMARK``. Read the parameters from here; read the scope and area
        of validity from the EPSG dataset via :attr:`authority_code`.

        Args:
            pretty: Whether to indent the output over several lines.

        Returns:
            The WKT2 of the applied operation, or None where it cannot be
            exported faithfully: either PROJ built something that is not a
            coordinate operation in its own right, or a step is applied
            inverted and WKT2 cannot say so (see ``has_inverted_step``).
            Also returns None when the raw definition was executed in reverse,
            or when :attr:`axis_order_corrected` is True, since PROJ would run
            the exported operation with the axis order this package had to
            correct. Use :attr:`TransformationResult.pipeline` in those cases,
            which states what actually ran.

        Example:
            >>> from geodetic_engine.geodesy import Transformation
            >>> tfm = Transformation("EPSG:4230", "EPSG:4326", operation="EPSG:1133")
            >>> tfm.operation.to_wkt()[:19]
            'COORDINATEOPERATION'
        """
        if (
            self.execution_direction is not TransformDirection.FORWARD
            or self.axis_order_corrected
            or not self.projjson
            or has_inverted_step(json.loads(self.projjson))
        ):
            return None
        try:
            operation = CoordinateOperation.from_json(self.projjson)
        except CRSError:
            return None
        return str(operation.to_wkt(pretty=pretty))

    def persistable_reference_from_catalog(
        self, *, database: Path | None = None
    ) -> CatalogPersistableReference | None:
        """The persistableReference an OSDU catalogue publishes for this operation.

        Read from a proj.db built by :mod:`geodetic_engine.osdudb`, which
        records it verbatim against the id of the record that publishes it. An
        operation requested by its OSDU id is looked up by that id; otherwise
        by the code of the operation applied.

        Args:
            database: The proj.db to read; the first on PROJ's data path by
                default.

        Returns:
            The reference, or None when none is recorded, or the operation
            applied has no single code: see
            :func:`~geodetic_engine.persistablereference.missing_reference_reason`.

        Raises:
            AmbiguousCatalogReferenceError: If records publishing different
                references name the operation applied.
        """
        if (
            self.requested
            and self.auth_name is not None
            and self.code is not None
            and (osdu := parse_osdu_id(self.requested)) is not None
            and osdu.is_transformation
            and recorded_identifiers(
                SCHEME,
                identifiers=osdu.candidates(),
                auth_name=self.auth_name,
                code=self.code,
                database=database,
            )
        ):
            # The record named is the one asked about, even when it states no
            # reference that another record naming the operation does.
            return persistable_reference_from_catalog(
                self.requested, entity="operation", database=database
            )
        if self.authority_code is None:
            return None
        try:
            return persistable_reference_from_catalog(
                self.authority_code, entity="operation", database=database
            )
        except ValueError:
            # A code no catalogue record could name, which reads as an id of
            # neither kind; no reference can be recorded for it.
            return None


@dataclass(frozen=True, slots=True)
class AreaOfUse:
    """The bounding box an operation or CRS is stated to be valid within.

    Mirrors :class:`pyproj.aoi.AreaOfUse`, so that the bounding box PROJ
    already computed does not have to be re-derived from the name string.

    Attributes:
        west: Western bound, in decimal degrees of longitude.
        south: Southern bound, in decimal degrees of latitude.
        east: Eastern bound, in decimal degrees of longitude.
        north: Northern bound, in decimal degrees of latitude.
        name: Human-readable description of the area, for example
            ``"Norway - onshore."``.
    """

    west: float
    south: float
    east: float
    north: float
    name: str

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        """``(west, south, east, north)``, as accepted by most GIS tooling."""
        return (self.west, self.south, self.east, self.north)

    def contains_points(self, lon: ArrayLike, lat: ArrayLike) -> NDArray[np.bool_]:
        """Vectorized check of whether Greenwich ``(lon, lat)`` points lie inside.

        Handles antimeridian-crossing areas where ``west > east`` (matching
        longitudes in ``[west, 180]`` or ``[-180, east]``). Non-finite values
        always evaluate to ``False``.

        Args:
            lon: Longitude(s) in Greenwich decimal degrees.
            lat: Latitude(s) in decimal degrees. Scalars broadcast against
                arrays; non-scalar arrays must have the same shape.

        Returns:
            Boolean NumPy array with the broadcasted shape of ``lon`` and ``lat``.

        Raises:
            ValueError: If ``lon`` and ``lat`` are non-scalar arrays with
                differing shapes.
        """
        lon_arr = np.asarray(lon, dtype=np.float64)
        lat_arr = np.asarray(lat, dtype=np.float64)
        if lon_arr.ndim > 0 and lat_arr.ndim > 0 and lon_arr.shape != lat_arr.shape:
            raise ValueError(
                f"lon and lat shapes must match, got {lon_arr.shape} and "
                f"{lat_arr.shape}"
            )
        lon_b, lat_b = np.broadcast_arrays(lon_arr, lat_arr)
        if self.west <= self.east:
            in_lon = (self.west <= lon_b) & (lon_b <= self.east)
            if self.west == -180.0:
                in_lon = in_lon | (lon_b == 180.0)
            if self.east == 180.0:
                in_lon = in_lon | (lon_b == -180.0)
        else:
            in_lon = ((self.west <= lon_b) & (lon_b <= 180.0)) | (
                (lon_b >= -180.0) & (lon_b <= self.east)
            )
        in_lat = (self.south <= lat_b) & (lat_b <= self.north)
        return np.asarray(in_lon & in_lat, dtype=np.bool_)

    def contains(self, lon: ArrayLike, lat: ArrayLike) -> bool:
        """Whether every Greenwich ``(lon, lat)`` point lies inside this area.

        Handles antimeridian-crossing areas where ``west > east``. Accepts
        scalars, 1D sequences, or N-D NumPy arrays.

        Args:
            lon: Longitude(s) in Greenwich decimal degrees.
            lat: Latitude(s) in decimal degrees.

        Returns:
            ``True`` when every supplied point lies within the bounding box,
            ``False`` otherwise.

        Raises:
            ValueError: If ``lon`` and ``lat`` are non-scalar arrays with
                differing shapes.
        """
        if (
            isinstance(lon, int | float)
            and not isinstance(lon, bool)
            and isinstance(lat, int | float)
            and not isinstance(lat, bool)
        ):
            x = float(lon)
            y = float(lat)
            if not (self.south <= y <= self.north):
                return False
            if self.west <= self.east:
                if self.west <= x <= self.east:
                    return True
                return (self.west == -180.0 and x == 180.0) or (
                    self.east == 180.0 and x == -180.0
                )
            return (self.west <= x <= 180.0) or (-180.0 <= x <= self.east)
        return bool(np.all(self.contains_points(lon, lat)))

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True, slots=True)
class OperationStep:
    """One substantive coordinate operation within a candidate.

    A step is a conversion or a datum transformation, not the axis-order
    bookkeeping PROJ inserts around them. A candidate has more than one
    whenever PROJ had to chain operations to span the pair, which a bound CRS
    on either side reliably causes: the bound CRS contributes its own datum
    transformation to the hub, and a second one carries on from there.

    Attributes:
        auth_name: Authority of this step, for example ``"EPSG"``. PROJ's
            ``INVERSE(...)`` wrapper is stripped: a step applied in reverse is
            still the same registered operation.
        code: Code of this step within that authority.
        name: Name of this step, as PROJ reports it, including any
            ``"Inverse of"`` prefix.
        method_name: Name of the operation method this step applies.
    """

    auth_name: str | None
    code: str | None
    name: str
    method_name: str | None

    @property
    def authority_code(self) -> str | None:
        """``"AUTH:CODE"`` of this step, or None if PROJ gave it no id."""
        if self.auth_name is None or self.code is None:
            return None
        return f"{self.auth_name}:{self.code}"

    @property
    def reference(self) -> str:
        """This step as an operation reference; its code, or else its name."""
        return self.authority_code or _base_operation_name(self.name)

    def __str__(self) -> str:
        return f"{self.name} ({self.authority_code or 'unidentified'})"


@dataclass(frozen=True, slots=True)
class OperationCandidate:
    """One coordinate operation PROJ offers for a CRS pair, not yet applied.

    Listed by
    :func:`geodetic_engine.geodesy.transformation.available_operations`, this
    package's equivalent of inspecting a
    :class:`pyproj.transformer.TransformerGroup` directly. Nothing here has
    been checked against a request or applied to coordinates; it is
    information to choose an ``operation=`` argument from, not a result.

    A candidate is not always a single registered operation. A registered
    concatenated operation such as ``EPSG:8047`` applies two Helmerts and
    still has its own code, because the authority publishes the chain itself.
    But when PROJ has to assemble a chain of its own to span the pair -- which
    a bound CRS on either side reliably causes -- no authority code names the
    result, so :attr:`auth_name`, :attr:`code` and :attr:`method_name` are all
    None. Either way :attr:`steps` lists the operations actually applied, and
    passing the candidate as ``operation=`` pins down every one of them; see
    :attr:`references`.

    Attributes:
        auth_name: Authority of the operation, for example ``"EPSG"``, or None
            when no authority publishes this chain as one operation.
        code: Code of the operation, or None in that same case.
        name: Name of the operation. For an unregistered chain, the step names
            joined with ``" + "``.
        method_name: Name of the operation method, or None when the candidate
            applies more than one operation.
        accuracy: Stated accuracy in metres, or None when PROJ reports none.
        area_of_use: The area the operation is valid for, with its bounding
            box, or None.
        ballpark: Whether this candidate is a ballpark approximation, or
            applies one among its operations.
        requires_epoch: Whether applying it would need a coordinate epoch.
        grids: The grid files PROJ reads to apply it, under the names PROJ
            reads them by, which need not be those an authority published.
            Not all need be installed.
        usable: Whether it could be applied right now: PROJ builds it here,
            it is not a ballpark, and every grid it depends on is installed.
        steps: The substantive operations this candidate applies, in pipeline
            order, excluding the axis-order bookkeeping PROJ inserts around
            them. Always at least one.
        datum_steps: Only the transformations, excluding projections and other
            conversions, in application order.
        datum_operation: Identity of the datum change when one operation names
            all its steps, including a uniquely registered concatenation.
            None for a pure conversion or a datum change without an authority
            code, such as a ballpark offset or an unidentified chain. Accuracy,
            area, grids, epoch and usability describe the offered route.
        projjson: PROJJSON of the pipeline PROJ would build, empty where PROJ
            does not build the candidate here. Read it through
            :meth:`to_json_dict` or :meth:`to_wkt` rather than directly.
    """

    auth_name: str | None
    code: str | None
    name: str
    method_name: str | None
    accuracy: float | None
    area_of_use: AreaOfUse | None
    ballpark: bool
    requires_epoch: bool
    grids: tuple[GridUsage, ...]
    usable: bool
    steps: tuple[OperationStep, ...] = ()
    projjson: str = field(default="", repr=False, compare=False)
    """PROJJSON of the pipeline PROJ would build.

    Raw, so it is present even when :meth:`to_json_dict` returns None because a
    step is applied inverted. Feeding it back to PROJ in that case silently
    applies that step forwards; prefer the transformation's PROJ pipeline
    string, which keeps the inversion explicit.

    Empty for a candidate PROJ does not build here, as when a grid it reads is
    not installed. PROJ states such a candidate in the axis order its CRSs
    declare, not in the ``xy`` order of this package's values, so what there
    is to export would take a longitude for a latitude once it could be run.
    """

    datum_steps: tuple[OperationStep, ...] = field(default=(), compare=False)
    datum_operation: OperationStep | None = field(default=None, compare=False)

    @property
    def available(self) -> bool:
        """Whether PROJ built this route, even if it is a ballpark."""
        return bool(self.projjson)

    @property
    def authority_code(self) -> str | None:
        """``"AUTH:CODE"`` of the operation as a whole, or None if it has none.

        A registered concatenated operation such as ``EPSG:8047`` has one even
        though it applies two Helmerts, because the authority publishes the
        chain itself under that code. A chain PROJ assembled on its own, which
        a bound CRS on either side of the pair causes, has none: reporting the
        first step's code for it would understate what is being applied by a
        whole datum shift. Use :attr:`references` in that case.
        """
        if self.auth_name is None or self.code is None:
            return None
        return f"{self.auth_name}:{self.code}"

    @property
    def is_chained(self) -> bool:
        """Whether this candidate applies more than one substantive operation.

        True for a registered concatenated operation as well as for an
        unregistered chain, so it does not by itself say whether the candidate
        has an :attr:`authority_code`.
        """
        return len(self.steps) > 1

    @property
    def references(self) -> tuple[str, ...]:
        """This candidate as ``operation=`` references.

        A single entry -- the :attr:`authority_code`, or the :attr:`name` if
        there is none -- whenever one reference names the whole candidate.
        Otherwise one entry per step, since an unregistered chain can only be
        pinned down by naming every operation in it. Passing the candidate
        object as ``operation=`` expands to exactly this.

        Example:
            >>> candidate = OperationCandidate(
            ...     auth_name="EPSG", code="1133", name="ED50 to WGS 84 (1)",
            ...     method_name=None, accuracy=10.0, area_of_use=None,
            ...     ballpark=False, requires_epoch=False, grids=(), usable=True,
            ...     steps=(OperationStep("EPSG", "1133", "ED50 to WGS 84 (1)", None),),
            ... )
            >>> candidate.references
            ('EPSG:1133',)
        """
        if (code := self.authority_code) is not None:
            return (code,)
        if self.steps:
            return tuple(step.reference for step in self.steps)
        return (self.name,)

    def to_json_dict(self) -> dict[str, Any] | None:
        """Export the pipeline PROJ would build for this candidate as PROJJSON.

        This is the whole pipeline as PROJ assembled it, not the registry's
        entry for :attr:`authority_code`: it includes the source and target
        CRS, every step, and the axis-order bookkeeping PROJ inserts to meet
        this package's ``xy`` value order. That last part is why the name
        inside carries PROJ's "(with axis order normalized for visualization)"
        annotation while :attr:`name` does not.

        Returns:
            The PROJJSON as a dict, or None where PROJ does not build the
            candidate here, as when a grid it reads is not installed, or the
            pipeline cannot be exported faithfully because a step is applied
            inverted (see ``has_inverted_step``). In the latter case the raw
            text is still on :attr:`projjson` for anyone who needs to inspect
            it knowing that caveat.

        Example:
            >>> from geodetic_engine.geodesy import available_operations
            >>> candidate = available_operations("EPSG:4230", "EPSG:4326")[0]
            >>> candidate.to_json_dict()["type"]
            'ConcatenatedOperation'
        """
        if not self.projjson:
            return None
        definition: dict[str, Any] = json.loads(self.projjson)
        return None if has_inverted_step(definition) else definition

    def to_wkt(self, *, pretty: bool = False) -> str | None:
        """Export the pipeline PROJ would build for this candidate as WKT2.

        Rendered from what PROJ assembled rather than looked up by code, so it
        also works for a candidate the EPSG dataset does not define, such as a
        chain across two bound CRSs. The consequence is that the registry's
        descriptive metadata is not present: expect the method, parameters and
        ``ID``, but no ``VERSION``, ``USAGE`` or ``REMARK``. Read the
        parameters from here; read the scope and area of validity from the
        EPSG dataset via :attr:`authority_code`, or from :attr:`area_of_use`.

        Args:
            pretty: Whether to indent the output over several lines.

        Returns:
            The WKT2 of the candidate, or None where it cannot be exported
            faithfully: PROJ does not build the candidate here, as when a
            grid it reads is not installed, or built something that is not a
            coordinate operation in its own right, or a step is applied
            inverted and WKT2 cannot say so (see ``has_inverted_step``).
            Transform a point and read
            :attr:`~geodetic_engine.geodesy.result.TransformationResult.pipeline`
            in the last case, which keeps the inversion explicit.

        Example:
            >>> from geodetic_engine.geodesy import available_operations
            >>> candidate = available_operations("EPSG:4230", "EPSG:4326")[0]
            >>> candidate.to_wkt()[:21]
            'CONCATENATEDOPERATION'
        """
        if not self.projjson or has_inverted_step(json.loads(self.projjson)):
            return None
        try:
            operation = CoordinateOperation.from_json(self.projjson)
        except CRSError:
            return None
        return str(operation.to_wkt(pretty=pretty))


# A candidate from available_operations(), usable as an operation reference in
# its own right -- the only way to name a candidate PROJ built with no EPSG id
# of its own. Kept distinct from the plain str | int forms so a signature such
# as str | int | OperationReference reads as three genuinely different things
# to pass, not one alias quietly standing in for all of them.
type OperationReference = OperationCandidate

# The tokens of an authority code, as Operation.from_authority checks them. A
# code may hold brackets and slashes, as PROJ's own operation codes do
# (PROJ:ETRS89_TO_ETRS89-DEU[ETRS89/DREF91/2016]), but nothing that would make
# it two codes or more than a code: no whitespace, colon, comma or plus.
_AUTHORITY_TOKEN = re.compile(r"[A-Za-z][\w.-]*", re.ASCII)
_CODE_TOKEN = re.compile(r"[\w.\-\[\]/]+", re.ASCII)


@runtime_checkable
class StatedOperation(Protocol):
    """Something that states a coordinate operation outright.

    A code names an operation for PROJ to look up; this states one, parameters
    and all, for PROJ to run as given. An OSDU persistableReference is the case
    this exists for: its parameters are the definition of record, and resolving
    its authority code against PROJ's database would answer with a different
    object that merely shares a code.

    Structural, so that anything stating an operation is accepted, not only
    the :class:`~geodetic_engine.persistablereference.OperationReference` a
    payload is read into.
    """

    def to_operation(self) -> CoordinateOperation:
        """Build the operation stated."""
        ...


# Everything that can name or state one operation to apply.
type AnyOperationReference = (
    str | int | OperationReference | StatedOperation | CoordinateOperation | Operation
)


@dataclass(frozen=True, slots=True)
class CombinedOperation:
    """A horizontal operation and a vertical one, to be applied together.

    What ``"EPSG:5661+EPSG:5429"`` writes as text, for operations text cannot
    name. Build one with :func:`combined`.

    Attributes:
        horizontal: The horizontal operation, or a chain of them.
        vertical: The vertical operation, or a chain of them.
    """

    horizontal: tuple[AnyOperationReference, ...]
    vertical: tuple[AnyOperationReference, ...]


def combined(
    horizontal: AnyOperationReference | Iterable[AnyOperationReference],
    vertical: AnyOperationReference | Iterable[AnyOperationReference],
) -> CombinedOperation:
    """Give a horizontal operation and a vertical one, to be applied together.

    The ``+`` of ``"EPSG:5661+EPSG:5429"``, for an operation that is not
    written as a code: a :class:`pyproj.crs.CoordinateOperation`, an OSDU
    persistableReference payload, an operation name or an
    :class:`OperationCandidate`.

    Args:
        horizontal: The horizontal operation, or a list of them to chain.
        vertical: The vertical operation, or a list of them to chain.

    Returns:
        Both, to pass as ``operation=``. That the first is horizontal and the
        second vertical is checked when the transformation is resolved.

    Raises:
        TypeError: If either side holds something that names no operation,
            or a combination itself.
        ValueError: If either side is empty.

    Example:
        >>> from pyproj.crs import CoordinateOperation
        >>> both = combined("EPSG:1133", CoordinateOperation.from_epsg(3858))
        >>> both.horizontal
        ('EPSG:1133',)
    """
    return CombinedOperation(_side(horizontal, _HORIZONTAL), _side(vertical, _VERTICAL))


def _side(
    references: AnyOperationReference | Iterable[AnyOperationReference], kind: str
) -> tuple[AnyOperationReference, ...]:
    side: list[AnyOperationReference] = []
    for item in operation_references(references):
        if isinstance(item, CombinedOperation):
            raise TypeError(f"the {kind} operation cannot itself be a combination")
        side.append(item)
    if not side:
        raise ValueError(f"no {kind} operation was given")
    return tuple(side)


_REFERENCE_TYPES = (
    str,
    int,
    OperationCandidate,
    StatedOperation,
    CoordinateOperation,
    CombinedOperation,
)

# An authority code written as such, AUTH:CODE, with nothing a name has. A
# code may hold brackets and slashes, as PROJ's own operation codes do
# (PROJ:ETRS89_TO_ETRS89-DEU[ETRS89/DREF91/2016]).
_AUTHORITY_CODE = re.compile(r"^[A-Za-z][\w.-]*:[\w.\-\[\]/]+$", re.ASCII)

_HORIZONTAL = "horizontal"
_VERTICAL = "vertical"
# An operation with a compound CRS at either end changes both at once.
_BOTH = "both"


def _written_sides(text: str) -> tuple[tuple[str, ...], ...] | None:
    """The operations a text names with ``+`` and ``[...]``, side by side.

    ``"EPSG:5661+EPSG:5429"`` has two sides, the horizontal and the vertical
    operation; ``"[EPSG:1147,EPSG:1146]"`` one, a chain of two. A bare number
    takes the authority of the code before it, as in the compound CRS code
    ``"EPSG:23031+5782"``.

    Returns:
        Each side's codes, or None when the text is not written that way and
        is one reference: an operation name may hold " + " itself, and a PROJ
        string, WKT or a payload hold both ``+`` and brackets.

    Raises:
        ValueError: If ``+`` or ``,`` leaves an empty place between codes.
    """
    stripped = text.strip()
    if "+" not in stripped and not stripped.startswith("["):
        return None
    sides: list[tuple[str, ...]] = []
    authority = "EPSG"
    empty = False
    for side in stripped.split("+"):
        side = side.strip()
        listed = side.startswith("[") and side.endswith("]")
        codes: list[str] = []
        for item in side[1:-1].split(",") if listed else (side,):
            item = item.strip()
            if not item:
                empty = True
            elif item.isdigit():
                codes.append(f"{authority}:{item}")
            elif _AUTHORITY_CODE.match(item):
                codes.append(item)
                authority = item.partition(":")[0]
            elif parse_osdu_id(item) is not None or (
                item.lower().startswith(_URN_PREFIX) and " " not in item
            ):
                codes.append(item)
            else:
                return None
        sides.append(tuple(codes))
    if empty:
        raise ValueError(
            f"{text!r} leaves an operation out: '+' joins a horizontal and a "
            "vertical operation, as in 'EPSG:5661+EPSG:5429', and ',' the "
            "operations of a chain, as in '[EPSG:1147,EPSG:1146]'"
        )
    return tuple(sides)


def _stated_operation(payload: str) -> tuple[CoordinateOperation, str | None]:
    """Build the operation an OSDU persistableReference payload states.

    Returns:
        The operation, and the ``authCode`` the payload states, None when it
        states none.

    Raises:
        ValueError: If the payload cannot be read, or states something that is
            not a coordinate operation.
    """
    try:
        reference = parse_persistable_reference(payload)
        if not isinstance(reference, PayloadOperation):
            stated = reference.kind.name.lower().replace("_", " ")
            raise ValueError(
                f"the persistableReference given states a {stated}, not a "
                "coordinate operation"
            )
        return reference.to_operation(), _provenance(reference)
    except PersistableReferenceError as error:
        raise ValueError(
            f"could not read the persistableReference given as an operation: {error}"
        ) from error


def _provenance(reference: object) -> str | None:
    """The authority code a stated operation carries beside its definition.

    A persistableReference read into an object keeps its ``authCode`` as
    ``authority_code``. Anything else stating an operation has none.
    """
    code = getattr(reference, "authority_code", None)
    return None if code is None else str(code)


def _looks_like_payload(text: str) -> bool:
    """Whether the text is a persistableReference rather than a code or a name."""
    return bool(looks_like_reference(text))


def _looks_like_esri_transformation(text: str) -> bool:
    """Whether the text is ESRI transformation WKT rather than a code or a name."""
    stripped = text.lstrip()
    return any(
        stripped[: len(keyword)].upper() == keyword
        and stripped[len(keyword) :].lstrip().startswith("[")
        for keyword in _ESRI_TRANSFORMATION_KEYWORDS
    )


def _esri_operation(wkt: str) -> CoordinateOperation:
    """Build the operation an ESRI ``GEOGTRAN`` states.

    Raises:
        ValueError: If the WKT cannot be read as a coordinate operation.
    """
    try:
        return operation_from_geogtran(wkt)
    except PersistableReferenceError as error:
        raise ValueError(
            f"could not read the ESRI transformation WKT given as an operation: {error}"
        ) from error


def _osdu_operation(osdu: OsduId, text: str) -> IdentifiedObject:
    """The operation an OSDU transformation id names in the active proj.db.

    Raises:
        ValueError: If the id names a CRS record rather than a transformation.
        OperationNotFoundError: If the active proj.db records no such id.
        NotAnOperationError: If it records the id against something that is
            not an operation.
    """
    if not osdu.is_transformation:
        raise ValueError(
            f"{text!r} is the OSDU id of a {osdu.described}, not of a "
            "coordinate transformation"
        )
    found = resolve_osdu_id(osdu)
    if found is None:
        raise OperationNotFoundError(
            f"{text!r} names no coordinate operation: {unresolved_reason(osdu)}"
        )
    if not found.is_operation:
        raise NotAnOperationError(
            f"{text!r} is recorded against {found.table_name} "
            f"{found.authority_code}, which is not a coordinate operation"
        )
    return found


@dataclass(frozen=True, slots=True)
class OperationRequest:
    """A caller's request for a particular coordinate operation.

    Either an authority code or a name, never a substring of either -- or the
    operation itself, when a payload stated it outright rather than naming it.

    Attributes:
        text: The reference as the caller wrote it.
        auth_name: Authority, when the reference is an authority code.
        code: Code, when the reference is an authority code.
        name: Operation name, when the reference is not an authority code.
        definition: The operation itself, when it was stated rather than named.
            Excluded from equality so that a request stays hashable whatever
            PROJ's own objects do.
    """

    text: str
    auth_name: str | None
    code: str | None
    name: str | None
    definition: CoordinateOperation | None = field(default=None, compare=False)

    @classmethod
    def stated(cls, operation: CoordinateOperation) -> OperationRequest:
        """A request for an operation supplied outright.

        No authority code is recorded even when the definition carries one:
        the code would invite a lookup, and what has to be applied is this
        object, whose parameters need not agree with whatever a register
        publishes under the same code.
        """
        name = str(operation.name)
        return cls(
            text=name, auth_name=None, code=None, name=name, definition=operation
        )

    @classmethod
    def parse(
        cls, reference: str | int | OperationReference | StatedOperation
    ) -> OperationRequest:
        """Parse an operation reference.

        Args:
            reference: ``"EPSG:15670"``, a bare EPSG code such as ``15670``, an
                OGC URN such as
                ``"urn:ogc:def:coordinateOperation:EPSG::15670"``, the id of
                an OSDU ``CoordinateTransformation`` record such as
                ``"opendes:reference-data--CoordinateTransformation:EPSG::1612"``
                (looked up exactly in the ids the active proj.db records; see
                :mod:`~geodetic_engine.geodesy.osdu_id`), an
                operation name such as ``"ITRF2014 to ETRF2014 (1)"``, an
                :class:`OperationCandidate` from
                :func:`~geodetic_engine.geodesy.transformation.available_operations`
                (its :attr:`~OperationCandidate.authority_code` is used when it
                has one, its name otherwise -- the latter is the only way to
                pin down a candidate PROJ built with no EPSG id of its own),
                or an operation stated outright: an OSDU persistableReference
                payload, an ESRI ``GEOGTRAN``, or anything that builds one
                through :class:`StatedOperation`. A stated operation is
                applied as given rather than looked up.

        Returns:
            The parsed request.

        Raises:
            ValueError: If given an :class:`OperationCandidate` that no single
                reference can name, because PROJ assembled it from operations
                no authority publishes as one. Use ``parse_operations``,
                which expands it. Or if a payload states no usable operation,
                or an OSDU id names a CRS record rather than a transformation.
            OperationNotAvailableError: If an OSDU transformation id names
                nothing in the active proj.db (an
                :class:`~geodetic_engine.geodesy.OperationNotFoundError`), or
                an integer is too long to be an EPSG code.

        Example:
            >>> OperationRequest.parse("EPSG:15670").code
            '15670'
            >>> OperationRequest.parse("ITRF2014 to ETRF2014 (1)").name
            'ITRF2014 to ETRF2014 (1)'
        """
        return cls._read(reference)[0]

    @classmethod
    def _read(
        cls, reference: str | int | OperationReference | StatedOperation
    ) -> tuple[OperationRequest, str | None]:
        """Parse a reference, keeping the code a stated operation is given with.

        A request records no code for an operation stated outright, so that
        nothing looks one up. The ``authCode`` of a persistableReference is
        still what the payload says the operation is, and is returned beside
        the request; None for every other reference.
        """
        if isinstance(reference, OperationCandidate):
            references = reference.references
            if len(references) > 1:
                raise ValueError(
                    f"{reference.name!r} applies {len(references)} operations "
                    "that no single code names, so it cannot be parsed as one "
                    "request; pass it to parse_operations() instead"
                )
            reference = references[0]
        if isinstance(reference, StatedOperation):
            return cls.stated(reference.to_operation()), _provenance(reference)
        if isinstance(reference, int):
            try:
                text = f"EPSG:{reference}"
            except ValueError:
                # More digits than sys.get_int_max_str_digits(): no code is that long.
                raise OperationNotAvailableError(
                    "cannot name an operation by an integer too long to be an EPSG code"
                ) from None
            return (
                cls(
                    text=text,
                    auth_name="EPSG",
                    code=text.removeprefix("EPSG:"),
                    name=None,
                ),
                None,
            )

        text = reference.strip()
        sides = _written_sides(text)
        if sides is not None:
            codes = [code for side in sides for code in side]
            if len(codes) > 1:
                raise ValueError(
                    f"{text!r} names {len(codes)} operations, so it cannot be "
                    "parsed as one request; pass it to parse_operations() instead"
                )
            text = codes[0]
        if (osdu := parse_osdu_id(text)) is not None:
            # Before payloads, which a {{NAMESPACE}} placeholder would resemble,
            # and before the AUTH:CODE split below, which would read the data
            # partition as an authority.
            found = _osdu_operation(osdu, text)
            return (
                cls(text=text, auth_name=found.auth_name, code=found.code, name=None),
                None,
            )
        if _looks_like_payload(text):
            stated, provenance = _stated_operation(text)
            return cls.stated(stated), provenance
        if _looks_like_esri_transformation(text):
            return cls.stated(_esri_operation(text)), None
        candidate = text
        if candidate.lower().startswith(_URN_PREFIX):
            candidate = candidate[len(_URN_PREFIX) :].replace("::", ":")
        if candidate.isdigit():
            return cls(text=text, auth_name="EPSG", code=candidate, name=None), None
        authority, separator, code = candidate.partition(":")
        if separator and code and authority and " " not in authority:
            return (
                cls(
                    text=text,
                    auth_name=registered_authority(authority, database_identity()),
                    code=code,
                    name=None,
                ),
                None,
            )
        return cls(text=text, auth_name=None, code=None, name=text), None

    @property
    def urn(self) -> str | None:
        """OGC URN for this operation, or None when the request is by name."""
        if self.auth_name is None or self.code is None:
            return None
        return f"urn:ogc:def:coordinateOperation:{self.auth_name}::{self.code}"

    def find_in(self, definition: dict[str, Any]) -> dict[str, Any] | None:
        """Locate this operation within a PROJJSON operation tree.

        Normalising axis order makes PROJ wrap the requested operation in a
        concatenated operation. That wrapper is often given the *same*
        identifier as the step it wraps, but PROJ also renames it, appending
        "(with axis order normalized for visualization)" to its name. Walking
        the tree in document order therefore meets the polluted wrapper name
        before the clean name on the step itself, so the last matching node
        is kept rather than the first: the wrapper can only repeat an
        identifier that a deeper, more specific node already carries.

        A step that needs to touch only part of a compound target CRS (a
        vertical shift folded into a horizontal+vertical compound, for
        example) cannot be looked up as the registered operation as-is, so
        PROJ rebuilds it as an unidentified "PROJ-based operation method" and
        drops its id. Its name survives that rebuild -- plain, or prefixed
        with "Inverse of" when applied in the reverse direction -- so a
        request by code also falls back to matching by that code's
        registered name.

        Args:
            definition: PROJJSON of the operation PROJ built.

        Returns:
            The matching operation node, or None if it is not present.
        """
        expected_name = self.name
        if (
            expected_name is None
            and self.auth_name is not None
            and self.code is not None
        ):
            expected_name = _registered_operation_name(
                self.auth_name, self.code, database_identity()
            )

        match: dict[str, Any] | None = None
        for node in operation_nodes(definition):
            identifier_hit = (
                self.auth_name is not None
                and self.code is not None
                and _identifier_of(node) == (self.auth_name.upper(), str(self.code))
            )
            name_hit = expected_name is not None and _operation_name_matches(
                str(node.get("name", "")), expected_name
            )
            unidentified_fused = _identifier_of(node) is None and str(
                (node.get("method") or {}).get("name", "")
            ).startswith("PROJ-based operation method")
            if identifier_hit or (
                name_hit and (self.name is not None or unidentified_fused)
            ):
                match = node
        return match

    def is_satisfied_by(self, definition: dict[str, Any]) -> bool:
        """Whether a PROJJSON operation tree really contains this operation.

        Args:
            definition: PROJJSON of the operation PROJ built.

        Returns:
            True if the requested operation appears as the whole operation or
            as one of its steps.
        """
        return self.find_in(definition) is not None

    def __str__(self) -> str:
        return self.text


@dataclass(frozen=True, slots=True)
class Operation:
    """A coordinate operation on its own, with the code it was given by.

    What :class:`~geodetic_engine.geodesy.CoordinateReferenceSystem` is for a
    CRS: read one from a reference with :meth:`from_user_input`, or strictly
    with :meth:`from_authority`, :meth:`from_osdu_id` or
    :meth:`from_persistable_reference`, to inspect it or export it with
    :meth:`to_wkt`. It is not applied here: give it to
    :class:`~geodetic_engine.geodesy.Transformation` as its ``operation``,
    with the CRSs to apply it between. One read from a code or an OSDU id is
    applied as that code would be; one stated outright, as its definition.

    Attributes:
        operation: The :class:`pyproj.crs.CoordinateOperation`: as PROJ
            registers it for a reference by code or OSDU id, so a
            concatenated operation is the chain; as stated for a
            persistableReference, an ESRI ``GEOGTRAN`` or an operation object.
        stated_authority_code: ``"AUTH:CODE"`` the operation was looked up
            by, as the database spells it, or that its definition states:
            the ``authCode`` of a persistableReference, or the ``ID`` an
            operation object carries. None when it states none. Never found
            by comparing the definition with the registered ones.
    """

    operation: CoordinateOperation = field(hash=False)
    stated_authority_code: str | None
    # The code the operation was looked up by, when it is the registered one:
    # what Transformation(operation=...) is given in its place.
    _looked_up_by: str | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_user_input(
        cls,
        value: str
        | int
        | Operation
        | OperationReference
        | StatedOperation
        | CoordinateOperation,
    ) -> Operation:
        """Read an operation from a code, an OSDU id, a payload or an object.

        A reference is read as :class:`~geodetic_engine.geodesy.Transformation`
        reads its ``operation``, by :meth:`OperationRequest.parse`, and refused
        where that refuses it, without a CRS pair to apply it to.

        Unlike :meth:`pyproj.crs.CoordinateOperation.from_user_input`, an
        operation given by name, or as a PROJ pipeline, is not read. A name
        picks an operation only among those PROJ offers between two CRSs,
        which is how a transformation reads one, and a pipeline states no code
        to read the operation back by.

        Args:
            value: ``"EPSG:1612"``, a bare EPSG code such as ``1612``, an OGC
                URN, the id of an OSDU ``CoordinateTransformation`` record, an
                :class:`OperationCandidate` with a code of its own, or an
                operation stated outright: an OSDU persistableReference
                payload, an ESRI ``GEOGTRAN``, a :class:`StatedOperation` or a
                :class:`pyproj.crs.CoordinateOperation`. An :class:`Operation`
                is returned as it is.

        Returns:
            The operation and its stated authority code.

        Raises:
            OperationNotFoundError: If an authority code or an OSDU
                transformation id names nothing in the active proj.db.
            NotAnOperationError: If it names another kind of object, such as a
                CRS.
            OperationNotAvailableError: If PROJ cannot build an operation the
                database holds, or an integer is too long to be an EPSG code.
            ValueError: If the value names an operation by name or as a PROJ
                pipeline, names more than one operation, is the OSDU id of a
                CRS record, or is a payload stating no usable operation.
            TypeError: If the value is of a type that names no operation.

        Example:
            >>> found = Operation.from_user_input(
            ...     "urn:ogc:def:coordinateOperation:EPSG::8517"
            ... )
            >>> found.stated_authority_code, found.operation.type_name
            ('EPSG:8517', 'Concatenated Operation')
        """
        if isinstance(value, cls):
            return value
        if isinstance(value, CoordinateOperation):
            return cls(value, stated_authority_code(value.to_json_dict()))
        if isinstance(value, bool) or not isinstance(
            value, str | int | OperationCandidate | StatedOperation
        ):
            raise TypeError(
                "an operation is read from an authority code, an OSDU record id, a "
                "persistableReference, an ESRI GEOGTRAN, an OperationCandidate, a "
                "stated operation or a pyproj CoordinateOperation; got "
                f"{type(value).__name__}"
            )
        request, provenance = OperationRequest._read(value)
        if request.definition is not None:
            return cls(
                request.definition,
                provenance or stated_authority_code(request.definition.to_json_dict()),
            )
        if request.auth_name is None or request.code is None:
            raise ValueError(
                f"{request.text!r} names an operation by name or states a PROJ "
                "pipeline, which picks one only between two CRSs; give an authority "
                "code, an OSDU record id, a persistableReference or an ESRI GEOGTRAN"
            )
        try:
            operation = CoordinateOperation.from_authority(
                request.auth_name, request.code
            )
        except CRSError as error:
            raise _unresolved_operation(request, error) from error
        return cls(
            operation,
            stated_authority_code(operation.to_json_dict())
            or f"{request.auth_name}:{stored_code(request.code)}",
            f"{request.auth_name}:{request.code}",
        )

    @classmethod
    def from_authority(cls, auth_name: str, code: str | int) -> Operation:
        """Read an operation strictly by authority name and code.

        Unlike :meth:`from_user_input`, this never accepts a payload, an OSDU
        id or WKT: both tokens are checked before PROJ sees them.

        Args:
            auth_name: Authority name, for example ``"EPSG"``.
            code: Code within that authority, for example ``1612``.

        Returns:
            The operation as registered.

        Raises:
            OperationNotFoundError: If the code names nothing.
            NotAnOperationError: If it names another kind of object.
            OperationNotAvailableError: If PROJ cannot build the operation.
            ValueError: If either token is malformed.
            TypeError: If the authority is not a string, or the code neither a
                string nor an integer.

        Example:
            >>> Operation.from_authority("EPSG", 1612).operation.name
            'ED50 to WGS 84 (23)'
        """
        if not isinstance(auth_name, str):
            raise TypeError(f"an authority is a name, not {type(auth_name).__name__}")
        if isinstance(code, bool) or not isinstance(code, str | int):
            raise TypeError(
                f"a code is a string or an integer, not {type(code).__name__}"
            )
        authority, code_text = auth_name.strip(), str(code).strip()
        if not _AUTHORITY_TOKEN.fullmatch(authority):
            raise ValueError(f"{auth_name!r} is not an authority name")
        if not _CODE_TOKEN.fullmatch(code_text):
            raise ValueError(f"{code!r} is not a code")
        return cls.from_user_input(f"{authority}:{code_text}")

    @classmethod
    def from_osdu_id(cls, value: str) -> Operation:
        """Read an operation from the id of the OSDU record that publishes it.

        The data partition and any version separator are dropped, and what
        remains is looked up exactly in the identifiers the active proj.db
        records, as :meth:`CoordinateReferenceSystem.from_osdu_id
        <geodetic_engine.geodesy.CoordinateReferenceSystem.from_osdu_id>` looks
        up a CRS. This also accepts a record's bare ``data.ID``, such as
        ``"EPSG::1612"``, since it can only mean a transformation here.

        Args:
            value: The id of a ``CoordinateTransformation`` record, with or
                without its partition, or the record's ``data.ID``.

        Returns:
            The operation the record's id names.

        Raises:
            OperationNotFoundError: If the active proj.db records no such id.
            NotAnOperationError: If it records the id against something that
                is not an operation.
            ValueError: If ``value`` is not an OSDU record id, or is the id of
                a CRS record.

        Example:
            >>> Operation.from_osdu_id(
            ...     "reference-data--CoordinateTransformation:EPSG::1612"
            ... ).stated_authority_code  # doctest: +SKIP
            'EPSG:1612'
        """
        osdu = (
            parse_osdu_id(value, entity=TRANSFORMATION_ENTITY)
            if isinstance(value, str)
            else None
        )
        if osdu is None:
            raise ValueError(f"{value!r} is not an OSDU record id")
        return cls.from_user_input(
            value.strip() if parse_osdu_id(value) else osdu.identifier
        )

    @classmethod
    def from_persistable_reference(cls, payload: str) -> Operation:
        """Read the operation an OSDU ``persistableReference`` payload states.

        The payload carries its own definition, an ``ST`` or a ``CT``, so the
        operation is built from the ESRI WKT it states rather than looked up
        by the ``authCode`` beside it. :meth:`from_user_input` accepts these
        too; this is for when a caller wants the input read as a reference and
        nothing else.

        Args:
            payload: The payload, plain or URL-encoded JSON, in the current
                format or the legacy one.

        Returns:
            The operation stated, with the ``authCode`` as its stated code.

        Raises:
            ValueError: If the text is not a persistableReference, or states
                no usable operation.
        """
        if not isinstance(payload, str) or not looks_like_reference(payload):
            raise ValueError(f"{payload!r} is not a persistableReference payload"[:200])
        return cls.from_user_input(payload)

    def to_wkt(
        self,
        version: WktVersionName | WktVersion = "WKT2_2019",
        *,
        pretty: bool = False,
    ) -> str:
        """Export the operation as WKT.

        WKT 2 is PROJ's rendering of the operation, as
        :meth:`pyproj.crs.CoordinateOperation.to_wkt` writes it. The ESRI
        versions are:

        * ``WKT1_ESRI``: the ESRI ``GEOGTRAN`` of a single transformation,
          assembled from PROJ's definition with Esri's method and parameter
          names, as a persistableReference states it but without
          ``AUTHORITY``, for any transformation ESRI WKT can state, OSDU's
          own included. PROJ writes none.
        * ``WKT1_ESRI_PE``: the ESRI WKT 1 Esri's Projection Engine states for
          the code the operation was resolved by, verbatim, as ArcGIS writes
          it, from the database PROJ reads; see
          :meth:`CoordinateReferenceSystem.to_wkt
          <geodetic_engine.geodesy.CoordinateReferenceSystem.to_wkt>`. Esri's
          definition of a code is not always EPSG's.
        * ``WKT2_ESRI_PE``: Esri's WKT 2 of it, with Esri's method and
          parameter names, which PROJ reads as a method it does not know.

        Args:
            version: The version: a name, case aside, or a
                :class:`pyproj.enums.WktVersion`.
            pretty: Lay the WKT out over indented lines.

        Returns:
            The WKT.

        Raises:
            UnsupportedEsriObjectError: If ``WKT1_ESRI`` is asked of an
                operation it cannot state, such as a concatenated operation, a
                conversion or a method ESRI has no equivalent for; or Esri's
                text of an operation that states no code or is not the one
                registered under it, or of a kind Esri defines none for.
            NoEsriDefinitionError: If Esri's data defines no such operation,
                as for OSDU's own, or states no WKT 2 of it.
            EsriDataUnavailableError: If Esri's text is asked of a database
                that records no Esri data.
            ValueError: If ``version`` is not a WKT version, or is WKT 1 GDAL,
                which states no coordinate operation; or the operation applies
                a datum transformation inverted, which PROJ's WKT and
                ``WKT1_ESRI`` state with its forward parameters
                (OSGeo/PROJ#4866), as some registered chains do. Esri's own
                text, ``WKT1_ESRI_PE`` and ``WKT2_ESRI_PE``, is not affected.

        Example:
            >>> found = Operation.from_user_input("EPSG:1612")
            >>> found.to_wkt("WKT1_ESRI")[:31]
            'GEOGTRAN["ED50 to WGS 84 (23)",'
            >>> found.to_wkt("WKT1_ESRI_PE")[:34]  # doctest: +SKIP
            'GEOGTRAN["ED_1950_To_WGS_1984_23",'
        """
        return operation_wkt(
            self.operation,
            self.stated_authority_code,
            version,
            pretty=pretty,
            registered=self._looked_up_by is not None,
        )


def _unresolved_operation(
    request: OperationRequest, error: CRSError
) -> OperationNotAvailableError:
    """The error for a code PROJ built no coordinate operation from.

    PROJ says the same of a code that names a CRS as of one that names
    nothing, so the database is asked what the code names.
    """
    objects = objects_named(str(request.auth_name), str(request.code))
    if objects is None or any(table in OPERATION_OBJECT_TABLES for table, _ in objects):
        # A database that cannot say, or an operation that is there and PROJ
        # could not build.
        return OperationNotAvailableError(
            f"{request} could not be built as a coordinate operation: {error}"
        )
    if not objects:
        return OperationNotFoundError(
            f"{request} names no coordinate operation: the active proj.db holds "
            f"no object under {request.auth_name}:{request.code}"
        )
    return NotAnOperationError(
        f"{request} names {described_objects(objects)}, not a coordinate operation"
    )


def parse_operations(
    reference: AnyOperationReference
    | CombinedOperation
    | Iterable[AnyOperationReference | CombinedOperation],
) -> tuple[OperationRequest, ...]:
    """Parse one operation reference, or several, into requests.

    More than one is for the case where a single request cannot name the whole
    operation: a compound CRS needing a horizontal and a vertical operation
    both pinned down, or a chain of two datum transformations to span the
    pair. PROJ fuses such pipelines into one unidentified step, so naming
    just one part would leave the rest chosen silently.

    A horizontal and a vertical operation are joined with ``+``, horizontal
    first, as a compound CRS code joins its two CRSs: ``"EPSG:5661+EPSG:5429"``,
    or ``"EPSG:5661+5429"`` with the authority given once. Everything after
    the first ``+`` is vertical, so ``"EPSG:1568+EPSG:9312+EPSG:7840"`` chains
    two vertical operations. Operations that are not codes are joined with
    :func:`combined` instead.

    A list, or ``[...]`` in text, chains operations of one kind, as
    ``["EPSG:1147", "EPSG:1146"]`` does the two Helmerts of ``EPSG:8047``;
    ``"[EPSG:1133,EPSG:1149]+EPSG:3858"`` chains on one side of ``+``. A
    chain is a set, not a sequence: each request is later checked for
    independently against whatever pipeline PROJ built, so the order its
    operations are given in does not affect which pipeline is accepted.

    Args:
        reference: A single operation reference, or an iterable of them (a
            plain string is never iterated as one, even though it is
            technically iterable). A reference may be an
            :class:`OperationCandidate`, which expands to one request per
            step it chains, or a :class:`pyproj.crs.CoordinateOperation`,
            which is applied as stated rather than looked up.

    Returns:
        One parsed request per operation, horizontal before vertical and
        otherwise in the order given, with a chained candidate expanded into
        one request per step.

    Raises:
        TypeError: If a reference is of a type that names no operation.
        ValueError: If a vertical operation is given as the horizontal one or
            the other way round, an operation that changes both is given as
            either, a list mixes horizontal and vertical operations, or a
            combination is given in a list.

    Example:
        >>> [r.text for r in parse_operations("EPSG:11028+EPSG:9484")]
        ['EPSG:11028', 'EPSG:9484']
        >>> [r.text for r in parse_operations(["EPSG:1147", "EPSG:1146"])]
        ['EPSG:1147', 'EPSG:1146']
    """
    items = operation_references(reference)
    whole = _combination(items)
    if whole is None:
        parsed = _parsed(items)
        if len(parsed) > 1:
            _require_one_kind(parsed)
    else:
        horizontal, vertical = _parsed(whole.horizontal), _parsed(whole.vertical)
        _require_kind(horizontal, _HORIZONTAL)
        _require_kind(vertical, _VERTICAL)
        parsed = horizontal + vertical
    return tuple(request for _, requests in parsed for request in requests)


# One reference as given, with the requests it parsed into.
type _Parsed = list[tuple[AnyOperationReference, tuple[OperationRequest, ...]]]


def _combination(
    items: tuple[AnyOperationReference | CombinedOperation, ...],
) -> CombinedOperation | None:
    """The horizontal and vertical operations given together, if they were."""
    for item in items:
        if isinstance(item, str):
            sides = _written_sides(item)
            if sides is None or len(sides) == 1:
                continue
            found = CombinedOperation(
                sides[0], tuple(code for side in sides[1:] for code in side)
            )
        elif isinstance(item, CombinedOperation):
            found = item
        else:
            continue
        if len(items) > 1:
            raise ValueError(
                "a horizontal and a vertical operation combined are given on "
                "their own, not in a list: chain operations of one kind in a "
                "list, on either side of '+'"
            )
        return found
    return None


def _parsed(items: Iterable[AnyOperationReference | CombinedOperation]) -> _Parsed:
    """Parse each reference, expanding a chain written as ``[...]``."""
    parsed: _Parsed = []
    for given in items:
        item = _applied_as(given) if isinstance(given, Operation) else given
        if isinstance(item, CombinedOperation) or (
            isinstance(item, str) and len(_written_sides(item) or ()) > 1
        ):
            raise ValueError(
                "a horizontal and a vertical operation combined cannot be one "
                "side of another combination"
            )
        if isinstance(item, CoordinateOperation):
            parsed.append((item, (OperationRequest.stated(item),)))
        elif isinstance(item, OperationCandidate):
            parsed.append(
                (item, tuple(OperationRequest.parse(text) for text in item.references))
            )
        elif isinstance(item, str) and (sides := _written_sides(item)) is not None:
            parsed.extend((code, (OperationRequest.parse(code),)) for code in sides[0])
        else:
            parsed.append((item, (OperationRequest.parse(item),)))
    return parsed


def _require_kind(parsed: _Parsed, expected: str) -> None:
    """Refuse an operation given on the wrong side of ``+``."""
    for item, requests in parsed:
        kind = _kind(item, requests)
        if kind is None or kind == expected:
            continue
        shown = _shown(item, requests)
        if kind == _BOTH:
            raise ValueError(
                f"{shown} operates between a compound CRS and another, changing "
                f"the horizontal position and the height at once, so it is not "
                f"the {expected} operation of a combination; give it on its own"
            )
        raise ValueError(
            f"{shown} is a {kind} operation, given as the {expected} one: the "
            "horizontal operation comes first and the vertical after '+', as "
            "in 'EPSG:5661+EPSG:5429'"
        )


def _require_one_kind(parsed: _Parsed) -> None:
    """Refuse a list mixing horizontal and vertical operations."""
    first: dict[str, str] = {}
    for item, requests in parsed:
        kind = _kind(item, requests)
        if kind in (_HORIZONTAL, _VERTICAL):
            first.setdefault(kind, _shown(item, requests))
    if len(first) > 1:
        joined = f"{first[_HORIZONTAL]}+{first[_VERTICAL]}"
        if _written_sides(joined) is None:  # not both codes
            joined = "EPSG:5661+EPSG:5429"
        raise ValueError(
            f"{first[_HORIZONTAL]} is a horizontal operation and "
            f"{first[_VERTICAL]} a vertical one, but a list chains operations "
            "of one kind: join a horizontal and a vertical operation with "
            f"'+', as in '{joined}', or with combined()"
        )


def _shown(item: AnyOperationReference, requests: tuple[OperationRequest, ...]) -> str:
    """A reference as an error message names it."""
    if isinstance(item, OperationCandidate):
        return item.authority_code or item.name
    return requests[0].text


def _kind(
    item: AnyOperationReference, requests: tuple[OperationRequest, ...]
) -> str | None:
    """Whether an operation is horizontal, vertical or both, from its CRSs.

    Vertical when either end is a vertical CRS, as for a geoid model between
    a geographic 3D CRS and a height. None when it cannot be told, which
    leaves the refusal, if any, to resolving it.
    """
    definition: dict[str, Any] | None = None
    if isinstance(item, OperationCandidate):
        definition = json.loads(item.projjson) if item.projjson else None
    elif len(requests) == 1:
        definition = _definition_of(requests[0])
    if definition is None:
        return None
    ends = [
        str((definition.get(end) or {}).get("type", ""))
        for end in ("source_crs", "target_crs")
    ]
    if not all(ends):
        return None
    if any("Compound" in end for end in ends):
        return _BOTH
    return _VERTICAL if any("Vertical" in end for end in ends) else _HORIZONTAL


def _definition_of(request: OperationRequest) -> dict[str, Any] | None:
    """The PROJJSON of the operation requested, from the registry if named."""
    if request.definition is not None:
        return request.definition.to_json_dict()
    try:
        if request.auth_name is not None and request.code is not None:
            return CoordinateOperation.from_authority(
                request.auth_name, request.code
            ).to_json_dict()
        return CoordinateOperation.from_user_input(request.text).to_json_dict()
    except (CRSError, ProjError):
        return None


_NON_DEFINING_KEYS = frozenset({"id", "ids", "remarks"})


def distinct_requests(
    requests: tuple[OperationRequest, ...],
) -> tuple[OperationRequest, ...]:
    """Deduplicate operation requests by code, registered name, or defining PROJJSON.

    Prefers an explicit code request over a stated or name-only equivalent so
    input order never changes resolution.
    """
    if len(requests) < 2:
        return requests
    identity = database_identity()
    codes: list[tuple[str, str] | None] = [
        None if r.auth_name is None or r.code is None else (r.auth_name, r.code)
        for r in requests
    ]
    beside = [c for c in codes if c is not None]
    for idx, req in enumerate(requests):
        if req.definition is not None:
            codes[idx] = _stated_code(req.definition, beside, identity)
    named_to_idx: dict[str, int] = {}
    has_name_only = any(
        codes[i] is None and r.definition is None and r.name
        for i, r in enumerate(requests)
    )
    if has_name_only:
        for idx, code in enumerate(codes):
            reg_name = code and _registered_operation_name(*code, identity)
            if reg_name:
                named_to_idx.setdefault(_base_operation_name(reg_name).casefold(), idx)

    kept: dict[tuple[str, ...], OperationRequest] = {}
    for idx, req in enumerate(requests):
        chosen = idx
        if codes[idx] is None and req.definition is None and req.name:
            chosen = named_to_idx.get(_base_operation_name(req.name).casefold(), idx)
        found, code = requests[chosen], codes[chosen]
        if code is not None:
            key: tuple[str, ...] = ("code", *code)
        elif found.definition is not None:
            key = ("stated", _canonical_definition(found.definition))
        else:
            key = ("name", _base_operation_name(found.name or "").casefold())
        held = kept.get(key)
        if held is None or (held.definition is not None and found.definition is None):
            kept[key] = found
    return tuple(kept.values())


def _stated_code(
    stated: CoordinateOperation,
    beside: list[tuple[str, str]],
    identity: DatabaseIdentity,
) -> tuple[str, str] | None:
    candidates = list(beside)
    carried = _identifier_of(stated.to_json_dict())
    if carried is not None:
        candidates.insert(0, (registered_authority(carried[0], identity), carried[1]))
    defn = _canonical_definition(stated)
    return next(
        (c for c in candidates if _registered_definition(*c, identity) == defn),
        None,
    )


@lru_cache(maxsize=256)
def _registered_definition(
    auth_name: str, code: str, identity: DatabaseIdentity
) -> str | None:
    try:
        op = CoordinateOperation.from_authority(auth_name, code)
        return _canonical_definition(op)
    except CRSError:
        return None


def _canonical_definition(operation: CoordinateOperation) -> str:
    cleaned = json.loads(
        operation.to_json(),
        object_hook=lambda node: {
            k: v for k, v in node.items() if k not in _NON_DEFINING_KEYS
        },
    )
    return json.dumps(cleaned, sort_keys=True)


def matched_request_directions(
    definition: dict[str, Any], requests: tuple[OperationRequest, ...]
) -> list[tuple[OperationRequest, TransformDirection]]:
    """Return ``(request, direction)`` pairs in candidate execution order."""
    found: list[tuple[OperationRequest, TransformDirection]] = []
    seen: set[int] = set()
    identity = database_identity()

    def _visit(node: dict[str, Any]) -> None:
        if node.get("type") == "ConcatenatedOperation":
            for step in node.get("steps", []):
                if isinstance(step, dict):
                    _visit(step)
            return
        if node.get("type") not in ("Transformation", "PointMotionOperation"):
            return
        name = str(node.get("name", ""))
        parts = name.split(_FUSED_NAME_SEPARATOR)
        for part in parts:
            inverse = part.strip().lower().startswith("inverse of ")
            for idx, req in enumerate(requests):
                if idx in seen:
                    continue
                if req.find_in(node) is not node:
                    continue
                req_names = (
                    req.name
                    or _registered_operation_name(
                        req.auth_name or "", req.code or "", identity
                    )
                    or ""
                ).split(_FUSED_NAME_SEPARATOR)
                if any(_operation_name_matches(part, rn) for rn in req_names):
                    seen.add(idx)
                    found.append(
                        (
                            req,
                            TransformDirection.INVERSE
                            if inverse
                            else TransformDirection.FORWARD,
                        )
                    )
                    break

    _visit(definition)
    return found


def operation_references(
    reference: AnyOperationReference
    | CombinedOperation
    | Iterable[AnyOperationReference | CombinedOperation],
) -> tuple[AnyOperationReference | CombinedOperation, ...]:
    """One reference per operation named, whether one or several were given.

    Raises:
        TypeError: If ``reference`` is neither a single reference nor an
            iterable of them, or an iterable holding anything else.
    """
    if isinstance(reference, Operation):
        return (_applied_as(reference),)
    if isinstance(reference, _REFERENCE_TYPES):
        return (reference,)
    # Bytes iterate as integers, which would each read as an EPSG code.
    if isinstance(reference, (bytes, bytearray)):
        raise _not_a_reference(reference)
    try:
        references = tuple(reference)
    except TypeError:
        raise _not_a_reference(reference) from None
    for item in references:
        if not isinstance(item, (*_REFERENCE_TYPES, Operation)):
            raise _not_a_reference(item)
    return tuple(
        _applied_as(item) if isinstance(item, Operation) else item
        for item in references
    )


def _applied_as(operation: Operation) -> str | CoordinateOperation:
    """What an :class:`Operation` names to apply.

    The code it was looked up by, so that it is applied as that code is, the
    way PROJ chooses to; or the definition it states, run as stated.
    """
    if operation._looked_up_by is not None:
        return operation._looked_up_by
    return operation.operation


def states_an_operation(reference: object) -> bool:
    """Whether a reference states an operation as an object, not as text.

    Looks inside a combination, whose sides may be such objects.
    """
    if isinstance(reference, CombinedOperation):
        sides = (*reference.horizontal, *reference.vertical)
        return any(map(states_an_operation, sides))
    if isinstance(reference, Operation):
        # On a side of a combination built without combined(), which would
        # have put in what it applies.
        return reference._looked_up_by is None
    return isinstance(reference, StatedOperation | CoordinateOperation)


def _not_a_reference(value: object) -> TypeError:
    """The error for something passed as an operation that names none."""
    return TypeError(
        "operation must be an authority code, a name, an OperationCandidate, "
        "an Operation, a stated operation or a pyproj CoordinateOperation, or "
        "a sequence "
        f"of those, or a combination of them; got {type(value).__name__}"
    )


def operation_names(definition: object) -> set[str]:
    """Collect the names of every coordinate operation in a PROJJSON tree."""
    return {name for node in operation_nodes(definition) if (name := node.get("name"))}


def fully_requested(
    definition: dict[str, Any], requests: tuple[OperationRequest, ...]
) -> bool:
    """Verify every datum step, including the executable content of fused steps."""
    kind = definition.get("type")
    if kind == "Conversion":
        return True
    if kind == "ConcatenatedOperation":
        if any(request.find_in(definition) is definition for request in requests):
            return True
        return all(
            fully_requested(step, requests) for step in definition.get("steps", [])
        )
    if kind not in ("Transformation", "PointMotionOperation"):
        return False
    method = str((definition.get("method") or {}).get("name", ""))
    if not method.startswith("PROJ-based operation method"):
        return any(
            request.find_in(definition) is definition for request in requests
        ) or _changes_nothing(definition)

    parts = str(definition.get("name", "")).split(_FUSED_NAME_SEPARATOR)
    classified: list[tuple[str, Any]] = []
    expected_steps: list[str] = []
    for part in parts:
        inverse = part.strip().lower().startswith("inverse of ")
        matched = next(
            (
                request
                for request in requests
                if request.find_in(definition) is definition
                and any(
                    _operation_name_matches(part, name)
                    for name in (
                        request.name
                        or _registered_operation_name(
                            request.auth_name or "",
                            request.code or "",
                            database_identity(),
                        )
                        or ""
                    ).split(_FUSED_NAME_SEPARATOR)
                )
            ),
            None,
        )
        registered = None if matched is None else _requested_part(matched, part)
        if registered is None:
            unrequested = _classify_unrequested_part(part, inverse)
            if unrequested is None:
                return False
            classified.append(unrequested)
            continue
        try:
            raw = _pipeline_opt.parse_steps(registered.to_proj4())
        except (CRSError, ValueError):
            return False
        if raw is None:
            return False
        steps = _pipeline_opt.strip_horizontal_bookkeeping(raw)
        if inverse:
            steps = [_pipeline_opt.invert_step(step) for step in reversed(steps)]
        expected_steps.extend(steps)
        classified.append(("req", _operation_datums(registered, inverse)))

    req_indices = [i for i, (tag, _) in enumerate(classified) if tag == "req"]
    first_req = req_indices[0] if req_indices else len(classified)
    last_req = req_indices[-1] if req_indices else -1
    node_src = _node_datums(definition, "source_crs")
    node_tgt = _node_datums(definition, "target_crs")

    leading_convs: list[tuple[str, Any]] = []
    trailing_convs: list[tuple[str, Any]] = []
    for i, (tag, payload) in enumerate(classified):
        if tag == "req":
            continue
        if tag == "bridge":
            if not _bridge_authorized(payload, i, classified, node_src, node_tgt):
                return False
            continue
        # Endpoint conversions only; interior conversions are refused.
        if req_indices and first_req < i < last_req:
            return False
        (leading_convs if i < first_req else trailing_convs).append((tag, payload))

    actual_raw = _pipeline_opt.parse_steps(method.partition(": ")[2])
    if actual_raw is None:
        return False
    actual = _pipeline_opt.strip_horizontal_bookkeeping(
        _pipeline_opt.optimize_steps(actual_raw)
    )
    first_req_v = next(
        (payload[3] for tag, payload in classified if tag == "req" and payload[3]),
        None,
    )
    last_req_v = next(
        (
            payload[4]
            for tag, payload in reversed(classified)
            if tag == "req" and payload[4]
        ),
        None,
    )
    src_v = _vertical_axis(definition.get("source_crs"))
    tgt_v = _vertical_axis(definition.get("target_crs"))
    for conv in leading_convs:
        if not _consume_endpoint_conversion(
            actual,
            conv,
            from_start=True,
            vertical_ends=(src_v, first_req_v or tgt_v),
        ):
            return False
    for conv in reversed(trailing_convs):
        if not _consume_endpoint_conversion(
            actual,
            conv,
            from_start=False,
            vertical_ends=(last_req_v or src_v, tgt_v),
        ):
            return False

    expected = _pipeline_opt.optimize_steps(expected_steps)
    return [_shift_tokens(s) for s in actual] == [_shift_tokens(s) for s in expected]


def _changes_nothing(
    definition: dict[str, Any], operation: CoordinateOperation | None = None
) -> bool:
    """Whether a transformation goes from a datum to itself and computes nothing.

    PROJ inserts one, such as "Null geographic offset from ED50 to ED50", where
    the CRS converted from and the base of a bound CRS state one datum in two
    axis orders. It changes neither datum nor coordinate, so it needs no request.
    """
    try:
        if operation is None:
            operation = CoordinateOperation.from_json_dict(definition)
        pipeline = operation.to_proj4()
    except (CRSError, ProjError):
        return False
    # These steps cannot cancel in optimize_steps. Most candidates therefore
    # need neither a pipeline parse nor two CRS reconstructions.
    if pipeline and _DATUM_SHIFTS.intersection(pipeline.split()):
        return False
    raw = _pipeline_opt.parse_steps(pipeline)
    if raw is None or _pipeline_opt.optimize_steps(raw):
        return False
    source = _node_datums(definition, "source_crs")
    target = _node_datums(definition, "target_crs")
    return len(source) == len(target) == 1 and source[0].equals(target[0])


_DATUM_SHIFTS = frozenset(
    {"+proj=helmert", "+proj=hgridshift", "+proj=vgridshift", "+proj=longlat"}
)


_CRS_PARAM_PREFIXES = (
    "ellps=",
    "a=",
    "b=",
    "rf=",
    "f=",
    "R=",
    "pm=",
    "units=",
    "to_meter=",
    "axis=",
    "vunits=",
    "vto_meter=",
)


def _requested_part(request: OperationRequest, part: str) -> CoordinateOperation | None:
    """The registered transformation a request asks for as one part of a fused step.

    None for a part that is no transformation. A request for the whole of a
    fused step by its name, which is how a candidate given as the operation
    asks for one PROJ built with no code of its own, names the conversions
    around its transformations too. Those are not what was asked for, and are
    held to the test of a part nobody named.
    """
    try:
        if request.auth_name and request.code:
            return CoordinateOperation.from_authority(request.auth_name, request.code)
        return CoordinateOperation.from_name(
            _base_operation_name(part), coordinate_operation_type="TRANSFORMATION"
        )
    except CRSError:
        return None


def _classify_unrequested_part(part: str, inverse: bool) -> tuple[str, Any] | None:
    """Classify an unrequested fused part as endpoint conversion or ensemble bridge."""
    base = _base_operation_name(part)
    if base.lower().startswith("conversion from "):
        return ("conv_from", None)
    try:
        conv = CoordinateOperation.from_name(
            base, coordinate_operation_type="CONVERSION"
        )
    except CRSError:
        conv = None
    if conv is not None:
        raw = _pipeline_opt.parse_steps(conv.to_proj4())
        if raw is None:
            return None
        steps = _pipeline_opt.optimize_steps(raw)
        if inverse:
            steps = [_pipeline_opt.invert_step(step) for step in reversed(steps)]
        return ("conv", steps)

    # Zero-step "X to X-Realisation" bridge between a datum ensemble and a member.
    try:
        op = CoordinateOperation.from_name(
            base, coordinate_operation_type="TRANSFORMATION"
        )
    except CRSError:
        return None
    raw = _pipeline_opt.parse_steps(op.to_proj4())
    if raw is None or _pipeline_opt.optimize_steps(raw):
        return None
    op_json = op.to_json_dict()
    src_datums = _node_datums(op_json, "source_crs")
    tgt_datums = _node_datums(op_json, "target_crs")
    if len(src_datums) != 1 or len(tgt_datums) != 1:
        return None
    pair = (tgt_datums[0], src_datums[0]) if inverse else (src_datums[0], tgt_datums[0])
    return ("bridge", pair)


def _bridge_authorized(
    pair: tuple[_datum.Datum, _datum.Datum],
    index: int,
    classified: list[tuple[str, Any]],
    node_src: tuple[_datum.Datum, ...],
    node_tgt: tuple[_datum.Datum, ...],
) -> bool:
    """Authorize a zero-step ensemble bridge using direction and adjacent endpoints."""
    exec_src, exec_tgt = pair
    if exec_src.equals(exec_tgt):
        return True
    earlier_out = [
        d
        for tag, payload in classified[:index]
        if tag == "req"
        for d in (*payload[1], *payload[2])
    ]
    later_in = [
        d
        for tag, payload in classified[index + 1 :]
        if tag == "req"
        for d in (*payload[0], *payload[2])
    ]
    if exec_tgt.within(exec_src):
        # Narrowing (ensemble -> realisation): only to enter a later requested op.
        enters_requested = any(exec_tgt.equals(d) for d in later_in)
        starts_from_valid = any(exec_src.equals(d) for d in earlier_out) or any(
            exec_src.equals(d) for d in node_src
        )
        return enters_requested and starts_from_valid
    if exec_src.within(exec_tgt):
        # Widening (realisation -> ensemble): only after an earlier requested op.
        leaves_requested = any(exec_src.equals(d) for d in earlier_out)
        ends_at_valid = any(exec_tgt.equals(d) for d in later_in) or any(
            exec_tgt.equals(d) for d in node_tgt
        )
        return leaves_requested and ends_at_valid
    return False


def _consume_endpoint_conversion(
    actual: list[str],
    conv: tuple[str, Any],
    *,
    from_start: bool,
    vertical_ends: tuple[tuple[float, bool] | None, tuple[float, bool] | None],
) -> bool:
    """Verify and pop one endpoint conversion from the leading or trailing end."""
    tag, payload = conv
    if tag == "conv_from":
        from_axis, to_axis = vertical_ends
        if from_axis is None or to_axis is None:
            return False
        expected_scale = (from_axis[0] / to_axis[0]) * (
            1.0 if from_axis[1] == to_axis[1] else -1.0
        )
        idx = 0 if from_start else -1
        popped: list[str] = []
        while actual and _is_vertical_conversion_step(actual[idx]):
            popped.append(actual.pop(idx))
        if not from_start:
            popped.reverse()
        if not popped:
            return math.isclose(1.0, expected_scale, rel_tol=1e-9)
        try:
            from pyproj import Transformer

            scale = float(
                Transformer.from_pipeline(
                    _pipeline_opt.format_pipeline(popped)
                ).transform(0.0, 0.0, 1.0)[2]
            )
        except ProjError:
            return False
        return math.isclose(scale, expected_scale, rel_tol=1e-9)
    expected_steps: list[str] = payload
    ordered = expected_steps if from_start else list(reversed(expected_steps))
    for exp_step in ordered:
        if not actual:
            return False
        idx = 0 if from_start else -1
        exp_tokens = set(_step_tokens(exp_step))
        act_tokens = set(_step_tokens(actual[idx]))
        if not exp_tokens <= act_tokens:
            return False
        extra = act_tokens - exp_tokens
        if not all(t.startswith(_CRS_PARAM_PREFIXES) for t in extra):
            return False
        del actual[idx]
    return True


def _is_vertical_conversion_step(step: str) -> bool:
    tokens = _step_tokens(step)
    if "proj=axisswap" in tokens and "order=1,2,-3" in tokens:
        return True
    if "proj=unitconvert" in tokens:
        other = [t for t in tokens if t not in ("proj=unitconvert", "inv")]
        return bool(other) and all(t.startswith(("z_in=", "z_out=")) for t in other)
    return False


def _operation_datums(
    operation: CoordinateOperation, inverse: bool
) -> tuple[
    tuple[_datum.Datum, ...],
    tuple[_datum.Datum, ...],
    tuple[_datum.Datum, ...],
    tuple[float, bool] | None,
    tuple[float, bool] | None,
]:
    op_json = operation.to_json_dict()
    src = _node_datums(op_json, "source_crs")
    tgt = _node_datums(op_json, "target_crs")
    interp = _node_datums(op_json, "interpolation_crs")
    src_v = _vertical_axis(op_json.get("source_crs"))
    tgt_v = _vertical_axis(op_json.get("target_crs"))
    return (
        (tgt, src, interp, tgt_v, src_v)
        if inverse
        else (src, tgt, interp, src_v, tgt_v)
    )


def _vertical_axis(node: Any) -> tuple[float, bool] | None:
    if not isinstance(node, dict):
        return None
    try:
        from pyproj import CRS

        crs = CRS.from_json_dict(node)
    except CRSError:
        return None
    for part in crs.sub_crs_list or [crs]:
        if part.type_name == "Vertical CRS" and len(part.axis_info) == 1:
            axis = part.axis_info[0]
            return float(axis.unit_conversion_factor), axis.direction.lower() != "down"
    if len(crs.axis_info) == 3 and crs.type_name != "Geocentric CRS":
        axis = crs.axis_info[2]
        return float(axis.unit_conversion_factor), axis.direction.lower() != "down"
    return None


def _node_datums(definition: dict[str, Any], key: str) -> tuple[_datum.Datum, ...]:
    node = definition.get(key)
    if not isinstance(node, dict):
        return ()
    try:
        from pyproj import CRS

        return _datum.datums(CRS.from_json_dict(node), vertical_ensembles=True)
    except CRSError:
        return ()


def _step_tokens(step: str) -> tuple[str, ...]:
    return tuple(sorted(_pipeline_opt.split_tokens(step)))


_OFFSET_STEP = "proj=geogoffset"
_OFFSET_KEYS = frozenset({"dlon", "dlat", "dh"})
_INVERSE_FLAG = "inv"
# Flags that leave a step out in one direction, which negating would not.
_OMITTING_FLAGS = frozenset({"omit_fwd", "omit_inv"})


def _shift_tokens(step: str) -> tuple[str, ...]:
    """The tokens of a step, with an offset run backwards written as its negative.

    PROJ writes the inverse of a plain offset either way, and both subtract
    the same: where it inverts the inverse of a registered operation, the
    step reads ``inv proj=geogoffset dh=0.486`` for what the register states
    as ``proj=geogoffset dh=-0.486``.

    Example:
        >>> _shift_tokens("inv proj=geogoffset dh=0.486")
        ('dh=-0.486', 'proj=geogoffset')
        >>> _shift_tokens("proj=geogoffset dh=-0.486")
        ('dh=-0.486', 'proj=geogoffset')
    """
    tokens = _pipeline_opt.split_tokens(step)
    if _OFFSET_STEP not in tokens or _OMITTING_FLAGS.intersection(tokens):
        return tuple(sorted(tokens))
    sign = -1.0 if _INVERSE_FLAG in tokens else 1.0
    shifted: list[str] = []
    for token in tokens:
        if token == _INVERSE_FLAG:
            continue
        key, _, value = token.partition("=")
        if key in _OFFSET_KEYS:
            try:
                # Adding zero turns a negative zero into zero.
                token = f"{key}={sign * float(value) + 0.0!r}"
            except ValueError:
                return tuple(sorted(tokens))
        shifted.append(token)
    return tuple(sorted(shifted))


def is_datum_step(
    node: dict[str, Any], operation: CoordinateOperation | None = None
) -> bool:
    """Whether a node changes reference frame rather than representation."""
    return node.get("type") in (
        "Transformation",
        "PointMotionOperation",
    ) and not _changes_nothing(node, operation)


def datum_operation_count(definition: dict[str, Any]) -> int:
    """How many datum transformations an operation tree applies.

    Counts only steps that move between reference frames, so a map projection
    or an axis-order reversal -- both conversions, and both part of expressing
    a CRS rather than changing its datum -- are excluded, as is a null
    transformation from a datum to itself. The tree's own root is excluded
    too, since a concatenated wrapper is not itself a step.

    Args:
        definition: PROJJSON of the operation PROJ built.

    Returns:
        The number of datum-changing steps, which is more than one exactly
        when no single published operation spans the pair.

    Example:
        >>> datum_operation_count(
        ...     {"type": "ConcatenatedOperation",
        ...      "steps": [{"type": "Transformation"}, {"type": "Conversion"}]}
        ... )
        1
    """
    return sum(
        1
        for node in operation_nodes(definition)
        if node is not definition and is_datum_step(node)
    )


def is_ballpark(definition: object) -> bool:
    """Whether any part of an operation tree is a ballpark approximation.

    PROJ names such a step "Ballpark geographic offset from X to Y", or
    "Transformation from X to Y (ballpark vertical transformation)" between
    two heights. It appears where no datum shift is defined between two
    frames, and it silently assumes the datums coincide. Where PROJ fuses it
    with other operations into one step, its name is one part of that step's.

    Args:
        definition: PROJJSON of the operation PROJ built.

    Returns:
        True if a ballpark step is present anywhere in the operation.

    Example:
        >>> is_ballpark({"type": "Transformation", "name": (
        ...     "Transformation from Alicante height to EVRF2000 height "
        ...     "(ballpark vertical transformation) + ED50 to ETRS89 (14)")})
        True
        >>> is_ballpark({"type": "Transformation", "name": "ED50 to ETRS89 (14)"})
        False
    """
    return any(
        _names_a_ballpark(str(node.get("name", "")))
        for node in operation_nodes(definition)
    )


def _names_a_ballpark(name: str) -> bool:
    """Whether an operation's name, or a part of a fused one, is a ballpark's."""
    for part in name.split(_FUSED_NAME_SEPARATOR):
        base = _base_operation_name(part).lower()
        if base.startswith(_BALLPARK_PREFIX) or _BALLPARK_VERTICAL in base:
            return True
    return False


def requires_epoch(
    definition: object,
    operations: Iterable[CoordinateOperation],
    pipeline: str | None = None,
) -> bool:
    """Whether the transformation consumes a coordinate epoch.

    A dynamic CRS on its own does not mean the epoch enters the arithmetic. It
    does when the operation carries rates of change and a reference epoch, when
    it is a point motion operation, or when PROJ renders a step that reads each
    coordinate's own time, and in exactly those cases omitting the epoch
    silently displaces the result. A plain Helmert between two frames produces
    the same numbers whatever epoch the coordinates were observed at, so
    demanding one there would block valid work without preventing any error.

    WGS 72 is the case that makes this worth stating: EPSG declares its datum a
    dynamic reference frame, but ``EPSG:1237`` to WGS 84 is a static seven
    parameter Helmert, and PROJ returns identical coordinates whether it is
    given an epoch of 1972, 2000 or none at all.

    Args:
        definition: PROJJSON of the operation PROJ built.
        operations: The operations being applied, for their parameters.
        pipeline: PROJ's rendering of the transformation, when it is known.
            Checked because a deformation model reads the epoch through a grid
            rather than through any parameter the operation declares.

    Returns:
        True if a coordinate epoch is needed to get the right answer.
    """
    if pipeline is not None and _EPOCH_READING_STEP in pipeline:
        return True
    if any(
        node.get("type") == "PointMotionOperation"
        for node in operation_nodes(definition)
    ):
        return True
    return any(
        any(marker in parameter.name.lower() for marker in _TIME_DEPENDENT_PARAMETERS)
        for operation in operations
        for parameter in operation.params
    )


def _identifier_of(node: dict[str, Any]) -> tuple[str, str] | None:
    """Read an ``(authority, code)`` pair from a PROJJSON object, if it has one."""
    identifier = node.get("id")
    if identifier is None:
        identifiers = node.get("ids")
        identifier = identifiers[0] if identifiers else None
    if not isinstance(identifier, dict):
        return None
    authority = identifier.get("authority")
    code = identifier.get("code")
    if authority is None or code is None:
        return None
    return base_authority(str(authority)).upper(), str(code)


def grid_usages(operations: Iterable[CoordinateOperation]) -> tuple[GridUsage, ...]:
    """Describe the grid files a set of operations depends on.

    Args:
        operations: The operations actually being applied.

    Returns:
        One entry per distinct grid, in the order first encountered.
    """
    seen: dict[str, GridUsage] = {}
    for operation in operations:
        for grid in operation.grids:
            if grid.short_name in seen:
                continue
            seen[grid.short_name] = GridUsage(
                name=grid.short_name,
                full_name=grid.full_name,
                package_name=grid.package_name,
                url=grid.url,
                available=bool(grid.available),
                open_license=bool(grid.open_license),
                direct_download=bool(grid.direct_download),
            )
    return tuple(seen.values())
