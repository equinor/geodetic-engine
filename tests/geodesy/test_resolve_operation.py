"""An operation reference read into the operation it names or states.

What a transformation resolves between two CRSs, a caller exporting an
operation needs without the pair: the operation as registered or as stated,
and the code it was given by, which is never worked out from the definition.
"""

from __future__ import annotations

import json

import pytest
from pyproj.crs import CoordinateOperation

from geodetic_engine.geodesy import (
    NotAnOperationError,
    OperationNotAvailableError,
    OperationNotFoundError,
    available_operations,
    resolve_operation,
)
from geodetic_engine.persistablereference import parse_persistable_reference

GEOGTRAN = (
    'GEOGTRAN["ED_1950_To_WGS_1984_1",'
    'GEOGCS["GCS_European_1950",DATUM["D_European_1950",'
    'SPHEROID["International_1924",6378388.0,297.0]],'
    'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]],'
    'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",'
    'SPHEROID["WGS_1984",6378137.0,298.257223563]],'
    'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]],'
    'METHOD["Geocentric_Translation"],PARAMETER["X_Axis_Translation",-87.0],'
    'PARAMETER["Y_Axis_Translation",-98.0],PARAMETER["Z_Axis_Translation",-121.0]]'
)


def payload(*, stated: bool = True) -> str:
    """An OSDU payload for ED50 to WGS 84 (1), with or without its authCode."""
    reference: dict[str, object] = {
        "name": "ED_1950_To_WGS_1984_1",
        "type": "ST",
        "wkt": GEOGTRAN,
    }
    if stated:
        reference["authCode"] = {"auth": "EPSG", "code": "1133"}
    return json.dumps(reference)


@pytest.mark.parametrize(
    "reference",
    [
        "EPSG:8517",
        "epsg:08517",
        8517,
        "urn:ogc:def:coordinateOperation:EPSG::8517",
        "[EPSG:8517]",
    ],
)
def test_a_code_gives_the_operation_as_registered(reference: str | int) -> None:
    """A chain stays the chain, where a bound CRS carries one collapsed step."""
    found = resolve_operation(reference)
    assert found.stated_authority_code == "EPSG:8517"
    assert found.operation == CoordinateOperation.from_epsg(8517)
    assert found.operation.to_json_dict()["type"] == "ConcatenatedOperation"


def test_a_candidate_with_a_code_is_read_by_it() -> None:
    candidate = next(
        candidate
        for candidate in available_operations("EPSG:4230", "EPSG:4326")
        if candidate.authority_code == "EPSG:1133"
    )
    assert resolve_operation(candidate) == resolve_operation("EPSG:1133")


def test_a_stated_operation_is_given_as_stated_with_the_code_it_states() -> None:
    """Its parameters are the definition, and its authCode is all that names it."""
    stated = resolve_operation(payload())
    assert stated.stated_authority_code == "EPSG:1133"
    assert stated.operation.name == "ED_1950_To_WGS_1984_1"
    assert stated.operation.to_json_dict().get("id") is None
    as_object = resolve_operation(parse_persistable_reference(payload()))
    assert as_object.stated_authority_code == "EPSG:1133"
    # The same operation, which nothing names: no code is worked out for it.
    for unstated in (payload(stated=False), GEOGTRAN):
        found = resolve_operation(unstated)
        assert found.stated_authority_code is None
        assert found.operation == stated.operation


def test_an_operation_object_states_the_id_it_carries() -> None:
    registered = CoordinateOperation.from_epsg(1133)
    found = resolve_operation(registered)
    assert found.operation is registered
    assert found.stated_authority_code == "EPSG:1133"
    without = registered.to_json_dict()
    del without["id"]
    unstated = resolve_operation(CoordinateOperation.from_json_dict(without))
    assert unstated.stated_authority_code is None


def test_a_code_that_names_nothing_is_told_from_one_that_names_something_else() -> None:
    with pytest.raises(NotAnOperationError, match="projected crs 'ED50 / UTM zone"):
        resolve_operation("EPSG:23031")
    for unknown in ("EPSG:99999999", 99999999, "NOAUTHORITY:1"):
        with pytest.raises(OperationNotFoundError, match="names no coordinate"):
            resolve_operation(unknown)


@pytest.mark.parametrize(
    "reference",
    [
        "ED50 to WGS 84 (1)",
        "+proj=pipeline +step +proj=axisswap +order=2,1",
        "EPSG:1133+EPSG:3858",
    ],
)
def test_what_names_no_single_operation_by_identifier_is_not_read(
    reference: str,
) -> None:
    """A name picks an operation only among those PROJ offers between two CRSs."""
    with pytest.raises(ValueError, match=r"by name or|names 2 operations") as refused:
        resolve_operation(reference)
    assert not isinstance(refused.value, OperationNotAvailableError)


@pytest.mark.parametrize("reference", [["EPSG:1133"], True, None, b"EPSG:1133"])
def test_what_is_no_reference_is_a_type_error(reference: object) -> None:
    with pytest.raises(TypeError, match="an operation is read from"):
        resolve_operation(reference)  # type: ignore[arg-type]
