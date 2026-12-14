"""The structured outcome of a transformation, with its provenance.

A transformation returns this rather than bare numbers, so that a result can
still answer, long after the call, which CRSs it went between, which EPSG
operation produced it, which grids that consumed, and at which epoch. Once the
numbers are separated from those facts they cannot be checked, only trusted.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np
from numpy.typing import NDArray

from geodetic_engine.geodesy._extent import check_columns_within_area
from geodetic_engine.geodesy.crs import CoordinateReferenceSystem
from geodetic_engine.geodesy.operation import AppliedOperation, GridUsage

if TYPE_CHECKING:
    import pandas as pd
else:
    from geodetic_engine.geodesy import _pandas as pd

type FloatArray = NDArray[np.float64]


@dataclass(frozen=True, slots=True, eq=False)
class ArrayTransformationResult:
    """A numeric batch with provenance, without Python objects per point.

    ``columns`` contains one contiguous, writable ``float64`` array per output
    axis, in coordinate value order. These buffers belong to this result:
    inputs are never modified, and later batches do not overwrite them.
    The dataclass is frozen, but its arrays can be modified by the caller.

    Provenance fields have the same meaning as on :class:`TransformationResult`.
    Use :meth:`to_result` only when the tuple-based API or JSON export is needed.
    """

    columns: tuple[FloatArray, ...]
    source_crs: CoordinateReferenceSystem
    target_crs: CoordinateReferenceSystem
    operation: AppliedOperation
    grids: tuple[GridUsage, ...]
    coordinate_epoch: float | None
    coordinate_order: str = "xy"
    pipeline: str | None = None
    database_fingerprints: tuple[tuple[str, str], ...] = ()

    @property
    def count(self) -> int:
        """Number of points in this batch."""
        return len(self.columns[0])

    @property
    def within_area_of_use(self) -> bool | None:
        """Whether every point in this batch lies in the operation's area of use.

        Returns ``None`` when the operation states no area of use, the batch
        is empty, or the target CRS has no geographic horizontal position.
        Computes lazily on access with zero extra PROJ calls for geographic
        targets in Greenwich degrees (such as ``EPSG:4326``).
        """
        return check_columns_within_area(self.operation, self.target_crs, self.columns)

    def to_numpy(self) -> FloatArray:
        """Allocate a row-oriented array of shape ``(count, output_axes)``."""
        return np.column_stack(self.columns)

    def metadata_json_dict(self) -> dict[str, Any]:
        """Export provenance only, without allocating coordinate rows.

        A streaming adapter can encode this once before sending numeric batches
        with the same CRS pair, operation and epoch.
        """
        return _metadata_json_dict(self)

    def to_result(self) -> TransformationResult:
        """Materialise Python coordinate tuples and retain all provenance."""
        return TransformationResult(
            coordinates=Coordinates(
                (
                    tuple(float(value) for value in row)
                    for row in zip(*self.columns, strict=True)
                ),
                target_crs=self.target_crs,
                width=len(self.columns),
            ),
            source_crs=self.source_crs,
            target_crs=self.target_crs,
            operation=self.operation,
            grids=self.grids,
            coordinate_epoch=self.coordinate_epoch,
            coordinate_order=self.coordinate_order,
            pipeline=self.pipeline,
            database_fingerprints=self.database_fingerprints,
        )


class Coordinates(tuple[tuple[float, ...], ...]):
    """Transformed coordinate values, one tuple per point.

    A plain tuple of tuples in every way that matters for existing code:
    indexing (``coordinates[0]``), iteration, ``len()``, and equality against
    a plain tuple all behave exactly as they would for the tuple it wraps.
    The only addition is knowing the target CRS well enough to export itself
    correctly -- in particular, to name a pandas DataFrame's columns.

    Example:
        >>> from geodetic_engine.geodesy import transform
        >>> coordinates = transform(
        ...     "EPSG:4230", "EPSG:4326", (2.5, 63.5), operation="EPSG:1612"
        ... ).coordinates
        >>> coordinates[0]
        (2.49818..., 63.49961...)
        >>> coordinates == (coordinates[0],)
        True
    """

    _target_crs: CoordinateReferenceSystem
    _width: int | None

    def __new__(
        cls,
        rows: Iterable[Iterable[float]],
        target_crs: CoordinateReferenceSystem,
        width: int | None = None,
    ) -> Coordinates:
        """Wrap ``rows``, values in ``target_crs``.

        ``width`` is how many values each point has, for exporting an empty
        set at the width a transformation gave, such as with a carried
        height; without it, an empty set has one value per axis the target
        CRS declares.
        """
        self = super().__new__(cls, (tuple(row) for row in rows))
        self._target_crs = target_crs
        self._width = width
        return self

    def __getnewargs__(self) -> tuple[Any, ...]:
        # tuple's own __getnewargs__ drops the target CRS, which __new__
        # requires, so pickle and deepcopy would both fail without this.
        return (tuple(self), self._target_crs, self._width)

    def to_list(self) -> list[list[float]]:
        """Coordinates as plain nested Python lists, one list per point.

        No dependency beyond the standard library; prefer this over the
        tuples themselves only when a caller specifically needs lists, for
        example to hand to a JSON encoder that does not accept tuples.

        Returns:
            One list of values per point, in the same order, units and axis
            count as the wrapped tuples.

        Example:
            >>> from geodetic_engine.geodesy import transform
            >>> transform(
            ...     "EPSG:4230", "EPSG:4326", (2.5, 63.5), operation="EPSG:1612"
            ... ).coordinates.to_list()
            [[2.49818..., 63.49961...]]
        """
        return [list(row) for row in self]

    def to_numpy(self) -> np.ndarray:
        """Coordinates as a 2D NumPy array, one row per point.

        Returns:
            A ``float64`` array of shape ``(n_points, n_axes)``.

        Example:
            >>> from geodetic_engine.geodesy import transform
            >>> transform(
            ...     "EPSG:4230", "EPSG:4326", (2.5, 63.5), operation="EPSG:1612"
            ... ).coordinates.to_numpy()
            array([[ 2.49818..., 63.49961...]])
        """
        width = len(self[0]) if self else self._empty_width(self._target_crs.dimension)
        return np.asarray(self, dtype=np.float64).reshape(len(self), width)

    def to_dataframe(self) -> pd.DataFrame:
        """Coordinates as a pandas DataFrame, one row per point.

        Columns are named after the target CRS's axes in coordinate value
        order, not in EPSG-declared order, so that each column label names the
        axis whose value the column actually holds: ``["Lon", "Lat"]`` for
        ``EPSG:4326``, whose declared order is ``("Lat", "Lon")``. Where the
        abbreviations do not tell the axes apart -- ``EPSG:3388`` abbreviates
        both of its axes ``none`` -- the axis names are used instead, so that
        no two columns share a label. A row carrying one value more than the
        target CRS declares -- a height passed through unchanged alongside a
        2D horizontal target -- gets one extra column, named ``"h"`` for a
        geographic target or ``"Z"`` for a Cartesian one (projected,
        geocentric, engineering), or ``"Z (carried)"`` / ``"h (carried)"``
        where an axis of the target already goes by that label, numbered
        further (``"Z (carried 2)"``) if that is taken too.

        Returns:
            A DataFrame with one row per point and one column per value.

        Example:
            >>> from geodetic_engine.geodesy import transform
            >>> transform(
            ...     "EPSG:4230", "EPSG:4326", (2.5, 63.5), operation="EPSG:1612"
            ... ).coordinates.to_dataframe()
                    Lon        Lat
            0  2.49818...  63.49961...
        """
        axes = _distinct_axis_labels(self._target_crs)
        width = len(self[0]) if self else self._empty_width(len(axes))
        columns = list(axes[:width])
        if width > len(columns):
            # _require_width allows at most one value beyond the declared
            # axes, so there is never more than one such column to name.
            extra = base = "h" if self._target_crs.crs.is_geographic else "Z"
            suffix = 1
            while extra in columns:
                extra = (
                    f"{base} (carried)" if suffix == 1 else f"{base} (carried {suffix})"
                )
                suffix += 1
            columns.append(extra)
        return pd.DataFrame(self, columns=columns)

    def _empty_width(self, declared: int) -> int:
        """The width of a set with no points: as given, else as declared."""
        return declared if self._width is None else self._width


def _distinct_axis_labels(crs: CoordinateReferenceSystem) -> tuple[str, ...]:
    """Axis labels in value order, each naming exactly one axis."""
    labels = crs.value_axis_abbreviations
    if len(set(labels)) == len(labels):
        return labels
    labels = tuple(crs.axes[index].name for index in crs.value_axis_order)
    if len(set(labels)) == len(labels):
        return labels
    labels = tuple(
        f"{crs.axes[index].name} ({crs.axes[index].direction})"
        for index in crs.value_axis_order
    )
    if len(set(labels)) == len(labels):
        return labels
    # Nothing the CRS declares tells the axes apart; their declared position does.
    return tuple(
        f"{label} [{index + 1}]"
        for label, index in zip(labels, crs.value_axis_order, strict=True)
    )


@dataclass(frozen=True, slots=True)
class TransformationResult:
    """Transformed coordinates together with everything that produced them.

    Attributes:
        coordinates: One tuple per point, holding that point's values in ``xy``
            order in the units of the target CRS's axes. There is one value per
            axis the target CRS declares, so a vertical target yields one value
            per point even though PROJ computes three. If the input carried one
            value more than the source CRS declares -- a height alongside a 2D
            horizontal CRS -- that value is carried through unchanged as one
            extra trailing component, so :attr:`coordinates` can then hold one
            more value per point than :attr:`target_axes` lists. Behaves as a
            plain tuple of tuples (indexing, iteration, equality), with
            :meth:`Coordinates.to_list`, :meth:`~Coordinates.to_numpy` and
            :meth:`~Coordinates.to_dataframe` for exporting it in a specific
            format.
        source_crs: CRS the input was expressed in.
        target_crs: CRS the output is expressed in.
        operation: Which coordinate operation was applied, and how it was
            arrived at.
        grids: Grid files the operation depended on.
        coordinate_epoch: Decimal year supplied with the input, if any.
        coordinate_order: Order the values in :attr:`coordinates` are in. Always
            ``"xy"``: easting or longitude first wherever the target CRS has
            an easting and a northing to order, whatever order it declares
            them in. A CRS with no such pair -- Krovak's southing and westing,
            a geocentric X/Y/Z, a plant grid with a north and a west axis --
            is left in its declared order, exactly as PROJ's ``always_xy``
            leaves it; :attr:`~CoordinateReferenceSystem.value_axis_order` on
            :attr:`target_crs` states the resulting order axis by axis.
            Present so that a caller reading :attr:`target_axes` as
            ``("Lat", "Lon")`` cannot mistake the declared axis order for the
            value order.
        pipeline: The whole chain as one PROJ pipeline definition, ready to be
            rebuilt with :meth:`pyproj.Transformer.from_pipeline`, or None when
            it cannot be written as a single pipeline. It reads the values the
            caller gave, in this package's ``xy`` order, and writes the values
            returned in :attr:`coordinates`, so replaying it reproduces the
            result -- with two exceptions. At a vertical *target* it writes
            PROJ's own three components, of which :attr:`coordinates` keeps
            only the height. At a geographic CRS in radians, pyproj converts
            the values to or from degrees unless told not to: replay with
            ``radians=True`` where no end of the pipeline is in degrees, and
            otherwise convert the radian end by hand.
        database_fingerprints: Paths and SHA-256 hashes of databases present
            when the transformation was resolved, retained across later calls.

    Example:
        >>> from geodetic_engine.geodesy import transform
        >>> result = transform(
        ...     "EPSG:4230", "EPSG:4326", (2.5, 63.5), operation="EPSG:1612"
        ... )
        >>> result.target_axes
        ('Lat', 'Lon')
        >>> result.coordinate_order
        'xy'
        >>> result.coordinates[0]
        (2.49818..., 63.49961...)

        The axes are declared latitude first, the values are longitude first.
    """

    coordinates: Coordinates
    source_crs: CoordinateReferenceSystem
    target_crs: CoordinateReferenceSystem
    operation: AppliedOperation
    grids: tuple[GridUsage, ...]
    coordinate_epoch: float | None
    coordinate_order: str = "xy"
    pipeline: str | None = None
    database_fingerprints: tuple[tuple[str, str], ...] = ()

    @property
    def count(self) -> int:
        """How many points the result holds."""
        return len(self.coordinates)

    @property
    def source_axes(self) -> tuple[str, ...]:
        """Source CRS axis abbreviations, in EPSG-declared order."""
        return self.source_crs.axis_abbreviations

    @property
    def target_axes(self) -> tuple[str, ...]:
        """Target CRS axis abbreviations, in EPSG-declared order."""
        return self.target_crs.axis_abbreviations

    @property
    def source_units(self) -> tuple[str, ...]:
        """Source CRS axis units, in EPSG-declared order."""
        return self.source_crs.axis_units

    @property
    def target_units(self) -> tuple[str, ...]:
        """Target CRS axis units, in EPSG-declared order."""
        return self.target_crs.axis_units

    @property
    def missing_grids(self) -> tuple[str, ...]:
        """Names of grids the operation needs that are not installed.

        Always empty on a returned result, since a missing grid raises. Kept so
        that a caller logging a result does not have to special-case it.
        """
        return tuple(grid.name for grid in self.grids if not grid.available)

    @property
    def within_area_of_use(self) -> bool | None:
        """Whether every transformed point lies in the operation's area of use.

        Returns ``None`` when the operation states no area of use, there are
        no points, or the target CRS has no geographic horizontal position.
        """
        if not self.coordinates:
            return None
        rows = self.coordinates.to_numpy()
        columns = tuple(
            np.ascontiguousarray(rows[:, axis]) for axis in range(rows.shape[1])
        )
        return check_columns_within_area(self.operation, self.target_crs, columns)

    def to_json_dict(self) -> dict[str, Any]:
        """Render the result as plain data, for logging or serialisation.

        Returns:
            A dict carrying the coordinates and every provenance field.

        Example:
            >>> from geodetic_engine.geodesy import transform
            >>> transform(
            ...     "EPSG:4230", "EPSG:4326", (2.5, 63.5), operation="EPSG:1612"
            ... ).to_json_dict()["coordinates"]
            [[2.49818..., 63.49961...]]
        """
        return {
            "coordinates": [list(row) for row in self.coordinates],
            **_metadata_json_dict(self),
        }

    def to_json(self, *, pretty: bool = True) -> str:
        """Serialise the result as JSON.

        Args:
            pretty: Whether to indent the output over several lines. True by
                default, since this is meant for a human to read; pass False
                for a compact form to log or send over the wire.

        Returns:
            The same fields as :meth:`to_json_dict`, as a JSON string.

        Example:
            >>> print(result.to_json(pretty=False))  # doctest: +SKIP
            {"coordinates": [[10.7522, 59.9139]], ...}
        """
        return json.dumps(self.to_json_dict(), indent=2 if pretty else None)


def _metadata_json_dict(
    result: TransformationResult | ArrayTransformationResult,
) -> dict[str, Any]:
    """The shared provenance schema, independent of coordinate storage."""
    return {
        "coordinate_order": result.coordinate_order,
        "coordinate_epoch": result.coordinate_epoch,
        "source_crs": result.source_crs.authority_code or result.source_crs.name,
        "target_crs": result.target_crs.authority_code or result.target_crs.name,
        "source_crs_wkt": result.source_crs.crs.to_wkt(),
        "target_crs_wkt": result.target_crs.crs.to_wkt(),
        "source_axes": list(result.source_crs.axis_abbreviations),
        "source_units": list(result.source_crs.axis_units),
        "target_axes": list(result.target_crs.axis_abbreviations),
        "target_units": list(result.target_crs.axis_units),
        "operation": _operation_json_dict(result.operation),
        "grids": [
            {
                "name": grid.name,
                "available": grid.available,
                "package": grid.package_name,
                "url": grid.url,
                "full_name": grid.full_name,
                "open_license": grid.open_license,
                "direct_download": grid.direct_download,
            }
            for grid in result.grids
        ],
        "pipeline": result.pipeline,
        "database_fingerprints": dict(result.database_fingerprints),
    }


def _operation_json_dict(operation: AppliedOperation) -> dict[str, Any]:
    """Serialize an applied operation and its chain parts as plain data."""
    return {
        "requested": operation.requested,
        "applied": operation.authority_code,
        "name": operation.name,
        "method": operation.method_name,
        "accuracy_m": operation.accuracy,
        "route": str(operation.route),
        "steps": list(operation.steps),
        "ballpark": operation.ballpark,
        "requires_epoch": operation.requires_epoch,
        "execution_direction": operation.execution_direction.value,
        "bound_operations": list(operation.bound_operations),
        "axis_order_corrected": operation.axis_order_corrected,
        "area_of_use": (
            None
            if operation.area_of_use is None
            else {
                "name": operation.area_of_use.name,
                "west": operation.area_of_use.west,
                "south": operation.area_of_use.south,
                "east": operation.area_of_use.east,
                "north": operation.area_of_use.north,
            }
        ),
        "definition": json.loads(operation.projjson) if operation.projjson else None,
        "parts": [_operation_json_dict(part) for part in operation.parts],
    }
