"""Datum identity, ensemble membership, and PROJ ensemble-cache workaround.

Private to the package.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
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

_GEODETIC = frozenset({"Geographic 2D CRS", "Geographic 3D CRS", "Geocentric CRS"})
_VERTICAL = "Vertical CRS"
_ENSEMBLE = "Datum Ensemble"

# WKT rounds inverse flattening to ~10 digits; GRS 1980 and WGS 84 differ at 1e-9.
_SAME_VALUE = 1e-9


@dataclass(frozen=True, slots=True)
class Datum:
    """Datum identity including ensemble members, ellipsoid figure, and prime meridian."""

    name: str
    members: frozenset[str] = frozenset()
    figure: tuple[float, float] | None = None
    meridian: float = 0.0

    def equals(self, other: Datum) -> bool:
        """Whether both represent the exact same datum, ellipsoid, and prime meridian."""
        return self.name == other.name and self._measured_as(other)

    def within(self, other: Datum) -> bool:
        """Whether this datum is ``other`` or one of the realisations ``other`` groups.

        Directional: an operation published on a realisation applies to a CRS on the
        ensemble, whereas an operation on the ensemble does not silently apply to a
        specific realisation.
        """
        named = self.name == other.name or self.name in other.members
        return named and self._measured_as(other)

    def same_as(self, other: Datum) -> bool:
        """Symmetric relation between two operations' datums (either within the other)."""
        return self.within(other) or other.within(self)

    def _measured_as(self, other: Datum) -> bool:
        return _same_figure(self.figure, other.figure) and math.isclose(
            self.meridian, other.meridian, rel_tol=_SAME_VALUE, abs_tol=_SAME_VALUE
        )


def datums(crs: CRS, *, vertical_ensembles: bool = False) -> tuple[Datum, ...]:
    """Datums of a CRS (component order for compound CRSs).

    Recovers registered datum ensembles when WKT1 omits them or PROJ's internal
    cache downgrades an ensemble into a plain ``Geodetic Reference Frame`` after
    identifying a PROJJSON CRS.
    """
    found: list[Datum] = []
    for part in crs.sub_crs_list or [crs]:
        datum = part.datum
        if datum is not None:
            found.append(_datum(part, datum))
        elif vertical_ensembles and part.type_name == _VERTICAL:
            ensemble = part.to_json_dict().get("datum_ensemble")
            if isinstance(ensemble, dict) and ensemble.get("name"):
                found.append(Datum(str(ensemble["name"]), _members(ensemble)))
    return tuple(found)


def position_datum(crs: CRS) -> Datum | None:
    """Horizontal/geodetic datum of a CRS, or None for a pure vertical CRS."""
    for part in crs.sub_crs_list or [crs]:
        if part.type_name != _VERTICAL and part.geodetic_crs is not None:
            found = datums(part)
            return found[0] if len(found) == 1 else None
    return None


def has_vertical(crs: CRS) -> bool:
    """Whether ``crs`` is a vertical CRS or a compound CRS with a vertical part."""
    return any(part.type_name == _VERTICAL for part in crs.sub_crs_list or [crs])


def namesakes(first: Sequence[Datum], second: Sequence[Datum]) -> tuple[str, ...]:
    """Datum names shared by both sequences where ellipsoid or prime meridian differs."""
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


def on_datum_of(crs: CRS, other: CRS) -> CRS | None:
    """Restate ``crs`` on ``other``'s datum ensemble when ``crs`` is a member realisation.

    Allows PROJ to construct a pure same-datum conversion without inserting a
    datum transformation between realisation and ensemble.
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


def _datum(part: CRS, datum: Any) -> Datum:
    ellipsoid = part.ellipsoid
    figure = (
        None
        if ellipsoid is None
        else (float(ellipsoid.semi_major_metre), float(ellipsoid.inverse_flattening))
    )
    identity = database_identity()
    found = _ensemble_under(datum, figure, identity)
    if found is None and datum.type_name == "Geodetic Reference Frame":
        geographic = part.geodetic_crs
        if geographic is not None and geographic.is_geographic:
            horizontal = geographic.to_2d()
            found = _resolve_plain_ensemble(
                horizontal.to_wkt(), str(datum.name), figure, identity
            )
    if found is None:
        found = (
            str(datum.name),
            _members(datum.to_json_dict())
            if datum.type_name == _ENSEMBLE
            else frozenset(),
        )
    return Datum(*found, figure, _meridian(part))


def _meridian(part: CRS) -> float:
    meridian = part.prime_meridian
    if not meridian:
        return 0.0
    return math.degrees(
        float(meridian.longitude) * float(meridian.unit_conversion_factor)
    )


def _ensemble_under(
    datum: Any, figure: tuple[float, float] | None, identity: DatabaseIdentity
) -> tuple[str, frozenset[str]] | None:
    """Recover a datum ensemble from a downgraded plain datum's own registry id."""
    if datum.type_name == _ENSEMBLE:
        return None
    identifier = _identifier(datum)
    if identifier is None:
        return None
    registered = _registered_ensemble(*identifier, identity)
    if registered is None or not _same_figure(registered[2], figure):
        return None
    return registered[0], registered[1]


@lru_cache(maxsize=512)
def _resolve_plain_ensemble(
    horizontal_wkt: str,
    datum_name: str,
    figure: tuple[float, float] | None,
    identity: DatabaseIdentity,
) -> tuple[str, frozenset[str]] | None:
    """Cached recovery of a datum ensemble from a plain geographic 2D CRS."""
    try:
        horizontal = CRS.from_wkt(horizontal_wkt)
    except CRSError:
        return None
    if identified := horizontal.to_authority(auth_name="EPSG", min_confidence=0):
        listed = CRS.from_authority(*identified)
        ensemble = listed.datum
        stated = (
            None
            if ensemble is None
            else (str(ensemble.name), _members(ensemble.to_json_dict()))
            if ensemble.type_name == _ENSEMBLE
            else _ensemble_under(ensemble, figure, identity)
        )
        if stated is not None and horizontal.equals(
            listed.to_2d(), ignore_axis_order=True
        ):
            return stated

    identifier = _listed_under(datum_name, identity)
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
    stated = datum.to_json_dict().get("id")
    if not isinstance(stated, dict):
        return None
    authority, code = stated.get("authority"), stated.get("code")
    if authority is None or code is None:
        return None
    return str(authority), str(code)


@lru_cache(maxsize=512)
def _listed_under(name: str, identity: DatabaseIdentity) -> tuple[str, str] | None:
    try:
        return _identifier(RegisteredDatum.from_name(name))
    except CRSError:
        return None


@lru_cache(maxsize=256)
def _registered_ensemble(
    authority: str, code: str, identity: DatabaseIdentity
) -> tuple[str, frozenset[str], tuple[float, float] | None] | None:
    try:
        registered = RegisteredDatum.from_authority(authority, code)
    except CRSError:
        return None
    if registered.type_name != _ENSEMBLE:
        return None
    stated = registered.to_json_dict()
    figure: tuple[float, float] | None = None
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
    return frozenset(
        str(member["name"])
        for member in ensemble.get("members", ())
        if isinstance(member, dict) and "name" in member
    )


def _same_figure(
    first: tuple[float, float] | None, second: tuple[float, float] | None
) -> bool:
    if first is None or second is None:
        return first is second
    return all(
        math.isclose(one, other, rel_tol=_SAME_VALUE, abs_tol=0.0)
        for one, other in zip(first, second, strict=True)
    )
