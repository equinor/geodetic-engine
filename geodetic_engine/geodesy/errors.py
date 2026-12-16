"""Exceptions raised while resolving or applying a coordinate transformation.

Every way a transformation can fail to be trustworthy gets its own type, so a
caller can tell "the grid is not installed" apart from "PROJ would only give me
a ballpark answer" apart from "the operation you asked for is not the one that
would be applied". None of these is recoverable by substituting a different
answer, so none of them is signalled by a return value.

Failures raised while building a custom proj.db are
:class:`~geodetic_engine.projdb.errors.ProjDbBuildError` instead. Both
hierarchies share :class:`~geodetic_engine.errors.GeodeticEngineError`.

:class:`GeodesyError`, :class:`UnembeddableOperationError` and
:class:`NotCollapsibleError` are defined in the private lower layer, which
raises them too, and are the same classes here.
"""

from geodetic_engine._referencing.errors import GeodesyError as GeodesyError
from geodetic_engine._referencing.errors import (
    NotCollapsibleError as NotCollapsibleError,
)
from geodetic_engine._referencing.errors import (
    UnembeddableOperationError as UnembeddableOperationError,
)


class UnresolvableCRSError(GeodesyError):
    """A CRS could not be constructed from the given input.

    An identifier, ``"AUTH:CODE"`` or an OSDU record id, is told further:
    :class:`CRSNotFoundError` for one that names nothing and
    :class:`NotACRSError` for one that names another kind of object.
    """


class CRSNotFoundError(UnresolvableCRSError):
    """An identifier given as a CRS names nothing in the active database.

    Raised for an authority code no object goes by, and for an OSDU record id
    the database does not record. An identifier that names another kind of
    object is :class:`NotACRSError` instead, so that a service can answer one
    with "not found" and the other with "bad request".
    """


class NotACRSError(UnresolvableCRSError):
    """An identifier given as a CRS names another kind of object.

    ``EPSG:1612`` names a transformation, as the id of an OSDU
    ``CoordinateTransformation`` record does. The message says what the
    identifier names.
    """


class UnsupportedCRSError(GeodesyError):
    """A CRS was resolved, but the requested computation does not apply to it.

    For example projection factors asked for in a geocentric, engineering or
    vertical CRS, which have no map projection to take them from.
    """


class BallparkTransformationError(GeodesyError):
    """The only path between the two CRSs is a ballpark approximation.

    Raised rather than returning the approximate coordinates. A ballpark result
    carries no usable accuracy statement, so a caller cannot tell how wrong it
    is, which is worse than having no answer at all.
    """


class OperationNotAvailableError(GeodesyError):
    """The requested EPSG coordinate operation cannot be applied to this pair.

    Raised instead of falling back to whichever operation PROJ would have
    chosen. Silently substituting an operation is how a caller ends up with
    coordinates that look right and are metres out.
    """


class OperationNotFoundError(OperationNotAvailableError):
    """An identifier given as a coordinate operation names nothing.

    Raised for an authority code no object in the active database goes by,
    and for an OSDU transformation record id it does not record. An identifier
    that names another kind of object is :class:`NotAnOperationError` instead.
    """


class NotAnOperationError(OperationNotAvailableError):
    """An identifier given as a coordinate operation names another kind of object.

    ``EPSG:23031`` names a CRS. The message says what the identifier names.
    """


class EsriDefinitionError(GeodesyError):
    """No ESRI WKT from Esri's projection engine data can be given.

    Raised by ``to_wkt()`` of a
    :class:`~geodetic_engine.geodesy.CoordinateReferenceSystem` or a
    :class:`~geodetic_engine.geodesy.ResolvedOperation` in an ESRI version, as
    one of the three below, so that a service can answer each its own way.
    """


class NoEsriDefinitionError(EsriDefinitionError):
    """Esri's data, as the database records it, defines nothing for this object.

    The identifier names nothing in the database, or a CRS or transformation
    Esri's release does not list: one of OSDU's own, or one PROJ has and the
    Esri release it took its objects from does not. A service answers it with
    "not found".
    """


class UnsupportedEsriObjectError(EsriDefinitionError):
    """The object is one ESRI WKT cannot state, or Esri's data defines none for.

    A CRS bound to a transformation, an engineering CRS, a conversion, a datum
    or anything else that is not a geographic, geocentric, projected, vertical
    or compound CRS, or a transformation; a chain or a method ``WKT1_ESRI``
    cannot state; or, for Esri's own text, a CRS resolved from no code or an
    operation that is not the one registered under its code. A service answers
    it with "bad request".
    """


class EsriDataUnavailableError(EsriDefinitionError):
    """The database records no Esri data, or cannot be read.

    Raised when Esri's own text, ``WKT1_ESRI_PE`` or ``WKT2_ESRI_PE``, is asked
    of a proj.db no build of this package recorded Esri's projection engine
    data in, such as PROJ's own. Nothing about the object asked for is known
    then.
    """


class AmbiguousOperationError(GeodesyError):
    """No operation was requested and more than one defensible choice exists.

    Raised when the transformation involves a datum change, where the choice of
    operation is a decision about accuracy and area of validity that this
    library will not make on the caller's behalf.
    """


class MissingGridError(GeodesyError):
    """The transformation needs a grid file that is not installed."""


class MissingCoordinateEpochError(GeodesyError):
    """A time-dependent transformation was asked for without a coordinate epoch.

    Raised when the operation actually reads the epoch: a deformation model, a
    point motion, or a Helmert with rates of change. Omitting it there would
    silently displace every result.

    A dynamic reference frame alone is not enough. EPSG declares WGS 72 dynamic,
    but the Helmert from it to WGS 84 gives the same coordinates at every epoch,
    and demanding one would block valid work without preventing any error.
    """


class TransformationFailedError(GeodesyError):
    """PROJ could not produce a finite result for one or more coordinates.

    Attributes:
        point: The index of the point that failed, counted from 0 in the batch
            or stream, or None when the failure is not one point's.
        detail: What is wrong with that point: the message without its
            ``point N`` prefix. The whole message when :attr:`point` is None.
    """

    def __init__(self, message: str, *, point: int | None = None) -> None:
        super().__init__(message if point is None else f"point {point} {message}")
        self.point = point
        self.detail = message


class CoordinateOutOfRangeError(TransformationFailedError):
    """An input coordinate is outside the range its axis can represent.

    Raised before PROJ is called, because PROJ's own message for this names
    neither the CRS, its units, nor the value order the number was read in --
    and the overwhelmingly common cause is passing projected coordinates in
    metres to a geographic CRS in degrees, or passing latitude first when this
    package reads values in ``xy`` order.

    A subclass of :class:`TransformationFailedError`, so code that already
    catches that keeps working.
    """


class GeometryError(GeodesyError, ValueError):
    """A geometry could not be read or written in the encoding asked for.

    For example WKT that does not parse, a curved geometry, which this package
    cannot transform, an SRID that names a different CRS than the one the
    geometry is transformed from, or EWKB asked for in a CRS without an
    integer code to write as its SRID. Failures transforming the coordinates
    themselves are :class:`TransformationFailedError`.
    """


class GeometryValidityWarning(UserWarning):
    """Rounding left a geometry invalid, for example a ring that collapsed.

    Rounding each coordinate keeps every vertex, so it can make a polygon
    self-intersect. Snapping to a grid with ``grid_size`` keeps it valid.
    """
