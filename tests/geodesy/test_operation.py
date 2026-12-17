"""An operation read on its own into the operation it names or states.

What a transformation resolves between two CRSs, a caller exporting an
operation needs without the pair: the operation as registered or as stated,
and the code it was given by, which is never worked out from the definition.
"""

from __future__ import annotations

import json

import pytest
from pyproj.crs import CoordinateOperation

from geodetic_engine.geodesy import (
    CombinedOperation,
    NotAnOperationError,
    Operation,
    OperationNotAvailableError,
    OperationNotFoundError,
    Transformation,
    available_operations,
    transform,
)
from geodetic_engine.geodesy.operation import parse_operations, states_an_operation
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
    found = Operation.from_user_input(reference)
    assert found.stated_authority_code == "EPSG:8517"
    assert found.operation == CoordinateOperation.from_epsg(8517)
    assert found.operation.to_json_dict()["type"] == "ConcatenatedOperation"


def test_a_candidate_with_a_code_is_read_by_it() -> None:
    candidate = next(
        candidate
        for candidate in available_operations("EPSG:4230", "EPSG:4326")
        if candidate.authority_code == "EPSG:1133"
    )
    assert Operation.from_user_input(candidate) == Operation.from_user_input(
        "EPSG:1133"
    )


def test_a_stated_operation_is_given_as_stated_with_the_code_it_states() -> None:
    """Its parameters are the definition, and its authCode is all that names it."""
    stated = Operation.from_user_input(payload())
    assert stated.stated_authority_code == "EPSG:1133"
    assert stated.operation.name == "ED_1950_To_WGS_1984_1"
    assert stated.operation.to_json_dict().get("id") is None
    as_object = Operation.from_user_input(parse_persistable_reference(payload()))
    assert as_object.stated_authority_code == "EPSG:1133"
    # The same operation, which nothing names: no code is worked out for it.
    for unstated in (payload(stated=False), GEOGTRAN):
        found = Operation.from_user_input(unstated)
        assert found.stated_authority_code is None
        assert found.operation == stated.operation


def test_an_operation_object_states_the_id_it_carries() -> None:
    registered = CoordinateOperation.from_epsg(1133)
    found = Operation.from_user_input(registered)
    assert found.operation is registered
    assert found.stated_authority_code == "EPSG:1133"
    without = registered.to_json_dict()
    del without["id"]
    unstated = Operation.from_user_input(CoordinateOperation.from_json_dict(without))
    assert unstated.stated_authority_code is None


def test_a_code_that_names_nothing_is_told_from_one_that_names_something_else() -> None:
    with pytest.raises(NotAnOperationError, match="projected crs 'ED50 / UTM zone"):
        Operation.from_user_input("EPSG:23031")
    for unknown in ("EPSG:99999999", 99999999, "NOAUTHORITY:1"):
        with pytest.raises(OperationNotFoundError, match="names no coordinate"):
            Operation.from_user_input(unknown)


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
        Operation.from_user_input(reference)
    assert not isinstance(refused.value, OperationNotAvailableError)


@pytest.mark.parametrize("reference", [["EPSG:1133"], True, None, b"EPSG:1133"])
def test_what_is_no_reference_is_a_type_error(reference: object) -> None:
    with pytest.raises(TypeError, match="an operation is read from"):
        Operation.from_user_input(reference)  # type: ignore[arg-type]


def test_an_operation_is_read_as_it_is() -> None:
    found = Operation.from_user_input("EPSG:1133")
    assert Operation.from_user_input(found) is found


def test_a_code_alone_is_read_by_authority_and_code() -> None:
    assert Operation.from_authority("EPSG", 8517) == Operation.from_user_input(
        "EPSG:8517"
    )
    assert Operation.from_authority(" epsg ", "08517").stated_authority_code == (
        "EPSG:8517"
    )
    # PROJ's own codes hold brackets and slashes.
    code = "ETRS89_TO_ETRS89-DEU[ETRS89/DREF91/2016]"
    assert Operation.from_authority("PROJ", code) == Operation.from_user_input(
        f"PROJ:{code}"
    )
    paired = parse_operations(f"PROJ:{code}+EPSG:5429")
    assert [(request.auth_name, request.code) for request in paired] == [
        ("PROJ", code),
        ("EPSG", "5429"),
    ]
    chained = parse_operations(f"[PROJ:{code},EPSG:1149]")
    assert [(request.auth_name, request.code) for request in chained] == [
        ("PROJ", code),
        ("EPSG", "1149"),
    ]
    for refused in ("1133 +proj=noop", "1133,1134", "1133+5335", "EPSG:1133"):
        with pytest.raises(ValueError, match="is not a code"):
            Operation.from_authority("EPSG", refused)
    with pytest.raises(ValueError, match="is not an authority name"):
        Operation.from_authority("urn:ogc", 1133)
    with pytest.raises(TypeError, match="a code is a string or an integer"):
        Operation.from_authority("EPSG", True)  # type: ignore[arg-type]


def test_a_payload_alone_is_read_as_a_persistable_reference() -> None:
    stated = Operation.from_persistable_reference(payload())
    assert stated == Operation.from_user_input(payload())
    with pytest.raises(ValueError, match="is not a persistableReference payload"):
        Operation.from_persistable_reference("EPSG:1133")


def test_an_osdu_id_alone_is_looked_up_as_a_transformation_record() -> None:
    """Any text is a record's data.ID here, as it is for a CRS's id."""
    with pytest.raises(OperationNotFoundError, match="records no OSDU id"):
        Operation.from_osdu_id("EPSG:1133")
    with pytest.raises(ValueError, match="is not an OSDU record id"):
        Operation.from_osdu_id(1133)  # type: ignore[arg-type]


def test_an_operation_read_from_a_code_is_applied_as_that_code() -> None:
    """PROJ chooses how to apply it, as it does for the code itself."""
    by_code = Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1133")
    read = Operation.from_user_input("EPSG:1133")
    for operation in (read, [read]):
        given = Transformation("EPSG:23031", "EPSG:4326", operation=operation)
        point = (500000.0, 6500000.0)
        assert given.transform(point).operation == by_code.transform(point).operation
        assert (
            given.transform(point).coordinates == by_code.transform(point).coordinates
        )


def test_an_operation_stated_outright_is_applied_as_stated() -> None:
    stated = Operation.from_persistable_reference(payload())
    given = Transformation("EPSG:4230", "EPSG:4326", operation=stated)
    as_payload = Transformation("EPSG:4230", "EPSG:4326", operation=payload())
    assert given.transform((3.0, 60.0)).coordinates == (
        as_payload.transform((3.0, 60.0)).coordinates
    )
    assert given.transform((3.0, 60.0)).operation.route == "chained"


def test_one_call_keeps_operations_apart() -> None:
    """transform() caches by the operation, so two must not share an entry."""
    first, second = (
        transform(
            "EPSG:4230",
            "EPSG:4326",
            [(3.0, 63.0)],
            operation=Operation.from_user_input(code),
        ).coordinates[0]
        for code in ("EPSG:1612", "EPSG:1613")
    )
    assert first != second


def test_a_combination_built_directly_states_what_an_operation_on_it_states() -> None:
    """A stated operation is resolved every time, never kept: on a side too."""
    stated = Operation.from_user_input(CoordinateOperation.from_epsg(3858))
    looked_up = Operation.from_user_input("EPSG:3858")

    assert states_an_operation(CombinedOperation(("EPSG:1133",), (stated,)))
    assert not states_an_operation(CombinedOperation(("EPSG:1133",), (looked_up,)))
