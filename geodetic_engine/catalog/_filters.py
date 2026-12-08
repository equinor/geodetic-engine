"""Reading and checking the filters every listing function shares.

Every filter is checked when the listing function is called, so a malformed
one fails at the call that gave it, not at the first use of the listing.
:func:`passing` then applies them, to a whole database at once where it can.
"""

from __future__ import annotations

import math
import re
import sys
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from typing import Any, NamedTuple, cast
from urllib.parse import unquote

import numpy as np
from numpy.typing import NDArray
from pyproj.aoi import AreaOfInterest, BBox
from pyproj.aoi import AreaOfUse as PyprojAreaOfUse

from geodetic_engine._referencing.database import DatabaseIdentity, identified_object
from geodetic_engine._referencing.osdu_id import (
    SCHEME as OSDU_SCHEME,
)
from geodetic_engine._referencing.osdu_id import (
    UNIT_ENTITY,
    OsduId,
    parse_osdu_id,
    parse_unit_id,
)
from geodetic_engine.catalog import _registry
from geodetic_engine.catalog._entry import ObjectRef, RegistryEntry
from geodetic_engine.catalog.errors import InvalidFilterError, UnknownAuthorityError
from geodetic_engine.geodesy import AreaOfUse

type TextFilter = str | re.Pattern[str]
"""Free text: a case-insensitive substring, or a pattern to ``search()`` with."""

type ReferenceFilter = (
    str
    | int
    | ObjectRef
    | RegistryEntry
    | Iterable[str | int | ObjectRef | RegistryEntry]
)
"""One object or several: ``"AUTH:CODE"``, a bare code, an entry, an
:class:`ObjectRef`, or a name or alias."""

type AreaFilter = (
    tuple[float, float, float, float]
    | AreaOfInterest
    | AreaOfUse
    | PyprojAreaOfUse
    | BBox
)
"""``(west, south, east, north)`` in degrees, or a pyproj or geodesy box."""

type RangeFilter = float | tuple[float | None, float | None]
"""One number, matched exactly, or ``(low, high)`` with None for an open end."""

type Reference = str | int | ObjectRef | RegistryEntry
type Bounds = tuple[float, float, float, float]
# (auth_name case folded, code): authorities are matched without case.
type Folded = tuple[str, str]

# OSDU UnitOfMeasure record codes (Energistics UOM symbols, decoded from the
# record ID, so "ft%5BUS%5D" reads as "ft[US]"), mapped by hand to the EPSG
# units they denote. The official OSDU CRS catalogue states each symbol it
# uses for an axis on EPSG CRSs with these units. "dega" maps to both EPSG
# degree units, and "gon" to EPSG's grad as well as its deprecated gon, which
# no CRS uses. "ftUS" is kept as an alias of "ft[US]". A symbol not listed
# resolves to nothing, so a unit filter naming it raises InvalidFilterError.
_OSDU_UNITS = {
    "m": ("9001",),
    "km": ("9036",),
    "cm": ("1033",),
    "mm": ("1025",),
    "ft": ("9002",),
    "ft[US]": ("9003",),
    "ftUS": ("9003",),
    "ft[Se]": ("9041",),
    "ft[GC]": ("9094",),
    "link[Cla]": ("9039",),
    "rad": ("9101",),
    "dega": ("9102", "9122"),
    "gon": ("9105", "9106"),
}


def given[T](value: T) -> T:
    """An iterable filter value as a tuple, so that it can be read twice."""
    if value is None or isinstance(
        value, (str, bytes, int, float, ObjectRef, RegistryEntry, re.Pattern, Mapping)
    ):
        return value
    if isinstance(value, Iterable):
        return cast("T", tuple(value))
    return value


def folded(auth_name: str, code: str) -> Folded:
    """An authority code as filters compare it."""
    return (auth_name.casefold(), str(code))


def authorities(
    value: str | Iterable[str] | None, databases: DatabaseIdentity
) -> tuple[str, ...] | None:
    """The authorities a filter names, as the database spells them."""
    if value is None:
        return None
    wanted = [value] if isinstance(value, str) else list(value)
    if not wanted or not all(isinstance(item, str) for item in wanted):
        raise InvalidFilterError(f"authority must be a name or names, not {value!r}")
    known = {name.casefold(): name for name in _registry.authorities(databases)}
    found = []
    for item in wanted:
        name = known.get(item.strip().casefold())
        if name is None:
            raise UnknownAuthorityError(
                f"the active database has no authority {item!r}; "
                f"it has {', '.join(sorted(known.values()))}"
            )
        if name not in found:
            found.append(name)
    return tuple(found)


def text(value: TextFilter | None, what: str) -> Callable[[Iterable[str]], bool] | None:
    """A matcher for free text: a case-insensitive substring, or a pattern."""
    if value is None:
        return None
    if isinstance(value, re.Pattern):
        pattern = value
        return lambda texts: any(pattern.search(t) for t in texts)
    if not isinstance(value, str) or not value.strip():
        raise InvalidFilterError(f"{what} must be text or a re.Pattern, not {value!r}")
    needle = value.strip().casefold()
    return lambda texts: any(needle in t.casefold() for t in texts)


def _items(value: ReferenceFilter) -> list[Reference]:
    if isinstance(value, (str, int, ObjectRef, RegistryEntry)):
        return [value]
    return list(value)


def authority_code(value: str, databases: DatabaseIdentity) -> Folded | None:
    """``"AUTH:CODE"`` read as a code, when ``AUTH`` is a known authority."""
    auth, separator, code = value.strip().partition(":")
    if not separator or not code.strip():
        return None
    known = {name.casefold() for name in _registry.authorities(databases)}
    if auth.strip().casefold() not in known:
        return None
    return folded(auth.strip(), code.strip())


def _osdu_record(value: str, entity: str | None) -> OsduId | None:
    if entity is None:
        return None
    text = value.strip()
    if not text.startswith("reference-data--") and ":reference-data--" not in text:
        return None
    record = parse_unit_id(text) if entity == UNIT_ENTITY else parse_osdu_id(text)
    if record is None or record.entity != entity or not record.record_id.strip(":"):
        raise InvalidFilterError(f"{value!r} is not an OSDU {entity} record ID")
    return record


def _recorded_osdu_id(record: OsduId) -> tuple[Folded, str] | None:
    for identifier in record.candidates():
        found = identified_object(OSDU_SCHEME, identifier)
        if found is not None:
            matches = found.is_crs if record.is_crs else found.is_operation
            if not matches:
                raise InvalidFilterError(
                    f"{record.identifier!r} is not registered as a {record.described}"
                )
            return folded(found.auth_name, found.code), identifier
    return None


@dataclass(frozen=True, slots=True)
class Codes:
    """The ``code`` filter: authority codes, bare codes and OSDU records."""

    full: frozenset[Folded]
    bare: frozenset[str]
    osdu: frozenset[tuple[Folded, str]]

    def admits(self, auth_name: str, code: str, osdu_ids: tuple[str, ...] = ()) -> bool:
        key = folded(auth_name, code)
        return (
            code in self.bare
            or key in self.full
            or (
                bool(self.osdu)
                and any((key, identifier) in self.osdu for identifier in osdu_ids)
            )
        )


def codes(
    value: ReferenceFilter | None,
    databases: DatabaseIdentity,
    allowed: tuple[str, ...] | None,
    *,
    osdu_entity: str | None = None,
) -> Codes | None:
    """The ``code`` filter, checked against the ``authority`` filter."""
    if value is None:
        return None
    items = _items(value)
    if not items:
        raise InvalidFilterError("code is empty")
    full: set[Folded] = set()
    bare: set[str] = set()
    osdu: set[tuple[Folded, str]] = set()
    for item in items:
        if isinstance(item, (ObjectRef, RegistryEntry)):
            full.add(folded(item.auth_name, item.code))
        elif isinstance(item, bool):
            raise InvalidFilterError(f"{item!r} is not a code")
        elif isinstance(item, int):
            bare.add(str(item))
        elif isinstance(item, str) and item.strip():
            if (record := _osdu_record(item, osdu_entity)) is not None:
                if (recorded := _recorded_osdu_id(record)) is not None:
                    osdu.add(recorded)
                continue
            parsed = authority_code(item, databases)
            if parsed is None and ":" in item:
                raise InvalidFilterError(
                    f"{item!r} names no authority the active database holds"
                )
            if parsed is None:
                bare.add(item.strip())
            else:
                full.add(parsed)
        else:
            raise InvalidFilterError(f"{item!r} is not a code")
    if allowed is not None:
        permitted = {name.casefold() for name in allowed}
        qualified = full | {key for key, _ in osdu}
        outside = sorted(f"{a}:{c}" for a, c in qualified if a not in permitted)
        if outside:
            raise InvalidFilterError(
                f"code {', '.join(outside)} is outside authority {', '.join(allowed)}"
            )
    return Codes(frozenset(full), frozenset(bare), frozenset(osdu))


@lru_cache(maxsize=16)
def registered(
    tables: frozenset[str], databases: DatabaseIdentity
) -> Mapping[Folded, tuple[str, ...]]:
    """The objects in some tables, with their names and aliases."""
    found: dict[Folded, list[str]] = {}
    for (table, auth, code), stated in _registry.names(databases).items():
        if table in tables:
            found.setdefault(folded(auth, code), []).append(stated)
    for (table, auth, code), alternatives in _registry.aliases(databases).items():
        key = folded(auth, code)
        if table in tables and key in found:
            found[key].extend(alternatives)
    return {key: tuple(value) for key, value in found.items()}


def references(
    value: ReferenceFilter | None,
    what: str,
    known: Mapping[Folded, tuple[str, ...]],
    databases: DatabaseIdentity,
    *,
    osdu_entity: str | None = None,
) -> frozenset[Folded] | None:
    """The objects a reference filter names, each checked to exist.

    Each item is an entry or :class:`ObjectRef`, ``"AUTH:CODE"``, a bare code
    (an integer, or digits as text) in any authority, or a name or alias,
    matched exactly but for case. An item that names nothing in ``known`` is
    an error rather than an empty listing, so that ``datum="EPSG:4326"`` -- a
    CRS code -- does not pass unnoticed.
    """
    if value is None:
        return None
    items = _items(value)
    if not items:
        raise InvalidFilterError(f"{what} is empty")
    found: set[Folded] = set()
    for item in items:
        if isinstance(item, bool):
            raise InvalidFilterError(f"{item!r} is not a {what}")
        if isinstance(item, (ObjectRef, RegistryEntry)):
            matches = {folded(item.auth_name, item.code)} & known.keys()
        elif isinstance(item, int) or (
            isinstance(item, str) and item.strip().isdigit()
        ):
            bare = str(item).strip()
            matches = {key for key in known if key[1] == bare}
        elif isinstance(item, str) and item.strip():
            if (record := _osdu_record(item, osdu_entity)) is not None:
                if record.entity == UNIT_ENTITY:
                    matches = set()
                    for candidate in record.candidates():
                        symbol = unquote(candidate.removeprefix(f"{UNIT_ENTITY}:"))
                        if symbol in _OSDU_UNITS:
                            matches = {folded("EPSG", c) for c in _OSDU_UNITS[symbol]}
                            break
                else:
                    resolved = _recorded_osdu_id(record)
                    matches = set() if resolved is None else {resolved[0]}
                matches &= known.keys()
            elif (parsed := authority_code(item, databases)) is not None:
                matches = {parsed} & known.keys()
            else:
                wanted = item.strip().casefold()
                matches = {
                    key
                    for key, stated in known.items()
                    if any(label.casefold() == wanted for label in stated)
                }
                if not matches:
                    raise InvalidFilterError(
                        f"the active database has no {what} named {item!r}"
                    )
        else:
            raise InvalidFilterError(f"{item!r} is not a {what}")
        if not matches:
            raise InvalidFilterError(f"{item} is not a {what} in the active database")
        found |= matches
    return frozenset(found)


def choices[E: StrEnum](
    value: str | E | Iterable[str | E] | None, kinds: type[E], what: str
) -> frozenset[E] | None:
    """Members of an enumeration, given by member or by value without case."""
    if value is None:
        return None
    items = [value] if isinstance(value, str) else list(value)
    if not items:
        raise InvalidFilterError(f"{what} is empty")
    by_value = {member.value.casefold(): member for member in kinds}
    found = set()
    for item in items:
        member = by_value.get(str(item).strip().casefold())
        if member is None:
            raise InvalidFilterError(
                f"{item!r} is not a {what}; choose from "
                f"{', '.join(repr(m.value) for m in kinds)}"
            )
        found.add(member)
    return frozenset(found)


def labels(value: str | Iterable[str] | None, what: str) -> frozenset[str] | None:
    """Exact names, compared without case."""
    if value is None:
        return None
    items = [value] if isinstance(value, str) else list(value)
    if not items or not all(isinstance(item, str) and item.strip() for item in items):
        raise InvalidFilterError(f"{what} must be a name or names, not {value!r}")
    return frozenset(item.strip().casefold() for item in items)


def flag(value: object, what: str) -> bool | None:
    """A three-way filter: True, False, or None for either."""
    if value is None or isinstance(value, bool):
        return value
    raise InvalidFilterError(f"{what} must be True, False or None, not {value!r}")


def admits_flag(wanted: bool | None, actual: bool) -> bool:
    """Whether a value passes a three-way filter."""
    return wanted is None or wanted == actual


def value_range(value: RangeFilter | None, what: str) -> tuple[float, float] | None:
    """A closed range: one number, or ``(low, high)`` with None for open."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise InvalidFilterError(f"{what} must be a number or (low, high)")
    if isinstance(value, (int, float)):
        exact = float(value)
        if math.isnan(exact):
            raise InvalidFilterError(f"{what} is not a number")
        return (exact, exact)
    try:
        low, high = value
    except (TypeError, ValueError):
        raise InvalidFilterError(
            f"{what} must be a number or (low, high), not {value!r}"
        ) from None
    bounds = []
    for bound, default in ((low, -math.inf), (high, math.inf)):
        if bound is None:
            bounds.append(default)
        elif isinstance(bound, (int, float)) and not isinstance(bound, bool):
            if math.isnan(bound):
                raise InvalidFilterError(f"{what} has a bound that is not a number")
            bounds.append(float(bound))
        else:
            raise InvalidFilterError(f"{what} has a bound {bound!r} that is no number")
    if bounds[0] > bounds[1]:
        raise InvalidFilterError(f"{what} {value!r} has its bounds the wrong way round")
    return (bounds[0], bounds[1])


def in_range(span: tuple[float, float] | None, value: float | None) -> bool:
    """Whether a value is inside a range; a missing value never is."""
    if span is None:
        return True
    return value is not None and span[0] <= value <= span[1]


def area_of_interest(value: AreaFilter | None) -> Bounds | None:
    """West, south, east, north in degrees, checked.

    West greater than east is an area across the antimeridian, as in PROJ.
    """
    if value is None:
        return None
    if isinstance(value, (AreaOfUse, PyprojAreaOfUse, BBox)):
        bounds = (value.west, value.south, value.east, value.north)
    elif isinstance(value, AreaOfInterest):
        bounds = (
            value.west_lon_degree,
            value.south_lat_degree,
            value.east_lon_degree,
            value.north_lat_degree,
        )
    else:
        try:
            west, south, east, north = value
            bounds = (float(west), float(south), float(east), float(north))
        except (TypeError, ValueError):
            raise InvalidFilterError(
                "area_of_interest must be (west, south, east, north) in degrees, "
                f"not {value!r}"
            ) from None
    west, south, east, north = (float(b) for b in bounds)
    if not all(math.isfinite(b) for b in (west, south, east, north)):
        raise InvalidFilterError(f"area_of_interest {value!r} is not finite")
    if not (-180 <= west <= 180 and -180 <= east <= 180):
        raise InvalidFilterError(
            f"area_of_interest {value!r} has a longitude outside -180..180"
        )
    if not (-90 <= south <= north <= 90):
        raise InvalidFilterError(
            f"area_of_interest {value!r} needs -90 <= south <= north <= 90"
        )
    return (west, south, east, north)


def _created(west: float, south: float, east: float, north: float) -> Bounds:
    """A box as PROJ's ``GeographicBoundingBox::create`` widens a degenerate one."""
    if west == east:
        west = math.nextafter(west, -math.inf) if west > -180 else west
        east = math.nextafter(east, math.inf) if east < 180 else east
    if south == north:
        south = math.nextafter(south, -math.inf) if south > -90 else south
        north = math.nextafter(north, math.inf) if north < 90 else north
    return (west, south, east, north)


def _box_intersects(box: Bounds, other: Bounds) -> bool:
    """PROJ's ``GeographicBoundingBox::intersects``."""
    west, south, east, north = box
    o_west, o_south, o_east, o_north = other
    if north < o_south or south > o_north:
        return False
    if west == -180 and east == 180 and o_west > o_east:
        return True
    if o_west == -180 and o_east == 180 and west > east:
        return True
    if west <= east:
        if o_west <= o_east:
            return max(west, o_west) < min(east, o_east)
        if o_west > 180 or o_east < -180:
            return False
        return _box_intersects(box, (o_west, o_south, 180.0, o_north)) or (
            _box_intersects(box, (-180.0, o_south, o_east, o_north))
        )
    if o_west <= o_east:
        return _box_intersects(other, box)
    return True


def _box_contains(box: Bounds, other: Bounds) -> bool:
    """PROJ's ``GeographicBoundingBox::contains``."""
    west, south, east, north = box
    o_west, o_south, o_east, o_north = other
    if not (south <= o_south and north >= o_north):
        return False
    if west == -180 and east == 180:
        return o_west != o_east
    if o_west == -180 and o_east == 180:
        return False
    if west < east:
        return o_west < o_east and west <= o_west and east >= o_east
    if o_west < o_east:
        return o_west >= west or o_east <= east
    return west <= o_west and east >= o_east


def intersects(area: AreaOfUse, bounds: Bounds) -> bool:
    """Whether an area of use and an area of interest share any point.

    Decided exactly as PROJ decides it when it searches CRSs by area, so that
    every listing agrees with :func:`pyproj.database.query_crs_info`: edges
    count between two boxes that do not cross the antimeridian, and do not
    when either does.
    """
    west, south, east, north = bounds
    if area.west <= area.east and west <= east:
        return not (
            area.east < west
            or area.west > east
            or area.north < south
            or area.south > north
        )
    extent = _created(area.west, area.south, area.east, area.north)
    return _box_intersects(_created(*bounds), extent)


def contains(area: AreaOfUse, bounds: Bounds) -> bool:
    """Whether an area of use contains the whole area of interest, as PROJ decides."""
    west, south, east, north = bounds
    if area.west <= area.east and west <= east:
        return not (
            west < area.west
            or east > area.east
            or south < area.south
            or north > area.north
        )
    extent = _created(area.west, area.south, area.east, area.north)
    return _box_contains(extent, _created(*bounds))


def located(areas: tuple[AreaOfUse, ...], bounds: Bounds | None, whole: bool) -> bool:
    """Whether any area of use qualifies for an area of interest."""
    if bounds is None:
        return True
    test = contains if whole else intersects
    # A loop: for the one area most entries have, any() over a generator
    # costs more than the test, and this runs for every entry of a listing.
    for area in areas:  # noqa: SIM110
        if test(area, bounds):
            return True
    return False


# PROJ widens a box that is a point or a line by the least step a float takes.
# Far wider than that, and far narrower than any area of use.
_MARGIN = 1e-9

# What reads the entries of one kind from a database: a listing module's
# ``entries``. Everything below is kept by it and by database, built once.
type _Entries = Callable[[DatabaseIdentity], Sequence[Any]]


class _Boxes(NamedTuple):
    """Every area of use of a listing's entries, one row for each."""

    owner: NDArray[np.intp]
    west: NDArray[np.float64]
    south: NDArray[np.float64]
    east: NDArray[np.float64]
    north: NDArray[np.float64]


@lru_cache(maxsize=16)
def _boxes(entries: _Entries, databases: DatabaseIdentity) -> _Boxes:
    """The areas of use of a listing's entries as arrays.

    ``owner`` is the position of the entry an area belongs to. An area across
    the antimeridian is held as every longitude, so it is near whatever the
    longitudes asked for, and :func:`located` decides it.
    """
    rows = [
        (position, area.west, area.south, area.east, area.north)
        for position, entry in enumerate(entries(databases))
        for area in entry.areas_of_use
    ]
    owner = np.array([row[0] for row in rows], dtype=np.intp)
    bounds = np.array([row[1:] for row in rows], dtype=np.float64).reshape(-1, 4)
    west, south, east, north = bounds.T.copy()
    crossing = west > east
    west[crossing], east[crossing] = -180.0, 180.0
    return _Boxes(owner, west, south, east, north)


@lru_cache(maxsize=16)
def _objects(entries: _Entries, databases: DatabaseIdentity) -> NDArray[np.object_]:
    """A listing's entries as an array, to pick many of them at once."""
    found = entries(databases)
    return np.fromiter(found, dtype=object, count=len(found))


@lru_cache(maxsize=64)
def _column(
    entries: _Entries, databases: DatabaseIdentity, attribute: str
) -> tuple[NDArray[np.intp], Mapping[Any, int]]:
    """One attribute of a listing's entries as numbers, and each value's number."""
    values = [getattr(entry, attribute) for entry in entries(databases)]
    numbers = {value: number for number, value in enumerate(dict.fromkeys(values))}
    return np.array([numbers[value] for value in values], dtype=np.intp), numbers


@lru_cache(maxsize=16)
def _by_code(
    entries: _Entries, databases: DatabaseIdentity
) -> Mapping[Folded | str, Sequence[int]]:
    """Where a listing's entries are, by authority code and by bare code."""
    found: dict[Folded | str, list[int]] = {}
    for position, entry in enumerate(entries(databases)):
        found.setdefault(folded(entry.auth_name, entry.code), []).append(position)
        found.setdefault(entry.code, []).append(position)
    return found


@lru_cache(maxsize=16)
def _names(entries: _Entries, databases: DatabaseIdentity) -> Sequence[str]:
    """The name and aliases of each of a listing's entries, case folded once."""
    return [
        "\n".join((entry.name, *entry.aliases)).casefold()
        for entry in entries(databases)
    ]


def _marked(count: int, positions: Any) -> NDArray[np.bool_]:
    """Positions among ``count`` entries, as a mask."""
    mask = np.zeros(count, dtype=bool)
    mask[positions] = True
    return mask


def _near(
    entries: _Entries, databases: DatabaseIdentity, bounds: Bounds
) -> NDArray[np.bool_] | None:
    """The entries with an area of use near an area of interest; None for all.

    Never short of an entry :func:`located` accepts, which still decides.
    """
    areas = _boxes(entries, databases)
    west, south, east, north = bounds
    near = (areas.north >= south - _MARGIN) & (areas.south <= north + _MARGIN)
    if west <= east:
        near &= (areas.east >= west - _MARGIN) & (areas.west <= east + _MARGIN)
    else:
        near &= (areas.east >= west - _MARGIN) | (areas.west <= east + _MARGIN)
    if near.all():  # the whole world, say: there is nothing to leave out
        return None
    return _marked(len(entries(databases)), areas.owner[near])


def passing[E](
    entries: Callable[[DatabaseIdentity], Sequence[E]],
    databases: DatabaseIdentity,
    admits: Callable[[E], bool],
    filters: Mapping[str, Any],
    *,
    bounds: Bounds | None = None,
    codes: Codes | None = None,
    name: TextFilter | None = None,
    **columns: tuple[str, Collection[Any] | bool | None],
) -> Iterator[E]:
    """The entries of a listing that pass its filters, in their order.

    ``admits`` is the listing's own test of one entry, and it is complete.
    Putting every entry of a database to it is what takes time, so whatever
    can be read off for all of them at once is, before it is asked:

    * ``columns`` are the filters that compare one attribute: each under the
      name ``filters`` echoes it by, with the attribute and the value, or
      values, to keep. They are decided here. A listing asked for nothing but
      these and paging never calls ``admits``; any other filter in
      ``filters``, and so any a listing gains later, has it called.
    * ``bounds``, ``codes`` and a ``name`` given as text only leave out
      entries that cannot pass: those with no area of use near, with another
      code, or without the text in their name and aliases.
    """
    found = entries(databases)
    count = len(found)
    masks = []
    for attribute, wanted in columns.values():
        if wanted is None:
            continue
        column, numbers = _column(entries, databases, attribute)
        values = (wanted,) if isinstance(wanted, bool) else wanted
        accepted = np.zeros(len(numbers), dtype=bool)
        accepted[[numbers[value] for value in values if value in numbers]] = True
        masks.append(accepted[column])
    if bounds is not None and (near := _near(entries, databases, bounds)) is not None:
        masks.append(near)
    if codes is not None:
        index = _by_code(entries, databases)
        keys: tuple[Folded | str, ...] = (*codes.full, *codes.bare)
        code_positions = [p for key in keys for p in index.get(key, ())]
        code_positions.extend(
            p
            for key, identifier in codes.osdu
            for p in index.get(key, ())
            if identifier in getattr(found[p], "osdu_ids", ())
        )
        masks.append(_marked(count, code_positions))
    keep = np.logical_and.reduce(masks) if masks else None
    if isinstance(name, str):
        texts, needle = _names(entries, databases), name.strip().casefold()
        positions = range(count) if keep is None else np.flatnonzero(keep).tolist()
        keep = _marked(count, [p for p in positions if needle in texts[p]])
    kept: Sequence[E] = (
        found if keep is None else _objects(entries, databases)[keep].tolist()
    )
    if filters.keys() <= {*columns, "limit", "offset"}:
        return iter(kept)
    return filter(admits, kept)


def paging(limit: int | None, offset: int) -> tuple[int | None, int]:
    """``limit`` and ``offset``, checked.

    Their sum must be an index Python can slice to, or reading the listing
    would fail later, not at the call.
    """
    for value, what in ((limit, "limit"), (offset, "offset")):
        if value is None and what == "limit":
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise InvalidFilterError(
                f"{what} must be a whole number >= 0, not {value!r}"
            )
    if offset + (limit or 0) > sys.maxsize:
        given = "offset" if limit is None else "offset + limit"
        raise InvalidFilterError(
            f"{given} must be at most {sys.maxsize}, not {offset + (limit or 0)}"
        )
    return limit, offset


def echo(**given: Any) -> Mapping[str, Any]:
    """The filters a listing was asked for, as JSON values, for its export.

    A filter left at None is left out. Not ``deprecated``: it defaults to
    False, so None there asks for something, the deprecated objects as well.
    """
    return {
        name: _json(value)
        for name, value in given.items()
        if value is not None or name == "deprecated"
    }


def _json(value: Any) -> Any:
    # Inside a value None means something, such as the open end of a range.
    if value is None or isinstance(value, (bool, int, float, str)):
        return value.value if isinstance(value, StrEnum) else value
    if isinstance(value, re.Pattern):
        return {"pattern": value.pattern}
    if isinstance(value, (ObjectRef, RegistryEntry)):
        return value.authority_code
    if isinstance(value, (AreaOfUse, PyprojAreaOfUse, BBox, AreaOfInterest)):
        bounds = area_of_interest(value)
        return list(bounds) if bounds is not None else None
    if isinstance(value, Mapping):
        return {str(k): _json(v) for k, v in value.items()}
    if isinstance(value, Iterable):
        return [_json(item) for item in value]
    return str(value)
