"""Coordinate transformation with the geodetic guarantees this package exists for.

Public entry points:

* :func:`transform` -- transform points in one call.
* :class:`Transformation` -- resolve once, transform many times.
* :func:`available_operations` -- list every coordinate operation PROJ
  offers between two CRSs, to choose an operation from.
* :func:`combined` -- give a horizontal and a vertical operation together
  where they are not codes to join with ``+``.
* :func:`resolve_operation` -- read an operation reference into the operation
  it names or states, with the code it was given by.
* :class:`CoordinateReferenceSystem` -- resolve a CRS and read the axis roles
  and units the EPSG dataset declares for it.
* :func:`bound_crs` -- the CRS bound to a transformation, both named by
  identifier and checked to belong together.
* :func:`esri_definition` -- the ESRI WKT 1 Esri's projection engine data
  states for a CRS or transformation, as the database records it.
* :class:`TransformationResult` -- coordinates with the provenance that
  produced them.
* :func:`projection_factors` -- grid convergence and point scale factor of a
  map projection at given points.
* :mod:`geodetic_engine.geodesy.geometry` -- read, write and round geometries
  as WKT, WKB, EWKB, GeoJSON or Esri JSON; transform them with
  :meth:`Transformation.transform_geometry`.

Coordinate **values** are always ordered ``xy``: longitude before latitude,
easting before northing, then height. A CRS's EPSG-declared axis order is
reported separately, is often different, and is never silently reinterpreted.
Points are passed as plain lists, tuples or 2D numpy arrays -- there is no
coordinate wrapper type to construct first. A result's
:attr:`~TransformationResult.coordinates` behaves the same way on the way out
(indexing, iteration, equality), with
:class:`~geodetic_engine.geodesy.result.Coordinates`'s ``to_list()``,
``to_numpy()`` and ``to_dataframe()`` added for exporting it in a specific
format.

Example:
    >>> from geodetic_engine.geodesy import transform
    >>> result = transform(
    ...     "EPSG:4258", "EPSG:25832", [(10.7522, 59.9139)],
    ...     operation="EPSG:16032",
    ... )
    >>> result.operation.authority_code
    'EPSG:16032'
    >>> result.target_axes, result.coordinate_order
    (('E', 'N'), 'xy')
"""

from typing import TYPE_CHECKING, Any

# Loaded with the package, as before they moved to _referencing.
from geodetic_engine.geodesy import database as database
from geodetic_engine.geodesy import osdu_id as osdu_id
from geodetic_engine.geodesy.crs import (
    AxisSpec,
    CoordinateReferenceSystem,
    bound_crs,
)
from geodetic_engine.geodesy.errors import (
    AmbiguousOperationError,
    BallparkTransformationError,
    CoordinateOutOfRangeError,
    CRSNotFoundError,
    EsriDataUnavailableError,
    EsriDefinitionError,
    GeodesyError,
    GeometryError,
    GeometryValidityWarning,
    MissingCoordinateEpochError,
    MissingGridError,
    NoEsriDefinitionError,
    NotACRSError,
    NotAnOperationError,
    NotCollapsibleError,
    OperationNotAvailableError,
    OperationNotFoundError,
    TransformationFailedError,
    UnembeddableOperationError,
    UnresolvableCRSError,
    UnsupportedCRSError,
    UnsupportedEsriObjectError,
)
from geodetic_engine.geodesy.esri_wkt import EsriDefinition, esri_definition
from geodetic_engine.geodesy.factors import ProjectionFactors, projection_factors
from geodetic_engine.geodesy.operation import (
    AppliedOperation,
    AreaOfUse,
    CombinedOperation,
    GridUsage,
    OperationCandidate,
    OperationRequest,
    OperationRoute,
    OperationStep,
    ResolvedOperation,
    StatedOperation,
    combined,
    resolve_operation,
)
from geodetic_engine.geodesy.result import (
    ArrayTransformationResult,
    Coordinates,
    TransformationResult,
)
from geodetic_engine.geodesy.transformation import (
    Transformation,
    available_operations,
    transform,
)

if TYPE_CHECKING:
    from geodetic_engine.geodesy.geometry import cut_antimeridian as cut_antimeridian


def __getattr__(name: str) -> Any:
    """Load geometry helpers lazily so importing geodesy does not load shapely."""
    if name == "cut_antimeridian":
        from geodetic_engine.geodesy.geometry import cut_antimeridian

        return cut_antimeridian
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AmbiguousOperationError",
    "AppliedOperation",
    "AreaOfUse",
    "ArrayTransformationResult",
    "AxisSpec",
    "BallparkTransformationError",
    "CRSNotFoundError",
    "CombinedOperation",
    "CoordinateOutOfRangeError",
    "CoordinateReferenceSystem",
    "Coordinates",
    "EsriDataUnavailableError",
    "EsriDefinition",
    "EsriDefinitionError",
    "GeodesyError",
    "GeometryError",
    "GeometryValidityWarning",
    "GridUsage",
    "MissingCoordinateEpochError",
    "MissingGridError",
    "NoEsriDefinitionError",
    "NotACRSError",
    "NotAnOperationError",
    "NotCollapsibleError",
    "OperationCandidate",
    "OperationNotAvailableError",
    "OperationNotFoundError",
    "OperationRequest",
    "OperationRoute",
    "OperationStep",
    "ProjectionFactors",
    "ResolvedOperation",
    "StatedOperation",
    "Transformation",
    "TransformationFailedError",
    "TransformationResult",
    "UnembeddableOperationError",
    "UnresolvableCRSError",
    "UnsupportedCRSError",
    "UnsupportedEsriObjectError",
    "available_operations",
    "bound_crs",
    "combined",
    "cut_antimeridian",
    "esri_definition",
    "projection_factors",
    "resolve_operation",
    "transform",
]
