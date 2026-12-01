"""Reading ``legacy_vectors.json``, and writing a payload the legacy way.

The file pairs the legacy (v1) payloads of the OSDU CRS conversion service with
the current-format payloads the service's own tests state beside them, and
holds the points its acceptance tests convert with them. See its ``source``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote_plus

VECTORS = Path(__file__).parents[1] / "legacy_vectors.json"

# Members the legacy format holds as the URL-encoded text of an object.
_ENCODED = ("LB_CRS", "TRF")
_ENCODED_LIST = "CartographicTransforms"


@dataclass(frozen=True, slots=True)
class Twin:
    """One definition stated in both formats.

    Attributes:
        name: The service's name for the pair, a constant of its tests.
        legacy: The legacy payload, URL-encoded as the service holds it.
        current: The current-format payload stating the same definition.
    """

    name: str
    legacy: str
    current: str


@dataclass(frozen=True, slots=True)
class Conversion:
    """One acceptance case: points converted between two legacy CRSs.

    Attributes:
        info: What the service's acceptance data calls the case.
        source: The legacy payload of the CRS the points are in.
        target: The legacy payload of the CRS they are converted to.
        points: The points, as x and y in the source CRS.
        expected: Where the service puts each of them, in the target CRS.
    """

    info: str
    source: str
    target: str
    points: tuple[tuple[float, float], ...]
    expected: tuple[tuple[float, float], ...]


@cache
def _document() -> dict[str, Any]:
    document: dict[str, Any] = json.loads(VECTORS.read_text(encoding="utf-8"))
    return document


def _twins(section: str) -> tuple[Twin, ...]:
    return tuple(
        Twin(case["name"], case["legacy"], case["current"])
        for case in _document()[section]["cases"]
    )


def references() -> tuple[Twin, ...]:
    """Every CRS and transformation the file states in both formats."""
    return _twins("references")


def units() -> tuple[Twin, ...]:
    """Every unit the file states in both formats."""
    return _twins("units")


def reference(name: str) -> Twin:
    """One CRS or transformation, by the service's name for it."""
    return next(twin for twin in references() if twin.name == name)


def current_of(legacy: str) -> str:
    """The current-format payload the file pairs a legacy one with."""
    return next(twin.current for twin in references() if twin.legacy == legacy)


def conversions() -> tuple[Conversion, ...]:
    """Every acceptance case in the file."""
    return tuple(
        Conversion(
            info=f"{case['from_info']} to {case['to_info']}",
            source=case["from"],
            target=case["to"],
            points=tuple(tuple(point["from"][:2]) for point in case["points"]),
            expected=tuple(tuple(point["to"][:2]) for point in case["points"]),
        )
        for case in _document()["conversions"]["cases"]
    )


def record() -> dict[str, Any]:
    """The Storage record whose ``PersistableReference`` is a legacy payload."""
    found: dict[str, Any] = _document()["record"]["record"]
    return found


def decoded(payload: str) -> dict[str, Any]:
    """A legacy payload as plain nested objects, with nothing left encoded.

    Reads the format the way the service does, independently of the package
    under test: every level is URL-decoded once and parsed.
    """
    data: dict[str, Any] = json.loads(unquote_plus(payload))
    for member in _ENCODED:
        if isinstance(data.get(member), str):
            data[member] = decoded(data[member])
    if isinstance(data.get(_ENCODED_LIST), list):
        data[_ENCODED_LIST] = [decoded(step) for step in data[_ENCODED_LIST]]
    return data


def encoded(data: dict[str, Any], encode: Callable[[str], str] = quote) -> str:
    """Write nested objects as a legacy payload: each nested member, then the whole.

    Args:
        data: A legacy object whose nested members are objects. Anything else
            a member holds is written as it is.
        encode: What stands in for URL encoding. The identity leaves every
            level as JSON text inside JSON text.
    """
    stated = dict(data)
    for key, value in data.items():
        if key.upper() in _ENCODED and isinstance(value, dict):
            stated[key] = encoded(value, encode)
        elif key.casefold() == _ENCODED_LIST.casefold() and isinstance(value, list):
            stated[key] = [
                encoded(step, encode) if isinstance(step, dict) else step
                for step in value
            ]
    return encode(json.dumps(stated, separators=(",", ":")))
