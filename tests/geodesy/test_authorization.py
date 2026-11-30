"""Regression tests for strict operation and epoch authorization."""

import math
import sys
from collections.abc import Callable
from typing import Any

import pytest
from pyproj import CRS, Transformer
from pyproj.crs import CoordinateOperation

from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    MissingCoordinateEpochError,
    OperationNotAvailableError,
    OperationRequest,
    Transformation,
)
from geodetic_engine.geodesy.operation import distinct_requests, fully_requested


def test_conflicting_id_cannot_be_satisfied_by_name() -> None:
    node = CoordinateOperation.from_authority("EPSG", 1133).to_json_dict()
    node["id"] = {"authority": "CUSTOM", "code": 999}
    node["parameters"][0]["value"] = 10000
    assert not OperationRequest.parse("EPSG:1133").is_satisfied_by(node)


@pytest.mark.parametrize("operations", ["EPSG:11028", "EPSG:11559"])
def test_partial_compound_request_is_refused(operations: str) -> None:
    with pytest.raises(OperationNotAvailableError):
        Transformation("EPSG:4979", "EPSG:6172", operation=operations)


def test_projection_request_does_not_authorize_a_datum_shift() -> None:
    with pytest.raises(OperationNotAvailableError):
        Transformation("EPSG:4326", "EPSG:25832", operation="EPSG:16032")


@pytest.mark.skipif(
    not sys.get_int_max_str_digits(), reason="Python writes out integers of any length"
)
def test_an_operation_code_too_long_to_write_out_is_not_available() -> None:
    too_long = 10 ** (2 * sys.get_int_max_str_digits())
    with pytest.raises(OperationNotAvailableError, match="too long to be an EPSG code"):
        OperationRequest.parse(too_long)
    with pytest.raises(OperationNotAvailableError, match="too long to be an EPSG code"):
        Transformation("EPSG:4326", "EPSG:25832", operation=too_long)


def test_a_dynamic_frame_alone_does_not_require_an_epoch() -> None:
    """ITRF2014 to ITRF2014: the frame is dynamic, the arithmetic is not."""
    transformation = Transformation("EPSG:7912", "EPSG:7789")
    assert not transformation.requires_epoch
    assert transformation.transform((10, 60, 0)).coordinates
    assert (
        transformation.transform((10, 60, 0), coordinate_epoch=2010).coordinate_epoch
        == 2010
    )


def test_a_static_helmert_out_of_a_dynamic_frame_needs_no_epoch() -> None:
    """EPSG declares WGS 72 dynamic, but EPSG:1237 is a plain seven parameter shift.

    PROJ returns identical coordinates at every epoch, so demanding one would
    refuse valid work without preventing any error.
    """
    transformation = Transformation("EPSG:4326", "EPSG:32232", operation="EPSG:1237")
    assert not transformation.requires_epoch
    unstated = transformation.transform((7.0, 52.0)).coordinates
    assert (
        unstated
        == transformation.transform((7.0, 52.0), coordinate_epoch=2026.0).coordinates
    )


def test_a_time_dependent_operation_requires_an_epoch() -> None:
    """EPSG:8366 carries rates of change, so the epoch enters the arithmetic."""
    transformation = Transformation("EPSG:7789", "EPSG:8401", operation="EPSG:8366")
    assert transformation.requires_epoch
    with pytest.raises(MissingCoordinateEpochError):
        transformation.transform((10, 60, 0))
    early = transformation.transform((10, 60, 0), coordinate_epoch=2000.0).coordinates
    late = transformation.transform((10, 60, 0), coordinate_epoch=2020.0).coordinates
    assert early != late


@pytest.mark.parametrize("epoch", [math.nan, math.inf, -math.inf])
def test_nonfinite_epoch_is_refused(epoch: float) -> None:
    with pytest.raises(MissingCoordinateEpochError):
        Transformation("EPSG:4326", "EPSG:3857").transform(
            (10, 60), coordinate_epoch=epoch
        )


@pytest.mark.parametrize("version", ["WKT1_ESRI", "WKT1_GDAL"])
@pytest.mark.parametrize("source_code, target_code", [(4326, 3857), (4258, 25832)])
@pytest.mark.parametrize("inverse", [False, True])
def test_wkt1_representation_does_not_require_a_datum_operation(
    version: str, source_code: int, target_code: int, inverse: bool
) -> None:
    geographic = CRS.from_wkt(CRS(source_code).to_wkt(version))
    projected = CRS(target_code)
    source, target = (projected, geographic) if inverse else (geographic, projected)
    point = (500000.0, 6650000.0) if inverse else (10.0, 60.0)
    expected = Transformer.from_crs(
        source, target, always_xy=True, allow_ballpark=False
    ).transform(*point)

    transformation = Transformation(source, target)
    result = transformation.transform(point)

    assert result.coordinates[0] == pytest.approx(expected, abs=1e-9)
    assert transformation.operation.requested is None
    assert not transformation.operation.ballpark
    assert result.pipeline is not None
    assert Transformer.from_pipeline(result.pipeline).transform(
        *point
    ) == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize("code", [4326, 4258])
def test_wkt1_identity_conversion_is_allowed(code: int) -> None:
    source = CRS.from_wkt(CRS(code).to_wkt("WKT1_ESRI"))
    result = Transformation(source, code).transform((10.0, 60.0))
    assert result.coordinates[0] == pytest.approx((10.0, 60.0))


@pytest.mark.parametrize("allow_any_operation", [False, True])
@pytest.mark.parametrize("source_code, target_code", [(4230, 4326), (4326, 25832)])
def test_wkt1_datum_change_still_requires_an_operation(
    source_code: int, target_code: int, allow_any_operation: bool
) -> None:
    source = CRS.from_wkt(CRS(source_code).to_wkt("WKT1_ESRI"))
    with pytest.raises(AmbiguousOperationError):
        Transformation(source, target_code, allow_any_operation=allow_any_operation)


def test_automatic_datum_selection_is_refused() -> None:
    with pytest.raises(AmbiguousOperationError):
        Transformation("EPSG:4230", "EPSG:4326", allow_any_operation=True)


def test_pyproj_group_index_error_is_wrapped() -> None:
    with pytest.raises(OperationNotAvailableError, match="PROJ cannot build"):
        Transformation("EPSG:2985", "EPSG:3031", operation="EPSG:1921")


def test_modified_fused_pipeline_is_not_authorized() -> None:
    transformation = Transformation("EPSG:4937", "EPSG:6172", operation="EPSG:11559")
    node = __import__("json").loads(transformation.operation.projjson)
    node["method"]["name"] = node["method"]["name"].replace(
        "multiplier=1", "multiplier=2"
    )
    assert not fully_requested(node, (OperationRequest.parse("EPSG:11559"),))


def kept(*requests: OperationRequest) -> list[OperationRequest]:
    """The requests left of those given, to compare one by one with ``is``."""
    return list(distinct_requests(requests))


def same(found: list[OperationRequest], *expected: OperationRequest) -> bool:
    """Whether they are these requests themselves: a stated one equals its twin."""
    return len(found) == len(expected) and all(
        one is other for one, other in zip(found, expected, strict=True)
    )


def test_a_code_and_the_name_it_is_registered_under_are_one_request() -> None:
    """The code is the one kept, wherever the name came: it says which operation."""
    by_code = OperationRequest.parse("EPSG:3858")
    by_name = OperationRequest.parse("WGS 84 to EGM2008 height (1)")
    as_a_candidate_names_it = OperationRequest.parse(
        "Inverse of WGS 84 to EGM2008 height (1)"
    )
    other = OperationRequest.parse("EPSG:1133")

    assert same(kept(by_name, other, by_code, as_a_candidate_names_it), by_code, other)
    assert same(kept(by_code, by_name, OperationRequest.parse(3858)), by_code)
    assert same(kept(by_name, as_a_candidate_names_it), by_name)
    assert same(kept(by_name, other), by_name, other)


def test_a_name_two_codes_are_registered_under_is_one_of_those_given() -> None:
    """EPSG:9223, which is deprecated, and EPSG:9225 are both "WGS 84 to ETRS89 (2)"."""
    current, deprecated = (
        OperationRequest.parse(code) for code in ("EPSG:9225", "EPSG:9223")
    )
    by_name = OperationRequest.parse("WGS 84 to ETRS89 (2)")

    assert same(kept(by_name, current, deprecated), current, deprecated)
    assert same(kept(deprecated, by_name), deprecated)


def restated(change: Callable[[dict[str, Any]], object]) -> OperationRequest:
    """ED50 to WGS 84 (1), EPSG:1133, stated with a change to its PROJJSON."""
    node = CoordinateOperation.from_epsg(1133).to_json_dict()
    change(node)
    return OperationRequest.stated(CoordinateOperation.from_json_dict(node))


def test_a_stated_operation_is_the_registered_one_where_it_is_defined_as_it_is() -> (
    None
):
    """Stated as the registry defines it, it is what its code and its name refer to.

    Identifiers and remarks define nothing. Read back from its WKT, which
    drops them from the objects inside it, an operation is the one it was,
    and without the code it carries it is the one a code beside it names. The
    request by code is the one kept, wherever it came, so the order they are
    given in decides nothing.

    Altered in a parameter, in its name or in its accuracy it is another
    operation, under the same code, and it is kept beside them.
    """
    registered = CoordinateOperation.from_epsg(1133)
    stated, again, read_back = (
        OperationRequest.stated(operation)
        for operation in (
            registered,
            CoordinateOperation.from_epsg(1133),
            CoordinateOperation.from_string(registered.to_wkt()),
        )
    )
    without_code = restated(lambda node: node.pop("id"))
    altered, altered_again = (
        restated(lambda node: node["parameters"][0].update(value=-88)) for _ in range(2)
    )
    renamed = restated(lambda node: node.update(name="mine"))
    less_accurate = restated(lambda node: node.update(accuracy="99"))
    by_code = OperationRequest.parse("EPSG:1133")
    by_name = OperationRequest.parse("ED50 to WGS 84 (1)")

    assert read_back.definition is not None
    assert read_back.definition.to_json() != registered.to_json()
    assert same(kept(stated, by_code, again, altered), by_code, altered)
    assert same(kept(by_code, stated, by_name), by_code)
    assert same(kept(by_name, stated), stated)
    assert same(kept(read_back, by_name, stated), read_back)
    assert same(kept(read_back, by_code), by_code)
    assert same(kept(without_code, by_name, by_code), by_code)
    assert same(kept(by_name, altered, altered_again), by_name, altered)
    assert same(kept(renamed, by_code, less_accurate), renamed, by_code, less_accurate)
    assert same(kept(stated), stated)
