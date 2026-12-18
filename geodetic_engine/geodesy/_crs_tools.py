"""Comparing CRSs, combining them, and reading their codes, axes and longitude.

Private to the package, shared by :mod:`geodetic_engine.geodesy.geometry` and
:mod:`geodetic_engine.geojson`, which both check a CRS stated in data against
the one a caller gives, both write a CRS back by its code, both put positions
in a CRS's declared axis order, both name a CRS in their messages, and both
cut positions at a geographic CRS's antimeridian.
"""

from __future__ import annotations

import math
from functools import lru_cache
from typing import Any

from pyproj import CRS
from pyproj.crs import CompoundCRS
from pyproj.exceptions import CRSError

from geodetic_engine.geodesy.crs import AxisSpec, CoordinateReferenceSystem
from geodetic_engine.geodesy.errors import UnsupportedCRSError


def same_crs(
    first: CoordinateReferenceSystem, second: CoordinateReferenceSystem
) -> bool:
    """Whether a CRS repeats another: the same positions at the same values.

    Equivalent by PROJ once both declare their axes in the order this package
    gives values in: longitude or easting first, then latitude or northing,
    then any height. So EPSG:4326 repeats OGC:CRS84, and EPSG:2193, declared
    northing first, repeats an OSDU persistableReference for it, declared
    easting first. PROJ's own ``ignore_axis_order`` reaches geographic CRSs
    only.

    Everything else counts: axis directions, units, the number of axes, and a
    transformation a CRS is bound with. A CRS counting longitude west does not
    repeat CRS84, and neither does a CRS that only states the same authority
    code: a persistableReference is defined by its parameters, not its code.

    Comparing takes milliseconds, so each pair of definitions is compared once.
    """
    return _same_definitions(first.crs.to_json(), second.crs.to_json())


@lru_cache(maxsize=128)
def _same_definitions(first: str, second: str) -> bool:
    """:func:`same_crs` for two CRSs given by their PROJJSON, all it reads."""
    if first == second:
        return True
    return _in_value_order(CRS.from_json(first)).equals(
        _in_value_order(CRS.from_json(second)), ignore_axis_order=True
    )


def is_bound_crs(crs: CRS) -> bool:
    """Whether ``crs`` is bound, or a compound CRS with a bound component."""
    return crs.is_bound or (
        crs.is_compound and any(sub.is_bound for sub in crs.sub_crs_list)
    )


def _unbound(crs: CRS) -> CRS | None:
    """``crs`` with any bound wrapper stripped, or None if already unbound."""
    if crs.is_bound:
        return crs.source_crs
    if crs.is_compound and any(sub.is_bound for sub in crs.sub_crs_list):
        components = [
            sub.source_crs if sub.is_bound and sub.source_crs is not None else sub
            for sub in crs.sub_crs_list
        ]
        try:
            return CompoundCRS(name=crs.name, components=components)
        except CRSError:
            return None
    return None


def matches_source_crs(
    stated: CoordinateReferenceSystem, source: CoordinateReferenceSystem
) -> bool:
    """Whether a geometry's stated CRS agrees with ``source``.

    Exact matches by :func:`same_crs` always agree. When ``source`` is a bound
    CRS (or a compound CRS with a bound component) and ``stated`` is unbound,
    ``stated`` also agrees when it matches ``source``'s unbound base CRS:
    encodings such as PostGIS EWKT/EWKB and Esri JSON WKIDs state only the base
    CRS and cannot carry an OSDU or PROJ binding.

    A differently bound ``stated`` CRS (for example a WKT carrying another
    ``TOWGS84``) never agrees, nor does a bound ``stated`` CRS against an
    unbound ``source``.
    """
    stated_json = stated.crs.to_json()
    source_json = source.crs.to_json()
    return _same_definitions(stated_json, source_json) or _states_unbound_base(
        stated_json, source_json
    )


@lru_cache(maxsize=128)
def _states_unbound_base(stated: str, source: str) -> bool:
    """Whether unbound ``stated`` is ``source``'s base, both given by PROJJSON.

    Stripping the binding builds a CRS, so each pair is compared once.
    """
    base = _unbound(CRS.from_json(source))
    if base is None or is_bound_crs(CRS.from_json(stated)):
        return False
    return _same_definitions(stated, base.to_json())


def prefer_bound_crs(
    stated: CoordinateReferenceSystem | None,
    given: CoordinateReferenceSystem | None,
) -> CoordinateReferenceSystem | None:
    """Choose the effective CRS after :func:`matches_source_crs` succeeded.

    Preserves ``given`` when it carries a binding that an unbound ``stated``
    encoding cannot express; otherwise prefers ``stated`` so aliases such as
    legacy Web Mercator are retained.
    """
    if (
        given is not None
        and is_bound_crs(given.crs)
        and (stated is None or not is_bound_crs(stated.crs))
    ):
        return given
    return stated if stated is not None else given


def compound(
    horizontal: CoordinateReferenceSystem, vertical: CoordinateReferenceSystem
) -> CoordinateReferenceSystem:
    """The compound CRS of a horizontal CRS and a vertical one.

    Raises:
        UnsupportedCRSError: If ``vertical`` is not a vertical CRS, or
            ``horizontal`` is not two-dimensional.
    """
    if not vertical.crs.is_vertical:
        raise UnsupportedCRSError(f"{label(vertical)} is not a vertical CRS")
    if horizontal.dimension != 2:
        raise UnsupportedCRSError(
            f"{label(horizontal)} has {horizontal.dimension} axes; a compound "
            "CRS joins a two-dimensional horizontal CRS to a vertical one"
        )
    name = f"{horizontal.name} + {vertical.name}"
    try:
        joined = CompoundCRS(name=name, components=[horizontal.crs, vertical.crs])
    except CRSError as error:
        raise UnsupportedCRSError(f"cannot join {name!r}: {error}") from error
    return CoordinateReferenceSystem(joined, joined.to_json())


def half_turn(axis: AxisSpec) -> float:
    """Half a turn in axis units, removing conversion noise, not coordinate detail."""
    value = math.pi / axis.unit_conversion_factor
    nearest = round(value)
    # PROJ and WKT can put 200 grads a few ulps to either side of the seam.
    if nearest > 0 and abs(value - nearest) <= 16 * math.ulp(value):
        return float(nearest)
    return value


def longitude_scale(source: AxisSpec, target: AxisSpec) -> float:
    """Signed conversion of longitude differences, independent of prime meridian."""
    factor = half_turn(target) / half_turn(source)
    return factor if source.direction.lower() == target.direction.lower() else -factor


def longitude(crs: CoordinateReferenceSystem) -> tuple[float, float] | None:
    """Half a turn of a geographic CRS's longitude, and its poles' latitude.

    Both in the CRS's own units, or None if its first two values are not a
    longitude and a latitude.
    """
    if not crs.is_geographic or crs.dimension < 2:
        return None
    lon_axis, lat_axis = (crs.axes[index] for index in crs.value_axis_order[:2])
    if lon_axis.direction.lower() not in ("east", "west"):
        return None
    if lat_axis.direction.lower() not in ("north", "south"):
        return None
    return half_turn(lon_axis), half_turn(lat_axis) / 2


def integer_code(crs: CoordinateReferenceSystem) -> tuple[str, int] | None:
    """The authority and integer code that identify ``crs``, if it has them.

    Only a code PROJ is certain of counts: a CRS defined by WKT that merely
    resembles a registered one has none, since writing that code would claim
    a definition the data does not have.
    """
    identity = crs.crs.to_authority(min_confidence=100)
    if identity is None:
        return None
    authority, code = identity
    if not code.isdigit():
        return None
    return authority, int(code)


def axis_permutation(
    crs: CoordinateReferenceSystem, width: int, *, to_values: bool
) -> list[int]:
    """Columns that reorder positions of ``width`` values for ``crs``.

    From its declared axis order into value order, or back for ``to_values``
    false. Values past the CRS's axes stay where they are.

    Raises:
        ValueError: If the CRS's first ``width`` axes are not its first
            ``width`` values, so that the positions have no declared order.
    """
    order = crs.value_axis_order
    count = min(width, len(order))
    moved = list(order[:count])
    if sorted(moved) != list(range(count)):
        raise ValueError(
            f"positions of {width} values cannot be put in the declared order of "
            f"{label(crs)}, which has {len(order)} axes"
        )
    if not to_values:
        moved = [moved.index(axis) for axis in range(count)]
    return [*moved, *range(count, width)]


def label(crs: CoordinateReferenceSystem) -> str:
    """``crs`` as a message names it: by its authority and code, else its name."""
    return crs.authority_code or repr(crs.name)


def _in_value_order(crs: CRS) -> CRS:
    """``crs`` with every coordinate system in it declared in value order."""
    definition = crs.to_json_dict()
    if not _declare_in_value_order(definition):
        return crs
    try:
        return CRS.from_json_dict(definition)
    except CRSError:
        return crs


def _declare_in_value_order(node: object) -> bool:
    """Reorder each CRS's axes in a PROJJSON node into value order, in place.

    Every node is visited, whatever an earlier one did.

    Returns:
        Whether any axis moved.
    """
    moved = False
    if isinstance(node, list):
        for item in node:
            moved = _declare_in_value_order(item) or moved
        return moved
    if not isinstance(node, dict):
        return False
    system = node.get("coordinate_system")
    if isinstance(system, dict) and isinstance(system.get("axis"), list):
        order = _value_order(node)
        if order is not None and order != tuple(range(len(order))):
            axes = system["axis"]
            system["axis"] = [axes[index] for index in order]
            # An identifier would claim the authority's own axis order.
            node.pop("id", None)
            node.pop("ids", None)
            moved = True
    for key, child in node.items():
        if key != "coordinate_system":
            moved = _declare_in_value_order(child) or moved
    return moved


def _value_order(node: dict[str, Any]) -> tuple[int, ...] | None:
    try:
        crs = CRS.from_json_dict(node)
    except CRSError:
        return None
    return CoordinateReferenceSystem(crs, crs.name).value_axis_order
