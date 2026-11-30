"""Tests for PROJ pipeline optimization, single-pipeline compilation, and fused authorization."""

from __future__ import annotations

import pytest

from geodetic_engine.geodesy import CoordinateReferenceSystem, Transformation
from geodetic_engine.geodesy._crs_tools import compound
from geodetic_engine.geodesy._pipeline_opt import (
    format_pipeline,
    invert_step,
    optimize_steps,
)


def test_invert_step_handles_push_pop_axisswap_and_unitconvert() -> None:
    assert invert_step("proj=push v_3") == "proj=pop v_3"
    assert invert_step("proj=pop v_1 v_2") == "proj=push v_1 v_2"
    assert invert_step("proj=axisswap order=2,1") == "proj=axisswap order=2,1"
    assert invert_step("proj=axisswap order=1,2,-3") == "proj=axisswap order=1,2,-3"
    assert (
        invert_step("proj=unitconvert xy_in=deg xy_out=rad")
        == "proj=unitconvert xy_out=deg xy_in=rad"
    )
    assert invert_step("proj=utm zone=31") == "inv proj=utm zone=31"
    assert invert_step("inv proj=utm zone=31") == "proj=utm zone=31"


def test_optimize_cancels_inverses_dead_projections_and_redundant_z_holds() -> None:
    raw = [
        "proj=push v_3",
        "inv proj=utm zone=31 ellps=intl",
        "proj=unitconvert xy_in=rad xy_out=deg",
        "proj=unitconvert xy_in=deg xy_out=rad",
        "proj=axisswap order=2,1",
        "proj=axisswap order=2,1",
        "proj=hgridshift grids=test.tif",
        "proj=utm zone=31 ellps=GRS80",
        "proj=pop v_3",
        "proj=push v_1 v_2",
        "inv proj=utm zone=31 ellps=GRS80",
        "proj=vgridshift grids=geoid.tif",
        "proj=utm zone=31 ellps=GRS80",
        "proj=pop v_1 v_2",
    ]
    optimized = optimize_steps(raw)
    assert optimized == [
        "inv proj=utm zone=31 ellps=intl",
        "proj=hgridshift grids=test.tif",
        "proj=utm zone=31 ellps=GRS80",
        "proj=push v_1 v_2",
        "inv proj=utm zone=31 ellps=GRS80",
        "proj=vgridshift grids=geoid.tif",
        "proj=pop v_1 v_2",
    ]
    assert format_pipeline([]) == "proj=noop"


def test_optimize_preserves_z_hold_when_inner_step_modifies_z() -> None:
    raw = [
        "proj=push v_3",
        "proj=unitconvert z_in=0.3048 z_out=1.0",
        "proj=cart ellps=intl",
        "proj=helmert x=-87 y=-98 z=-121",
        "inv proj=cart ellps=WGS84",
        "proj=pop v_3",
    ]
    assert optimize_steps(raw) == raw


def test_optimize_drops_redundant_outer_z_hold_around_inner_helmert_hold() -> None:
    raw = [
        "proj=push v_3",
        "inv proj=utm zone=31 ellps=intl",
        "proj=push v_3",
        "proj=cart ellps=intl",
        "proj=helmert x=-87 y=-98 z=-121",
        "inv proj=cart ellps=WGS84",
        "proj=pop v_3",
        "proj=pop v_3",
    ]
    assert optimize_steps(raw) == [
        "inv proj=utm zone=31 ellps=intl",
        "proj=push v_3",
        "proj=cart ellps=intl",
        "proj=helmert x=-87 y=-98 z=-121",
        "inv proj=cart ellps=WGS84",
        "proj=pop v_3",
    ]


def test_optimize_merges_and_cancels_unitconvert_chains() -> None:
    assert (
        optimize_steps(
            [
                "proj=unitconvert z_in=0.3048 z_out=1.0",
                "proj=unitconvert z_in=1.0 z_out=0.3048",
            ]
        )
        == []
    )
    assert optimize_steps(
        [
            "proj=unitconvert z_in=0.3048 z_out=1.0",
            "proj=unitconvert z_in=1.0 z_out=0.01",
        ]
    ) == ["proj=unitconvert z_in=0.3048 z_out=0.01"]


def test_chained_single_operation_compiles_to_one_transformer() -> None:
    tfm = Transformation("EPSG:27700", "EPSG:4258", operation="EPSG:11509")
    assert tfm._pipeline.compiled is not None
    result = tfm.transform((530000.0, 180000.0))
    assert result.coordinates[0] == pytest.approx((-0.12832889, 51.50399216), abs=1e-7)
    assert result.pipeline is not None
    # Intermediate rad->deg + deg->rad at the leg boundary should be cancelled.
    assert (
        "xy_in=rad xy_out=deg step proj=unitconvert xy_in=deg xy_out=rad"
        not in result.pipeline
    )


def test_fused_compound_candidates_pass_fully_requested() -> None:
    src = compound(
        CoordinateReferenceSystem.from_user_input("EPSG:23031"),
        CoordinateReferenceSystem.from_user_input("EPSG:5782"),
    )
    tgt = compound(
        CoordinateReferenceSystem.from_user_input("EPSG:25831"),
        CoordinateReferenceSystem.from_user_input("EPSG:5730"),
    )
    result = Transformation(src, tgt, operation=["EPSG:5661", "EPSG:5429"]).transform(
        (430600.0, 4582300.0, 12.0)
    )
    assert result.coordinates[0] == pytest.approx(
        (430505.8869, 4582095.6520, 11.5272), abs=1e-4
    )
