"""Whether a transformation can be bound to a CRS, in words a caller can act on.

A bound CRS states a CRS together with the transformation from its geodetic CRS
to a hub. The transformation therefore has to start from exactly that geodetic
CRS: one that starts from another datum would move coordinates on the wrong
one, and one stated the other way round, from the hub to the CRS, would be
applied backwards. Writing such a payload, reading one and generating one all
refuse the same pairs with the same explanation, which names both geodetic
CRSs.
"""

from __future__ import annotations

from pyproj import CRS
from pyproj.crs import CoordinateOperation
from pyproj.exceptions import CRSError

from geodetic_engine.persistablereference.envelope import JsonObject


def binding_mismatch(crs: CRS, operation: CoordinateOperation) -> str | None:
    """Why a transformation cannot be bound to a CRS, or None when it can.

    Args:
        crs: The CRS being bound, not itself bound.
        operation: The transformation, single or concatenated.

    Returns:
        A clause naming the transformation's source CRS and the CRS's geodetic
        CRS, for a message; None when the transformation starts from the
        geodetic CRS, ignoring axis order.

    Example:
        >>> binding_mismatch(
        ...     CRS.from_epsg(23031), CoordinateOperation.from_authority("EPSG", 1149)
        ... )
        'EPSG:1149 transforms from ETRS89, and ED50 / UTM zone 31N is on ED50'
    """
    definition = operation.to_json_dict()
    described = operation_label(operation, definition)
    geodetic = crs.geodetic_crs
    if geodetic is None:
        return f"{crs.name} has no geodetic CRS for {described} to transform from"
    source = _end(definition, "source_crs")
    if source is None:
        return f"{described} states no source CRS"
    if geodetic.equals(source, ignore_axis_order=True):
        return None
    target = _end(definition, "target_crs")
    if target is not None and geodetic.equals(target, ignore_axis_order=True):
        return (
            f"{described} is stated from {source.name} to {target.name}, the "
            f"geodetic CRS of {crs.name}. A bound CRS carries the transformation "
            "from its own geodetic CRS to the hub, and one stated from the hub "
            "to the CRS cannot be bound yet"
        )
    if source.name != geodetic.name:
        return (
            f"{described} transforms from {source.name}, and {crs.name} is on "
            f"{geodetic.name}"
        )
    if source.type_name != geodetic.type_name:
        return (
            f"{described} transforms from {source.name} as a {source.type_name}, "
            f"and {crs.name} is on {geodetic.name} as a {geodetic.type_name}"
        )
    return (
        f"{described} transforms from a definition of {source.name} that differs "
        f"from the one {crs.name} is on"
    )


def operation_label(
    operation: CoordinateOperation, definition: JsonObject | None = None
) -> str:
    """Name a transformation for a message: by its code, else by its name."""
    identifier = (definition or operation.to_json_dict()).get("id")
    if isinstance(identifier, dict) and identifier.get("authority"):
        return f"{identifier['authority']}:{identifier.get('code')}"
    return repr(operation.name) if operation.name else "the transformation"


def _end(definition: JsonObject, end: str) -> CRS | None:
    """One end of a transformation, or None when it states none PROJ reads."""
    stated = definition.get(end)
    if not isinstance(stated, dict):
        return None
    try:
        return CRS.from_json_dict(stated)
    except CRSError:
        return None
