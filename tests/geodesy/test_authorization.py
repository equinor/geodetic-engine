"""Regression tests for strict operation and epoch authorization."""

import math
import sys
from pathlib import Path

import pytest
from pyproj import CRS, Transformer
from pyproj.crs import CoordinateOperation
from pyproj.transformer import TransformerGroup

from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    CoordinateReferenceSystem,
    MissingCoordinateEpochError,
    OperationNotAvailableError,
    OperationRequest,
    Transformation,
    available_operations,
)
from geodetic_engine.geodesy.operation import fully_requested


def test_projected_candidates_expose_datum_without_authorizing_it() -> None:
    candidates = available_operations(
        23031, 4326, extent=(450000, 6500000, 460000, 6510000)
    )
    (candidate,) = [
        c
        for c in candidates
        if c.datum_operation and c.datum_operation.authority_code == "EPSG:1613"
    ]
    assert candidate.authority_code is None
    assert candidate.datum_steps == (candidate.datum_operation,)
    assert candidate.usable and candidate.available
    assert candidate.accuracy == 1 and candidate.area_of_use is not None
    assert available_operations(4326, 3857)[0].datum_operation is None
    with pytest.raises(AmbiguousOperationError):
        Transformation(23031, 4326)


@pytest.mark.parametrize("source,target", [(4807, 4326), (27573, 4326), (4326, 27573)])
def test_datum_identity_spans_the_whole_registered_chain(
    source: int, target: int
) -> None:
    (candidate,) = available_operations(source, target, allow_ballpark=False)
    assert candidate.datum_operation is not None
    assert candidate.datum_operation.authority_code == "EPSG:8094"
    ids = ["EPSG:1763", "EPSG:1193"]
    assert [s.authority_code for s in candidate.datum_steps] == (
        ids[::-1] if source == 4326 else ids
    )


def test_registered_chain_uses_the_group_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from geodetic_engine.geodesy import transformation

    offered = transformation._offered

    def switch_after_search(
        source: CoordinateReferenceSystem,
        target: CoordinateReferenceSystem,
        search: transformation._Search,
    ) -> TransformerGroup:
        group = offered(source, target, search)
        monkeypatch.setattr(transformation, "database_identity", lambda: ())
        return group

    monkeypatch.setattr(transformation, "_offered", switch_after_search)
    (candidate,) = available_operations(27573, 4326, allow_ballpark=False)
    assert candidate.datum_operation is not None
    assert candidate.datum_operation.authority_code == "EPSG:8094"


@pytest.mark.parametrize(
    "source,target,expected",
    [
        ("EPSG:4283", "EPSG:9057", "EPSG:9687"),
        ("EPSG:9000", "EPSG:4283", "EPSG:9683"),
        ("EPSG:9309", "EPSG:4283", "EPSG:9685"),
        ("EPSG:3107", "EPSG:9057", "EPSG:9687"),
        ("EPSG:9057", "EPSG:3107", "EPSG:9687"),
    ],
)
def test_registered_chain_recognizes_geocentric_bridges(
    source: str, target: str, expected: str
) -> None:
    candidate = available_operations(source, target)[0]
    assert candidate.datum_operation is not None
    assert candidate.datum_operation.authority_code == expected


def test_a_datum_change_without_a_code_has_no_datum_identity() -> None:
    (ballpark,) = [c for c in available_operations(3107, 9057) if c.ballpark]
    assert [s.authority_code for s in ballpark.datum_steps] == [None]
    assert ballpark.datum_operation is None


def test_unreadable_optional_chain_metadata(tmp_path: Path) -> None:
    from geodetic_engine._referencing.database import registered_chains

    database = tmp_path / "proj.db"
    database.write_bytes(b"not a SQLite database")
    assert registered_chains(((str(database), 0, 0, 0, 0, 0, 0, 0),)) == {}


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


@pytest.mark.parametrize(
    ("target", "offset", "authorized"),
    [(4230, 0.0, True), (4326, 0.0, False), (4230, 1.0, False)],
)
def test_only_a_null_offset_within_one_datum_needs_no_request(
    target: int, offset: float, authorized: bool
) -> None:
    """A zero offset between two datums assumes they coincide: a datum change."""
    node = {
        "type": "Transformation",
        "name": "Null geographic offset",
        "source_crs": CRS(4230).to_json_dict(),
        "target_crs": CRS(target).to_json_dict(),
        "method": {
            "name": "Geographic2D offsets",
            "id": {"authority": "EPSG", "code": 9619},
        },
        "parameters": [
            {
                "name": name,
                "value": offset,
                "unit": "degree",
                "id": {"authority": "EPSG", "code": code},
            }
            for name, code in (("Latitude offset", 8601), ("Longitude offset", 8602))
        ],
    }
    assert fully_requested(node, ()) is authorized


def test_modified_fused_pipeline_is_not_authorized() -> None:
    transformation = Transformation("EPSG:4937", "EPSG:6172", operation="EPSG:11559")
    node = __import__("json").loads(transformation.operation.projjson)
    node["method"]["name"] = node["method"]["name"].replace(
        "multiplier=1", "multiplier=2"
    )
    assert not fully_requested(node, (OperationRequest.parse("EPSG:11559"),))


def test_interior_axisswap_around_vgridshift_is_not_authorized() -> None:
    transformation = Transformation("EPSG:4937", "EPSG:6172", operation="EPSG:11559")
    node = __import__("json").loads(transformation.operation.projjson)
    vgrid = "+step +inv +proj=vgridshift +grids=no_kv_href2008a.tif +multiplier=1"
    swapped = f"+step +proj=axisswap +order=2,1 {vgrid} +step +proj=axisswap +order=2,1"
    assert vgrid in node["method"]["name"]
    node["method"]["name"] = node["method"]["name"].replace(vgrid, swapped)
    assert not fully_requested(node, (OperationRequest.parse("EPSG:11559"),))


def test_mismatched_endpoint_vertical_adapter_is_not_authorized() -> None:
    transformation = Transformation("EPSG:4937", "EPSG:6172", operation="EPSG:11559")
    node = __import__("json").loads(transformation.operation.projjson)
    node["name"] = f"{node['name']} + Conversion from metre height to metre height"
    vgrid = "+step +inv +proj=vgridshift +grids=no_kv_href2008a.tif +multiplier=1"
    tampered = f"{vgrid} +step +proj=unitconvert +z_in=m +z_out=ft"
    node["method"]["name"] = node["method"]["name"].replace(vgrid, tampered)
    assert not fully_requested(node, (OperationRequest.parse("EPSG:11559"),))


def test_trailing_ensemble_to_realisation_bridge_is_refused() -> None:
    from geodetic_engine.geodesy import CoordinateReferenceSystem
    from geodetic_engine.geodesy._crs_tools import compound

    ed50_alicante = compound(
        CoordinateReferenceSystem.from_user_input("EPSG:23031"),
        CoordinateReferenceSystem.from_user_input("EPSG:5782"),
    )
    etrf2000_evrf = compound(
        CoordinateReferenceSystem.from_user_input("EPSG:9067"),
        CoordinateReferenceSystem.from_user_input("EPSG:5730"),
    )
    with pytest.raises(OperationNotAvailableError):
        Transformation(ed50_alicante, etrf2000_evrf, operation="EPSG:5661+EPSG:5429")
    with pytest.raises(OperationNotAvailableError):
        Transformation(etrf2000_evrf, ed50_alicante, operation="EPSG:5661+EPSG:5429")


def test_proj_still_turns_a_datum_ensemble_into_a_datum() -> None:
    """Canary: PROJ downgrades EPSG:4258's ensemble after identifying PROJJSON first."""
    import subprocess
    import sys

    text = CRS.from_epsg(4258).to_json()
    script = (
        "import sys\n"
        "from pyproj import CRS\n"
        "from geodetic_engine.geodesy import _datum\n"
        "CRS.from_json(sys.argv[1]).to_authority()\n"
        "degraded = CRS.from_epsg(4258)\n"
        "recovered = _datum.datums(degraded)[0]\n"
        "print(degraded.datum.type_name)\n"
        "print(recovered.name)\n"
        "print('AGRS2010 (ETRF2000)' in recovered.members)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script, text],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = completed.stdout.strip().splitlines()
    assert lines[0] == "Geodetic Reference Frame"
    assert lines[1] == "European Terrestrial Reference System 1989 ensemble"
    assert lines[2] == "True"


def test_realisation_operation_applies_to_ensemble_crs() -> None:
    result = Transformation(
        "EPSG:27700", "EPSG:4258", operation="EPSG:11509"
    ).transform((530000.0, 180000.0))
    assert result.coordinates[0] == pytest.approx((-0.12832889, 51.50399216), abs=1e-7)


def test_geoid_model_on_wrong_datum_is_refused() -> None:
    with pytest.raises(OperationNotAvailableError):
        Transformation("EPSG:4230", "EPSG:3855", operation="EPSG:3858")
