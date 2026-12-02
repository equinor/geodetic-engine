"""Tests for PROJ pipeline optimization, single-pipeline compilation, and fused authorization."""

from __future__ import annotations

import pytest

from geodetic_engine.geodesy import CoordinateReferenceSystem, Transformation
from geodetic_engine.geodesy._crs_tools import compound
from geodetic_engine.geodesy._pipeline_opt import (
    format_pipeline,
    invert_step,
    optimize_steps,
    parse_steps,
    preserves_z,
    split_pipeline,
    steps_as_built,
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
    assert (
        invert_step("inv proj=unitconvert z_in=ft z_out=m")
        == "proj=unitconvert z_in=ft z_out=m"
    )
    assert invert_step("proj=unitconvert z_out=ft") == "proj=unitconvert z_in=ft"
    assert invert_step("inv proj=unitconvert z_out=ft") == "proj=unitconvert z_out=ft"
    assert invert_step("proj=utm zone=31") == "inv proj=utm zone=31"
    assert invert_step("inv proj=utm zone=31") == "proj=utm zone=31"
    assert invert_step("omit_fwd proj=utm zone=31") == "inv omit_inv proj=utm zone=31"
    assert invert_step("omit_inv inv proj=utm zone=31") == "omit_fwd proj=utm zone=31"
    assert invert_step("omit_fwd proj=push v_3") == "omit_inv proj=pop v_3"
    assert (
        invert_step("omit_inv proj=axisswap order=2,1")
        == "omit_fwd proj=axisswap order=2,1"
    )


def test_optimize_cancels_inverses_and_redundant_z_holds_while_keeping_pop_xy_adapters() -> (
    None
):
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
        "proj=utm zone=31 ellps=GRS80",
        "proj=pop v_1 v_2",
    ]
    assert format_pipeline([]) == "proj=noop"


def test_parse_and_format_preserve_windows_paths_and_proj_quoting() -> None:
    from pyproj import Transformer

    assert parse_steps(None) is None
    assert parse_steps("") is None

    win = r"+proj=pipeline +step +proj=hgridshift +grids=@C:\grids\ntv2.gsb"
    assert parse_steps(win) == [r"proj=hgridshift grids=@C:\grids\ntv2.gsb"]

    spaced = r'+proj=pipeline +step +proj=hgridshift +grids="@C:\my grids\a""b.gsb"'
    steps = parse_steps(spaced)
    assert steps == [r'proj=hgridshift grids="@C:\my grids\a""b.gsb"']
    formatted = format_pipeline(steps)
    assert (
        formatted == r'proj=pipeline step proj=hgridshift grids="@C:\my grids\a""b.gsb"'
    )
    assert Transformer.from_pipeline(formatted) is not None


def test_the_parameters_of_a_pipeline_are_split_from_its_steps() -> None:
    """They apply to every step, so such a pipeline has no steps to flatten."""
    own = (
        '+proj=pipeline +ellps=GRS80 +towgs84="0, 0, 0" '
        "+step +proj=axisswap +order=2,1 +step +inv +proj=utm +zone=31"
    )
    steps = ["proj=axisswap order=2,1", "inv proj=utm zone=31"]

    assert split_pipeline(own) == (["ellps=GRS80", 'towgs84="0, 0, 0"'], steps)
    assert parse_steps(own) is None

    plain = "proj=pipeline step proj=axisswap order=2,1 step inv proj=utm zone=31"
    assert split_pipeline(plain) == ([], steps)
    assert parse_steps(plain) == steps

    assert split_pipeline("+proj=utm +zone=31") == ([], ["proj=utm zone=31"])
    assert split_pipeline(None) is None
    assert split_pipeline("  ") is None
    assert split_pipeline('proj=pipeline step proj=hgridshift grids="a') is None


def test_a_step_is_built_with_the_parameters_of_its_pipeline() -> None:
    """After its own: a value of its own wins, and ``inv`` on both cancels out."""
    pipeline = (
        '+proj=pipeline +ellps=GRS80 +grids="shared grid.tif" +inv '
        "+step +proj=hgridshift +grids=own.tif "
        "+step +inv +proj=vgridshift "
        "+step +proj=axisswap +order=2,1"
    )

    assert steps_as_built(pipeline) == [
        "inv proj=hgridshift grids=own.tif ellps=GRS80",
        'proj=vgridshift ellps=GRS80 grids="shared grid.tif"',
        'inv proj=axisswap order=2,1 ellps=GRS80 grids="shared grid.tif"',
    ]
    assert steps_as_built("proj=pipeline step proj=utm zone=31") == ["proj=utm zone=31"]
    assert steps_as_built(None) is None


def test_map_projections_and_temporal_unitconvert_do_not_cancel() -> None:
    from pyproj import Transformer

    # Map projection + inverse normalizes 351 deg -> -9 deg and checks domain.
    merc_pair = ["proj=merc ellps=WGS84", "inv proj=merc ellps=WGS84"]
    assert optimize_steps(merc_pair) == merc_pair

    # decimalyear -> yyyymmdd -> decimalyear truncates sub-day fractional epochs.
    temporal_pair = [
        "proj=unitconvert t_in=decimalyear t_out=yyyymmdd",
        "proj=unitconvert t_in=yyyymmdd t_out=decimalyear",
    ]
    assert optimize_steps(temporal_pair) == temporal_pair
    t = Transformer.from_pipeline(format_pipeline(optimize_steps(temporal_pair)))
    assert t.transform(0.0, 0.0, 0.0, 2020.5015)[3] != pytest.approx(
        2020.5015, abs=1e-4
    )


def test_preserves_z_rejects_vertical_modifiers_and_retains_z_holds() -> None:
    for modifier in (
        "z_0=10",
        "vunits=ft",
        "vto_meter=0.3048",
        "axis=end",
        "geoidgrids=egm.gtx",
    ):
        step = f"proj=utm zone=31 ellps=WGS84 {modifier}"
        assert not preserves_z(step)
        wrapped = ["proj=push v_3", step, "proj=pop v_3"]
        assert optimize_steps(wrapped) == wrapped


def test_inverse_push_pop_and_mixed_register_z_stack_ops_are_retained() -> None:
    # inv push + inv pop executes as pop then push, not an identity.
    inv_pair = ["inv proj=push v_3", "inv proj=pop v_3"]
    assert optimize_steps(inv_pair) == inv_pair

    # Mixed-register push v_1 v_3 inside a nested push/pop v_3 must retain outer hold.
    mixed = [
        "proj=push v_3",
        "proj=push v_3",
        "proj=push v_1 v_3",
        "proj=pop v_3",
        "proj=pop v_3",
    ]
    assert optimize_steps(mixed) == mixed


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
    # Same-direction already-inverted unitconvert steps must not cancel.
    same_dir = [
        "inv proj=unitconvert z_in=ft z_out=m",
        "inv proj=unitconvert z_in=ft z_out=m",
    ]
    assert optimize_steps(same_dir) == same_dir
    # One-sided, temporal, and unknown-parameter unitconvert steps are retained.
    assert optimize_steps(["proj=unitconvert z_out=ft"]) == [
        "proj=unitconvert z_out=ft"
    ]
    assert optimize_steps(["proj=unitconvert t_in=gps_week t_out=decimalyear"]) == [
        "proj=unitconvert t_in=gps_week t_out=decimalyear"
    ]
    assert optimize_steps(["proj=unitconvert xy_in=rad xy_out=rad foo=bar"]) == [
        "proj=unitconvert xy_in=rad xy_out=rad foo=bar"
    ]
    assert optimize_steps(["proj=unitconvert t_in=decimalyear t_out=decimalyear"]) == []
    # Temporal unitconvert before pop v_1 v_2 is not horizontal-only and must stay.
    temporal_before_pop = [
        "proj=push v_1 v_2",
        "inv proj=unitconvert t_in=gps_week t_out=decimalyear",
        "proj=pop v_1 v_2",
    ]
    assert optimize_steps(temporal_before_pop) == temporal_before_pop
    # Steps with omit_fwd/omit_inv must not cancel as unconditional inverses.
    omitted = ["omit_fwd proj=utm zone=31", "inv omit_inv proj=utm zone=31"]
    assert optimize_steps(omitted) == omitted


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
    result = Transformation(src, tgt, operation="EPSG:5661+EPSG:5429").transform(
        (430600.0, 4582300.0, 12.0)
    )
    assert result.coordinates[0] == pytest.approx(
        (430505.8869, 4582095.6520, 11.5272), abs=1e-4
    )
