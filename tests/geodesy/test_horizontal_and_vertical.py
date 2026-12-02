"""Tests for combined horizontal + vertical transformations in a single pipeline."""

from __future__ import annotations

import json
import re
from typing import Any

import numpy as np
import pytest
from pyproj import CRS, Transformer
from pyproj.crs import CoordinateOperation
from pyproj.enums import TransformDirection

from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    CoordinateReferenceSystem,
    OperationNotAvailableError,
    OperationRoute,
    Transformation,
    combined,
    transform,
)
from geodetic_engine.geodesy._crs_tools import compound
from geodetic_engine.geodesy.operation import parse_operations


def _compound(horizontal: str | CRS, vertical: str | CRS) -> CoordinateReferenceSystem:
    return compound(
        CoordinateReferenceSystem.from_user_input(horizontal),
        CoordinateReferenceSystem.from_user_input(vertical),
    )


def _with_vertical_unit(epsg: int, factor: float, name: str) -> CRS:
    node = CRS.from_epsg(epsg).to_json_dict()
    node["coordinate_system"]["axis"][0]["unit"] = {
        "type": "LinearUnit",
        "name": name,
        "conversion_factor": factor,
    }
    node.pop("id", None)
    return CRS.from_json_dict(node)


# --- Acceptance table from issue #42 (forward, reverse, both spellings, replay) ---


@pytest.mark.parametrize(
    ("source", "target", "operations", "point", "expected", "tol"),
    [
        pytest.param(
            _compound("EPSG:23031", "EPSG:5782"),
            _compound("EPSG:25831", "EPSG:5730"),
            "EPSG:5661+EPSG:5429",
            (430600.0, 4582300.0, 12.0),
            (430505.8869, 4582095.6520, 11.5272),
            1e-4,
            id="row1-spain-projected-h-and-v",
        ),
        pytest.param(
            "EPSG:4979",
            _compound("EPSG:23031", "EPSG:3855"),
            "EPSG:1133+EPSG:3858",
            (2.0, 59.5, 70.0),
            (443477.2022, 6596370.4707, 24.0745),
            1e-4,
            id="row2-wgs84-3d-to-ed50-egm2008",
        ),
        pytest.param(
            "EPSG:7405",
            "EPSG:4937",
            "EPSG:11509+EPSG:11879",
            (530000.0, 180000.0, 20.0),
            (-0.12832889, 51.50399216, 65.5444),
            1e-4,
            id="row3-gb-ostn15-osgm15",
        ),
        pytest.param(
            "EPSG:7415",
            "EPSG:4937",
            "EPSG:11481+EPSG:11482",
            (155000.0, 463000.0, 10.0),
            (5.38720365, 52.15517289, 53.2772),
            1e-4,
            id="row4-nl-rdnaptrans2018",
        ),
    ],
)
def test_issue_42_acceptance_cases(
    source: str | CoordinateReferenceSystem,
    target: str | CoordinateReferenceSystem,
    operations: str,
    point: tuple[float, float, float],
    expected: tuple[float, float, float],
    tol: float,
) -> None:
    fwd = transform(source, target, point, operation=operations)
    assert fwd.coordinates[0] == pytest.approx(expected, abs=tol)
    assert len(fwd.operation.parts) == 2
    assert fwd.pipeline is not None
    assert Transformer.from_pipeline(fwd.pipeline).transform(*point) == pytest.approx(
        fwd.coordinates[0], abs=1e-9
    )

    # The short form and combined() name the same two operations.
    horizontal, vertical = operations.split("+")
    short = transform(
        source, target, point, operation=f"{horizontal}+{vertical.split(':')[1]}"
    )
    assert short.coordinates[0] == pytest.approx(fwd.coordinates[0], abs=1e-12)
    joined = transform(source, target, point, operation=combined(horizontal, vertical))
    assert joined.coordinates[0] == pytest.approx(fwd.coordinates[0], abs=1e-12)

    # Reversing source/target CRSs must invert the transformation.
    rev = transform(target, source, fwd.coordinates[0], operation=operations)
    assert rev.coordinates[0] == pytest.approx(point, abs=1e-4)


def test_single_vertical_op_between_compound_crss() -> None:
    src = _compound("EPSG:4258", "EPSG:5782")
    tgt = _compound("EPSG:4258", "EPSG:5730")
    res = transform(src, tgt, (2.17, 41.39, 12.0), operation="EPSG:5429")
    assert res.coordinates[0] == pytest.approx((2.17, 41.39, 11.5272), abs=1e-4)

    stated = transform(
        src, tgt, (2.17, 41.39, 12.0), operation=CoordinateOperation.from_epsg(5429)
    )
    assert stated.coordinates[0] == pytest.approx(res.coordinates[0], abs=1e-9)
    assert stated.operation.route is OperationRoute.CHAINED


def test_stated_geoid_combined_matches_proj_fused_pipeline() -> None:
    tgt = _compound("EPSG:23031", "EPSG:3855")
    named = transform(
        "EPSG:4979", tgt, (2.0, 59.5, 70.0), operation="EPSG:1133+EPSG:3858"
    )
    stated = transform(
        "EPSG:4979",
        tgt,
        (2.0, 59.5, 70.0),
        operation=combined("EPSG:1133", CoordinateOperation.from_epsg(3858)),
    )
    assert stated.operation.route is OperationRoute.CHAINED
    assert stated.coordinates[0] == pytest.approx(named.coordinates[0], abs=1e-9)
    assert stated.pipeline == named.pipeline
    assert [
        (p.authority_code, p.execution_direction) for p in stated.operation.parts
    ] == [
        ("EPSG:3858", TransformDirection.FORWARD),
        ("EPSG:1133", TransformDirection.INVERSE),
    ]


def test_deprecated_and_non_default_operations_compile_minimally() -> None:
    tgt = _compound("EPSG:32632", "EPSG:5941")
    tfm = Transformation("EPSG:4937", tgt, operation="EPSG:1149+EPSG:9485")
    res = tfm.transform((10.65894583, 60.93562145, 62.458))
    assert res.operation.route is OperationRoute.CHAINED
    assert res.coordinates[0] == pytest.approx(
        (589900.3751, 6756754.3263, 23.7946), abs=1e-4
    )
    assert res.pipeline is not None
    # Optimal 3-step pipeline: deg->rad, vgridshift, utm (no push/pop, no noop).
    steps = res.pipeline.removeprefix("proj=pipeline step ").split(" step ")
    assert len(steps) == 3
    assert "proj=push" not in res.pipeline


def test_depth_and_feet_helmert_gives_metres_upwards_and_converts_once() -> None:
    ft_depth = _with_vertical_unit(5715, 0.3048, "foot")
    src_m_depth = _compound("EPSG:23031", "EPSG:5715")
    src_m_height = _compound("EPSG:23031", "EPSG:5714")
    src_ft_depth = _compound("EPSG:23031", ft_depth)
    tgt_m_height = _compound("EPSG:4326", "EPSG:5714")

    # 3000 m down == -3000 m height: horizontal result must be identical.
    from_height = transform(
        src_m_height,
        tgt_m_height,
        (500000.0, 6600000.0, -3000.0),
        operation="EPSG:1133",
    )
    from_depth = transform(
        src_m_depth, tgt_m_height, (500000.0, 6600000.0, 3000.0), operation="EPSG:1133"
    )
    from_ft = transform(
        src_ft_depth,
        tgt_m_height,
        (500000.0, 6600000.0, 3000.0 / 0.3048),
        operation="EPSG:1133",
    )
    assert from_depth.coordinates[0] == pytest.approx(
        from_height.coordinates[0], abs=1e-9
    )
    assert from_ft.coordinates[0] == pytest.approx(from_height.coordinates[0], abs=1e-9)

    # Height unit+sign conversion must happen ONCE (before push v_3), not twice.
    assert from_ft.pipeline is not None
    assert from_ft.pipeline.count("proj=axisswap order=1,2,-3") == 1
    assert from_ft.pipeline.count("proj=unitconvert z_in=0.3048 z_out=1.0") == 1


def test_hub_datum_third_datum_chain_works_both_ways() -> None:
    # ED50/UTM31 + EGM2008 -> ETRS89 3D via WGS 84 hub datum:
    # ED50 --(EPSG:1133)--> WGS 84 --(EPSG:3858 inv)--> EGM2008->ellip --(EPSG:1149 inv)--> ETRS89
    src = _compound("EPSG:23031", "EPSG:3855")
    ops = "[EPSG:1133,EPSG:1149]+EPSG:3858"
    pt = (443477.2022, 6596370.4707, 24.0745)

    fwd = transform(src, "EPSG:4937", pt, operation=ops)
    assert fwd.coordinates[0] == pytest.approx((2.0, 59.5, 70.0), abs=1e-4)
    assert [(p.authority_code, p.execution_direction) for p in fwd.operation.parts] == [
        ("EPSG:1133", TransformDirection.FORWARD),
        ("EPSG:3858", TransformDirection.INVERSE),
        ("EPSG:1149", TransformDirection.INVERSE),
    ]
    assert fwd.pipeline is not None
    assert fwd.pipeline.count("proj=utm") == 1

    rev = transform("EPSG:4937", src, fwd.coordinates[0], operation=ops)
    # 2D Helmert (push/pop v_3) has ~0.5 mm forward/inverse height asymmetry.
    assert rev.coordinates[0] == pytest.approx(pt, abs=1e-3)
    assert rev.coordinates[0][2] == pytest.approx(pt[2], abs=1e-9)


def test_geocentric_crs_to_compound_crs_named_and_stated() -> None:
    tgt = _compound("EPSG:23031", "EPSG:3855")
    # Forward from WGS 84 3D -> WGS 84 Geocentric (X, Y, Z)
    xyz = transform("EPSG:4979", "EPSG:4978", (2.0, 59.5, 70.0)).coordinates[0]

    named = transform("EPSG:4978", tgt, xyz, operation="EPSG:1133+EPSG:3858")
    stated = transform(
        "EPSG:4978",
        tgt,
        xyz,
        operation=combined("EPSG:1133", CoordinateOperation.from_epsg(3858)),
    )
    assert named.coordinates[0] == pytest.approx(
        (443477.2022, 6596370.4707, 24.0745), abs=1e-4
    )
    assert stated.coordinates[0] == pytest.approx(named.coordinates[0], abs=1e-9)

    back = transform(
        tgt,
        "EPSG:4978",
        stated.coordinates[0],
        operation=combined("EPSG:1133", CoordinateOperation.from_epsg(3858)),
    )
    assert back.coordinates[0] == pytest.approx(xyz, abs=1e-3)


def test_bound_crs_inside_compound_crs_combines_with_vertical_op() -> None:
    bound_ed50 = CRS.from_json_dict(
        {
            "type": "BoundCRS",
            "source_crs": CRS.from_epsg(23031).to_json_dict(),
            "target_crs": CRS.from_epsg(4326).to_json_dict(),
            "transformation": CoordinateOperation.from_epsg(1133).to_json_dict(),
        }
    )
    bound_compound = CRS.from_json_dict(
        {
            "type": "CompoundCRS",
            "name": "Bound ED50 UTM31 + EGM2008",
            "components": [
                bound_ed50.to_json_dict(),
                CRS.from_epsg(3855).to_json_dict(),
            ],
        }
    )
    res = transform(
        bound_compound,
        "EPSG:4979",
        (443477.2022, 6596370.4707, 24.0745),
        operation="EPSG:3858",
    )
    assert res.coordinates[0] == pytest.approx((2.0, 59.5, 70.0), abs=1e-4)
    assert res.operation.requested == "EPSG:3858"
    assert res.operation.bound_operations == ("EPSG:1133",)
    assert res.operation.route is OperationRoute.CHAINED
    assert [p.authority_code for p in res.operation.parts] == ["EPSG:1133", "EPSG:3858"]
    bound_part, req_part = res.operation.parts
    assert bound_part.requested is None
    assert bound_part.bound_operations == ("EPSG:1133",)
    assert bound_part.route is OperationRoute.BOUND
    assert req_part.requested == "EPSG:3858"
    assert req_part.bound_operations == ()
    assert req_part.route is OperationRoute.CHAINED


def test_bound_crs_preserves_altered_and_synthesized_parameters() -> None:
    op1133 = CoordinateOperation.from_epsg(1133).to_json_dict()
    op1133["parameters"][0]["value"] = -187.0
    altered_bound = CRS.from_json_dict(
        {
            "type": "BoundCRS",
            "source_crs": CRS.from_epsg(23031).to_json_dict(),
            "target_crs": CRS.from_epsg(4326).to_json_dict(),
            "transformation": op1133,
        }
    )
    altered_compound = CRS.from_json_dict(
        {
            "type": "CompoundCRS",
            "name": "Altered ED50 + EGM2008",
            "components": [
                altered_bound.to_json_dict(),
                CRS.from_epsg(3855).to_json_dict(),
            ],
        }
    )
    synth_bound = altered_bound.to_json_dict()
    synth_bound["transformation"].pop("id", None)
    synth_bound["transformation"]["name"] = "Synthesized ED50 shift"
    synth_bound["transformation"]["parameters"][0] = {
        "name": "X-axis translation",
        "value": -0.187,
        "unit": {"type": "LinearUnit", "name": "kilometre", "conversion_factor": 1000},
        "id": {"authority": "EPSG", "code": 8605},
    }
    synth_compound = CRS.from_json_dict(
        {
            "type": "CompoundCRS",
            "name": "Synthesized ED50 + EGM2008",
            "components": [synth_bound, CRS.from_epsg(3855).to_json_dict()],
        }
    )

    pt = (443477.2022, 6596370.4707, 24.0745)
    res_altered = transform(altered_compound, "EPSG:4979", pt, operation="EPSG:3858")
    res_synth = transform(synth_compound, "EPSG:4979", pt, operation="EPSG:3858")
    assert res_altered.pipeline is not None and "x=-187" in res_altered.pipeline
    assert res_synth.coordinates[0] == pytest.approx(
        res_altered.coordinates[0], abs=1e-12
    )
    assert res_synth.operation.bound_operations == ("Synthesized ED50 shift",)
    assert res_synth.operation.parts[0].authority_code is None
    assert res_synth.operation.parts[0].requested is None


def test_same_bound_horizontal_bypasses_binding_for_identity_and_height_conversions() -> (
    None
):
    bound_ed50 = CRS.from_json_dict(
        {
            "type": "BoundCRS",
            "source_crs": CRS.from_epsg(23031).to_json_dict(),
            "target_crs": CRS.from_epsg(4326).to_json_dict(),
            "transformation": CoordinateOperation.from_epsg(1133).to_json_dict(),
        }
    )
    egm_ft = _with_vertical_unit(3855, 0.3048, "foot")
    egm_depth_node = CRS.from_epsg(3855).to_json_dict()
    egm_depth_node.pop("id", None)
    egm_depth_node["name"] = "EGM2008 depth"
    egm_depth_node["coordinate_system"]["axis"][0]["direction"] = "down"

    def _bound_comp(v_crs: dict[str, object], name: str) -> CRS:
        return CRS.from_json_dict(
            {
                "type": "CompoundCRS",
                "name": name,
                "components": [bound_ed50.to_json_dict(), v_crs],
            }
        )

    c_m = _bound_comp(CRS.from_epsg(3855).to_json_dict(), "Bound ED50 + EGM2008 m")
    c_ft = _bound_comp(egm_ft.to_json_dict(), "Bound ED50 + EGM2008 ft")
    c_depth = _bound_comp(egm_depth_node, "Bound ED50 + EGM2008 depth")
    pt = (443477.2022, 6596370.4707, 24.0745)

    ident = transform(c_m, c_m, pt)
    assert ident.coordinates[0] == pytest.approx(pt, abs=1e-9)
    assert ident.operation.bound_operations == ()

    to_ft = transform(c_m, c_ft, pt)
    assert to_ft.coordinates[0] == pytest.approx(
        (pt[0], pt[1], pt[2] / 0.3048), abs=1e-6
    )
    assert to_ft.operation.bound_operations == ()

    to_depth = transform(c_m, c_depth, pt)
    assert to_depth.coordinates[0] == pytest.approx((pt[0], pt[1], -pt[2]), abs=1e-9)
    assert to_depth.operation.bound_operations == ()


def test_emit_steps_proj_error_is_wrapped_as_operation_not_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyproj.exceptions import ProjError

    from geodetic_engine.geodesy import _compose

    def _fail(*args: object, **kwargs: object) -> list[str]:
        raise ProjError("adapter failure")

    monkeypatch.setattr(_compose, "emit_steps", _fail)
    src = _compound("EPSG:23031", "EPSG:3855")
    with pytest.raises(OperationNotAvailableError, match="adapter failure"):
        Transformation(
            src,
            "EPSG:4979",
            operation=combined("EPSG:1133", CoordinateOperation.from_epsg(3858)),
        )


def test_coupled_helmert_geoid_round_trips_accurately() -> None:
    tgt = _compound("EPSG:10639", "EPSG:10642")
    pt = (-63.24, 17.63, 100.0)
    there = transform("EPSG:4979", tgt, pt, operation="EPSG:10648+EPSG:10675")
    back = transform(
        tgt, "EPSG:4979", there.coordinates[0], operation="EPSG:10648+EPSG:10675"
    )
    assert back.coordinates[0] == pytest.approx(pt, abs=1e-7)


def test_duplicate_requests_are_deduplicated() -> None:
    tgt = _compound("EPSG:23031", "EPSG:3855")
    res = transform(
        "EPSG:4979",
        tgt,
        (2.0, 59.5, 70.0),
        operation=combined(
            "EPSG:1133",
            [
                "EPSG:3858",
                CoordinateOperation.from_epsg(3858),
                "WGS 84 to EGM2008 height (1)",
            ],
        ),
    )
    assert res.coordinates[0] == pytest.approx(
        (443477.2022, 6596370.4707, 24.0745), abs=1e-4
    )
    assert len(res.operation.parts) == 2


def test_parts_serialize_to_json() -> None:
    res = transform(
        "EPSG:7415",
        "EPSG:4937",
        (155000.0, 463000.0, 10.0),
        operation="EPSG:11481+EPSG:11482",
    )
    payload = json.loads(json.dumps(res.to_json_dict()))["operation"]
    assert [p["applied"] for p in payload["parts"]] == ["EPSG:11481", "EPSG:11482"]
    assert [p["execution_direction"] for p in payload["parts"]] == [
        "FORWARD",
        "INVERSE",
    ]


def test_arrays_and_batches_match_single_point() -> None:
    tfm = Transformation(
        "EPSG:4979",
        _compound("EPSG:23031", "EPSG:3855"),
        operation=combined("EPSG:1133", CoordinateOperation.from_epsg(3858)),
    )
    pts = np.array([[2.0, 59.5, 70.0], [2.5, 60.0, 120.0]])
    arr = tfm.transform_arrays(pts).to_numpy()
    single = np.array([tfm.transform(row.tolist()).coordinates[0] for row in pts])
    np.testing.assert_allclose(arr, single, atol=1e-12)


def test_missing_horizontal_or_vertical_operation_is_refused() -> None:
    src = _compound("EPSG:23031", "EPSG:5782")
    tgt = _compound("EPSG:25831", "EPSG:5730")
    with pytest.raises(AmbiguousOperationError):
        Transformation(src, tgt)
    with pytest.raises(OperationNotAvailableError):
        Transformation(src, tgt, operation="EPSG:5661")
    with pytest.raises(OperationNotAvailableError):
        Transformation(src, tgt, operation="EPSG:5429")


def test_unbridged_third_datum_vertical_op_is_refused() -> None:
    src = _compound("EPSG:23031", "EPSG:3855")
    with pytest.raises(OperationNotAvailableError):
        Transformation(src, "EPSG:4937", operation="EPSG:5661+EPSG:3858")


def test_hub_chain_with_position_free_vertical_op_reverses_unambiguously() -> None:
    src = _compound("EPSG:23031", "EPSG:5782")
    tgt = _compound("EPSG:25831", "EPSG:5730")
    ops = "[EPSG:1133,EPSG:1149]+EPSG:5429"
    pt = (430600.0, 4582300.0, 12.0)

    fwd = transform(src, tgt, pt, operation=ops)
    rev = transform(tgt, src, fwd.coordinates[0], operation=ops)
    assert rev.coordinates[0] == pytest.approx(pt, abs=1e-2)


def test_projected_interpolation_vertical_op_replays_forward_and_inverse() -> None:
    src = _compound("EPSG:4123", "EPSG:5717")
    tgt = _compound("EPSG:4123", "EPSG:3900")
    pt = (25.0, 61.0, 50.0)

    res = transform(src, tgt, pt, operation=CoordinateOperation.from_epsg(10705))
    assert res.pipeline is not None
    compiled = Transformer.from_pipeline(res.pipeline)
    assert compiled.transform(*pt, errcheck=True) == pytest.approx(
        res.coordinates[0], abs=1e-9
    )
    assert compiled.transform(
        *res.coordinates[0], direction=TransformDirection.INVERSE, errcheck=True
    ) == pytest.approx(pt, abs=1e-7)


def test_unused_optional_binding_with_missing_grid_does_not_fail_pure_conversions() -> (
    None
):
    from pyproj.crs import BoundCRS

    from geodetic_engine.geodesy import MissingGridError

    op_missing = CoordinateOperation.from_json_dict(
        {
            "type": "Transformation",
            "name": "Missing grid shift",
            "source_crs": CRS.from_epsg(4230).to_json_dict(),
            "target_crs": CRS.from_epsg(4326).to_json_dict(),
            "method": {"name": "NTv2", "id": {"authority": "EPSG", "code": 9615}},
            "parameters": [
                {
                    "name": "Latitude and longitude difference file",
                    "value": "no_such_grid_xyz.gsb",
                    "id": {"authority": "EPSG", "code": 8656},
                }
            ],
        }
    )
    bound_missing = BoundCRS(CRS.from_epsg(23031), CRS.from_epsg(4326), op_missing)
    c_m = CRS.from_json_dict(
        {
            "type": "CompoundCRS",
            "name": "Missing-grid ED50 + EGM2008 m",
            "components": [
                bound_missing.to_json_dict(),
                CRS.from_epsg(3855).to_json_dict(),
            ],
        }
    )
    c_ft = CRS.from_json_dict(
        {
            "type": "CompoundCRS",
            "name": "Missing-grid ED50 + EGM2008 ft",
            "components": [
                bound_missing.to_json_dict(),
                _with_vertical_unit(3855, 0.3048, "foot").to_json_dict(),
            ],
        }
    )
    pt = (443477.2, 6596370.5, 24.0)
    assert transform(c_m, c_m, pt).coordinates[0] == pytest.approx(pt, abs=1e-9)
    assert transform(c_m, c_ft, pt).coordinates[0] == pytest.approx(
        (pt[0], pt[1], pt[2] / 0.3048), abs=1e-6
    )
    with pytest.raises(MissingGridError, match=r"no_such_grid_xyz\.gsb"):
        Transformation(c_m, "EPSG:4979", operation="EPSG:3858")


def test_promoted_3d_horizontal_part_records_3d_definition() -> None:
    ed50_3d = CRS.from_epsg(4230).to_3d()
    wgs_egm = _compound("EPSG:4326", "EPSG:3855")
    tfm = Transformation(
        ed50_3d,
        wgs_egm,
        operation=combined("EPSG:1133", CoordinateOperation.from_epsg(3858)),
    )
    part_def = json.loads(tfm.operation.parts[0].projjson)
    assert len(CRS.from_json_dict(part_def["source_crs"]).axis_info) == 3
    assert len(CRS.from_json_dict(part_def["target_crs"]).axis_info) == 3


def test_same_bound_horizontal_supports_hub_round_trip_between_geoids() -> None:
    from pyproj.crs import BoundCRS

    b31 = BoundCRS(
        CRS.from_epsg(23031), CRS.from_epsg(4326), CoordinateOperation.from_epsg(1133)
    )
    c_egm08 = CRS.from_json_dict(
        {
            "type": "CompoundCRS",
            "name": "Bound ED50 + EGM2008",
            "components": [b31.to_json_dict(), CRS.from_epsg(3855).to_json_dict()],
        }
    )
    c_egm96 = CRS.from_json_dict(
        {
            "type": "CompoundCRS",
            "name": "Bound ED50 + EGM96",
            "components": [b31.to_json_dict(), CRS.from_epsg(5773).to_json_dict()],
        }
    )
    ops = [CoordinateOperation.from_epsg(3858), CoordinateOperation.from_epsg(10084)]
    pt = (443477.2022, 6596370.4707, 24.0745)

    fwd = transform(c_egm08, c_egm96, pt, operation=ops)
    assert [(p.authority_code, p.execution_direction) for p in fwd.operation.parts] == [
        ("EPSG:1133", TransformDirection.FORWARD),
        ("EPSG:3858", TransformDirection.INVERSE),
        ("EPSG:10084", TransformDirection.FORWARD),
        ("EPSG:1133", TransformDirection.INVERSE),
    ]
    assert fwd.operation.bound_operations == ("EPSG:1133",)
    rev = transform(c_egm96, c_egm08, fwd.coordinates[0], operation=ops)
    assert rev.coordinates[0] == pytest.approx(pt, abs=1e-2)


def test_intermediate_hub_allows_ensemble_geoid_at_realisation_both_ways() -> None:
    op_r_to_wgs = CoordinateOperation.from_epsg(1149).to_json_dict()
    op_r_to_wgs["source_crs"] = CoordinateOperation.from_epsg(11509).to_json_dict()[
        "target_crs"
    ]
    op_r_to_wgs.pop("id", None)
    op_r_to_wgs["name"] = "ETRS89-GBR to WGS 84"
    h2 = CoordinateOperation.from_json_dict(op_r_to_wgs)
    ops = combined(["EPSG:11509", h2], CoordinateOperation.from_epsg(7711))
    pt = (530000.0, 180000.0, 20.0)

    fwd = transform("EPSG:7405", "EPSG:4979", pt, operation=ops)
    assert fwd.coordinates[0] == pytest.approx(
        (-0.12832889, 51.50399216, 65.5444), abs=1e-4
    )
    rev = transform("EPSG:4979", "EPSG:7405", fwd.coordinates[0], operation=ops)
    assert rev.coordinates[0] == pytest.approx(pt, abs=1e-4)


# --- '+' joins a horizontal and a vertical operation; a list chains one kind ---

SPAIN = (_compound("EPSG:23031", "EPSG:5782"), _compound("EPSG:25831", "EPSG:5730"))
SPAIN_POINT = (430600.0, 4582300.0, 12.0)


@pytest.mark.parametrize(
    "operation",
    [
        "EPSG:5661+EPSG:5429",
        "EPSG:5661+5429",
        " EPSG:5661 + EPSG:5429 ",
        "urn:ogc:def:coordinateOperation:EPSG::5661+EPSG:5429",
        "[EPSG:5661]+[EPSG:5429]",
        ["EPSG:5661+EPSG:5429"],
        combined("EPSG:5661", "EPSG:5429"),
        combined([5661], CoordinateOperation.from_epsg(5429)),
    ],
)
def test_every_spelling_of_a_horizontal_and_a_vertical_operation_agrees(
    operation: Any,
) -> None:
    res = transform(*SPAIN, SPAIN_POINT, operation=operation)
    assert res.coordinates[0] == pytest.approx(
        (430505.8869, 4582095.6520, 11.5272), abs=1e-4
    )


def test_everything_after_the_first_plus_is_vertical() -> None:
    """NZGD49 + Auckland 1946 height to NZGD2000, via NZVD2016 height."""
    src = _compound("EPSG:4272", "EPSG:5759")
    pt = (174.76, -36.85, 10.0)

    there = transform(src, "EPSG:4959", pt, operation="EPSG:1568+EPSG:9312+EPSG:7840")
    assert [p.authority_code for p in there.operation.parts] == [
        "EPSG:1568",
        "EPSG:9312",
        "EPSG:7840",
    ]
    chained = transform(src, "EPSG:4959", pt, operation="EPSG:1568+[9312,7840]")
    assert chained.coordinates[0] == pytest.approx(there.coordinates[0], abs=1e-12)
    back = transform("EPSG:4959", src, there.coordinates[0], operation="1568+9312+7840")
    assert back.coordinates[0] == pytest.approx(pt, abs=1e-6)


@pytest.mark.parametrize(
    ("operation", "message"),
    [
        (
            "EPSG:5429+EPSG:5661",
            "EPSG:5429 is a vertical operation, given as the horizontal one",
        ),
        (
            combined("EPSG:5661", ["EPSG:5429", "EPSG:1133"]),
            "EPSG:1133 is a horizontal operation, given as the vertical one",
        ),
        (["EPSG:5661", "EPSG:5429"], "as in 'EPSG:5661+EPSG:5429', or with combined()"),
        ("[EPSG:5661,EPSG:5429]", "a list chains operations of one kind"),
        (["EPSG:5661+EPSG:5429", "EPSG:1133"], "on their own, not in a list"),
        (combined("EPSG:5661", "EPSG:5429+EPSG:1133"), "cannot be one side"),
        ("EPSG:5661+", "leaves an operation out"),
        ("EPSG:5661+EPSG:15670", "the horizontal position and the height at once"),
    ],
)
def test_a_horizontal_and_a_vertical_operation_given_wrongly_are_refused(
    operation: Any, message: str
) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        Transformation(*SPAIN, operation=operation)


def test_an_operation_name_holding_a_plus_is_one_reference() -> None:
    """PROJ joins the names of the steps it fuses with ' + '."""
    name = "ED50 to ETRS89 (14) + Alicante height to EVRF2000 height (1)"
    (request,) = parse_operations(name)
    assert request.name == name


def test_combined_refuses_an_empty_side() -> None:
    with pytest.raises(ValueError, match="no vertical operation"):
        combined("EPSG:5661", [])
