"""The legacy (v1) spelling of a persistableReference.

Before the format :mod:`~geodetic_engine.persistablereference.envelope` reads,
OSDU stated a CRS or a transformation under other member names and with its
nested members encoded. Data written then still carries it and the OSDU CRS
conversion service still reads it, so it is read here. It is not written: the
service writes the current format alone, and so does
:func:`~geodetic_engine.persistablereference.to_persistable_reference`.

A legacy object is restated member for member:

* ``Type`` ``LBCRS``, ``EBCRS``, ``STRF`` and ``CTRF`` are ``type`` ``LBC``,
  ``EBC``, ``ST`` and ``CT``.
* ``Name``, ``WKT`` and ``Policy`` are ``name``, ``wkt`` and ``policy``.
* ``EngineVersion`` is ``ver``.
* ``AuthorityCode``, with ``Authority`` and ``Code``, is ``authCode``, with
  ``auth`` and ``code``.
* ``LB_CRS`` is ``lateBoundCRS``.
* ``TRF`` is ``singleCT`` or ``compoundCT``, by the kind it states.
* ``CartographicTransforms`` is ``cts``.

Member names are matched without case, as the service matches them. A member
the legacy format does not have is left out.

**Nested members are encoded again.** The whole payload is URL-encoded, and
``LB_CRS``, ``TRF`` and each of the ``CartographicTransforms`` are strings
holding a URL-encoded object of their own, so the steps of a compound
transformation bound to a CRS arrive encoded three times. Each is decoded where
it is found, within the limits the payload itself is held to. One that has
already been decoded into an object is taken as it is.

A unit has a legacy spelling too, and needs nothing from this module: its
members differ from the current ones in case alone, it states no ``Type``, and
its ``BaseMeasurement`` is URL-encoded text, all of which the reader of the
current format already allows for.

Nothing here reaches for the rest of the package, which is how the envelope can
use it: whatever reads a nested member's text is handed in.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from geodetic_engine.persistablereference.errors import MalformedReferenceError

type Reader = Callable[[str], dict[str, Any]]
"""Reads the text of a nested member into its object, within the payload limits."""

TYPES = {"LBCRS": "LBC", "EBCRS": "EBC", "STRF": "ST", "CTRF": "CT"}
"""The current ``type`` of each legacy ``Type``."""

# Members only the legacy format has. WKT, Name and Policy do not count: the
# current format has them too, and keys are matched without case.
_OWN_MEMBERS = frozenset(
    {"engineversion", "authoritycode", "lb_crs", "trf", "cartographictransforms"}
)
# What tells a unit, in either format.
_UNIT_MEMBERS = frozenset({"scaleoffset", "abcd"})
# Members carried under another name, with their value as it is.
_RENAMED = (
    ("name", "name"),
    ("engineversion", "ver"),
    ("wkt", "wkt"),
    ("policy", "policy"),
)
_AUTHORITY = (("authority", "auth"), ("code", "code"))
# The member of an early bound CRS that holds a transformation of each kind.
_TRANSFORMATION_MEMBERS = {"ST": "singleCT", "CT": "compoundCT"}
# Members stated as the URL-encoded text of an object, and the one stated as a
# list of them. BaseMeasurement is a unit's.
_ENCODED = frozenset({"lb_crs", "trf", "basemeasurement"})
_ENCODED_LIST = "cartographictransforms"
# The deepest the format nests: an EBCRS, its TRF, and the steps of that CTRF.
_MAX_NESTING = 2


def is_legacy(data: dict[str, Any]) -> bool:
    """Whether an object is spelled the legacy way.

    It is when it states one of the four legacy types, or carries a member
    only the legacy format has, or states its type under ``Type``, as the
    legacy format spells it and the current one does not. Member names are
    otherwise matched without case, but for a type neither format has the
    spelling is all that is left to tell a mistaken legacy ``Type`` from a
    current kind this package does not model.

    A unit is not, whatever it carries: its legacy spelling is read as it is.

    The envelope asks this only of a payload stating no current type. One
    that does is read as the current format, whatever else it carries.

    Args:
        data: A decoded persistableReference object.

    Returns:
        True if the object is to be read as the legacy format.
    """
    stated = _member(data, "type")
    if isinstance(stated, str) and stated.upper() in TYPES:
        return True
    members = {key.casefold() for key in data}
    if members & _UNIT_MEMBERS:
        return False
    if members & _OWN_MEMBERS:
        return True
    return isinstance(stated, str) and bool(stated) and "Type" in data


def restated(data: dict[str, Any], read: Reader) -> dict[str, Any]:
    """Restate a legacy object in the current format.

    Args:
        data: A decoded legacy object.
        read: Reads the text of a nested member into its object.

    Returns:
        The object the current format states the same definition as, with
        every nested member decoded and restated too.

    Raises:
        MalformedReferenceError: If the object, or one nested in it, states a
            ``Type`` the legacy format does not have, a nested member is not
            an object or does not decode into one, ``TRF`` holds something
            other than a transformation, or members nest deeper than the
            format does.

    Example:
        >>> import json
        >>> legacy = {"Type": "STRF", "EngineVersion": "PE_10_3_1", "WKT": "GEOGTRAN[]"}
        >>> restated(legacy, json.loads)
        {'type': 'ST', 'ver': 'PE_10_3_1', 'wkt': 'GEOGTRAN[]'}
    """
    return _restated(data, read, 0)


def expanded(data: dict[str, Any], read: Reader) -> dict[str, Any]:
    """Decode the members an object states as the URL-encoded text of another.

    For laying a payload out to be read. Every member keeps its name and its
    place, and one that does not decode is left as the text it is.

    Args:
        data: A decoded persistableReference object, of either format.
        read: Reads the text of a nested member into its object.

    Returns:
        The object, with its nested members as objects wherever they decode.

    Example:
        >>> import json
        >>> expanded({"Type": "EBCRS", "LB_CRS": '{"Type": "LBCRS"}'}, json.loads)
        {'Type': 'EBCRS', 'LB_CRS': {'Type': 'LBCRS'}}
    """
    return _expanded(data, read, 0)


def _restated(data: dict[str, Any], read: Reader, depth: int) -> dict[str, Any]:
    """Restate one legacy object, ``depth`` members below the payload's own."""
    described = _described(data)
    result: dict[str, Any] = {}
    stated = _member(data, "type")
    # As in the current format, a type that is not text is not stated.
    if isinstance(stated, str) and stated:
        try:
            result["type"] = TYPES[stated.upper()]
        except KeyError:
            raise MalformedReferenceError(
                f"{described} states Type {stated!r}, which is not one of "
                f"{', '.join(TYPES)}"
            ) from None
    for legacy, current in _RENAMED:
        if (value := _member(data, legacy)) is not None:
            result[current] = value
    if (code := _member(data, "authoritycode")) is not None:
        result["authCode"] = _authority(code)
    if (crs := _member(data, "lb_crs")) is not None:
        result["lateBoundCRS"] = _nested(crs, "LB_CRS", described, read, depth)
    if (trf := _member(data, "trf")) is not None:
        transformation = _nested(trf, "TRF", described, read, depth)
        result[_transformation_member(transformation, described)] = transformation
    if (steps := _member(data, _ENCODED_LIST)) is not None:
        if not isinstance(steps, list):
            raise MalformedReferenceError(
                f"{described} states CartographicTransforms as a JSON "
                f"{type(steps).__name__}, not a list"
            )
        result["cts"] = [
            _nested(step, "CartographicTransforms", described, read, depth)
            for step in steps
        ]
    return result


def _nested(
    value: Any, member: str, described: str, read: Reader, depth: int
) -> dict[str, Any]:
    """Decode and restate a nested member, found in an object at ``depth``."""
    if depth >= _MAX_NESTING:
        raise MalformedReferenceError(
            f"{described} nests {member} deeper than the steps of a bound CRS's "
            "transformation, which is as deep as the legacy format goes"
        )
    if isinstance(value, str):
        try:
            value = read(value)
        except MalformedReferenceError as error:
            raise MalformedReferenceError(
                f"{described} states {member} as text that does not decode: {error}"
            ) from error
    if not isinstance(value, dict):
        raise MalformedReferenceError(
            f"{described} states {member} as a JSON {type(value).__name__}, not "
            "an object or the URL-encoded text of one"
        )
    return _restated(value, read, depth + 1)


def _transformation_member(transformation: dict[str, Any], described: str) -> str:
    """The member of an early bound CRS a restated ``TRF`` goes under."""
    kind = transformation.get("type")
    if kind is None:
        # Unstated: settled by its members, as the current format settles it.
        kind = "CT" if "cts" in transformation else "ST"
    if kind not in _TRANSFORMATION_MEMBERS:
        raise MalformedReferenceError(
            f"{described} states TRF as a CRS, where a transformation, STRF or "
            "CTRF, is required"
        )
    return _TRANSFORMATION_MEMBERS[kind]


def _authority(value: Any) -> Any:
    """Restate an ``AuthorityCode``; anything but an object is left to the reader."""
    if not isinstance(value, dict):
        return value
    return {
        current: stated
        for legacy, current in _AUTHORITY
        if (stated := _member(value, legacy)) is not None
    }


def _expanded(data: dict[str, Any], read: Reader, depth: int) -> dict[str, Any]:
    """Expand one object, ``depth`` members below the payload's own."""
    result: dict[str, Any] = {}
    for key, value in data.items():
        folded = key.casefold()
        if folded in _ENCODED:
            value = _expanded_member(value, read, depth)
        elif folded == _ENCODED_LIST and isinstance(value, list):
            value = [_expanded_member(item, read, depth) for item in value]
        result[key] = value
    return result


def _expanded_member(value: Any, read: Reader, depth: int) -> Any:
    """Decode a nested member for reading, leaving what does not decode."""
    if depth >= _MAX_NESTING:
        return value
    if isinstance(value, str):
        try:
            value = read(value)
        except MalformedReferenceError:
            return value
    return _expanded(value, read, depth + 1) if isinstance(value, dict) else value


def _member(data: dict[str, Any], name: str) -> Any:
    """The value under the first key that is ``name`` without case, or None."""
    for key, value in data.items():
        if key.casefold() == name:
            return value
    return None


def _described(data: dict[str, Any]) -> str:
    """Name a legacy object for an error message."""
    name = _member(data, "name")
    if isinstance(name, str) and name:
        return f"persistableReference {name!r}"
    return "persistableReference"
