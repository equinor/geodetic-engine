"""A CRS as a horizontal part and a height, and the order their operations go in.

A compound CRS joins a horizontal CRS to a vertical one, and a geographic or
projected CRS of three dimensions joins a horizontal position to a height above
the ellipsoid. A datum change between two such CRSs is one operation for the
position and another for the height, each published between CRSs of its own:
ED50 to WGS 84 between two geographic CRSs, a geoid model between a geographic
3D CRS and a vertical one.

This module says what the parts of a CRS are, which part an operation changes,
and in which order the operations of a transformation run. It builds no
transformer: :mod:`geodetic_engine.geodesy.transformation` does, from the plan
made here.

Private to the package.
"""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from pyproj import CRS
from pyproj.crs import Datum as RegisteredDatum
from pyproj.crs import Ellipsoid
from pyproj.database import query_geodetic_crs_from_datum
from pyproj.enums import PJType
from pyproj.exceptions import CRSError

from geodetic_engine._referencing.database import DatabaseIdentity, database_identity
from geodetic_engine._referencing.projjson import operation_nodes
from geodetic_engine.geodesy.crs import CoordinateReferenceSystem
from geodetic_engine.geodesy.operation import _VISUALIZATION_SUFFIX

_GEOGRAPHIC = frozenset({"Geographic 2D CRS", "Geographic 3D CRS"})
_GEODETIC = _GEOGRAPHIC | {"Geocentric CRS"}
_PROJECTED = "Projected CRS"
_HORIZONTAL = frozenset({"Geographic 2D CRS", _PROJECTED})
_VERTICAL = "Vertical CRS"
_COMPOUND = "Compound CRS"
_ENSEMBLE = "Datum Ensemble"

# What PROJ writes at the ends of an operation between geographic CRSs: the
# axis order they declare, and their angular unit to and from radians.
_AXIS_SWAP = "proj=axisswap"
_HORIZONTAL_ORDERS = frozenset({"order=2,1", "order=2,1,3"})
_UNIT_CONVERSION = "proj=unitconvert"
_HORIZONTAL_UNITS = ("xy_in=", "xy_out=")
_NO_OPERATION = "proj=noop"

_TO_RADIANS = "proj=unitconvert xy_in=deg xy_out=rad"
_TO_DEGREES = "proj=unitconvert xy_in=rad xy_out=deg"
_DEPTH_ORDER = "order=1,2,-3"
_DEPTH = f"{_AXIS_SWAP} {_DEPTH_ORDER}"

# PROJ's steps that change the third value and read the first two, and its
# step of offsets, which changes all three.
_HEIGHT_STEPS = frozenset({"proj=vgridshift", "proj=vertoffset"})
_OFFSETS = "proj=geogoffset"
_HORIZONTAL_OFFSETS = ("dlat=", "dlon=")

# What two statements of one ellipsoid or prime meridian may differ by,
# relatively: WKT can round an inverse flattening to ten digits, and those of
# GRS 1980 and WGS 84 differ in the ninth.
_SAME_VALUE = 1e-9

# How many steps the search for the orders of a request's vertical operations
# takes before it is given up. Operations that connect in a line take a few
# each. Ones that connect the same heights have as many orders as they have
# permutations, of which none is the one meant.
_SEARCH_LIMIT = 10_000

_LONGITUDE_LATITUDE = {
    "subtype": "ellipsoidal",
    "axis": [
        {
            "name": "Geodetic longitude",
            "abbreviation": "Lon",
            "direction": "east",
            "unit": "degree",
        },
        {
            "name": "Geodetic latitude",
            "abbreviation": "Lat",
            "direction": "north",
            "unit": "degree",
        },
    ],
}


class AmbiguousOrder(Exception):
    """The vertical operations named have no one order to run in.

    Its text is the reason, to follow "but" in a message that says what was
    requested.
    """


@dataclass(frozen=True, slots=True)
class Datum:
    """A datum, as far as matching an operation to a CRS needs to know it.

    Attributes:
        name: Its name. For a CRS read from WKT1, which cannot state a datum
            ensemble, the name of the registered ensemble when the CRS is the
            registered one.
        members: The names of its realisations, when it is a datum ensemble.
        figure: The semi-major axis and inverse flattening of its ellipsoid,
            or None for a vertical datum.
        meridian: The longitude of its prime meridian, in degrees east of
            Greenwich.
    """

    name: str
    members: frozenset[str] = frozenset()
    figure: tuple[float, float] | None = None
    meridian: float = 0.0

    def equals(self, other: Datum) -> bool:
        """Whether both are one datum: one name, ellipsoid and prime meridian.

        The name alone does not say so. A CRS can state a datum of a
        registered name on another ellipsoid, or with another prime meridian,
        and what is published on the registered datum does not apply to it.
        """
        return self.name == other.name and self._measured_as(other)

    def within(self, other: Datum) -> bool:
        """Whether this datum is ``other``, or one of the realisations it groups.

        An operation published on a realisation of a datum ensemble applies
        to a CRS on the ensemble. The ensemble groups realisations that are
        not significantly different for its accuracy, and a CRS on it says no
        more than that its coordinates are on one of them: an operation on
        ETRS89-NOR [EUREF89] applies to a CRS on ETRS89, with no change of
        coordinates.

        The reverse does not hold. A CRS on a realisation says which one, and
        what an operation published on the ensemble gives is not known to be
        on it: PROJ registers a transformation from the ensemble to each
        realisation, with the ensemble's accuracy, which is to be named like
        any other. Nor are two realisations of one ensemble the same datum.
        """
        named = self.name == other.name or self.name in other.members
        return named and self._measured_as(other)

    def same_as(self, other: Datum) -> bool:
        """Whether one datum is the other, or a realisation the other groups.

        Either way round, which is what two operations ask of each other: a
        height one writes above the ellipsoid of a realisation is a height
        another reads above the ensemble's, with nothing a CRS states at
        stake. An operation and a CRS ask :meth:`within`.
        """
        return self.within(other) or other.within(self)

    def _measured_as(self, other: Datum) -> bool:
        """Whether both have one ellipsoid and one prime meridian."""
        return _same_figure(self.figure, other.figure) and math.isclose(
            self.meridian, other.meridian, rel_tol=_SAME_VALUE, abs_tol=_SAME_VALUE
        )


@dataclass(frozen=True, slots=True)
class Height:
    """What the third value of a position is measured from, and how.

    Attributes:
        datum: The vertical datum of a gravity-related height or depth, or the
            geodetic datum of the ellipsoid a height is measured above.
        ellipsoidal: Whether it is a height above the ellipsoid.
        metres: The length of its unit in metres.
        up: Whether it counts upwards. False for a depth.
        name: The name of the CRS that states it, for messages.
    """

    datum: Datum
    ellipsoidal: bool
    metres: float
    up: bool
    name: str

    def same_surface(self, other: Height) -> bool:
        """Whether both count from one surface, whatever their unit and direction.

        Between the heights of two operations; see :meth:`Datum.same_as`.
        """
        return self.ellipsoidal == other.ellipsoidal and self.datum.same_as(other.datum)

    def within(self, stated: Height) -> bool:
        """Whether this height, of an operation, is the one a CRS states.

        Counted from the same surface, or from a realisation of the datum
        ensemble the CRS is on; see :meth:`Datum.within`.
        """
        return self.ellipsoidal == stated.ellipsoidal and self.datum.within(
            stated.datum
        )

    @property
    def described(self) -> str:
        """The height as a message names it."""
        if self.ellipsoidal:
            return f"the height above the ellipsoid of {self.name!r}"
        return repr(self.name)


@dataclass(frozen=True, slots=True)
class Parts:
    """A CRS of three dimensions as a horizontal CRS and a height.

    Attributes:
        horizontal: The two-dimensional geographic or projected CRS.
        datum: The datum of ``horizontal``.
        height: What the third value is.
        geographic: The CRS of longitude and latitude in degrees on
            ``horizontal``'s datum, which is where a vertical operation reads
            its position.
    """

    horizontal: CoordinateReferenceSystem
    datum: Datum
    height: Height
    geographic: CRS


@dataclass(frozen=True, slots=True)
class VerticalOperation:
    """An operation that changes the height and leaves the position alone.

    Either between two vertical CRSs, or a geoid model between a geographic
    CRS, whose height is above the ellipsoid, and a vertical one.

    Attributes:
        key: Which of the requested operations it is, counted from 0.
        label: The operation as its request wrote it, for messages.
        reads: The height it reads when run forwards.
        writes: The height it writes when run forwards.
        position: The datum of the CRS its position is given in: the
            interpolation CRS it states, else the geographic CRS of a geoid
            model. None when it states none.
        steps: Its PROJ steps when run forwards, reading longitude and
            latitude in radians: without the axis order and angular unit of
            its own CRSs at either end.
        projected: The projected CRS its steps read easting and northing in
            instead, in metres, when that is the interpolation CRS it states.
    """

    key: int
    label: str
    reads: Height
    writes: Height
    position: Datum | None
    steps: tuple[str, ...]
    projected: CRS | None = None

    @property
    def keeps_position(self) -> bool:
        """Whether every step is known to leave the first two values as they are.

        Not so for a geoid model that is a Helmert transformation, as
        ``EPSG:10675``, BES2020 Saba to Saba height (1): its steps leave the
        position on another datum, of which a vertical CRS keeps nothing.
        """
        return all(_changes_height_alone(step.split()) for step in self.steps)

    @property
    def between_heights(self) -> bool:
        """Whether it runs between two vertical CRSs, with no geographic one.

        PROJ then writes it no steps for a CRS of its own, and its steps read
        longitude counted from Greenwich.
        """
        return not (self.reads.ellipsoidal or self.writes.ellipsoidal)


@dataclass(frozen=True, slots=True)
class VerticalStep:
    """A vertical operation and the direction it is run in."""

    operation: VerticalOperation
    inverse: bool

    @property
    def reads(self) -> Height:
        """The height the step reads, in the direction it is run."""
        return self.operation.writes if self.inverse else self.operation.reads

    @property
    def writes(self) -> Height:
        """The height the step writes, in the direction it is run."""
        return self.operation.reads if self.inverse else self.operation.writes


@dataclass(frozen=True, slots=True)
class Plan:
    """The order a transformation between two split CRSs runs in.

    Attributes:
        before: The vertical steps run at the position in the source CRS.
        crossing: The height the position changes CRS with.
        three_dimensional: Whether the position changes CRS in three
            dimensions, the height with it. Otherwise the height is carried.
        after: The vertical steps run at the position in the target CRS.
        arrives: The height after the position has changed CRS.
    """

    before: tuple[VerticalStep, ...]
    crossing: Height
    three_dimensional: bool
    after: tuple[VerticalStep, ...]
    arrives: Height


def datums(crs: CRS, *, vertical_ensembles: bool = False) -> tuple[Datum, ...]:
    """The datum of each CRS a CRS is built on, a compound CRS's parts in order.

    WKT1 cannot represent ensembles, and PROJ at times builds a CRS with a
    datum in an ensemble's place. A plain geodetic datum is read as a
    registered ensemble when it states that ensemble's identifier on the
    ensemble's ellipsoid, or when its geographic CRS is equivalent to a
    registry definition on the ensemble. A registry lookup only proposes a
    candidate; its confidence score does not establish equivalence. A name
    suffix is not evidence that two frames are interchangeable. See
    ``_datum``.

    pyproj reports no datum for a vertical CRS on a datum ensemble, such as
    DVR90 height or BI height, and by default it has none here either: the
    comparisons of whole CRSs that decide whether a request changes datum
    were written to that, and are left as they are.

    Args:
        crs: The CRS.
        vertical_ensembles: Whether to read the ensemble of such a vertical
            CRS from its own definition, with its realisations. An operation
            published to one of them applies to the CRS; see
            :meth:`Datum.within`.
    """
    found = []
    for part in crs.sub_crs_list or [crs]:
        datum = part.datum
        if datum is not None:
            found.append(_datum(part, datum))
        elif vertical_ensembles and part.type_name == _VERTICAL:
            ensemble = part.to_json_dict().get("datum_ensemble")
            if isinstance(ensemble, dict) and ensemble.get("name"):
                found.append(Datum(str(ensemble["name"]), _members(ensemble)))
    return tuple(found)


def split(crs: CoordinateReferenceSystem) -> Parts | None:
    """The horizontal CRS and the height of a CRS of three dimensions.

    Returns:
        The parts of a compound CRS of a geographic 2D or projected CRS and a
        vertical one, or of a geographic or projected CRS with a height above
        the ellipsoid. None for any other CRS, a bound one and a compound CRS
        with a bound part among them.
    """
    whole = crs.crs
    kind = whole.type_name
    height: Height | None
    if kind == _COMPOUND:
        components = whole.sub_crs_list
        if len(components) != 2:
            return None
        horizontal, vertical = components
        if horizontal.type_name not in _HORIZONTAL or vertical.type_name != _VERTICAL:
            return None
        height = _vertical_height(vertical)
    elif kind in ("Geographic 3D CRS", "Projected CRS") and len(whole.axis_info) == 3:
        horizontal = whole.to_2d()
        height = _ellipsoidal_height(whole)
    else:
        return None
    found = datums(horizontal)
    base = horizontal.geodetic_crs
    if (
        height is None
        or base is None
        or len(found) != 1
        or len(horizontal.axis_info) != 2
    ):
        return None
    return Parts(
        CoordinateReferenceSystem(horizontal, horizontal.srs),
        found[0],
        height,
        _longitude_latitude(base),
    )


def is_horizontal(source: CRS, target: CRS) -> bool:
    """Whether an operation between two CRSs changes the horizontal datum."""
    kinds = _GEODETIC | {_PROJECTED}
    return source.type_name in kinds and target.type_name in kinds


def position_datum(crs: CRS) -> Datum | None:
    """The datum a CRS gives a position on, in longitude and latitude or a map.

    Returns:
        None for a CRS that gives no position, as a vertical one, and for one
        whose datum cannot be read.
    """
    for part in crs.sub_crs_list or [crs]:
        if part.type_name != _VERTICAL and part.geodetic_crs is not None:
            found = datums(part)
            return found[0] if len(found) == 1 else None
    return None


def has_vertical(crs: CRS) -> bool:
    """Whether a CRS is a vertical CRS, or a compound CRS with one."""
    return any(part.type_name == _VERTICAL for part in crs.sub_crs_list or [crs])


def namesakes(first: Sequence[Datum], second: Sequence[Datum]) -> tuple[str, ...]:
    """The names two CRSs both give a datum, where it is not one datum.

    One name on two ellipsoids, or with two prime meridians; see
    :meth:`Datum.equals`.

    Args:
        first: The datums of one CRS, as :func:`datums` reads them.
        second: Those of the other.
    """
    return tuple(
        sorted(
            {
                mine.name
                for mine in first
                for other in second
                if mine.name == other.name and not mine.equals(other)
            }
        )
    )


def vertical_operation(
    key: int,
    label: str,
    source: CRS,
    target: CRS,
    definition: object,
    steps: Sequence[str],
) -> VerticalOperation | None:
    """Read an operation between two CRSs as one that changes the height alone.

    Args:
        key: Which of the requested operations it is.
        label: The operation as its request wrote it.
        source: The CRS the operation runs from.
        target: The CRS the operation runs to.
        definition: The operation's PROJJSON, for its interpolation CRS.
        steps: The operation's PROJ steps.

    Returns:
        The operation, or None when it is not a vertical operation, or is one
        of a shape that cannot be placed in a chain: positions it reads in
        more than one CRS, or in one that is neither geographic nor projected
        in metres, or steps for its horizontal axes other than an axis order
        and an angular unit at either end. None as well for an operation
        published into a compound CRS with a step that is not known to leave
        the position as it is, such as the latitude and longitude offsets of
        "Geographic2D with Height Offsets": the position it gives is then
        part of what it does, and a chain would put the position back.
    """
    reads, writes = _end_height(source, target), _end_height(target, source)
    if reads is None or writes is None or (reads.ellipsoidal and writes.ellipsoidal):
        return None
    stated = _interpolation(definition)
    if len(stated) > 1:
        return None
    position: Datum | None = None
    projected: CRS | None = None
    if stated:
        found = datums(stated[0])
        if len(found) != 1:
            return None
        position = found[0]
        if stated[0].type_name == _PROJECTED:
            if any(axis.unit_conversion_factor != 1.0 for axis in stated[0].axis_info):
                return None
            projected = stated[0]
        elif stated[0].type_name not in _GEOGRAPHIC:
            return None
    elif reads.ellipsoidal:
        position = reads.datum
    elif writes.ellipsoidal:
        position = writes.datum
    core = _vertical_core(steps)
    if core is None:
        return None
    # An operation to a vertical CRS gives a height and no position, whatever
    # its steps do on the way. One into a compound CRS gives both.
    if _COMPOUND in (source.type_name, target.type_name) and not all(
        _changes_height_alone(step.split()) for step in core
    ):
        return None
    return VerticalOperation(key, label, reads, writes, position, core, projected)


def plan(
    source: Parts, target: Parts, operations: Sequence[VerticalOperation]
) -> Plan | None:
    """Order the vertical operations around the change of horizontal CRS.

    Every operation is run once, forwards or in reverse, on a height it reads,
    at a position on the datum it reads positions on: before the position
    changes CRS when that is the source's datum, after when it is the
    target's. The height then has to arrive as the target's. An operation
    published on a realisation of a datum ensemble reads what a CRS on the
    ensemble states, and writes it, but not the reverse; see
    :meth:`Datum.within`.

    The position changes CRS in two dimensions with a gravity-related height
    or depth, which is carried, and with a height above the ellipsoid that is
    already above the target's. A height above the source's ellipsoid changes
    CRS with the position, in three dimensions.

    Where more than one order does this, the one preferred hands every height
    over under the name of its own datum. That settles the direction of a
    transformation between a datum ensemble and one of its realisations,
    which reads the height at either of its ends as the other: it runs from
    the one the height is on.

    Then each operation that states no datum for its position is put on the
    side of the height it reads as registered: forwards before the position
    changes CRS, in reverse after. That is an offset, which reads no
    position, and a grid published without an interpolation CRS, such as
    VERTCON's, which is then read at the position its source height comes
    with. Both preferences read the same for an order and for its reverse, so
    reversing the CRSs reverses the order, and a transformation and its
    reverse undo each other.

    Orders still equal are one order where they run the same operations in
    the same directions and differ only in the side of an operation whose
    position is the same on either: between CRSs on one horizontal datum,
    and for an operation on a realisation of a datum ensemble between a CRS
    on the ensemble and one on the realisation. The operation then runs
    before the position changes CRS. Any other difference changes the result,
    and nothing here says which order was meant.

    Returns:
        The plan, or None when no order takes the source's height to the
        target's.

    Raises:
        AmbiguousOrder: If orders equally preferred give different results:
            they run the operations in another sequence, or put one that
            states no datum for its position on the other side of a change
            of horizontal datum. Or if the operations have more orders than
            are tried.
    """
    moves = not source.datum.equals(target.datum)
    least: tuple[int, int] | None = None
    best: list[Plan] = []
    for found in _plans(source, target, operations):
        misplaced = sum(
            1 for step in found.before if _states_no_position(step) and step.inverse
        ) + sum(
            1 for step in found.after if _states_no_position(step) and not step.inverse
        )
        cost = (_renamed(found, source, target), misplaced if moves else 0)
        if least is None or cost < least:
            least, best = cost, [found]
        elif cost == least:
            best.append(found)
    if not best:
        return None
    sequences = {_sequence(found): found for found in best}
    if len(sequences) > 1:
        first, second = list(sequences.values())[:2]
        raise AmbiguousOrder(
            f"they take the height from {source.height.described} to "
            f"{target.height.described} in more than one way, to different "
            f"results: {_described(first)}; or {_described(second)}. Name "
            "operations that take it there in one way only"
        )
    if moves:
        sides = [
            {step.operation.key for step in found.before if _states_no_position(step)}
            for found in best
        ]
        undecided = set[int]().union(*sides) - sides[0].intersection(*sides)
        if undecided:
            labels = [
                operation.label
                for operation in operations
                if operation.key in undecided
            ]
            one = len(labels) == 1
            raise AmbiguousOrder(
                f"{' and '.join(labels)} {'states' if one else 'state'} no datum "
                f"for {'its position' if one else 'their positions'}, and "
                f"{'belongs' if one else 'belong'} before the position changes "
                "datum as much as after it, to different results. Apply the "
                "vertical operations in a transformation of their own, between "
                "CRSs on one horizontal datum, and change the horizontal datum "
                "in another"
            )
    return min(best, key=lambda found: len(found.after))


def gap(source: Parts, target: Parts, operations: Sequence[VerticalOperation]) -> str:
    """Why no plan takes the source's height to the target's, for a message."""
    start, end = source.height, target.height
    if not operations:
        change = (
            "which takes a geoid model that was not named"
            if start.ellipsoidal != end.ellipsoidal
            else "a change of vertical datum that no operation named makes"
        )
        return (
            f"the height changes from {start.described} to {end.described}, "
            f"{change}; name the vertical operation as well"
        )
    described = "; ".join(
        f"{operation.label} runs between {operation.reads.described} and "
        f"{operation.writes.described}"
        + (
            ""
            if operation.position is None
            else f", at a position on {operation.position.name!r}"
        )
        for operation in operations
    )
    elsewhere = [
        (operation.label, position)
        for operation in operations
        if (position := operation.position) is not None
        and not position.within(source.datum)
        and not position.within(target.datum)
    ]
    advice = ""
    if elsewhere:
        labels = ", ".join(label for label, _ in elsewhere)
        reads = "reads its position" if len(elsewhere) == 1 else "read their positions"
        advice = (
            f". Neither CRS is on the datum {labels} {reads} on, "
            "and a vertical operation is applied at a position in the source "
            "CRS or in the target CRS: transform to a CRS on that datum first, "
            "and on from it in a second transformation"
        )
        namesakes = sorted(
            {position.name for _, position in elsewhere}
            & {source.datum.name, target.datum.name}
        )
        if namesakes:
            advice += (
                f". A CRS here states {' and '.join(map(repr, namesakes))} on "
                "another ellipsoid, or with another prime meridian, than the "
                "operation does, which makes it another datum"
            )
    return (
        f"no order of the vertical operations named takes the height from "
        f"{start.described}, at a position on {source.datum.name!r}, to "
        f"{end.described}, at a position on {target.datum.name!r}: {described}"
        f"{advice}"
    )


def height_steps(current: Height, wanted: Height) -> tuple[str, ...]:
    """PROJ steps that restate a height in another unit and direction.

    Both count from the same surface; see :meth:`Height.same_surface`.
    """
    steps = []
    if current.metres != wanted.metres:
        steps.append(
            f"{_UNIT_CONVERSION} z_in={current.metres!r} z_out={wanted.metres!r}"
        )
    if current.up != wanted.up:
        steps.append(_DEPTH)
    return tuple(steps)


def metres_up(height: Height) -> Height:
    """The same height in metres, counted upwards."""
    return Height(height.datum, height.ellipsoidal, 1.0, True, height.name)


def to_radians(steps: Sequence[str]) -> tuple[str, ...]:
    """End a conversion to longitude and latitude in degrees in radians instead.

    Args:
        steps: The PROJ steps of a conversion that writes longitude and
            latitude in degrees.

    Returns:
        The steps, writing radians, which is what PROJ's own steps read.
    """
    kept = list(without_no_operation(steps))
    if kept and kept[-1] == _TO_DEGREES:
        return tuple(kept[:-1])
    return (*kept, _TO_RADIANS)


def without_no_operation(steps: Sequence[str]) -> tuple[str, ...]:
    """PROJ steps without those PROJ writes where there is nothing to do."""
    return tuple(step for step in steps if _NO_OPERATION not in step.split())


def from_greenwich(meridian: float) -> str:
    """The PROJ step that counts a longitude in radians from Greenwich.

    Args:
        meridian: The prime meridian the longitude is counted from, in
            degrees east of Greenwich.
    """
    # PROJ's longlat needs an ellipsoid and does nothing with it.
    return f"inv proj=longlat ellps=WGS84 pm={meridian!r}"


def on_datum_of(crs: CRS, other: CRS) -> CRS | None:
    """An operation's CRS restated on the datum ensemble a caller's CRS is on.

    For an operation published on a realisation and a CRS on the ensemble the
    realisation belongs to: see :meth:`Datum.within`. The conversions between
    the operation's CRS and the caller's then stay on one datum, which is
    PROJ's to build, without PROJ choosing a transformation between the two.

    Args:
        crs: The CRS the operation is published from or to.
        other: The caller's CRS.

    Returns:
        The CRS with its coordinates unchanged, or None unless ``crs`` is on
        a realisation of the ensemble that ``other`` is on: a geographic or
        geocentric CRS, or a vertical one where ``other`` is vertical too.
    """
    vertical = crs.type_name == _VERTICAL and other.type_name == _VERTICAL
    if not vertical and crs.type_name not in _GEODETIC:
        return None
    frame = other if vertical else other.geodetic_crs
    found = datums(crs, vertical_ensembles=vertical)
    others = datums(other, vertical_ensembles=vertical)
    if frame is None or len(found) != 1 or len(others) != 1:
        return None
    mine, theirs = found[0], others[0]
    if mine.equals(theirs) or not mine.within(theirs):
        return None
    node = crs.to_json_dict()
    stated = frame.to_json_dict()
    for key in ("datum", "datum_ensemble"):
        node.pop(key, None)
        if key in stated:
            node[key] = stated[key]
    node.pop("id", None)
    try:
        return CRS.from_json_dict(node)
    except CRSError:
        return None


def _longitude_latitude(base: CRS) -> CRS:
    """A geographic CRS with longitude and latitude in degrees for its axes."""
    node = base.to_2d().to_json_dict()
    node.pop("id", None)
    node["coordinate_system"] = _LONGITUDE_LATITUDE
    return CRS.from_json_dict(node)


def projected_on(projected: CRS, geographic: CRS) -> CRS:
    """The projection a vertical operation interpolates in, on a position's datum.

    The operation's own projected CRS may be on a realisation of the datum
    ensemble the position is on; see :meth:`Datum.within`. Stated on the
    position's datum, the way there is a conversion, without PROJ choosing a
    transformation between the two.

    Args:
        projected: The projected CRS the operation states.
        geographic: A geographic CRS on the datum the position is on.
    """
    node = projected.to_json_dict()
    base = node.get("base_crs")
    stated = geographic.to_json_dict()
    if isinstance(base, dict):
        for key in ("datum", "datum_ensemble"):
            base.pop(key, None)
            if key in stated:
                base[key] = stated[key]
        base.pop("id", None)
    node.pop("id", None)
    return CRS.from_json_dict(node)


def _datum(part: CRS, datum: Any) -> Datum:
    """The datum of a single CRS, a WKT1 one read as its registered ensemble.

    WKT1 cannot state an ensemble, and PROJ at times builds a CRS with a
    datum in the ensemble's place; see ``_ensemble_under``. Either way a
    plain datum is read as a registered ensemble only on evidence: its own
    identifier, or a geographic CRS registered on the ensemble that the
    CRS's own is equivalent to. PROJ's identification of the CRS proposes
    one, and so does the registry under the datum's name.
    """
    ellipsoid = part.ellipsoid
    figure = (
        None
        if ellipsoid is None
        else (float(ellipsoid.semi_major_metre), float(ellipsoid.inverse_flattening))
    )
    found = _ensemble_under(datum, figure)
    geographic = part.geodetic_crs
    plain = found is None and datum.type_name == "Geodetic Reference Frame"
    if plain and geographic is not None and geographic.is_geographic:
        horizontal = geographic.to_2d()
        if identified := horizontal.to_authority(auth_name="EPSG", min_confidence=0):
            listed = CRS.from_authority(*identified)
            registered = listed.to_2d()
            # Of the CRS as listed: reduced to two dimensions, its datum no
            # longer states the identifier ``_ensemble_under`` reads.
            ensemble = listed.datum
            stated = (
                None
                if ensemble is None
                else (str(ensemble.name), _members(ensemble.to_json_dict()))
                if ensemble.type_name == _ENSEMBLE
                else _ensemble_under(ensemble, figure)
            )
            if stated is not None and horizontal.equals(
                registered, ignore_axis_order=True
            ):
                found = stated
        if found is None:
            found = _ensemble_named(horizontal, datum, figure)
    if found is None:
        found = (
            str(datum.name),
            _members(datum.to_json_dict())
            if datum.type_name == _ENSEMBLE
            else frozenset(),
        )
    return Datum(*found, figure, _meridian(part))


def _meridian(part: CRS) -> float:
    """The longitude of a CRS's prime meridian, in degrees east of Greenwich."""
    meridian = part.prime_meridian
    # pyproj answers None or False for a CRS that has none, as a vertical one.
    if not meridian:
        return 0.0
    return math.degrees(
        float(meridian.longitude) * float(meridian.unit_conversion_factor)
    )


def _ensemble_under(
    datum: Any, figure: tuple[float, float] | None
) -> tuple[str, frozenset[str]] | None:
    """The ensemble the registry defines under a plain datum's own identifier.

    PROJ workaround. Once PROJ has identified a CRS on a datum ensemble that
    it had not yet built from the registry, as one stated in PROJJSON, it
    builds every later CRS on that ensemble with a datum in its place: of
    the ensemble's name without "ensemble", with the ensemble's identifier
    and without its members. EPSG:4258 is then on "European Terrestrial
    Reference System 1989", and no operation on a realisation of ETRS89 is
    known to apply to it. The registry still answers for the identifier, so
    it is asked, and believed where the ellipsoid is the datum's own. See
    "PROJ turns a datum ensemble into a datum" in ``docs/workarounds.md``.

    Returns:
        The ensemble's name and the names of its realisations, or None when
        the datum is an ensemble already, states no identifier, or states
        one the registry does not define as an ensemble on its ellipsoid.
    """
    if datum.type_name == _ENSEMBLE:
        return None
    identifier = _identifier(datum)
    if identifier is None:
        return None
    registered = _registered_ensemble(*identifier, database_identity())
    if registered is None or not _same_figure(registered[2], figure):
        return None
    return registered[0], registered[1]


def _ensemble_named(
    horizontal: CRS, datum: Any, figure: tuple[float, float] | None
) -> tuple[str, frozenset[str]] | None:
    """The ensemble the registry lists under a plain datum's name, if it is that.

    For a datum that states no identifier, on a CRS that PROJ identifies as
    nothing or as another: the ends of an operation, whose axes PROJ has put
    in another order, come so, and with PROJ's datum in the ensemble's place
    where PROJ built them in that state (see ``_ensemble_under``).

    The name is not the evidence. It proposes the ensemble, as PROJ's
    identification proposes a CRS, and the datum is read as that ensemble
    only where its CRS is equivalent to a geographic CRS registered on it.

    Args:
        horizontal: The geographic 2D CRS on the datum.
        datum: The datum, which is no ensemble.
        figure: Its ellipsoid's semi-major axis and inverse flattening.
    """
    identity = database_identity()
    identifier = _listed_under(str(datum.name), identity)
    if identifier is None:
        return None
    registered = _registered_ensemble(*identifier, identity)
    if registered is None or not _same_figure(registered[2], figure):
        return None
    for candidate in query_geodetic_crs_from_datum(
        None, *identifier, PJType.GEOGRAPHIC_2D_CRS
    ):
        if horizontal.equals(candidate, ignore_axis_order=True):
            return registered[0], registered[1]
    return None


def _identifier(datum: Any) -> tuple[str, str] | None:
    """The authority and code a datum states for itself."""
    stated = datum.to_json_dict().get("id")
    if not isinstance(stated, dict):
        return None
    return str(stated.get("authority")), str(stated.get("code"))


@lru_cache(maxsize=512)
def _listed_under(name: str, identity: DatabaseIdentity) -> tuple[str, str] | None:
    """The identifier of the datum or ensemble the registry lists under a name."""
    try:
        return _identifier(RegisteredDatum.from_name(name))
    except CRSError:
        return None


@lru_cache(maxsize=256)
def _registered_ensemble(
    authority: str, code: str, identity: DatabaseIdentity
) -> tuple[str, frozenset[str], tuple[float, float] | None] | None:
    """A registered datum ensemble's name, realisations and ellipsoid.

    None for a code that is no datum ensemble in the active database, which
    ``identity`` keys the answer to.
    """
    try:
        registered = RegisteredDatum.from_authority(authority, code)
    except CRSError:
        return None
    if registered.type_name != _ENSEMBLE:
        return None
    stated = registered.to_json_dict()
    figure: tuple[float, float] | None = None
    # pyproj reports no ellipsoid for an ensemble, which states one itself.
    if isinstance(stated.get("ellipsoid"), dict):
        try:
            ellipsoid = Ellipsoid.from_json_dict(
                {"type": "Ellipsoid", **stated["ellipsoid"]}
            )
        except CRSError:
            return None
        figure = (
            float(ellipsoid.semi_major_metre),
            float(ellipsoid.inverse_flattening),
        )
    return str(registered.name), _members(stated), figure


def _members(ensemble: dict[str, Any]) -> frozenset[str]:
    """The names of the realisations a datum ensemble's PROJJSON lists."""
    return frozenset(
        str(member["name"])
        for member in ensemble.get("members", ())
        if isinstance(member, dict) and "name" in member
    )


def _same_figure(
    first: tuple[float, float] | None, second: tuple[float, float] | None
) -> bool:
    """Whether two datums are on one ellipsoid, as far as either states one."""
    if first is None or second is None:
        return first is second
    return all(
        math.isclose(one, other, rel_tol=_SAME_VALUE, abs_tol=0.0)
        for one, other in zip(first, second, strict=True)
    )


def _vertical_height(crs: CRS) -> Height | None:
    """The height or depth a vertical CRS states."""
    found = datums(crs, vertical_ensembles=True)
    if len(found) != 1 or len(crs.axis_info) != 1:
        return None
    axis = crs.axis_info[0]
    return Height(
        found[0],
        ellipsoidal=False,
        metres=float(axis.unit_conversion_factor),
        up=axis.direction.lower() != "down",
        name=_name(crs),
    )


def _ellipsoidal_height(crs: CRS) -> Height | None:
    """The height above the ellipsoid of a geographic or projected CRS.

    In metres and upwards for a CRS of two dimensions, which is how an
    operation published from a geographic 2D CRS to a height reads it.
    """
    found = datums(crs)
    if len(found) != 1:
        return None
    axes = crs.axis_info
    metres, up = 1.0, True
    if len(axes) == 3:
        metres = float(axes[2].unit_conversion_factor)
        up = axes[2].direction.lower() != "down"
    return Height(found[0], ellipsoidal=True, metres=metres, up=up, name=_name(crs))


def _name(crs: CRS) -> str:
    """A CRS's name, without what PROJ appends when it normalises axis order."""
    return str(crs.name).removesuffix(_VISUALIZATION_SUFFIX)


def _end_height(crs: CRS, other: CRS) -> Height | None:
    """The height an operation reads or writes at one of its CRSs.

    A geoid model is also published from a geographic 3D CRS into the compound
    CRS of its own geographic 2D CRS and the vertical one, where the height is
    the compound CRS's.
    """
    kind = crs.type_name
    if kind == _VERTICAL:
        return _vertical_height(crs)
    if kind in _GEOGRAPHIC:
        return _ellipsoidal_height(crs)
    if kind == _COMPOUND and other.type_name in _GEOGRAPHIC:
        components = crs.sub_crs_list
        if (
            len(components) == 2
            and components[0].type_name == "Geographic 2D CRS"
            and components[1].type_name == _VERTICAL
            and datums(components[0]) == datums(other)
        ):
            return _vertical_height(components[1])
    return None


def _interpolation(definition: object) -> list[CRS]:
    """The interpolation CRSs an operation states, each once.

    Geographic ones are one where they are on one datum, whatever their axes:
    the operation's steps read radians from either. A projected one is its
    own projection.
    """
    found: list[CRS] = []
    for node in operation_nodes(definition):
        stated = node.get("interpolation_crs")
        if not isinstance(stated, dict):
            continue
        try:
            interpolation = CRS.from_json_dict(stated)
        except CRSError:
            continue
        if not any(_one_interpolation(interpolation, other) for other in found):
            found.append(interpolation)
    return found


def _one_interpolation(first: CRS, second: CRS) -> bool:
    if _PROJECTED in (first.type_name, second.type_name):
        return bool(first == second)
    return datums(first) == datums(second)


def _vertical_core(steps: Sequence[str]) -> tuple[str, ...] | None:
    """A vertical operation's steps without those for its horizontal axes.

    PROJ writes an operation from a geographic CRS with that CRS's axis order
    and angular unit at both ends, and an operation between two vertical CRSs
    with neither. Stripped of them, both read longitude and latitude in
    radians, as PROJ's own steps do, and can be placed after any conversion
    that writes those.

    Returns:
        The steps, or None when a step for the horizontal axes is left among
        them, which is a shape this package does not recognise.
    """
    core = [step.split() for step in steps if _NO_OPERATION not in step.split()]
    for end in (0, -1):
        while core:
            stripped = _without_horizontal(core[end])
            if stripped == core[end]:
                break
            if stripped:
                core[end] = stripped
                break
            del core[end]
    if any(_without_horizontal(step) != step for step in core):
        return None
    return tuple(" ".join(step) for step in core)


def _without_horizontal(step: list[str]) -> list[str]:
    """A step without what it does to the horizontal axes; empty if nothing is left."""
    if _AXIS_SWAP in step:
        return [] if _HORIZONTAL_ORDERS.intersection(step) else step
    if _UNIT_CONVERSION in step:
        kept = [token for token in step if not token.startswith(_HORIZONTAL_UNITS)]
        if kept == step:
            return step
        vertical = any(token.startswith(("z_in=", "z_out=")) for token in kept)
        return kept if vertical else []
    return step


def _changes_height_alone(step: list[str]) -> bool:
    """Whether a step is known to leave the first two values as they are."""
    if _HEIGHT_STEPS.intersection(step):
        return True
    if _OFFSETS in step:
        return all(
            float(token.partition("=")[2]) == 0.0
            for token in step
            if token.startswith(_HORIZONTAL_OFFSETS)
        )
    if _AXIS_SWAP in step:
        return _DEPTH_ORDER in step
    if _UNIT_CONVERSION in step:
        return not any(token.startswith(_HORIZONTAL_UNITS) for token in step)
    return False


def _states_no_position(step: VerticalStep) -> bool:
    return step.operation.position is None


def _sequence(found: Plan) -> tuple[tuple[int, bool], ...]:
    """The operations a plan runs and their directions, in the order run."""
    return tuple(
        (step.operation.key, step.inverse) for step in (*found.before, *found.after)
    )


def _described(found: Plan) -> str:
    """The operations a plan runs, in order, for a message."""
    return ", then ".join(
        f"{step.operation.label}{' in reverse' if step.inverse else ''}"
        for step in (*found.before, *found.after)
    )


def _renamed(found: Plan, source: Parts, target: Parts) -> int:
    """How often a plan hands a height over as one on another datum.

    From the source CRS to the first operation, from each operation to the
    next, into a change of datum the height makes with the position, and
    from the last operation to the target CRS: a height on a realisation of
    a datum ensemble read as one on the ensemble, or the reverse. A plan and
    its reverse hand over the same heights, and count the same.
    """
    count = 0
    height = source.height
    for step in found.before:
        count += not step.reads.datum.equals(height.datum)
        height = step.writes
    if found.three_dimensional:
        count += not height.datum.equals(source.datum)
    # Carried, the height is handed to no one across the change of CRS.
    height = found.arrives
    for step in found.after:
        count += not step.reads.datum.equals(height.datum)
        height = step.writes
    return count + (not height.datum.equals(target.height.datum))


def _plans(
    source: Parts, target: Parts, operations: Sequence[VerticalOperation]
) -> Iterator[Plan]:
    """Every order of the operations that takes the source's height to the target's.

    Raises:
        AmbiguousOrder: If there are more orders to try than ``_SEARCH_LIMIT``.
    """
    tried = 0

    def search(
        height: Height,
        stated: bool,
        remaining: tuple[VerticalOperation, ...],
        before: tuple[VerticalStep, ...],
        crossed: tuple[Height, bool, Height] | None = None,
        after: tuple[VerticalStep, ...] = (),
    ) -> Iterator[Plan]:
        """Every order of the remaining operations that takes the height across.

        ``stated`` says whether ``height`` is as a CRS states it, rather than
        as an operation wrote it: the source's, or one that changed datum
        with the position, which is then the target's. ``crossed`` holds the
        height the position changed CRS with, whether it did so in three
        dimensions, and the height it arrived with, once it has.
        """
        nonlocal tried
        tried += 1
        if tried > _SEARCH_LIMIT:
            raise AmbiguousOrder(
                "they can be put in more orders than are tried. Name fewer "
                "vertical operations, or apply them in more than one "
                "transformation"
            )
        if crossed is None:
            arrival = _cross(height, source, target)
            if arrival is not None:
                arrived, with_position = arrival
                yield from search(
                    arrived,
                    stated or with_position,
                    remaining,
                    before,
                    (height, with_position, arrived),
                )
        elif not remaining:
            if _arrives(height, stated, target.height):
                yield Plan(before, crossed[0], crossed[1], after, crossed[2])
            return
        side = source if crossed is None else target
        for index, operation in enumerate(remaining):
            position = operation.position
            if position is not None and not position.within(side.datum):
                continue
            rest = (*remaining[:index], *remaining[index + 1 :])
            for inverse in (False, True):
                step = VerticalStep(operation, inverse)
                reads = step.reads
                if not (reads.within(height) if stated else reads.same_surface(height)):
                    continue
                if crossed is None:
                    yield from search(step.writes, False, rest, (*before, step))
                else:
                    yield from search(
                        step.writes, False, rest, before, crossed, (*after, step)
                    )

    yield from search(source.height, True, tuple(operations), ())


def _arrives(height: Height, stated: bool, wanted: Height) -> bool:
    """Whether a height is the one the target CRS states, unit and direction apart.

    One that no operation wrote is still what a CRS stated, and has to count
    from the very surface the target's counts from.
    """
    if not stated:
        return height.within(wanted)
    return height.ellipsoidal == wanted.ellipsoidal and height.datum.equals(
        wanted.datum
    )


def _cross(height: Height, source: Parts, target: Parts) -> tuple[Height, bool] | None:
    """The height after the position changes CRS, and whether it changed with it.

    A gravity-related height is carried. So is a height above the target's
    ellipsoid, and one above the ellipsoid of a realisation of the datum
    ensemble the target is on. A height above the source's ellipsoid, or that
    of a realisation of the ensemble the source is on, changes datum with the
    position.

    The source's own datum is asked first. Between a CRS on a datum ensemble
    and one on a realisation of it, a height above the source's ellipsoid is
    then not taken to be above the target's as it stands: going from one to
    the other is an operation, which is named, and the height goes through
    it with the position.

    Returns:
        None for a height above an ellipsoid that is neither CRS's.
    """
    if not height.ellipsoidal:
        return height, False
    datum = height.datum
    if datum.equals(target.datum):
        return height, False
    if not datum.equals(source.datum) and datum.within(target.datum):
        return height, False
    if datum.within(source.datum):
        name = target.horizontal.name
        return Height(target.datum, True, metres=1.0, up=True, name=name), True
    return None
