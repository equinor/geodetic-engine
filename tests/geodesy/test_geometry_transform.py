"""Transforming geometries with the guarantees points have."""

from __future__ import annotations

import math
import sys
from itertools import pairwise
from types import ModuleType
from typing import Any

import numpy as np
import pandas as pd
import pytest
import shapely
from hypothesis import given
from hypothesis import strategies as st
from pyproj import CRS
from pyproj.crs import BoundCRS, CompoundCRS, CoordinateOperation

from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    ArrayTransformationResult,
    CoordinateOutOfRangeError,
    GeometryError,
    MissingCoordinateEpochError,
    Transformation,
    TransformationFailedError,
    cut_antimeridian,
)
from geodetic_engine.geodesy import geometry as geometry_module
from geodetic_engine.geodesy._segments import VERTEX_CHUNK, Refinement
from geodetic_engine.geodesy.geometry import (
    EsriBatch,
    GeometryResult,
    GeometryResults,
    read_esri_batch,
    read_geometry,
)

POLYGON = (
    "POLYGON ((2 60, 3 60, 3 61, 2 61, 2 60), (2.2 60.2, 2.2 60.4, 2.4 60.4, 2.2 60.2))"
)


@pytest.fixture(scope="module")
def ed50_to_utm() -> Transformation:
    return Transformation("EPSG:4230", "EPSG:32631", operation="EPSG:1612")


def _flat(geometry: Any, include_z: bool = False) -> np.ndarray:
    return shapely.get_coordinates(geometry, include_z=include_z)


@pytest.mark.parametrize("batch", [False, True])
def test_step_only_skips_accepted_midpoints(
    batch: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    tfm = Transformation(4326, 32631)
    # The chord passes its length test; the midpoint is outside UTM's domain.
    paths = {"paths": [[[80, 0], [106, 0]]]}
    if batch:
        result = read_esri_batch([paths], crs=4326).transform(
            tfm, max_target_step=20_000_000
        )
        assert result.vertex_count == 2
    else:
        line = tfm.transform_geometry(paths, max_target_step=20_000_000).geometry
        assert len(line.coords) == 2

    calls = []
    execute = Transformation._execute

    def count(self: Transformation, columns: Any, *args: Any, **kwargs: Any) -> Any:
        calls.extend(columns[0])
        return execute(self, columns, *args, **kwargs)

    monkeypatch.setattr(Transformation, "_execute", count)
    identity = Transformation(4326, 4326)
    data = {"paths": [[[0, 0], [1, 0], [5, 0]]]}
    if batch:
        read_esri_batch([data], crs=4326).transform(identity, max_longitude_step=2)
    else:
        identity.transform_geometry(data, max_longitude_step=2)
    assert sorted(calls) == [0, 1, 3, 5]


@pytest.mark.parametrize(
    ("source", "operation", "pts"),
    [
        (32631, None, [[450000, 6500000], [450010, 6500000], [450020, 6500000]]),
        (23031, 1613, [[450000, 6500000], [450010, 6500000], [450020, 6500000]]),
        (3413, None, [[-80000, -100000], [-79990, -100000], [-79980, -100000]]),
        (27573, 8094, [[600000, 3200000], [600010, 3200000], [600020, 3200000]]),
    ],
)
def test_step_only_skips_accepted_midpoints_for_projected_sources(
    source: int,
    operation: int | None,
    pts: list[list[int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    execute = Transformation._execute

    def count(self: Transformation, columns: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(len(columns[0]))
        return execute(self, columns, *args, **kwargs)

    monkeypatch.setattr(Transformation, "_execute", count)
    tfm = Transformation(source, 4326, operation=operation)
    batch = read_esri_batch([{"paths": [pts]}], crs=source)
    result = batch.transform(tfm, max_target_step=1.0)
    assert result.vertex_count == len(pts)
    assert calls == [len(pts)]


@pytest.mark.parametrize("limit", ["max_longitude_step", "max_target_step"])
def test_step_only_keeps_long_edges_across_the_pacific(limit: str) -> None:
    source = "+proj=merc +lon_0=180 +datum=WGS84 +units=m +type=crs"
    tfm = Transformation(source, 4326)
    west, east = -19_000_000, 19_000_000
    polygon = {"rings": [[[west, 0], [west, 1_000_000], [east, 1_000_000], [east, 0]]]}
    batch = read_esri_batch([polygon], crs=source)
    expected = batch.transform(tfm, max_source_step=10_000_000, **{limit: 30})
    actual = batch.transform(tfm, **{limit: 30})
    assert actual.bounds[0] > actual.bounds[2]
    np.testing.assert_allclose(actual.coordinates, expected.coordinates)
    assert np.max(np.abs(np.diff(actual.coordinates[:, 0]))) <= 30
    single = tfm.transform_geometry(polygon, **{limit: 30}).geometry
    assert single.area == pytest.approx(expected.to_shapely()[0].area)
    with pytest.raises(GeometryError, match="max_vertices"):
        batch.transform(tfm, max_vertices=batch.vertex_count, **{limit: 30})
    tiny_scale = "+proj=merc +lon_0=180 +k_0=1e-6 +datum=WGS84 +units=m +type=crs"
    tiny_tfm = Transformation(tiny_scale, 4326)
    tiny_line = read_esri_batch([{"paths": [[[-19, 0], [19, 0]]]}], crs=tiny_scale)
    tiny_actual = tiny_line.transform(tiny_tfm, **{limit: 30})
    assert (
        tiny_actual.vertex_count == 17 and tiny_actual.bounds[0] > tiny_actual.bounds[2]
    )


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize(
    "crs,target,half_turns",
    [
        (3857, 4326, 460 / 180),
        (6933, 4326, 2.0),
        (32662, 4326, 2.0),
        (32663, 4326, 2.0),
        (3785, 4055, 2.0),
    ],
)
@pytest.mark.parametrize(
    "limits",
    [{"max_target_step": 250}, {"max_longitude_step": 250}, {"max_error": 0.01}],
)
def test_web_mercator_keeps_turns_hidden_by_a_long_chord(
    direction: int, crs: int, target: int, half_turns: float, limits: dict[str, float]
) -> None:
    tfm = Transformation(crs, target)
    ellipsoid = tfm.source_crs.crs.ellipsoid
    assert ellipsoid is not None
    scale = 1.0
    if crs == 6933:
        phi = math.radians(30.0)
        ratio = ellipsoid.semi_minor_metre / ellipsoid.semi_major_metre
        scale = math.cos(phi) / math.hypot(math.cos(phi), ratio * math.sin(phi))
    x = math.pi * ellipsoid.semi_major_metre * scale * half_turns * direction
    expected_span = direction * 360.0 * half_turns
    batch = read_esri_batch([{"paths": [[[-x, 0], [x, 0]]]}], crs=crs)
    lon = batch.transform(tfm, **limits).coordinates[:, 0]
    assert lon[-1] - lon[0] == pytest.approx(expected_span)
    assert np.all(direction * np.diff(lon) > 0)
    for key in ("max_target_step", "max_longitude_step"):
        if key in limits:
            assert np.all(np.abs(np.diff(lon)) <= limits[key])
    line = tfm.transform_geometry(
        batch.to_shapely()[0], antimeridian="unwrap", **limits
    )
    np.testing.assert_allclose(_flat(line.geometry)[:, 0], lon)


def test_cylindrical_hidden_turns_respect_lat_ts_and_oblate_spherical_radii() -> None:
    w9842 = (
        'PROJCRS["t9842",BASEGEOGCRS["WGS 84",DATUM["World Geodetic System 1984",'
        'ELLIPSOID["WGS 84",6378137,298.257223563]],PRIMEM["Greenwich",0]],'
        'CONVERSION["t",METHOD["Equidistant Cylindrical",ID["EPSG",9842]],'
        'PARAMETER["Latitude of 1st standard parallel",80,'
        'ANGLEUNIT["degree",0.0174532925199433],ID["EPSG",8823]],'
        'PARAMETER["Longitude of natural origin",0,'
        'ANGLEUNIT["degree",0.0174532925199433],ID["EPSG",8802]],'
        'PARAMETER["False easting",0,LENGTHUNIT["metre",1],ID["EPSG",8806]],'
        'PARAMETER["False northing",0,LENGTHUNIT["metre",1],ID["EPSG",8807]]],'
        'CS[Cartesian,2],AXIS["easting",east,LENGTHUNIT["metre",1]],'
        'AXIS["northing",north,LENGTHUNIT["metre",1]]]'
    )
    c9842 = CRS.from_wkt(w9842)
    ell = c9842.ellipsoid
    assert ell is not None
    phi80 = math.radians(80.0)
    nu80 = ell.semi_major_metre / math.hypot(
        math.cos(phi80), (ell.semi_minor_metre / ell.semi_major_metre) * math.sin(phi80)
    )
    x720 = 4.0 * math.pi * nu80 * math.cos(phi80)
    moved_9842 = read_esri_batch(
        [{"paths": [[[0.0, 0.0], [x720, 0.0]]]}], crs=c9842
    ).transform(Transformation(c9842, 4326), max_longitude_step=1.0, max_error=1e-6)
    assert moved_9842.coordinates[-1, 0] == pytest.approx(720.0)

    w9823 = (
        w9842.replace("9842", "9823")
        .replace('Equidistant Cylindrical"', 'Equidistant Cylindrical (Spherical)"')
        .replace("80,", "70,")
    )
    c9823 = CRS.from_wkt(w9823)
    phi70 = math.radians(70.0)
    nu70 = ell.semi_major_metre / math.hypot(
        math.cos(phi70), (ell.semi_minor_metre / ell.semi_major_metre) * math.sin(phi70)
    )
    x360 = 2.0 * math.pi * nu70 * math.cos(phi70)
    moved_9823 = read_esri_batch(
        [{"paths": [[[0.0, 0.0], [x360, 0.0]]]}], crs=c9823
    ).transform(Transformation(c9823, 4326), max_longitude_step=1.0)
    assert moved_9823.coordinates[-1, 0] == pytest.approx(360.0)

    w9841 = (
        w9842.replace("9842", "9841")
        .replace('Equidistant Cylindrical"', 'Mercator (variant B)"')
        .replace("80,", "70,")
    )
    c9841 = CRS.from_wkt(w9841)
    moved_9841 = read_esri_batch(
        [{"paths": [[[0.0, 0.0], [x360, 0.0]]]}], crs=c9841
    ).transform(Transformation(c9841, 4326), max_longitude_step=10.0)
    assert moved_9841.coordinates[-1, 0] == pytest.approx(360.0)

    w9841_k0 = (
        'PROJCRS["t9841k0",BASEGEOGCRS["WGS 84",DATUM["World Geodetic System 1984",'
        'ELLIPSOID["WGS 84",6378137,298.257223563]],PRIMEM["Greenwich",0]],'
        'CONVERSION["t",METHOD["Mercator (variant A)",ID["EPSG",9841]],'
        'PARAMETER["Latitude of natural origin",0,'
        'ANGLEUNIT["degree",0.0174532925199433],ID["EPSG",8801]],'
        'PARAMETER["Longitude of natural origin",0,'
        'ANGLEUNIT["degree",0.0174532925199433],ID["EPSG",8802]],'
        'PARAMETER["Scale factor at natural origin",0.5,'
        'SCALEUNIT["unity",1],ID["EPSG",8805]],'
        'PARAMETER["False easting",0,LENGTHUNIT["metre",1],ID["EPSG",8806]],'
        'PARAMETER["False northing",0,LENGTHUNIT["metre",1],ID["EPSG",8807]]],'
        'CS[Cartesian,2],AXIS["easting",east,LENGTHUNIT["metre",1]],'
        'AXIS["northing",north,LENGTHUNIT["metre",1]]]'
    )
    c9841_k0 = CRS.from_wkt(w9841_k0)
    x360_k0 = 2.0 * math.pi * ell.semi_major_metre * 0.5
    moved_9841_k0 = read_esri_batch(
        [{"paths": [[[0.0, 0.0], [x360_k0, 0.0]]]}], crs=c9841_k0
    ).transform(Transformation(c9841_k0, 4326), max_longitude_step=10.0)
    assert moved_9841_k0.coordinates[-1, 0] == pytest.approx(360.0)

    for iau_code, degrees in ((100003691, 355.0), (200043391, 360.0)):
        c_iau = CRS.from_authority("IAU_2015", iau_code)
        assert c_iau.ellipsoid is not None and c_iau.geodetic_crs is not None
        x_iau = math.radians(degrees) * c_iau.ellipsoid.semi_minor_metre
        moved_iau = read_esri_batch(
            [{"paths": [[[0.0, 0.0], [x_iau, 0.0]]]}], crs=c_iau
        ).transform(Transformation(c_iau, c_iau.geodetic_crs), max_longitude_step=10.0)
        assert moved_iau.coordinates[-1, 0] == pytest.approx(degrees)


def test_antimeridian_touch_turnback_keeps_repeated_vertices_on_same_part() -> None:
    tfm = Transformation(4326, 3857)
    for coords, expected_parts in (
        ([[0, 0], [180, 0], [240, 0], [180, 0], [180, 0], [240, 0]], 2),
        ([[240, 0], [180, 0], [180, 0], [240, 0]], 1),
        ([[-240, 0], [-180, 0], [-180, 0], [-240, 0]], 1),
    ):
        moved = read_esri_batch([{"paths": [coords]}], crs=4326).transform(tfm)
        offsets = moved.offsets[0]
        assert len(offsets) - 1 == expected_parts
        for start, stop in pairwise(offsets):
            assert np.ptp(moved.coordinates[start:stop, 0]) > 0
    line = cut_antimeridian(
        shapely.LineString([(240, 0), (180, 0), (180, 0), (240, 0)])
    )
    assert isinstance(line, shapely.LineString)
    assert len(line.coords) == 4


def test_seam_shifted_chords_bisect_to_meet_target_step_limits() -> None:
    inv = Transformation(3857, 4326)
    a = 6378137.0
    xs = a * np.deg2rad([179.95, 180.05, 360.1, 360.2])
    path = np.column_stack([xs, np.zeros_like(xs), [10, 20, 30, 40], [1, 2, 3, 4]])
    batch = read_esri_batch(
        [{"paths": [path.tolist()], "hasZ": True, "hasM": True}], crs=3857
    )
    result = batch.transform(inv, max_longitude_step=0.1)
    assert np.max(np.abs(np.diff(result.coordinates[:, 0]))) <= 0.1
    assert result.provenance is not None
    assert result.provenance.count == result.vertex_count
    assert result.coordinates[-2, 2] == 35.0
    assert result.coordinates[-2, 3] == 3.5

    exact = batch.transform(
        inv, max_longitude_step=0.1, max_vertices=result.vertex_count
    )
    np.testing.assert_array_equal(exact.coordinates, result.coordinates)
    with pytest.raises(GeometryError, match="max_vertices"):
        batch.transform(
            inv, max_longitude_step=0.1, max_vertices=result.vertex_count - 1
        )

    # Shifted chord bisection still honours max_refinements.
    dense_lons = [*np.linspace(179.95, 360.0, 3602), 360.2]
    dense_xs = a * np.deg2rad(dense_lons)
    dense = read_esri_batch(
        [{"paths": [np.column_stack([dense_xs, np.zeros_like(dense_xs)]).tolist()]}],
        crs=3857,
    )
    with pytest.raises(GeometryError, match="max_refinements=1"):
        dense.transform(inv, max_longitude_step=0.1, max_refinements=1)
    repaired = dense.transform(inv, max_longitude_step=0.1, max_refinements=2)
    assert np.max(np.abs(np.diff(repaired.coordinates[:, 0]))) <= 0.1

    # Strict max_source_step rounding splits must not be miscounted as refine depth.
    x_start = a * np.deg2rad(360.1)
    x_end = a * np.deg2rad(360.1 + 0.1 * 6)
    step = (x_end - x_start) / 6
    src_xs = np.r_[a * np.deg2rad(np.linspace(179.95, 360.1, 3604)), x_end]
    src_batch = read_esri_batch(
        [{"paths": [np.column_stack([src_xs, np.zeros_like(src_xs)]).tolist()]}],
        crs=3857,
    )
    src_repaired = src_batch.transform(
        inv, max_source_step=step, max_longitude_step=0.1, max_refinements=1
    )
    assert np.max(np.abs(np.diff(src_repaired.coordinates[:, 0]))) <= 0.1

    # Also verify depth=0 when _check_source_steps splits a 0.2 deg piece to 0.1 deg.
    from geodetic_engine.geodesy._esri import _edge_depths_and_origins
    from geodetic_engine.geodesy._segments import densify_rows

    x_end_18 = a * np.deg2rad(360.1 + 0.2 * 18)
    step_18 = (x_end_18 - x_start) / 18
    raw_seg = np.array([[x_start, 0.0], [x_end_18, 0.0]])
    strict_seg, _, _ = densify_rows(
        raw_seg,
        np.zeros(2, dtype=np.intp),
        inv.source_crs,
        step_18,
        "straight",
        Refinement(None, None, 12, max_source_step=step_18),
    )
    assert len(strict_seg) == 20
    depths, origins = _edge_depths_and_origins(
        np.array([9, 10], dtype=np.intp),
        np.zeros(2, dtype=np.intp),
        read_esri_batch([{"paths": [strict_seg.tolist()]}], crs=3857),
        read_esri_batch([{"paths": [raw_seg.tolist()]}], crs=3857),
        step_18,
        12,
        inv.source_crs,
    )
    assert depths.tolist() == [0, 0]
    assert origins.tolist() == [0, 0]

    # 0 -> 10 with max_source_step=4 differs by 1 ULP between strict and non-strict.
    raw_010 = np.array([[0.0, 0.0], [10.0, 0.0]])
    strict_010, _, _ = densify_rows(
        raw_010,
        np.zeros(2, dtype=np.intp),
        inv.source_crs,
        4.0,
        "straight",
        Refinement(None, None, 12, max_source_step=4.0),
    )
    depths_010, origins_010 = _edge_depths_and_origins(
        np.array([0, 1, 2], dtype=np.intp),
        np.zeros(3, dtype=np.intp),
        read_esri_batch([{"paths": [strict_010.tolist()]}], crs=3857),
        read_esri_batch([{"paths": [raw_010.tolist()]}], crs=3857),
        4.0,
        12,
        inv.source_crs,
    )
    assert depths_010.tolist() == [0, 0, 0]
    assert origins_010.tolist() == [0, 0, 0]

    # Post-shift bisection must also re-check max_error on newly created children.
    inflection = read_esri_batch(
        [
            {
                "paths": [
                    np.column_stack(
                        [xs, [0.0, 0.0, -10_000_000.0, 10_000_000.0]]
                    ).tolist()
                ]
            }
        ],
        crs=3857,
    )
    for metric in ("euclidean", "geographic"):
        curved = inflection.transform(
            inv, max_longitude_step=0.1, max_error=0.01, error_metric=metric
        )
        coords = curved.coordinates
        assert np.max(np.abs(np.diff(coords[:, 0]))) <= 0.1
        tail_start = int(np.flatnonzero(coords[:, 1] == coords[:, 1].min())[0])
        sub_x, sub_y = coords[tail_start:, 0], coords[tail_start:, 1]
        mx = a * np.deg2rad(sub_x)
        my = a * np.log(np.tan(np.pi / 4 + np.deg2rad(sub_y) / 2))
        mid = inv.transform_arrays(
            np.column_stack([0.5 * (mx[:-1] + mx[1:]), 0.5 * (my[:-1] + my[1:])])
        ).to_numpy()
        mid_lon = mid[:, 0] + (
            np.rint((0.5 * (sub_x[:-1] + sub_x[1:]) - mid[:, 0]) / 360.0) * 360.0
        )
        err_lon = mid_lon - 0.5 * (sub_x[:-1] + sub_x[1:])
        err_lat = mid[:, 1] - 0.5 * (sub_y[:-1] + sub_y[1:])
        err = (
            np.maximum(np.abs(err_lon * np.cos(np.deg2rad(mid[:, 1]))), np.abs(err_lat))
            if metric == "geographic"
            else np.hypot(err_lon, err_lat)
        )
        assert float(err.max()) <= 0.01
    with pytest.raises(GeometryError, match="max_vertices"):
        inflection.transform(
            inv,
            max_longitude_step=0.1,
            max_error=0.01,
            max_vertices=curved.vertex_count - 1,
        )
    # Build a dense lead-in so only the shifted inflection chord needs > 3 refinements.
    lead_xs = a * np.deg2rad(np.linspace(179.95, 360.1, 3604))
    lead_pts = np.vstack(
        (
            np.column_stack([lead_xs[:-1], np.zeros(len(lead_xs) - 1)]),
            [lead_xs[-1], -10_000_000.0],
            [a * np.deg2rad(360.2), 10_000_000.0],
        )
    )
    inflection_dense = read_esri_batch([{"paths": [lead_pts.tolist()]}], crs=3857)
    with pytest.raises(GeometryError, match="max_refinements=3"):
        inflection_dense.transform(
            inv, max_longitude_step=0.1, max_error=0.01, max_refinements=3
        )

    # Single-geometry antimeridian="unwrap" also repairs shifted input edges in
    # source space under remaining max_error and max_refinements budgets.
    inflection_line = inflection.to_shapely()[0]
    for metric in ("euclidean", "geographic"):
        unwrapped_geom = inv.transform_geometry(
            inflection_line,
            max_longitude_step=0.1,
            max_error=0.01,
            error_metric=metric,
            antimeridian="unwrap",
        )
        g_coords = shapely.get_coordinates(unwrapped_geom.geometry)
        assert np.max(np.abs(np.diff(g_coords[:, 0]))) <= 0.1
        tail_start = int(np.flatnonzero(g_coords[:, 1] == g_coords[:, 1].min())[0])
        sub_x, sub_y = g_coords[tail_start:, 0], g_coords[tail_start:, 1]
        mx = a * np.deg2rad(sub_x)
        my = a * np.log(np.tan(np.pi / 4 + np.deg2rad(sub_y) / 2))
        mid = inv.transform_arrays(
            np.column_stack([0.5 * (mx[:-1] + mx[1:]), 0.5 * (my[:-1] + my[1:])])
        ).to_numpy()
        mid_lon = mid[:, 0] + (
            np.rint((0.5 * (sub_x[:-1] + sub_x[1:]) - mid[:, 0]) / 360.0) * 360.0
        )
        err_lon = mid_lon - 0.5 * (sub_x[:-1] + sub_x[1:])
        err_lat = mid[:, 1] - 0.5 * (sub_y[:-1] + sub_y[1:])
        err = (
            np.maximum(np.abs(err_lon * np.cos(np.deg2rad(mid[:, 1]))), np.abs(err_lat))
            if metric == "geographic"
            else np.hypot(err_lon, err_lat)
        )
        assert float(err.max()) <= 0.01
    dense_line = dense.to_shapely()[0]
    with pytest.raises(GeometryError, match="max_refinements=1"):
        inv.transform_geometry(
            dense_line,
            max_longitude_step=0.1,
            max_refinements=1,
            antimeridian="unwrap",
        )
    dense_ok = inv.transform_geometry(
        dense_line,
        max_longitude_step=0.1,
        max_refinements=2,
        antimeridian="unwrap",
    )
    assert (
        np.max(np.abs(np.diff(shapely.get_coordinates(dense_ok.geometry)[:, 0]))) <= 0.1
    )

    # Polar cap shifted non-crossing edges are also repaired in source space before clipping.
    fwd_polar = Transformation(4326, 3413)
    inv_polar = Transformation(3413, 4326)
    cap_xy = fwd_polar.transform_arrays(
        np.array(
            [
                [180.0, 80.0],
                [90.0, 80.0],
                [0.139, 80.0],
                [0.039, 80.0],
                [-90.0, 80.0],
                [180.0, 80.0],
            ]
        )
    ).to_numpy()
    if (
        np.sum(
            (cap_xy[:-1, 0] - cap_xy[0, 0]) * (cap_xy[1:, 1] - cap_xy[0, 1])
            - (cap_xy[1:, 0] - cap_xy[0, 0]) * (cap_xy[:-1, 1] - cap_xy[0, 1])
        )
        > 0
    ):
        cap_xy = cap_xy[::-1]
    cap_moved = read_esri_batch([{"rings": [cap_xy.tolist()]}], crs=3413).transform(
        inv_polar, max_longitude_step=0.1
    )
    assert np.max(np.abs(np.diff(cap_moved.coordinates[:, 0]))) <= 0.1

    # Split-mode repair handles curved shifted edges whose midpoint crosses ±half.
    fwd_laea = Transformation(4258, 3035)
    inv_laea = Transformation(3035, 4258)
    laea_line = shapely.LineString(
        fwd_laea.transform_arrays(
            np.array(
                [[-179.95, 50.0], [179.95, 50.0], [-179.99, 50.0], [-179.89, 70.0]]
            )
        ).to_numpy()
    )
    laea_split = inv_laea.transform_geometry(
        laea_line, max_longitude_step=0.1, antimeridian="split"
    )
    assert not laea_split.geometry.is_empty
    for part in shapely.get_parts(laea_split.geometry):
        assert np.max(np.abs(np.diff(shapely.get_coordinates(part)[:, 0]))) <= 0.1


def test_multiturn_continuous_path_near_displaced_pole() -> None:
    tfm = Transformation(4230, 4326, operation="EPSG:1613")
    near_pole = [
        [x, 89.99999993] for x in [-180, -60, 60, 180, -60, 60, 180, -60, 40, 100]
    ]
    batch_pole = read_esri_batch([{"paths": [near_pole]}], crs=4230, edges="shortest")
    for kwargs in (
        {"max_longitude_step": 130.0},
        {"max_error": 10.0},
        {"max_target_step": 130.0},
    ):
        moved = batch_pole.transform(tfm, **kwargs)
        assert moved.vertex_count >= len(near_pole)

    # Greenwich-crossing edge with |midpoint lon| > 360 stays westward near a displaced pole.
    greenwich = [
        [x, 60.0]
        for x in [0, 120, -120, 0, 120, -120, 0, 120, -120, 0, 120, -120, 0, 90, -90]
    ] + [[40, 89.99999993], [100, 89.99999993]]
    batch_gw = read_esri_batch([{"paths": [greenwich]}], crs=4230, edges="shortest")
    assert batch_gw.coordinates[13, 0] > 360 and batch_gw.coordinates[14, 0] > 360
    moved_gw = batch_gw.transform(tfm)
    ref_gw = read_esri_batch(
        [{"paths": [[*greenwich[:-2], [40, 89.0], [100, 89.0]]]}],
        crs=4230,
        edges="shortest",
    ).transform(tfm)
    diff_gw = moved_gw.coordinates[14, 0] - moved_gw.coordinates[13, 0]
    ref_diff = ref_gw.coordinates[14, 0] - ref_gw.coordinates[13, 0]
    assert diff_gw == pytest.approx(ref_diff) and diff_gw < 0


@pytest.mark.parametrize("deferred", [False, True])
def test_shortest_datum_shift_keeps_the_hole_without_refinement(deferred: bool) -> None:
    shell = [[-2, 48], [-2, 52], [197.9999, 52], [197.9999, 48]]
    hole = [[97, 49], [99, 49], [99, 51], [97, 51]]
    batch = read_esri_batch(
        [{"rings": [shell, hole]}], crs=4807, edges="shortest", preserve=deferred
    )
    if deferred:
        batch = batch.normalize()
    tfm = Transformation(4807, 4326, operation=8094)
    actual = batch.transform(tfm)
    reference = batch.transform(tfm, max_source_step=50)
    assert actual.to_shapely()[0].is_valid
    np.testing.assert_allclose(actual.bounds, reference.bounds)
    assert actual.coordinates[2, 0] - actual.coordinates[1, 0] > 180


@pytest.mark.parametrize("start,end", [(-180, 0), (0, -180)])
def test_shortest_half_turn_keeps_direction_without_refinement(
    start: int, end: int
) -> None:
    batch = read_esri_batch(
        [{"paths": [[[start, 50], [end, 50]]]}], crs=4326, edges="shortest"
    )
    tfm = Transformation(4326, 4807, operation=8094)
    mapped = batch.transform(tfm)
    expected = batch.transform(tfm, max_source_step=90)
    np.testing.assert_allclose(mapped.coordinates, expected.coordinates[[0, -1]])
    np.testing.assert_array_equal(
        mapped.provenance.to_numpy(), tfm.transform_arrays(batch.coordinates).to_numpy()
    )


@pytest.mark.parametrize("start,end", [(10, 350), (180, 360), (-360, 360)])
def test_geographic_steps_keep_planar_direction_across_datum_change(
    start: int, end: int
) -> None:
    batch = read_esri_batch(
        [{"paths": [[[start, 50], [end, 50]]]}], crs=4326, edges="planar"
    )
    tfm = Transformation(4326, 4807, operation=8094)
    actual = batch.transform(tfm, max_longitude_step=50)
    lon = actual.coordinates[:, 0]
    assert np.all(np.diff(lon) > 0) and np.diff(lon).max() <= 50
    assert lon[-1] - lon[0] == pytest.approx((end - start) / 0.9, abs=0.01)
    direct = batch.transform(tfm)
    np.testing.assert_allclose(direct.coordinates, actual.coordinates[[0, -1]])
    np.testing.assert_allclose(
        direct.provenance.to_numpy(), tfm.transform_arrays(batch.coordinates).to_numpy()
    )


def test_planar_policy_survives_raw_normalization_slicing_and_concatenation() -> None:
    raw = read_esri_batch(
        [{"paths": [[[10, 50], [350, 50]]]}], crs=4326, preserve=True, edges="planar"
    )
    tfm = Transformation(4326, 4807, operation=8094)
    page = EsriBatch.concatenate([raw, raw]).slice(1)
    assert np.diff(page.normalize().transform(tfm).coordinates[:, 0])[0] > 370
    assert (
        np.diff(page.normalize(edges="shortest").transform(tfm).coordinates[:, 0])[0]
        < 0
    )


@pytest.mark.parametrize(
    "start,end", [(-2, 197.9999), (197.9999, -2), (1, -399), (-399, 1)]
)
@pytest.mark.parametrize(
    "limit", [{"max_longitude_step": 180}, {"max_latitude_step": 1}]
)
def test_datum_shift_near_half_turn_preserves_signed_winding(
    start: float, end: float, limit: dict[str, float]
) -> None:
    data = {"paths": [[[start, 50], [end, 50]]]}
    batch = read_esri_batch([data], crs=4807, edges="planar")
    tfm = Transformation(4807, 4326, operation=8094)
    reference = batch.transform(tfm, max_source_step=50)
    result = batch.transform(tfm, **limit)
    np.testing.assert_allclose(
        result.coordinates[[0, -1]], reference.coordinates[[0, -1]]
    )
    assert np.all(np.diff(result.coordinates[:, 0]) * (end - start) > 0)
    single = tfm.transform_geometry(data, antimeridian="unwrap", **limit).geometry
    np.testing.assert_allclose(_flat(single), result.coordinates)


def test_refinement_crosses_work_blocks_but_never_path_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from geodetic_engine.geodesy import _segments

    monkeypatch.setattr(_segments, "VERTEX_CHUNK", 4)
    data = {
        "paths": [
            [[0, 0], [1, 0], [2, 0], [3, 0], [35, 0]],
            [[90, 0], [92, 0], [92, 0]],
        ]
    }
    raw = read_esri_batch([data], crs=4326)
    result = raw.transform(
        Transformation(4326, 4326), max_target_step=1, max_vertices=40
    )
    assert result.offsets[0].tolist() == [0, 36, 40]
    np.testing.assert_array_equal(
        result.coordinates[:, 0], [*range(36), 90, 91, 92, 92]
    )


def test_adaptive_projection_reuses_xyz_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transform = Transformation(4326, 3857)
    path = [[2, 60, 5], [2, 70, 7]]
    batch = read_esri_batch([{"paths": [path], "hasZ": True}], crs=4326)
    expected = transform.transform_arrays(
        [[2, 60, 5], [2, 65, 6], [2, 70, 7]]
    ).to_numpy()
    calls = []
    execute = Transformation._execute

    def count(self: Transformation, columns: Any, *args: Any, **kwargs: Any) -> Any:
        calls.extend(columns[1])
        return execute(self, columns, *args, **kwargs)

    monkeypatch.setattr(Transformation, "_execute", count)
    single = transform.transform_geometry(shapely.LineString(path), max_error=100000)
    np.testing.assert_array_equal(_flat(single.geometry, True), expected)
    assert sorted(calls) == [60, 62.5, 65, 67.5, 70]
    calls.clear()
    moved = batch.transform(transform, max_error=100000)
    assert sorted(calls) == [60, 62.5, 65, 67.5, 70]
    np.testing.assert_array_equal(moved.coordinates, expected)
    assert moved.provenance is not None
    moved.coordinates[0, 0] = 0
    np.testing.assert_array_equal(moved.provenance.to_numpy(), expected)


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("height", [None, 250])
def test_local_polygons_do_not_probe_datum_seams(
    monkeypatch: pytest.MonkeyPatch,
    bound: bool,
    ed50_to_utm: Transformation,
    height: int | None,
) -> None:
    transform = (
        Transformation("+proj=longlat +ellps=WGS84 +towgs84=0,1000,0 +type=crs", 3857)
        if bound
        else ed50_to_utm
    )
    ring = [[3, 63], [3, 64], [4, 64], [4, 63], [3, 63]]
    if height is not None:
        ring = [[*row, height] for row in ring]
    raw = {"rings": [ring], "hasZ": height is not None}
    batch = read_esri_batch([raw] * 20, crs=transform.source_crs)
    calls = []
    execute = Transformation._execute

    def count(self: Transformation, columns: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(len(columns[0]))
        return execute(self, columns, *args, **kwargs)

    monkeypatch.setattr(Transformation, "_execute", count)
    scalar = transform.transform_geometries(batch.to_shapely()).geometries
    moved = batch.transform(transform)
    assert calls == [batch.vertex_count] * 2
    np.testing.assert_array_equal(_flat(scalar, height is not None), moved.coordinates)


@pytest.mark.parametrize("dy", [-1000, 1000, -1000000])
def test_datum_bound_keeps_crossings_within_a_mixed_layer(dy: int) -> None:
    transform = Transformation(
        f"+proj=longlat +ellps=WGS84 +towgs84=0,{dy},0 +type=crs", 3857
    )
    seam = 180 + np.degrees(np.arcsin(dy / 6378137))

    def rectangle(x: float) -> dict[str, Any]:
        return {
            "rings": [
                [
                    [x - 0.002, 0],
                    [x - 0.002, 0.1],
                    [x + 0.002, 0.1],
                    [x + 0.002, 0],
                    [x - 0.002, 0],
                ]
            ]
        }

    batch = read_esri_batch(
        [rectangle(5), rectangle(seam), rectangle(6)], crs=transform.source_crs
    )
    result = batch.transform(transform).to_shapely()
    assert [g.geom_type for g in result] == ["Polygon", "MultiPolygon", "Polygon"]
    for original, moved in zip(batch.to_shapely(), result, strict=True):
        assert moved.equals(transform.transform_geometry(original).geometry)


@pytest.mark.parametrize("latitude", [95, -95])
def test_geodesic_preparation_validates_original_holes(latitude: int) -> None:
    polygon = shapely.Polygon(
        [(-180, 60), (180, 60), (180, 70), (-180, 70)],
        [
            [
                (175, latitude),
                (-175, latitude),
                (-175, latitude + 1),
                (175, latitude + 1),
            ]
        ],
    )
    collection = shapely.GeometryCollection([shapely.Point(0, 0), polygon])
    with pytest.raises(
        CoordinateOutOfRangeError, match="geometry 1, part 1, ring 1, vertex 0"
    ):
        Transformation(4326, 3857).transform_geometries(
            [None, collection], segments="geodesic", densify=100000
        )


def test_adaptive_point_members_are_batched(monkeypatch: pytest.MonkeyPatch) -> None:
    transform = Transformation(4326, 3857)
    count = VERTEX_CHUNK + 7
    points = shapely.points(np.arange(count) % 10, np.zeros(count))
    line = shapely.LineString([(0, 0), (1, 0)])
    collection = shapely.GeometryCollection([line, *points])
    sizes = []
    execute = Transformation._execute

    def record(self: Transformation, columns: Any, *args: Any, **kwargs: Any) -> Any:
        sizes.append(len(columns[0]))
        return execute(self, columns, *args, **kwargs)

    monkeypatch.setattr(Transformation, "_execute", record)
    result = transform.transform_geometry(collection, max_error=1).geometry
    assert sorted(sizes) == [1, 2, 7, VERTEX_CHUNK]
    assert shapely.equals_identical(
        result, transform.transform_geometry(collection).geometry
    )


@given(
    st.lists(
        st.tuples(
            st.integers(-170, 170), st.integers(-80, 80), st.booleans(), st.booleans()
        ),
        min_size=1,
        max_size=10,
    )
)
def test_refined_collection_matches_individual_point_dimensions(
    values: list[tuple[int, int, bool, bool]],
) -> None:
    transform = Transformation(4326, 3857)
    points = [shapely.Point(1, 1), shapely.Point(2, 2, 5)]
    for x, y, z, m in values:
        tag = ("Z" if z else "") + ("M" if m else "")
        points.append(
            shapely.from_wkt(
                f"POINT {tag} ({x} {y}{' 9' if z else ''}{' 11' if m else ''})"
            )
        )
    multi = shapely.multipoints(points)
    line = shapely.LineString([(1, 60), (1, 70)])
    original = shapely.GeometryCollection([line, shapely.GeometryCollection([multi])])
    result = transform.transform_geometry(original, max_error=1000).geometry
    expected = transform.transform_geometry(multi).geometry
    assert shapely.equals_identical(result.geoms[1].geoms[0], expected)
    assert len(result.geoms[0].coords) > 2


@pytest.mark.parametrize("error", [None, 1000])
def test_mixed_point_members_keep_empty_slots(error: float | None) -> None:
    transform = Transformation(4326, 3857)
    points = shapely.multipoints(
        [shapely.Point(), shapely.Point(1, 2), shapely.Point(3, 4, 5)]
    )
    line = shapely.LineString([(2, 60), (2, 70)])
    collection = shapely.GeometryCollection([line, points])
    moved = transform.transform_geometry(collection, max_error=error).geometry
    members = moved.geoms[1].geoms
    assert len(members) == 3 and members[0].is_empty
    for i in (1, 2):
        expected = transform.transform_geometry(points.geoms[i]).geometry
        assert shapely.equals_identical(members[i], expected)


def test_refined_point_failure_retains_nested_original_path() -> None:
    points = shapely.MultiPoint([(0, 0, 1), (1, 95)])
    nested = shapely.GeometryCollection([shapely.LineString([(0, 0), (1, 1)]), points])
    with pytest.raises(
        CoordinateOutOfRangeError, match="geometry 1, part 1, part 1, vertex 0"
    ):
        Transformation(4326, 3857).transform_geometries([None, nested], max_error=10)


@pytest.mark.parametrize("error", [None, 0.01])
def test_batch_polylines_follow_scalar_unwrap_per_path(error: float | None) -> None:
    transform = Transformation(32660, 4326)
    crossing = [[600000, 7000000], [800000, 7000000]]
    raw = {"paths": [crossing, crossing[::-1]]}
    batch = read_esri_batch([None, raw], crs=32660)
    result = batch.transform(transform, max_error=error)
    scalar = transform.transform_geometry(
        raw, antimeridian="unwrap", max_error=error
    ).geometry
    assert shapely.equals_identical(result.to_shapely()[1], scalar)
    west, _, east, _ = result.bounds
    assert west > 178 and east < -177
    assert result.provenance is not None
    assert np.max(np.abs(result.provenance.columns[0])) <= 180


@pytest.mark.parametrize("error", [None, 1000, 1])
def test_chained_scalar_and_batch_paths_split_before_projection(
    error: float | None,
) -> None:
    geographic = Transformation(32660, 4326)
    mercator = Transformation(4326, 3857)
    path = [[600000, 7000000], [800000, 7000000]]
    raw = {"paths": [path]}
    batch = read_esri_batch([None, raw, None, {"paths": [path[::-1]]}], crs=32660)
    continuous = batch.transform(geographic)
    projected = continuous.transform(mercator, max_error=error)
    assert projected.feature_offsets.tolist() == [0, 0, 2, 2, 4]
    for index, source in [(1, path), (3, path[::-1])]:
        split = geographic.transform_geometry({"paths": [source]})
        scalar_scalar = mercator.transform_geometry(split.geometry, max_error=error)
        scalar_batch = read_esri_batch([split.esrijson()]).transform(
            mercator, max_error=error
        )
        batch_scalar = mercator.transform_geometry(
            continuous.to_shapely()[index], max_error=error
        )
        assert scalar_scalar.geometry.length == pytest.approx(440288, abs=1)
        for actual in (
            scalar_batch.to_shapely()[0],
            batch_scalar.geometry,
            projected.to_shapely()[index],
        ):
            assert shapely.equals_exact(actual, scalar_scalar.geometry, tolerance=1e-7)
    with pytest.raises(GeometryError, match="max_vertices"):
        continuous.transform(mercator, max_vertices=7)
    restored = continuous.transform(Transformation(4326, 32660))
    np.testing.assert_array_equal(restored.feature_offsets, batch.feature_offsets)
    np.testing.assert_allclose(
        restored.coordinates, batch.coordinates, atol=1e-7, rtol=0
    )


def test_projection_seam_interpolates_zm_only_on_crossing_paths() -> None:
    raw = {
        "hasZ": True,
        "hasM": True,
        "paths": [
            [[175, 10, 1, 10], [-175, 10, 2, 20]],
            [[175, 10, 3, 30], [185, 10, 5, 50], [175, 10, 7, 70]],
            [[185, 10, 8, 80], [190, 10, 9, 90]],
        ],
    }
    moved = read_esri_batch([raw], crs=4326).transform(Transformation(4326, 3857))
    assert moved.offsets[0].tolist() == [0, 2, 4, 7, 9, 11]
    z = np.array([1, 2, 3, 4, 4, 5, 6, 6, 7, 8, 9])
    np.testing.assert_array_equal(moved.coordinates[:, 2], z)
    np.testing.assert_array_equal(moved.coordinates[:, 3], z * 10)
    assert np.ptp(moved.coordinates[:2, 0]) > 38000000
    scalar = Transformation(4326, 3857).transform_geometry(raw).geometry
    assert shapely.equals_identical(scalar, moved.to_shapely()[0])


def test_nested_unwrapped_path_splits_only_in_split_mode() -> None:
    transform = Transformation(4326, 3857)
    line = shapely.LineString([(175, 10), (185, 10)])
    collection = shapely.GeometryCollection([shapely.Point(0, 0), line])
    result = transform.transform_geometry(collection).geometry
    assert result.geoms[0].equals(shapely.Point(0, 0))
    assert len(result.geoms[1].geoms) == 2
    assert result.length == pytest.approx(1113194.908, abs=0.001)
    assert (
        transform.transform_geometry(line, antimeridian=None).geometry.length > 38000000
    )
    with pytest.raises(GeometryError, match="max_vertices"):
        transform.transform_geometry(collection, max_vertices=4)


def test_measured_path_follows_shifted_projection_seam() -> None:
    transform = Transformation(
        "+proj=longlat +ellps=WGS84 +towgs84=0,-1000,0 +type=crs", 3857
    )
    raw = {"hasM": True, "paths": [[[179.98, 0, 0], [179.999, 5, 1]]]}
    moved = read_esri_batch([raw], crs=transform.source_crs).transform(transform)
    assert moved.offsets[0].tolist() == [0, 2, 4]
    exit_, entry = moved.coordinates[1:3]
    assert exit_[0] == pytest.approx(20037508.343, abs=0.001)
    assert entry[0] == pytest.approx(-exit_[0], abs=0.001)
    np.testing.assert_allclose(exit_[1:], entry[1:])
    assert 0 < exit_[2] < 1


@pytest.mark.parametrize("batch", [True, False])
def test_source_limit_is_checked_after_following_the_datum_seam(
    batch: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Place the Mercator seam inside EPSG:1613's North Sea area of use.
    tfm = Transformation(
        4230, "+proj=merc +lon_0=-177 +datum=WGS84 +units=m +type=crs", operation=1613
    )
    polygon = {"rings": [[[2.5, 57], [2.5, 61], [3.5, 61], [3.5, 57], [2.5, 57]]]}
    limit = 2.0000000031
    calls = []
    execute = Transformation._execute

    def capture(self: Transformation, columns: Any, *args: Any, **kwargs: Any) -> Any:
        if self is tfm and kwargs["errcheck"]:
            calls.append(np.column_stack(columns).copy())
        return execute(self, columns, *args, **kwargs)

    monkeypatch.setattr(Transformation, "_execute", capture)
    if batch:
        result = read_esri_batch([polygon], crs=4230).transform(
            tfm, max_source_step=limit
        )
        offsets = result.offsets[0]
    else:
        shape = tfm.transform_geometry(polygon, max_source_step=limit).geometry
        offsets = np.cumsum([0, *(len(p.exterior.coords) for p in shape.geoms)])
    rows = calls[-1]
    assert len(rows) == offsets[-1]
    for ring in np.split(rows, offsets[1:-1]):
        assert np.hypot(*np.diff(ring, axis=0).T).max() <= limit
    with pytest.raises(GeometryError, match="max_vertices"):
        read_esri_batch([polygon], crs=4230).transform(
            tfm, max_source_step=limit, max_vertices=len(rows) - 1
        )


def test_batch_unwrap_keeps_measures_and_long_straight_edges() -> None:
    raw = {"hasM": True, "paths": [[[600000, 7000000, 5], [800000, 7000000, 7]]]}
    moved = read_esri_batch([raw], crs=32660).transform(Transformation(32660, 4326))
    assert moved.coordinates[1, 0] > 180
    np.testing.assert_array_equal(moved.coordinates[:, 2], [5, 7])
    path = [[175, 10], [-175, 10]]
    original = read_esri_batch([{"paths": [path]}], crs=4326)
    unchanged = original.transform(Transformation(4326, 4326))
    np.testing.assert_array_equal(unchanged.coordinates, path)
    assert unchanged.bounds == (-175, 10, 175, 10)


@pytest.mark.parametrize("error", [None, 1.0])
def test_invalid_height_is_not_xy_padding(error: float | None) -> None:
    transform = Transformation(4326, 3857)
    rows = np.array([[1, 1, 10], [2, 2, np.nan]])
    invalid = shapely.LineString(rows)
    valid = shapely.LineString([(1, 1), (2, 2)])
    for geom, path in (
        (invalid, "geometry 0, vertex 1"),
        (shapely.GeometryCollection([valid, invalid]), "geometry 0, part 1, vertex 1"),
    ):
        with pytest.raises(TransformationFailedError, match=path):
            transform.transform_geometry(geom, max_error=error)
    batch = EsriBatch(
        "polyline", rows, (np.array([0, 2]), np.array([0, 1])), has_z=True
    )
    with pytest.raises(TransformationFailedError, match="feature 0, part 0, vertex 1"):
        batch.transform(transform, max_error=error)


def test_adaptive_mixed_lines_keep_declared_dimensions_through_refinement() -> None:
    transform = Transformation(4326, 3857)
    lines = [
        shapely.LineString([(1, 60), (1, 70)]),
        shapely.LineString([(2, 60, 3), (2, 70, 5)]),
    ]
    for collection in (
        shapely.GeometryCollection(lines),
        shapely.MultiLineString(lines),
    ):
        moved = transform.transform_geometry(collection, max_error=1000).geometry
        for line, part in zip(lines, moved.geoms, strict=True):
            expected = transform.transform_geometry(line, max_error=1000).geometry
            assert shapely.equals_identical(part, expected)


@pytest.mark.parametrize("source,operation,probes", [(4720, 15876, 0), (3857, None, 2)])
def test_crossing_probes_are_bounded(
    monkeypatch: pytest.MonkeyPatch, source: int, operation: int | None, probes: int
) -> None:
    transform = Transformation(source, 4326, operation=operation)
    scale = float(6378137 * np.deg2rad(1)) if source == 3857 else 1
    west, east = 179 * scale, 181 * scale
    raw = {"rings": [[[west, -18], [west, -17], [east, -17], [east, -18], [west, -18]]]}
    batch = read_esri_batch([raw] * (VERTEX_CHUNK // 2 + 1), crs=source)
    sizes = []
    execute = Transformation._execute

    def count(self: Transformation, columns: Any, *args: Any, **kwargs: Any) -> Any:
        sizes.append(len(columns[0]))
        return execute(self, columns, *args, **kwargs)

    monkeypatch.setattr(Transformation, "_execute", count)
    moved = batch.transform(transform)
    assert max(sizes) <= VERTEX_CHUNK
    assert sum(sizes) == batch.vertex_count + probes * batch.feature_count
    assert np.ptp(moved.coordinates[:, 0]) == pytest.approx(2)


def test_esri_failures_identify_original_feature_and_part() -> None:
    transform = Transformation(4326, 32631)
    batch = read_esri_batch(
        [None, {"paths": [[[2, 60], [3, 60]], [[80, 0], [132, 0]]]}], crs=4326
    )
    with pytest.raises(
        TransformationFailedError, match=r"feature 1, part 1, vertex 0 .*midpoint"
    ):
        batch.transform(transform, max_error=1000)
    points = read_esri_batch(
        [{"points": [[2, 60]] * VERTEX_CHUNK}, None, {"points": [[3, 60], [93, 0]]}],
        crs=4326,
    )
    with pytest.raises(TransformationFailedError, match="feature 2, vertex 1"):
        points.transform(transform)


@pytest.mark.parametrize(
    "longitude,latitude,feature,vertex",
    [(-170, 20, 1, 2), (-180, 20, 1, 1), (-175, 20, 1, 1), (3, 60, 3, 3)],
)
def test_esri_failure_after_seam_split(
    monkeypatch: pytest.MonkeyPatch,
    longitude: int,
    latitude: int,
    feature: int,
    vertex: int,
) -> None:
    crossing = {"rings": [[[170, 10], [170, 20], [190, 20], [190, 10], [170, 10]]]}
    local = {"rings": [[[2, 60], [2, 61], [3, 61], [3, 60], [2, 60]]]}
    batch = read_esri_batch([None, crossing, None, local], crs=4326)
    transform = Transformation(4326, 3857)
    execute = Transformation._execute

    def fail(self: Transformation, columns: Any, *args: Any, **kwargs: Any) -> Any:
        if np.any((columns[0] == longitude) & (columns[1] == latitude)):
            raise TransformationFailedError("unprojectable position")
        return execute(self, columns, *args, **kwargs)

    monkeypatch.setattr(Transformation, "_execute", fail)
    path = f"feature {feature}, part 0, ring 0, vertex {vertex}"
    with pytest.raises(TransformationFailedError, match=path):
        batch.transform(transform, max_error=100000 if longitude == -175 else None)
    index = 0 if feature == 1 else 1
    collection = shapely.GeometryCollection(
        [shapely.Point(1, 1), batch.to_shapely()[feature]]
    )
    with pytest.raises(
        TransformationFailedError,
        match=f"geometry {index}, part 1, ring 0, vertex {vertex}",
    ):
        transform.transform_geometries(
            [None] * index + [collection],
            max_error=100000 if longitude == -175 else None,
        )


def test_adaptive_midpoint_accuracy_and_batch_boundaries() -> None:
    transform = Transformation(3413, 4326)
    edge = [[-80000, -100000, 0], [80000, -100000, 160]]
    line = shapely.LineString(edge)
    assert len(transform.transform_geometry(line).geometry.coords) == 2
    dense = transform.transform_geometry(line, max_error=0.01).geometry
    rows = _flat(dense, True)
    assert rows[len(rows) // 2] == pytest.approx([-45, 89.076891, 80])
    # Interpolated heights give the exact source parameters of every edge.
    heights = (rows[1:, 2] + rows[:-1, 2]) / 2
    x, y = transform.transform_arrays((heights - 80) * 1000, -100000).columns
    chords = (rows[1:, :2] + rows[:-1, :2]) / 2
    assert np.max(np.linalg.norm(np.column_stack((x, y)) - chords, axis=1)) <= 0.01
    straight = [[0, -100000, 1], [0, -99999, 2]]
    batch = read_esri_batch([None, {"paths": [edge, straight], "hasZ": True}], crs=3413)
    result = batch.transform(transform, max_error=0.01, max_vertices=len(rows) + 2)
    parts = result.to_shapely()[1].geoms
    assert shapely.equals_identical(parts[0], dense)
    assert len(parts[1].coords) == 2
    with pytest.raises(GeometryError, match="max_vertices"):
        batch.transform(transform, max_error=0.01, max_vertices=len(rows) + 1)


def test_adaptive_polygon_offsets_and_shared_budget() -> None:
    transform = Transformation(4326, 3857)
    raw = {
        "rings": [
            [[0, 60], [0, 70], [10, 70], [10, 60], [0, 60]],
            [[2, 62], [8, 62], [8, 68], [2, 68], [2, 62]],
        ]
    }
    batch = read_esri_batch([raw], crs=4326).transform(transform, max_error=1000)
    polygon = batch.to_shapely()[0]
    assert polygon.is_valid and len(polygon.interiors) == 1
    assert len(polygon.interiors[0].coords) > 5
    values = ["POINT (0 0)", None, raw]
    result = transform.transform_geometries(
        values, max_error=1000, max_vertices=batch.vertex_count + 1
    )
    assert shapely.equals_identical(result.geometries[2], polygon)
    with pytest.raises(GeometryError, match="max_vertices"):
        transform.transform_geometries(
            values, max_error=1000, max_vertices=batch.vertex_count
        )


def test_default_adaptive_budget_limits_growth_across_features(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("geodetic_engine.geodesy._segments._DEFAULT_EXTRA_VERTICES", 2)
    transform = Transformation(4326, 3857)
    local = {"paths": [[[0, 0], [1, 0]]]}
    crossing = {"paths": [[[170, 0], [190, 0]]]}
    values = [local, crossing]
    batch = read_esri_batch(values, crs=4326)
    assert batch.transform(transform, max_error=1).vertex_count == 6
    moved = transform.transform_geometries(values, max_error=1)
    assert shapely.get_num_coordinates(moved.geometries).tolist() == [2, 4]
    with pytest.raises(GeometryError, match="max_vertices"):
        read_esri_batch([crossing, crossing], crs=4326).transform(
            transform, max_error=1
        )
    with pytest.raises(GeometryError, match="max_vertices"):
        transform.transform_geometries([crossing, crossing], max_error=1)


@pytest.mark.parametrize("sparse", [False, True])
def test_unrepresentable_source_step_is_not_silently_accepted(sparse: bool) -> None:
    x = 450000.0
    y = float(np.nextafter(x, np.inf))
    path = [[x, 0], [y, 0]]
    if sparse:
        path.append([y, 0])
    item = {"paths": [path]}
    limit = (y - x) / 2
    tfm = Transformation(3857, 3857)
    with pytest.raises(GeometryError, match="precision"):
        read_esri_batch([item], crs=3857).transform(tfm, max_source_step=limit)
    with pytest.raises(GeometryError, match="precision"):
        tfm.transform_geometry(item, max_source_step=limit)
    assert (
        len(tfm.transform_geometry(item, densify=limit).geometry.coords)
        == len(path) + 1
    )


@pytest.mark.parametrize("length,sparse", [(2, False), (5, False), (2, True)])
def test_extreme_measures_interpolate_without_overflow(
    length: int, sparse: bool
) -> None:
    path = [[0, 0, -1e308], [length, 0, 1e308]]
    if sparse:
        path.append(path[-1])
    batch = read_esri_batch([{"paths": [path], "hasM": True}], crs=3857)
    with np.errstate(over="raise", invalid="raise"):
        result = batch.transform(Transformation(3857, 3857), max_source_step=1)
    expected = np.linspace(-1, 1, length + 1)
    np.testing.assert_allclose(result.coordinates[: length + 1, 2] / 1e308, expected)
    assert result.coordinates[-1, 2] == 1e308


@pytest.mark.parametrize("source,operation", [(4326, None), (4230, 1613)])
def test_extreme_measures_remain_finite_at_projection_seams(
    source: int, operation: int | None
) -> None:
    path = [[170, 50, -1e308], [190, 55, 1e308]]
    batch = read_esri_batch([{"paths": [path], "hasM": True}], crs=source)
    with np.errstate(over="raise", invalid="raise"):
        moved = batch.transform(Transformation(source, 3857, operation=operation))
    measures = moved.coordinates[:, 2]
    assert np.isfinite(measures).all()
    assert np.max(np.abs(measures[1:-1])) < 1e305


def test_rounded_source_steps_respect_part_boundaries_and_budget() -> None:
    tfm = Transformation(3857, 3857)
    batch = read_esri_batch([{"paths": [[[0, 0], [1, 0]], [[5, 0], [5, 0]]]}], crs=3857)
    exact = batch.transform(tfm, max_source_step=0.25, max_refinements=0)
    assert exact.offsets[0].tolist() == [0, 5, 7]
    with pytest.raises(GeometryError, match="max_refinements"):
        batch.transform(tfm, max_source_step=0.1, max_refinements=0)
    sampled = batch.transform(tfm, max_source_step=0.1, max_refinements=1)
    first, second = np.split(sampled.coordinates, [sampled.offsets[0][1]])
    assert np.diff(first[:, 0]).max() <= 0.1
    assert second.tolist() == [[5, 0], [5, 0]]
    with pytest.raises(GeometryError, match="max_vertices"):
        batch.transform(tfm, max_source_step=0.1, max_vertices=sampled.vertex_count - 1)


@pytest.mark.parametrize("limit", ["max_longitude_step", "max_target_step"])
def test_seam_chord_rounding_bisects_instead_of_failing_validation(limit: str) -> None:
    fwd = Transformation(4326, 3857)
    inv = Transformation(3857, 4326)
    x1 = float(fwd.transform_arrays([[np.nextafter(179.0, 0.0), 0.0]]).to_numpy()[0, 0])
    x2 = float(6378137 * np.deg2rad(181.0))
    batch = read_esri_batch([{"paths": [[[x1, 0.0], [x2, 0.0]]]}], crs=3857)
    moved = batch.transform(inv, **{limit: 2.0})
    assert moved.vertex_count == 3
    assert np.max(np.abs(np.diff(moved.coordinates[:, 0]))) <= 2.0


def test_independent_source_step_on_straight_edges_and_measures() -> None:
    tfm = Transformation(3857, 4326)
    raw = {"paths": [[[0, 0], [10_000_000, 0]]]}
    batch = read_esri_batch([raw], crs=3857)
    options = {
        "max_source_step": 200_000,
        "max_target_step": 15,
        "max_error": 0.01,
        "error_metric": "geographic",
    }
    moved = batch.transform(tfm, **options)
    assert moved.vertex_count == 51
    assert len(tfm.transform_geometry(raw, **options).geometry.coords) == 51
    with pytest.raises(GeometryError, match="max_vertices"):
        batch.transform(tfm, **options, max_vertices=50)
    measured = read_esri_batch(
        [
            None,
            {
                "paths": [
                    [[0, 0, 0, 1], [0, 0, 0, 1], [10, 0, 2, 3]],
                    [[1000, 0, 4, 5], [1001, 0, 6, 7]],
                ],
                "hasZ": True,
                "hasM": True,
            },
        ],
        crs=3857,
    )
    refined = measured.transform(tfm, max_source_step=5, max_error=0.01)
    assert refined.offsets[0].tolist() == [0, 4, 6]
    np.testing.assert_array_equal(
        refined.coordinates[:, 2:], [[0, 1], [0, 1], [1, 2], [2, 3], [4, 5], [6, 7]]
    )
    assert len(refined.provenance.columns) == 3


def test_list_transform_while_pandas_is_partially_imported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "pandas", ModuleType("pandas"))
    result = Transformation(4326, 3857).transform_geometries(["POINT (0 0)"])
    assert result.geometries == [shapely.Point(0, 0)]


@pytest.mark.parametrize("limit", ["max_target_step", "max_longitude_step"])
def test_raw_projected_target_steps_wrap_unless_disabled(limit: str) -> None:
    batch = read_esri_batch(
        [{"paths": [[[600000, 7000000], [800000, 7000000]]]}], crs=32660, preserve=True
    )
    tfm = Transformation(32660, 4326)
    # Default wrap_longitude=None wraps target longitude deltas for projected
    # preserve=True batches while keeping longitudes in [-180, 180].
    wrapped = batch.transform(tfm, **{limit: 1})
    assert np.all(np.abs(wrapped.coordinates[:, 0]) <= 180.0)
    diffs = np.diff(wrapped.coordinates[:, 0])
    wrapped_diffs = (diffs + 180.0) % 360.0 - 180.0
    assert np.max(np.abs(wrapped_diffs)) <= 1.0
    # Passing wrap_longitude=False explicitly enforces raw planar deltas.
    with pytest.raises(GeometryError, match="max_refinements"):
        batch.transform(tfm, wrap_longitude=False, **{limit: 1})
    continuous = batch.normalize().transform(tfm, **{limit: 1})
    assert np.max(np.abs(np.diff(continuous.coordinates[:, 0]))) <= 1
    # Normalized batches rely on wrapping, so they cannot opt out.
    with pytest.raises(ValueError, match="preserve=True"):
        batch.normalize().transform(tfm, wrap_longitude=False, **{limit: 1})


@pytest.mark.parametrize(
    ("epsg", "lats"),
    [(3832, [-18.0, -18.0]), (3031, [-75.0, -75.0])],
)
@pytest.mark.parametrize("kind", ["polyline", "polygon"])
def test_preserve_projected_batches_wrap_antimeridian_refinement(
    epsg: int, lats: list[float], kind: str
) -> None:
    inv = Transformation(4326, epsg)
    if kind == "polyline":
        lons = [175.0, -175.0]
        xs, ys = inv.transform_arrays(np.array(lons), np.array(lats)).columns[:2]
        raw: dict[str, Any] = {
            "paths": [[[float(x), float(y)] for x, y in zip(xs, ys, strict=True)]]
        }
    else:
        lons = [175.0, 175.0, -175.0, -175.0]
        lat0 = lats[0]
        poly_lats = [lat0, lat0 + 2.0, lat0 + 2.0, lat0]
        xs, ys = inv.transform_arrays(np.array(lons), np.array(poly_lats)).columns[:2]
        raw = {"rings": [[[float(x), float(y)] for x, y in zip(xs, ys, strict=True)]]}

    tr = Transformation(epsg, 4326)
    batch = read_esri_batch([raw], kind=kind, crs=epsg, preserve=True)  # type: ignore[arg-type]
    if kind == "polygon":
        batch = batch.group_rings(rings="lenient", containment="representative")
    moved = batch.transform(
        tr,
        max_error=0.01,
        max_longitude_step=15.0,
        max_latitude_step=15.0,
        error_metric="geographic",
        max_refinements=12,
    )
    assert moved.preserve is True
    assert len(moved.offsets[0]) == 2  # single uncut path/ring
    assert np.all(np.abs(moved.coordinates[:, 0]) <= 180.0 + 1e-9)
    diffs = np.diff(moved.coordinates[:, 0])
    wrapped_diffs = (diffs + 180.0) % 360.0 - 180.0
    assert np.max(np.abs(wrapped_diffs)) <= 15.0 + 1e-9

    # Explicit wrap_longitude=False fails on the 360-degree jump.
    with pytest.raises(GeometryError, match="max_refinements"):
        batch.transform(
            tr,
            max_error=0.01,
            max_longitude_step=15.0,
            max_latitude_step=15.0,
            error_metric="geographic",
            max_refinements=12,
            wrap_longitude=False,
        )


def test_wrap_longitude_default_for_geographic_preserve_and_validation() -> None:
    # Geographic edges="planar" preserve=True batches retain planar deltas by default.
    raw = read_esri_batch(
        [{"paths": [[[175.0, 0.0], [-175.0, 0.0]]]}],
        kind="polyline",
        crs=4326,
        preserve=True,
        edges="planar",
    )
    identity = Transformation(4326, 4326)
    planar = raw.transform(identity, max_longitude_step=50.0)
    assert planar.vertex_count > 2
    assert np.any(np.abs(planar.coordinates[:, 0]) < 100.0)

    # A geographic preserve=True batch crossing the target antimeridian (under
    # prime-meridian shift to Paris, EPSG:4807) keeps planar deltas by default
    # and wraps when wrap_longitude=True is passed explicitly.
    crossing = read_esri_batch(
        [{"paths": [[[-179.0, 50.0], [-176.0, 50.0]]]}],
        kind="polyline",
        crs=4326,
        preserve=True,
        edges="planar",
    )
    to_paris = Transformation(4326, 4807, operation=8094)
    with pytest.raises(GeometryError, match="max_refinements"):
        crossing.transform(to_paris, max_longitude_step=10.0)
    wrapped = crossing.transform(to_paris, max_longitude_step=10.0, wrap_longitude=True)
    assert wrapped.vertex_count == 2
    # Non-boolean wrap_longitude is rejected.
    with pytest.raises(ValueError, match="wrap_longitude"):
        raw.transform(identity, wrap_longitude="auto")  # type: ignore[arg-type]


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize(
    "longitudes",
    [
        [-10, 120, -120, 10],
        [0, 120, -120, 0, 120, -120, 0, 120],
    ],
)
def test_continuous_multiturn_transform(direction: int, longitudes: list[int]) -> None:
    path = [[x * direction, 5, i] for i, x in enumerate(longitudes)]
    batch = read_esri_batch(
        [None, {"paths": [path], "hasM": True}], crs=4326, edges="shortest"
    )
    original = batch.coordinates.copy()
    assert np.max(np.abs(original[:, 0])) > 360
    identity = Transformation(4326, 4326)
    mapped = batch.transform(identity)
    np.testing.assert_allclose(mapped.coordinates, original)
    dense = batch.transform(
        identity, max_source_step=45, max_longitude_step=25, max_error=1e-7
    )
    assert np.all(direction * np.diff(dense.coordinates[:, 0]) > 0)
    assert np.max(np.abs(np.diff(dense.coordinates[:, 0]))) <= 25
    np.testing.assert_allclose(dense.coordinates[[0, -1]], original[[0, -1]])
    mercator = Transformation(4326, 3857)
    projected = mapped.slice(1).transform(mercator)
    assert len(projected.offsets[0]) > 2
    for start, stop in zip(
        projected.offsets[0][:-1], projected.offsets[0][1:], strict=True
    ):
        assert np.all(direction * np.diff(projected.coordinates[start:stop, 0]) > 0)
    keep = np.flatnonzero(projected.coordinates[:, 2] % 1 == 0)
    expected = mercator.transform_arrays(np.asarray(path)[:, :2]).to_numpy()
    np.testing.assert_allclose(projected.coordinates[keep, :2], expected, atol=1e-7)
    np.testing.assert_array_equal(batch.coordinates, original)


@pytest.mark.parametrize("end", [-10, 10])
def test_raw_multiturn_refines_the_uncut_target_chord(end: int) -> None:
    path = [[x, 50] for x in [-10, 120, -120, end]]
    raw = read_esri_batch(
        [{"paths": [path]}], crs=4326, preserve=True, edges="shortest"
    )
    tfm = Transformation(4326, 4807, operation=8094)
    moved = raw.transform(tfm)
    np.testing.assert_array_equal(moved.coordinates, moved.provenance.to_numpy())
    with pytest.raises(GeometryError, match="max_refinements"):
        raw.transform(tfm, max_longitude_step=50)
    normalized = raw.normalize().transform(tfm, max_longitude_step=50)
    assert np.all(np.diff(normalized.coordinates[:, 0]) > 0)


@pytest.mark.parametrize("kind", ["paths", "rings"])
def test_single_multiturn_read_can_be_transformed_without_relaxing_range_checks(
    kind: str,
) -> None:
    xs = [-10, 120, -120, 10]
    path = [[x, 10] for x in xs]
    if kind == "rings":
        path.extend([x, 0] for x in reversed(xs))
    item = {kind: [path]}
    shape, crs = read_geometry(item, crs=4326, edges="shortest")
    tfm = Transformation(crs, 3857)
    actual = tfm.transform_geometry(shape).geometry
    expected = read_esri_batch([item], crs=4326, edges="shortest").transform(tfm)
    assert actual.equals(expected.to_shapely()[0])
    with pytest.raises(CoordinateOutOfRangeError):
        tfm.transform_geometry(shapely.LineString([(0, 0), (370, 5)]))


def test_multiturn_projection_limits_each_edge_and_total_growth() -> None:
    path = [[x, 5] for x in [0, 120, -120] * 66]
    batch = read_esri_batch([{"paths": [path]}], crs=4326, edges="shortest")
    tfm = Transformation(4326, 3857)
    count = len(path) + 2 * 66
    projected = batch.transform(tfm, max_vertices=count)
    assert projected.vertex_count == count
    assert projected.feature_offsets.tolist() == [0, 67]
    with pytest.raises(GeometryError, match="max_vertices"):
        batch.transform(tfm, max_vertices=count - 1)


@pytest.mark.parametrize("options", [{}, {"max_error": 1e-7}, {"max_target_step": 100}])
def test_multiturn_edited_edge_and_operation_provenance(
    options: dict[str, float],
) -> None:
    path = [[x, 5] for x in [0, 120, -120] * 3]
    batch = read_esri_batch([{"paths": [path]}], crs=4326, edges="shortest")
    batch.coordinates[-3, 0] = 290
    result = batch.transform(Transformation(4326, 4326), **options)
    lon = result.coordinates[:, 0]
    assert np.all(np.diff(lon) > 0)
    assert lon[-1] == 600
    if "max_target_step" in options:
        assert np.diff(lon).max() <= 100
    else:
        np.testing.assert_array_equal(result.coordinates, batch.coordinates)
    folded = np.where(np.abs(lon) > 360, lon - np.rint(lon / 360) * 360, lon)
    np.testing.assert_array_equal(result.provenance.to_numpy()[:, 0], folded)


def test_multiturn_reprojection_preserves_range_checks_and_path_boundaries() -> None:
    path = [[-10, 70], [120, 70], [-120, 70], [10, 70]]
    raw = read_esri_batch([{"paths": [path]}], crs=4326, preserve=True)
    continuous = raw.normalize(edges="shortest")
    local = read_esri_batch([{"paths": [[[2, 60], [3, 60]]]}], crs=4326)
    combined = EsriBatch.concatenate([local, continuous])
    polar = Transformation(4326, 3413)
    projected = combined.transform(polar, max_target_step=5_000_000)
    np.testing.assert_allclose(
        projected.slice(1).coordinates,
        polar.transform_arrays(path).to_numpy(),
        atol=1e-7,
    )
    combined.coordinates[-1, 0] = 400
    with pytest.raises(CoordinateOutOfRangeError, match="longitude"):
        combined.transform(polar)


def test_multiturn_ring_survives_deferred_normalization() -> None:
    xs = [-10, 120, -120, 10]
    ring = [[x, 10] for x in xs] + [[x, 0] for x in reversed(xs)]
    data = [{"rings": [ring]}]
    direct = read_esri_batch(data, crs=4326, edges="shortest")
    raw = read_esri_batch(data, crs=4326, preserve=True, edges="shortest")
    tfm = Transformation(4326, 3857)
    expected = direct.transform(tfm).to_shapely()[0]
    assert expected.is_valid
    assert expected.bounds[0] == pytest.approx(-20037508.342789244)
    assert expected.bounds[2] == pytest.approx(20037508.342789244)
    assert (
        raw.normalize(edges="shortest").transform(tfm).to_shapely()[0].equals(expected)
    )


@pytest.mark.parametrize("options", [{}, {"max_target_step": 25}])
def test_multiturn_shell_lifts_its_hole_but_not_a_local_part(
    options: dict[str, float],
) -> None:
    xs = [-10, 120, -120, 10]
    shell = [[x, 10] for x in xs] + [[x, 0] for x in reversed(xs)]
    hole = [[300, 2], [330, 2], [330, 8], [300, 8]]
    local = [[350, 40], [350, 45], [355, 45], [355, 40]]
    batch = read_esri_batch(
        [{"rings": [shell, hole, local]}], crs=4326, edges="shortest"
    )
    tfm = Transformation(4326, 4807, operation=8094)
    moved = batch.transform(tfm, **options)
    polygon, other = moved.to_shapely()[0].geoms
    assert polygon.is_valid and polygon.interiors[0].bounds[0] > 300
    np.testing.assert_allclose(
        _flat(other)[:-1], tfm.transform_arrays(local).to_numpy()
    )


@pytest.mark.parametrize(
    "options", [{}, {"max_source_step": 40, "max_target_step": 25}]
)
def test_multiturn_datum_change_keeps_other_paths_on_their_own_sheet(
    options: dict[str, float],
) -> None:
    tfm = Transformation(4326, 4807, operation=8094)
    path = [[x, 50] for x in [-10, 120, -120, 10]]
    local = [[350, 50], [351, 50]]
    batch = read_esri_batch([{"paths": [path, local]}], crs=4326, edges="shortest")
    moved = batch.transform(tfm, **options)
    first, second = np.split(moved.coordinates, [moved.offsets[0][1]])
    assert np.all(np.diff(first[:, 0]) > 0)
    assert first[-1, 0] - first[0, 0] > 400
    np.testing.assert_allclose(second, tfm.transform_arrays(local).to_numpy())
    restored = moved.transform(Transformation(4807, 4326, operation=8094))
    np.testing.assert_allclose(
        restored.coordinates[[0, len(first) - 1], 0], [-10, 370], atol=1e-6
    )


@pytest.mark.parametrize("west,east,sign", [(40, 100, 1), (-180, -130, -1)])
@pytest.mark.parametrize(
    "options", [{}, {"max_longitude_step": 30}, {"max_target_step": 10}]
)
def test_displaced_pole_preserves_cap_and_step_limits(
    west: int, east: int, sign: int, options: dict[str, float]
) -> None:
    tfm = Transformation(9057, 9056, operation="ESRI:108469")
    low, high = sorted([sign * 89.99999985, sign * 89.99999993])
    ring = [[west, low], [west, high], [east, high], [east, low], [west, low]]
    item = {"rings": [ring]}
    local = {"rings": [[[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]]}
    batch = read_esri_batch([local, item, None], crs=9057)
    moved = batch.transform(tfm, **options)
    cap = moved.slice(1, 2)
    expected = tfm.transform_geometry(item, **options).geometry
    assert cap.to_shapely()[0].equals(expected)
    assert cap.bounds[0::2] == (-180, 180)
    assert sign * 90 in cap.bounds[1::2]
    assert cap.provenance.count < cap.vertex_count
    np.testing.assert_array_equal(
        moved.slice(0, 1).coordinates,
        batch.slice(0, 1).transform(tfm, **options).coordinates,
    )
    if options:
        delta = np.diff(cap.coordinates, axis=0)
        assert np.max(np.abs(delta[:, 0])) <= options.get("max_longitude_step", 180)
        assert np.hypot(*delta.T).max() <= options.get("max_target_step", 180)
    with pytest.raises(GeometryError, match="max_vertices"):
        batch.transform(tfm, **options, max_vertices=moved.vertex_count - 1)


def test_displaced_pole_does_not_introduce_a_jump_after_line_refinement() -> None:
    tfm = Transformation(9057, 9056, operation="ESRI:108469")
    line = {"paths": [[[40, 89.99999993], [100, 89.99999993]]]}
    batch = read_esri_batch([line], crs=9057)
    result = batch.transform(tfm, max_longitude_step=30)
    assert np.max(np.abs(np.diff(result.coordinates[:, 0]))) <= 30
    np.testing.assert_array_equal(result.coordinates, result.provenance.to_numpy())


@pytest.mark.parametrize("repeats", [(3,), (0, 6), (6, 0)])
def test_polar_budget_counts_actual_overlay_vertices(repeats: tuple[int, ...]) -> None:
    t = 100_000
    polygons = [
        {"rings": [[[-t, -t]] * (n + 1) + [[-t, t], [t, t], [t, -t], [-t, -t]]]}
        for n in repeats
    ]
    batch = read_esri_batch(polygons, crs=3413)
    tfm = Transformation(3413, 4326)
    expected = batch.transform(tfm, max_latitude_step=30)
    assert expected.vertex_count == batch.vertex_count
    result = batch.transform(
        tfm, max_latitude_step=30, max_vertices=expected.vertex_count
    )
    np.testing.assert_array_equal(result.coordinates, expected.coordinates)
    with pytest.raises(GeometryError, match="max_vertices"):
        batch.transform(
            tfm, max_latitude_step=30, max_vertices=expected.vertex_count - 1
        )


@pytest.mark.parametrize("repeats", [10, 50])
def test_polar_refinement_with_repeated_vertices_fits_output_budget(
    repeats: int,
) -> None:
    t = 100_000
    polygon = {
        "rings": [[[-t, -t]] * (repeats + 1) + [[-t, t], [t, t], [t, -t], [-t, -t]]]
    }
    tfm = Transformation(3413, 4326)
    batch = read_esri_batch([polygon], crs=3413)
    expected = batch.transform(tfm, max_longitude_step=30)
    limit = max(batch.vertex_count, expected.vertex_count)
    result = batch.transform(tfm, max_longitude_step=30, max_vertices=limit)
    np.testing.assert_array_equal(result.coordinates, expected.coordinates)
    single = tfm.transform_geometry(polygon, max_longitude_step=30, max_vertices=limit)
    assert single.geometry.equals(expected.to_shapely()[0])
    if expected.vertex_count > batch.vertex_count:
        with pytest.raises(GeometryError, match="max_vertices"):
            batch.transform(
                tfm, max_longitude_step=30, max_vertices=expected.vertex_count - 1
            )
        with pytest.raises(GeometryError, match="max_vertices"):
            tfm.transform_geometry(
                polygon, max_longitude_step=30, max_vertices=expected.vertex_count - 1
            )

    nonpolar = {
        "rings": [
            [[t, t]] * (repeats + 1) + [[t, 2 * t], [2 * t, 2 * t], [2 * t, t], [t, t]]
        ]
    }
    np_batch = read_esri_batch([nonpolar], crs=3413)
    with pytest.raises(GeometryError, match="max_vertices"):
        np_batch.transform(
            tfm, max_longitude_step=1, max_vertices=np_batch.vertex_count
        )


def test_target_line_split_checks_budget_before_allocating_pieces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from geodetic_engine.geodesy import _antimeridian

    inv = Transformation(3857, 4326)
    a = 6378137.0
    xs = a * np.deg2rad(np.where(np.arange(100) % 2 == 0, 179.0, 181.0))
    line = shapely.LineString(np.column_stack([xs, np.zeros_like(xs)]))
    cuts = 0
    original_interpolate = _antimeridian.interpolate

    def counting_interpolate(*args: Any, **kwargs: Any) -> Any:
        nonlocal cuts
        cuts += 1
        return original_interpolate(*args, **kwargs)

    monkeypatch.setattr(_antimeridian, "interpolate", counting_interpolate)
    with pytest.raises(GeometryError, match="max_vertices"):
        inv.transform_geometry(
            line, max_longitude_step=5, max_vertices=120, antimeridian="split"
        )
    assert cuts == 0


@pytest.mark.parametrize("batch", [True, False])
def test_polar_closure_obeys_target_steps_and_total_budget(batch: bool) -> None:
    t = 1_000_000
    polygon = {"rings": [[[-t, -t], [-t, t], [t, t], [t, -t], [-t, -t]]]}
    tfm = Transformation(3413, 4326)
    options = {
        "max_longitude_step": 15,
        "max_latitude_step": 0.5,
        "max_target_step": 12,
    }

    def project(max_vertices: int) -> np.ndarray:
        if batch:
            return (
                read_esri_batch([polygon], crs=3413)
                .transform(tfm, **options, max_vertices=max_vertices)
                .coordinates
            )
        return shapely.get_coordinates(
            tfm.transform_geometry(
                polygon, **options, max_vertices=max_vertices
            ).geometry
        )

    rows = project(1000)
    delta = np.diff(rows, axis=0)
    assert np.max(np.abs(delta[:, 0])) <= 15
    assert np.max(np.abs(delta[:, 1])) <= 0.5
    assert np.max(np.linalg.norm(delta, axis=1)) <= 12
    assert rows[:, 1].max() == 90
    np.testing.assert_array_equal(project(len(rows)), rows)
    with pytest.raises(GeometryError, match="max_vertices"):
        project(len(rows) - 1)


def test_polar_closure_checks_total_before_expanding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t = 100_000
    polygon = {"rings": [[[-t, -t], [-t, t], [t, t], [t, -t], [-t, -t]]]}
    tfm = Transformation(3413, 4326)
    limit = (90 - tfm.transform_geometry(polygon).geometry.bounds[1]) / 2**60
    repeat = np.repeat

    def bounded(values: Any, repeats: Any, *args: Any, **kwargs: Any) -> Any:
        if np.max(repeats, initial=0) > 100:
            pytest.fail("attempted to expand a closure beyond the vertex budget")
        return repeat(values, repeats, *args, **kwargs)

    monkeypatch.setattr(np, "repeat", bounded)
    with pytest.raises(GeometryError, match="max_vertices"):
        tfm.transform_geometries(
            [polygon] * 5, max_latitude_step=limit, max_refinements=60, max_vertices=100
        )


def test_polar_closure_checks_rounded_coordinates() -> None:
    # Fix the endpoint rather than relying on the last bit of a PROJ result.
    rows = np.array([[180.0, 88.69455383515991], [180.0, 90.0]])
    limit = float(90 - rows[0, 1]) / 2

    def close(depth: int, vertices: int) -> np.ndarray:
        budget = Refinement(None, vertices, depth, max_latitude_step=limit)
        budget.reserve_input(len(rows))
        return budget.refine_closure(rows, np.zeros(len(rows), dtype=np.intp), 0)[0]

    with pytest.raises(GeometryError, match="max_refinements"):
        close(1, 4)
    result = close(2, 4)
    assert np.max(np.abs(np.diff(result[:, 1]))) <= limit
    with pytest.raises(GeometryError, match="max_vertices"):
        close(2, len(result) - 1)


def test_closure_refinement_interpolates_extreme_z_without_overflow() -> None:
    rows = np.array([[180.0, 88.0, -1e308], [180.0, 90.0, 1e308]])
    budget = Refinement(None, 100, 12, max_latitude_step=0.5)
    budget.reserve_input(len(rows))
    refined, _ = budget.refine_closure(rows, np.zeros(len(rows), dtype=np.intp), 0)
    assert np.isfinite(refined).all()
    assert refined[len(refined) // 2, 2] == 0.0

    # End-to-end target seam closure between finite -1e308 and +1e308 heights.
    a = 6378137.0
    west, east = a * math.radians(179.0), a * math.radians(181.0)
    south = 0.0
    north = a * math.log(math.tan(math.pi / 4 + math.radians(10.0) / 2))
    ring = [
        (west, south, -1e308),
        (east, south, -1e308),
        (east, north, 1e308),
        (west, north, 1e308),
        (west, south, -1e308),
    ]
    split = Transformation(3857, 4326).transform_geometry(
        shapely.Polygon(ring), max_latitude_step=2.5, antimeridian="split"
    )
    coords = shapely.get_coordinates(split.geometry, include_z=True)
    assert np.isfinite(coords).all()
    seam = coords[np.isclose(np.abs(coords[:, 0]), 180.0)]
    assert len(seam) >= 10
    assert np.any(seam[:, 2] == 0.0)


def test_engineering_target_supports_step_but_not_midpoint_error() -> None:
    tfm = Transformation(5800, 5800)
    batch = read_esri_batch([{"paths": [[[0, 0], [8, 0]]]}], crs=5800)
    result = batch.transform(tfm, max_target_step=2)
    assert result.coordinates[:, 0].tolist() == [0, 2, 4, 6, 8]
    with pytest.raises(GeometryError, match="max_error"):
        batch.transform(tfm, max_error=1)


def test_target_step_limits_and_geographic_metric() -> None:
    raw = {"paths": [[[0, 0], [8, 4]]]}
    batch = read_esri_batch([raw], crs=4326)
    identity = Transformation(4326, 4326)
    for options in (
        {"max_target_step": 3},
        {"max_longitude_step": 2},
        {"max_latitude_step": 1},
    ):
        assert batch.transform(identity, **options).vertex_count == 5
        assert (
            len(identity.transform_geometries([raw], **options).geometries[0].coords)
            == 5
        )
        with pytest.raises(GeometryError, match="max_refinements"):
            batch.transform(identity, **options, max_refinements=1)
    with pytest.raises(GeometryError, match="geographic target"):
        batch.transform(Transformation(4326, 3857), max_latitude_step=1)
    with pytest.raises(ValueError, match="max_target_step"):
        batch.transform(identity, max_target_step=float("nan"))
    polar = read_esri_batch([{"paths": [[[-80000, -100000], [0, -100000]]]}], crs=3413)
    tfm = Transformation(3413, 4326)
    assert (
        polar.transform(tfm, max_error=0.2, error_metric="geographic").vertex_count == 2
    )
    assert polar.transform(tfm, max_error=0.2).vertex_count > 2


@pytest.mark.parametrize(
    "source,target,operation",
    [
        (3857, 4326, None),
        ("ESRI:102100", 4326, None),
        ("ESRI:102113", 4326, None),
        (32631, 4326, None),
        (23031, 4230, None),
        (23031, 4326, 1613),
        (25832, 4258, None),
        (3413, 4326, None),
        (4720, 4720, None),
        (4807, 4326, 8094),
    ],
)
def test_refinement_keeps_original_vertices_within_one_mm(
    source: object, target: int, operation: int | None
) -> None:
    edge = (
        [[1, 50], [2, 51]]
        if source in (4807, 4720)
        else [[450000, 6500000], [460000, 6510000]]
    )
    if source == "ESRI:102113":
        with pytest.raises(AmbiguousOperationError):
            Transformation(source, target)
        batch = read_esri_batch(
            [{"paths": [edge], "spatialReference": {"wkid": 102113}}], preserve=True
        )
    else:
        batch = read_esri_batch(
            [{"paths": [edge]}], crs=CRS(source).to_wkt(), preserve=True
        )
    tfm = Transformation(batch.crs, target, operation=operation)
    actual = batch.transform(tfm, max_source_step=1 if source in (4807, 4720) else 5000)
    expected = tfm.transform_arrays(np.array(edge, dtype=float)).to_numpy()
    _, _, distance = (
        CRS(target).get_geod().inv(*expected.T, *actual.coordinates[[0, -1]].T)
    )
    assert np.max(distance) <= 0.001
    assert actual.provenance.operation == tfm.operation


def test_adaptive_limits_are_explicit_and_shared() -> None:
    transform = Transformation(3413, 4326)
    edge = "LINESTRING (-80000 -100000, 80000 -100000)"
    fixed = transform.transform_geometry(edge, densify=80000).geometry
    combined = transform.transform_geometry(
        edge, densify=80000, max_error=0.01
    ).geometry
    assert shapely.equals_identical(
        combined, transform.transform_geometry(edge, max_error=0.01).geometry
    )
    assert len(fixed.coords) < len(combined.coords)
    with pytest.raises(GeometryError, match="max_vertices"):
        transform.transform_geometry(
            edge, densify=80000, max_error=0.01, max_vertices=len(combined.coords) - 1
        )
    with pytest.raises(GeometryError, match="max_vertices"):
        transform.transform_geometry(edge, max_error=0.01, max_vertices=2)
    with pytest.raises(GeometryError, match="max_refinements"):
        transform.transform_geometry(edge, max_error=0.01, max_refinements=1)
    with pytest.raises(GeometryError, match="max_vertices"):
        transform.transform_geometries(
            [edge, "POINT (0 -100000)"], densify=80000, max_vertices=3
        )
    with pytest.raises(GeometryError, match="max_vertices"):
        transform.transform_geometry(edge, densify=1e-6, max_vertices=100)
    for options in (
        {"max_error": float("nan")},
        {"max_error": 0},
        {"max_vertices": 0},
        {"max_refinements": -1},
    ):
        with pytest.raises(ValueError, match=next(iter(options))):
            transform.transform_geometry(edge, **options)


def test_measured_points_do_not_prevent_refining_other_edges() -> None:
    transform = Transformation(4326, 3857)
    point = "POINT M (2 60 7)"
    line = "LINESTRING (0 60, 0 70)"
    collection = f"GEOMETRYCOLLECTION ({point}, {line})"
    result = transform.transform_geometries(
        [point, "MULTIPOINT M ((2 60 7), (3 61 8))", line, collection], max_error=1000
    ).geometries
    assert result[0].m == result[3].geoms[0].m == 7
    assert result[1].geoms[1].m == 8
    assert len(result[2].coords) > 2
    assert shapely.equals_identical(result[2], result[3].geoms[1])
    with pytest.raises(GeometryError, match="M values"):
        transform.transform_geometry(
            "GEOMETRYCOLLECTION (POINT (0 60), LINESTRING M (0 60 7, 0 70 8))",
            max_error=1000,
        )


def test_adaptive_long_geographic_segment_needs_no_refinement() -> None:
    identity = Transformation(4326, 4326)
    line = shapely.LineString([(170, 0), (-170, 0)])
    single = identity.transform_geometry(
        line, max_error=1, max_vertices=2, antimeridian=None
    )
    batch = read_esri_batch([{"paths": [list(line.coords)]}], crs=4326)
    assert shapely.equals_identical(single.geometry, line)
    np.testing.assert_array_equal(
        batch.transform(identity, max_error=1, max_vertices=2).coordinates, line.coords
    )


def test_uncut_seam_must_meet_actual_chord_tolerance() -> None:
    transform = Transformation(32660, 4326)
    path = shapely.LineString([(600000, 7000000), (800000, 7000000)])
    with pytest.raises(GeometryError, match="max_refinements"):
        transform.transform_geometry(path, antimeridian=None, max_error=0.1)
    for mode in ("split", "unwrap"):
        moved = transform.transform_geometry(path, antimeridian=mode, max_error=0.1)
        assert moved.geometry.length < 5


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("polygon", [False, True])
def test_seam_growth_checked_before_cutting(
    monkeypatch: pytest.MonkeyPatch, batch: bool, polygon: bool
) -> None:
    from geodetic_engine.geodesy import _esri

    raw = (
        {"rings": [[[170, 0], [170, 1], [190, 1], [190, 0], [170, 0]]]}
        if polygon
        else {"paths": [[[170, 0], [190, 1], [170, 2], [190, 3]]]}
    )
    transform = Transformation(4326, 3857)
    source = read_esri_batch([raw], crs=4326)

    def project(limit: int) -> int:
        if batch:
            return source.transform(transform, max_vertices=limit).vertex_count
        result = transform.transform_geometry(raw, max_vertices=limit)
        return int(shapely.get_num_coordinates(result.geometry))

    assert project(10) == 10

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("seam materialized before the budget check")

    monkeypatch.setattr(_esri, "_cut_polygon" if polygon else "_cut_line", unexpected)
    for limit in (source.vertex_count - 1, source.vertex_count, 9):
        with pytest.raises(GeometryError, match="max_vertices"):
            project(limit)


@pytest.mark.parametrize("lon,part,vertex", [(-170, 1, 1), (-175, 1, 0), (1, 0, 0)])
def test_split_line_failure_names_original_edge(
    monkeypatch: pytest.MonkeyPatch, lon: int, part: int, vertex: int
) -> None:
    transform = Transformation(4326, 3857)
    execute = Transformation._execute

    def fail(self: Transformation, columns: Any, *args: Any, **kwargs: Any) -> Any:
        if np.any(columns[0] == lon):
            raise TransformationFailedError("failed line position")
        return execute(self, columns, *args, **kwargs)

    monkeypatch.setattr(Transformation, "_execute", fail)
    collection = shapely.GeometryCollection(
        [shapely.Point(1, 2), shapely.LineString([(170, 10), (190, 10)])]
    )
    with pytest.raises(
        TransformationFailedError, match=f"geometry 1, part {part}, vertex {vertex}"
    ):
        transform.transform_geometries(
            [None, collection], max_error=1000 if lon == -175 else None
        )


def test_adaptive_longitude_wrap_and_projected_units() -> None:
    transform = Transformation(3413, 4326)
    edge = "LINESTRING (-100001 99999, -99999 100001)"
    result = transform.transform_geometry(
        edge, max_error=0.001, max_vertices=2, antimeridian="unwrap"
    )
    assert len(result.geometry.coords) == 2
    with pytest.raises(GeometryError, match="max_vertices"):
        transform.transform_geometry(edge, max_error=0.001, max_vertices=2)
    mercator = Transformation(4326, 3857)
    line = "LINESTRING (0 60, 0 70)"
    # The projected midpoint is 125855.26 metres south of the chord midpoint.
    coarse = mercator.transform_geometry(line, max_error=125856)
    fine = mercator.transform_geometry(line, max_error=125855)
    assert len(coarse.geometry.coords) == 2
    assert len(fine.geometry.coords) == 3


@pytest.mark.parametrize(
    "wkt",
    [
        "POINT (2.5 63.5)",
        "LINESTRING (2.5 63.5, 3 64, 3.5 64.5)",
        POLYGON,
        "MULTIPOLYGON (((2 60, 3 60, 3 61, 2 60)), ((4 62, 5 62, 5 63, 4 62)))",
        "GEOMETRYCOLLECTION (POINT (2 60), LINESTRING (2 61, 3 62))",
    ],
)
def test_coordinates_are_bitwise_those_of_transform_arrays(
    ed50_to_utm: Transformation, wkt: str
) -> None:
    geometry = shapely.from_wkt(wkt)
    result = ed50_to_utm.transform_geometry(wkt)
    expected = ed50_to_utm.transform_arrays(_flat(geometry)).to_numpy()
    assert np.array_equal(_flat(result.geometry), expected)
    assert result.geometry.geom_type == geometry.geom_type


def test_ed50_to_wgs84_utm_with_a_named_operation(ed50_to_utm: Transformation) -> None:
    result = ed50_to_utm.transform_geometry("SRID=4230;POINT (2.5 63.5)")
    assert result.wkt(decimals=2) == "POINT (475017.58 7041354.6)"
    assert result.ewkt(decimals=2) == "SRID=32631;POINT (475017.58 7041354.6)"
    assert "EPSG:1612" in str(result.transformation)
    assert isinstance(result, GeometryResult)


def test_ed50_utm_and_wgs84_there_and_back() -> None:
    there = Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1612")
    back = Transformation("EPSG:4326", "EPSG:23031", operation="EPSG:1612")
    polygon = shapely.from_wkt(
        "POLYGON ((500000 6650000, 510000 6650000, 510000 6660000, 500000 6650000))"
    )
    returned = back.transform_geometry(there.transform_geometry(polygon).geometry)
    # A Helmert reversed by negating its parameters returns within 0.1 mm.
    assert np.allclose(_flat(returned.geometry), _flat(polygon), rtol=0, atol=1e-3)


def test_an_early_bound_crs_brings_its_operation() -> None:
    bound = BoundCRS(
        CRS.from_epsg(23031),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", 1612),
    )
    result = Transformation(bound, "EPSG:4326").transform_geometry(
        "POINT (500000 6650000)"
    )
    expected = Transformation(
        "EPSG:23031", "EPSG:4326", operation="EPSG:1612"
    ).transform((500000.0, 6650000.0))
    assert result.geometry.coords[0] == expected.coordinates[0]


def test_heights_change_vertical_datum_in_a_compound_crs() -> None:
    transformation = Transformation("EPSG:9518", "EPSG:4979", operation="EPSG:3858")
    result = transformation.transform_geometry("LINESTRING Z (10 60 40, 11 61 50)")
    expected = transformation.transform([(10.0, 60.0, 40.0), (11.0, 61.0, 50.0)])
    assert _flat(result.geometry, include_z=True).tolist() == [
        list(p) for p in expected.coordinates
    ]
    assert result.geometry.has_z


def test_an_epoch_dependent_operation_needs_the_epoch() -> None:
    transformation = Transformation("EPSG:4896", "EPSG:4938", operation="EPSG:6277")
    point = "POINT Z (-2593197.524 5656917.6189 -1394397.8828)"
    with pytest.raises(MissingCoordinateEpochError):
        transformation.transform_geometry(point)
    with pytest.raises(MissingCoordinateEpochError):
        transformation.transform_geometry("POINT EMPTY")
    early = transformation.transform_geometry(point, coordinate_epoch=1994.0)
    late = transformation.transform_geometry(point, coordinate_epoch=2024.0)
    assert early.geometry.coords[0] != late.geometry.coords[0]
    assert early.transformation["coordinate_epoch"] == 1994.0


def test_a_datum_change_needs_an_operation() -> None:
    with pytest.raises(AmbiguousOperationError):
        Transformation("EPSG:4230", "EPSG:4326").transform_geometry("POINT (2 60)")


def test_heights_are_carried_and_measures_kept(ed50_to_utm: Transformation) -> None:
    result = ed50_to_utm.transform_geometry("LINESTRING ZM (2 60 10 1, 3 61 20 2)")
    coordinates = shapely.get_coordinates(
        result.geometry, include_z=True, include_m=True
    )
    assert coordinates[:, 2:].tolist() == [[10.0, 1.0], [20.0, 2.0]]
    expected = ed50_to_utm.transform_arrays(
        [[2.0, 60.0, 10.0], [3.0, 61.0, 20.0]]
    ).to_numpy()
    assert np.array_equal(coordinates[:, :3], expected)
    measured = ed50_to_utm.transform_geometry("POINT M (2 60 7)")
    assert measured.geometry.m == 7.0 and not measured.geometry.has_z


def test_none_and_empty_geometries_pass_through(ed50_to_utm: Transformation) -> None:
    assert ed50_to_utm.transform_geometry(None).geometry is None
    assert ed50_to_utm.transform_geometry("POLYGON EMPTY").wkt() == "POLYGON EMPTY"


def test_the_provenance_is_written_out_when_read(ed50_to_utm: Transformation) -> None:
    # Writing it out takes longer than transforming a point, so a geometry
    # transformed alone does not pay for it until it is read.
    results = ed50_to_utm.transform_geometries(["POINT (2 60)", "POINT (3 61)"])
    expected = ed50_to_utm.transform_arrays(np.array([[2.0, 60.0]]))
    assert results.transformation == expected.metadata_json_dict()
    assert results[1].transformation == results.transformation
    assert results.transformation is not results.transformation
    assert all(not len(column) for column in results._provenance.columns)


def test_provenance_properties_avoid_metadata_serialization(
    ed50_to_utm: Transformation, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = ed50_to_utm.transform_arrays(
        np.array([[2.0, 60.0]]), coordinate_epoch=2020.5
    )
    single = ed50_to_utm.transform_geometry("POINT (2 60)", coordinate_epoch=2020.5)
    batch = ed50_to_utm.transform_geometries(
        ["POINT (2 60)", None], coordinate_epoch=2020.5
    )
    empty_single = ed50_to_utm.transform_geometry(None, coordinate_epoch=2020.5)
    empty_batch = ed50_to_utm.transform_geometries(
        [None, "POINT EMPTY"], coordinate_epoch=2020.5
    )

    def _forbidden(self: ArrayTransformationResult) -> dict[str, Any]:
        raise AssertionError("metadata_json_dict should not be called")

    monkeypatch.setattr(ArrayTransformationResult, "metadata_json_dict", _forbidden)
    for result in (single, batch, batch[0], empty_single, empty_batch):
        assert result.operation == expected.operation
        assert result.grids == expected.grids
        assert result.coordinate_epoch == 2020.5
        assert result.pipeline == expected.pipeline
        assert result.pipeline is not None


def test_large_measured_batch_preserves_input_and_independent_provenance() -> None:
    n = 131_073
    rows = np.column_stack(
        (np.linspace(5, 10, n), np.linspace(60, 62, n), np.arange(n))
    )
    transform = Transformation(4326, 3857)
    batch = EsriBatch(
        "polyline",
        rows,
        (np.array([0, n]), np.array([0, 1])),
        has_m=True,
        crs=transform.source_crs,
    )
    expected = transform.transform_arrays(rows[:, :2]).to_numpy()
    rows.flags.writeable = False
    result = batch.transform(transform)
    assert np.array_equal(result.coordinates[:, :2], expected)
    assert np.array_equal(result.coordinates[:, 2], rows[:, 2])
    assert result.provenance is not None
    result.coordinates[0, 0] = 0
    assert np.array_equal(result.provenance.to_numpy(), expected)


@pytest.mark.parametrize(
    ("target", "bad", "error"),
    [
        (3857, "4 95", CoordinateOutOfRangeError),
        (32631, "93 0", TransformationFailedError),
    ],
)
def test_late_vertex_failure_retains_global_geometry_location(
    target: int, bad: str, error: type[TransformationFailedError]
) -> None:
    transform = Transformation(4326, target)
    first = shapely.LineString(
        np.column_stack((np.linspace(5, 10, 70_000), np.full(70_000, 60.0)))
    )
    last = f"MULTILINESTRING ((1 60, 2 60), (3 60, {bad}))"
    with pytest.raises(error, match="geometry 3, part 1, vertex 1"):
        transform.transform_geometries(
            [shapely.MultiLineString([first]), None, "LINESTRING EMPTY", last]
        )
    assert first.coords[0] == (5, 60)


@pytest.mark.parametrize(
    "value", [None, "POINT EMPTY", "POLYGON EMPTY", "GEOMETRYCOLLECTION EMPTY"]
)
def test_none_and_empty_geometries_need_no_height_for_a_3d_target(
    value: str | None,
) -> None:
    # Positions of two values cannot reach EPSG:4979, but these have none.
    to_3d = Transformation("EPSG:32631", "EPSG:4979")
    result = to_3d.transform_geometry(value)
    assert result.wkt() == value
    assert result.transformation["target_crs"] == "EPSG:4979"
    assert to_3d.transform_geometries([value, None]).wkt() == [value, None]


def test_polygon_duplicate_rows_counts_vectorized_and_nested_collections() -> None:
    from geodetic_engine.geodesy.geometry import _polygon_duplicate_rows

    p1 = shapely.from_wkt("POLYGON ((0 0, 0 0, 1 0, 1 1, 0 1, 0 0))")
    p2 = shapely.from_wkt(
        "POLYGON ((0 0, 10 0, 10 10, 0 10, 0 0), (2 2, 2 2, 2 2, 4 2, 4 4, 2 4, 2 2))"
    )
    p_m = shapely.from_wkt("POLYGON M ((0 0 1, 0 0 2, 1 0 3, 1 1 4, 0 1 5, 0 0 6))")
    mp = shapely.MultiPolygon([p1, p2])
    nested = shapely.GeometryCollection(
        [
            shapely.from_wkt("GEOMETRYCOLLECTION EMPTY"),
            shapely.Point(0, 0),
            shapely.GeometryCollection(
                [
                    mp,
                    shapely.from_wkt("POLYGON EMPTY"),
                    shapely.from_wkt("MULTIPOLYGON EMPTY"),
                ]
            ),
        ]
    )
    empty_only = np.array(
        [
            None,
            shapely.from_wkt("POLYGON EMPTY"),
            shapely.from_wkt("MULTIPOLYGON EMPTY"),
            shapely.from_wkt("GEOMETRYCOLLECTION EMPTY"),
        ],
        dtype=object,
    )
    assert _polygon_duplicate_rows(empty_only) == 0
    mixed = np.array([None, p1, p_m, mp, nested], dtype=object)
    # p1: 1, p_m: 1, mp: 1 + 2 = 3, nested: 1 + 2 = 3 -> 8 total.
    assert _polygon_duplicate_rows(mixed) == 8


def test_an_srid_must_be_the_source_crs(ed50_to_utm: Transformation) -> None:
    with pytest.raises(GeometryError, match="EPSG:4326"):
        ed50_to_utm.transform_geometry("SRID=4326;POINT (2 60)")
    with pytest.raises(GeometryError, match="geometry 1"):
        ed50_to_utm.transform_geometries(["POINT (2 60)", "SRID=4326;POINT (2 60)"])
    assert ed50_to_utm.transform_geometry("SRID=0;POINT (2 60)").geometry is not None


def test_vectorized_point_batch_matches_single_geometry_encodings(
    ed50_to_utm: Transformation,
) -> None:
    items: list[Any] = [
        {"type": "Point", "coordinates": [2.5, 63.5]},
        {"type": "Point", "coordinates": [2.5, 63.5, 10.0]},
        {"type": "Point", "coordinates": []},
        {"x": 2.5, "y": 63.5, "spatialReference": {"wkid": 4230}},
        {"x": 2.5, "y": 63.5, "z": 12.5, "spatialReference": {"wkid": 4230}},
        {"x": None, "spatialReference": {"wkid": 4230}},
        "POINT M (2.5 63.5 7.5)",
        "POINT ZM (2.5 63.5 10 7.5)",
        "POINT Z EMPTY",
        None,
    ]
    batch = ed50_to_utm.transform_geometries(items)
    singles = [ed50_to_utm.transform_geometry(item) for item in items]
    for fmt in ("wkt", "ewkt", "esrijson"):
        assert getattr(batch, fmt)(decimals=2) == [
            getattr(single, fmt)(decimals=2) for single in singles
        ]

    # GeoJSON has no M values; test all non-M items against single encoding.
    no_m = [item for item in items if not isinstance(item, str) or "M" not in item]
    batch_gj = ed50_to_utm.transform_geometries(no_m)
    singles_gj = [ed50_to_utm.transform_geometry(item) for item in no_m]
    assert batch_gj.geojson(decimals=2) == [
        single.geojson(decimals=2) for single in singles_gj
    ]

    # Mismatched SRID/spatialReference still names the first failing geometry.
    with pytest.raises(GeometryError, match="geometry 2"):
        ed50_to_utm.transform_geometries(
            [
                {"x": 2.5, "y": 63.5, "spatialReference": {"wkid": 4230}},
                {"x": 2.6, "y": 63.6, "spatialReference": {"wkid": 4230}},
                {"x": 2.7, "y": 63.7, "spatialReference": {"wkid": 4326}},
            ]
        )
    with pytest.raises(GeometryError, match="geometry 1"):
        ed50_to_utm.transform_geometries(
            [
                shapely.to_wkb(
                    shapely.set_srid(shapely.Point(2.5, 63.5), 4230),
                    flavor="extended",
                    include_srid=True,
                ),
                shapely.to_wkb(
                    shapely.set_srid(shapely.Point(2.6, 63.6), 4326),
                    flavor="extended",
                    include_srid=True,
                ),
            ]
        )

    # axis_order="crs" on a point batch matches single-geometry encoding.
    to_geog = Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1612")
    pts = ["POINT (500000 6650000)", "POINT Z (500000 6650000 25)"]
    batch_crs = to_geog.transform_geometries(pts, axis_order="crs")
    singles_crs = [to_geog.transform_geometry(p, axis_order="crs") for p in pts]
    for fmt in ("wkt", "ewkt", "geojson", "esrijson"):
        assert getattr(batch_crs, fmt)(decimals=4) == [
            getattr(single, fmt)(decimals=4) for single in singles_crs
        ]


def test_unbound_srid_and_wkid_match_early_bound_source_crs() -> None:
    bound_1612 = BoundCRS(
        CRS.from_epsg(23031),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", 1612),
    )
    bound_1133 = BoundCRS(
        CRS.from_epsg(23031),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", 1133),
    )
    tfm = Transformation(bound_1612, "EPSG:4326")
    expected = tfm.transform((500000.0, 6650000.0)).coordinates[0]

    ewkb = shapely.to_wkb(
        shapely.set_srid(shapely.Point(500000.0, 6650000.0), 23031),
        flavor="extended",
        include_srid=True,
    )
    esri = {
        "x": 500000.0,
        "y": 6650000.0,
        "spatialReference": {"wkid": 23031},
    }
    for geom in ("SRID=23031;POINT (500000 6650000)", ewkb, esri):
        assert tfm.transform_geometry(geom).geometry.coords[0] == expected

    batch = read_esri_batch([esri])
    assert tuple(batch.transform(tfm).coordinates[0]) == expected

    # A GeoSeries stating the unbound base CRS is also accepted.
    class _FakeGeoSeries(pd.Series):
        __module__ = "geopandas.geoseries"

        def __init__(self, data: Any, *, crs: Any = None, **kwargs: Any) -> None:
            super().__init__(data, **kwargs)
            self.crs = crs

    geo_series = _FakeGeoSeries([shapely.Point(500000.0, 6650000.0)], crs="EPSG:23031")
    moved_series = tfm.transform_geometries(geo_series)
    assert moved_series.geometries.iloc[0].coords[0] == expected
    assert moved_series.geometries.crs == CRS.from_epsg(4326)
    with pytest.raises(GeometryError, match="GeoSeries"):
        tfm.transform_geometries(
            _FakeGeoSeries([shapely.Point(500000.0, 6650000.0)], crs=bound_1133)
        )

    # Wrong base CRS and differently bound stated CRSs are still refused.
    with pytest.raises(GeometryError, match="EPSG:23032"):
        tfm.transform_geometry("SRID=23032;POINT (500000 6650000)")
    with pytest.raises(GeometryError):
        tfm.transform_geometry(
            {
                "x": 500000.0,
                "y": 6650000.0,
                "spatialReference": {"wkt2": bound_1133.to_wkt("WKT2_2019")},
            }
        )

    # A bound stated CRS is never accepted when source_crs is unbound.
    unbound_tfm = Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1612")
    with pytest.raises(GeometryError):
        unbound_tfm.transform_geometry(
            {
                "x": 500000.0,
                "y": 6650000.0,
                "spatialReference": {"wkt2": bound_1612.to_wkt("WKT2_2019")},
            }
        )

    # A compound source with a bound horizontal component accepts the matching
    # unbound compound CRS, while still rejecting a 2D-only SRID.
    compound_bound = CompoundCRS(
        name="ED50 UTM 31N (1612) + EGM96",
        components=[bound_1612, CRS.from_epsg(5773)],
    )
    compound_target = CompoundCRS(
        name="WGS 84 + EGM96",
        components=[CRS.from_epsg(4326), CRS.from_epsg(5773)],
    )
    compound_tfm = Transformation(compound_bound, compound_target)
    esri_3d = {
        "x": 500000.0,
        "y": 6650000.0,
        "z": 50.0,
        "spatialReference": {"wkid": 23031, "vcsWkid": 5773},
    }
    moved_3d = compound_tfm.transform_geometry(esri_3d)
    expected_3d = compound_tfm.transform((500000.0, 6650000.0, 50.0)).coordinates[0]
    assert moved_3d.geometry.coords[0] == expected_3d
    with pytest.raises(GeometryError, match="EPSG:23031"):
        compound_tfm.transform_geometry("SRID=23031;POINT Z (500000 6650000 50)")


def test_a_batch_reads_each_geometry_as_it_reads_one(
    ed50_to_utm: Transformation,
) -> None:
    # A batch is read with one Shapely call per encoding, in any order.
    point = shapely.Point(2, 60)
    items: list[Any] = [
        shapely.to_wkb(point),
        bytearray(shapely.to_wkb(point)),
        shapely.to_wkb(point, hex=True),
        " POINT (2 60) ",
        "SRID=4230;POINT (2 60)",
        shapely.to_wkb(shapely.set_srid(point, 4230), include_srid=True),
        point,
        None,
        {"type": "Point", "coordinates": [2, 60]},
        '{"x": 2, "y": 60}',
    ]
    alone = [
        None if item is None else ed50_to_utm.transform_geometry(item).ewkt()
        for item in items
    ]
    assert ed50_to_utm.transform_geometries(items).ewkt() == alone


def test_a_batch_names_the_first_geometry_that_fails(
    ed50_to_utm: Transformation,
) -> None:
    # The WKB is read before the WKT, but comes after it in the batch.
    with pytest.raises(GeometryError, match="geometry 1: not WKT"):
        ed50_to_utm.transform_geometries(["POINT (2 60)", "POINT (2", b"garbage"])
    with pytest.raises(GeometryError, match="geometry 1: an SRID is not negative"):
        ed50_to_utm.transform_geometries(
            [shapely.to_wkb(shapely.Point(2, 60)), "SRID=-1;POINT (2 60)", b"garbage"]
        )


def test_a_batch_reads_each_srid_once(
    ed50_to_utm: Transformation, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reading an SRID looks at the database files: once per geometry was most
    # of the time a batch of EWKB took. SRID 0 states no CRS, and is not read.
    read: list[int] = []
    original = geometry_module._srid_crs

    def counting(srid: int, authority: str) -> Any:
        read.append(srid)
        return original(srid, authority)

    monkeypatch.setattr(geometry_module, "_srid_crs", counting)
    batch = [
        *["SRID=4230;POINT (2 60)"] * 5,
        "SRID=0;POINT (2 61)",
        shapely.Point(2, 62),
    ]
    assert len(ed50_to_utm.transform_geometries(batch).wkt()) == 7
    assert sorted(read) == [4230]


def test_a_target_without_an_integer_code_writes_no_srid() -> None:
    bound = BoundCRS(
        CRS.from_epsg(23031),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", 1612),
    )
    result = Transformation("EPSG:4326", bound).transform_geometry("POINT (3 60)")
    assert result.wkt() is not None
    with pytest.raises(GeometryError, match="no integer code"):
        result.ewkt()


@pytest.mark.parametrize("max_error", [None, 1000])
def test_a_failing_position_names_its_geometry_part_and_vertex(
    ed50_to_utm: Transformation,
    max_error: float | None,
) -> None:
    with pytest.raises(
        CoordinateOutOfRangeError, match="geometry 1, part 1, vertex 1 "
    ):
        ed50_to_utm.transform_geometries(
            ["POINT (2 60)", "MULTILINESTRING ((2 60, 3 61), (2 60, 3 95))"],
            max_error=max_error,
        )
    with pytest.raises(
        CoordinateOutOfRangeError, match="geometry 0, ring 1, vertex 2 "
    ):
        ed50_to_utm.transform_geometry(
            "POLYGON ((2 60, 3 60, 3 61, 2 60), (2.1 60.1, 2.2 60.1, 2.2 95, 2.1 60.1))",
            max_error=max_error,
        )


@pytest.mark.parametrize("end", [106, 132])
def test_adaptive_midpoint_failure_names_source_segment(end: int) -> None:
    utm = Transformation(4326, 32631)
    with pytest.raises(
        TransformationFailedError, match="geometry 1, part 2, vertex 0, midpoint"
    ):
        utm.transform_geometries(
            [
                None,
                f"GEOMETRYCOLLECTION (POINT (3 60), LINESTRING Z (3 60 0, 4 60 0), LINESTRING (80 0, {end} 0))",
            ],
            max_error=1000,
        )


def test_a_failure_proj_does_not_place_is_found(ed50_to_utm: Transformation) -> None:
    utm = Transformation("EPSG:4326", "EPSG:32631")
    with pytest.raises(TransformationFailedError, match="geometry 0, part 2, vertex 0"):
        utm.transform_geometry("MULTIPOINT ((3 60), (4 61), (93 0))")


def test_a_failure_no_position_is_to_blame_for_names_none() -> None:
    # EPSG:4979 has a height that two values per position do not give, whichever.
    to_3d = Transformation("EPSG:32631", "EPSG:4979")
    with pytest.raises(TransformationFailedError, match="declares 3 axes") as raised:
        to_3d.transform_geometries(
            ["POINT (500000 6600000)", "LINESTRING (500000 6600000, 500100 6600100)"]
        )
    assert "geometry" not in str(raised.value)
    assert "vertex" not in str(raised.value)


def test_collection_members_keep_their_own_dimensions(
    ed50_to_utm: Transformation,
) -> None:
    result = ed50_to_utm.transform_geometry(
        "GEOMETRYCOLLECTION (POINT (2.5 63.5), POINT M (3 64 7), POINT Z (3 64 10))"
    )
    assert result.wkt(decimals=1) == (
        "GEOMETRYCOLLECTION ZM (POINT (475017.6 7041354.6), "
        "POINT M (499910.8 7096974.1 7), POINT Z (499910.8 7096974.1 10))"
    )
    with pytest.raises(
        CoordinateOutOfRangeError, match="geometry 1, part 1, vertex 1 "
    ):
        ed50_to_utm.transform_geometries(
            [
                "POINT (2 60)",
                "GEOMETRYCOLLECTION (POINT (2 60), LINESTRING Z (2 60 1, 3 95 2))",
            ]
        )


def test_a_split_collection_after_a_missing_geometry_keeps_its_members(
    ed50_to_utm: Transformation,
) -> None:
    mixed = "GEOMETRYCOLLECTION (POINT (2 60), POINT Z (3 61 10))"
    batch = ed50_to_utm.transform_geometries([None, mixed, "POINT (2 60)"])
    assert batch.wkt() == [
        None,
        ed50_to_utm.transform_geometry(mixed).wkt(),
        ed50_to_utm.transform_geometry("POINT (2 60)").wkt(),
    ]


def test_an_empty_member_beside_measures_is_kept(ed50_to_utm: Transformation) -> None:
    result = ed50_to_utm.transform_geometry(
        "GEOMETRYCOLLECTION (POINT ZM (2 60 1 2), POINT EMPTY)"
    )
    assert result.wkt(decimals=1) == (
        "GEOMETRYCOLLECTION ZM (POINT ZM (444131.2 6651774.9 1 2), POINT EMPTY)"
    )
    with pytest.raises(ValueError, match="geometry 0"):
        Transformation("EPSG:4979", "EPSG:4978").transform_geometry("POINT (10 60)")


def test_orientation_is_kept_unless_asked_for() -> None:
    utm = Transformation("EPSG:4326", "EPSG:32631")
    # Counterclockwise as written, latitude first; clockwise once read xy.
    declared = "POLYGON ((60 2, 61 2, 61 3, 60 3, 60 2))"
    kept = utm.transform_geometry(declared, axis_order="crs")
    assert not kept.geometry.exterior.is_ccw
    assert utm.transform_geometry(
        declared, axis_order="crs", orient="ccw"
    ).geometry.exterior.is_ccw
    assert not utm.transform_geometry(
        declared, axis_order="crs", orient="cw"
    ).geometry.exterior.is_ccw


def test_axis_order_crs_is_read_and_written() -> None:
    transformation = Transformation("EPSG:4326", "EPSG:4258", operation="EPSG:1149")
    result = transformation.transform_geometry("POINT (60 10)", axis_order="crs")
    assert result.geometry.coords[0] == pytest.approx((10.0, 60.0))
    assert result.wkt(decimals=6) == "POINT (60 10)"


def test_densify_adds_vertices_in_source_units(ed50_to_utm: Transformation) -> None:
    result = ed50_to_utm.transform_geometry("LINESTRING (2 60, 3 60)", densify=0.25)
    assert len(result.geometry.coords) == 5
    with pytest.raises(ValueError, match="densify"):
        ed50_to_utm.transform_geometry("LINESTRING (2 60, 3 60)", densify=0)


def test_densify_interpolates_heights_as_earlier_releases() -> None:
    line = "LINESTRING Z (500000 6000000 0.1, 500600 6000000 0.3)"
    moved = Transformation(32631, 32631).transform_geometry(line, densify=100)
    heights = [z for _, _, z in moved.geometry.coords]
    assert heights[1:-1] == [0.1 + k / 6 * (0.3 - 0.1) for k in range(1, 6)]


def test_a_batch_comes_back_in_its_container(ed50_to_utm: Transformation) -> None:
    values = ["POINT (2 60)", None, "LINESTRING (2 60, 3 61)"]
    listed = ed50_to_utm.transform_geometries(values)
    assert isinstance(listed, GeometryResults)
    assert len(listed) == 3 and listed[1].geometry is None
    assert isinstance(listed.wkt(), list)
    arrayed = ed50_to_utm.transform_geometries(np.array(values, dtype=object))
    assert isinstance(arrayed.geometries, np.ndarray)
    hexes = arrayed.wkb_hex()
    assert isinstance(hexes, np.ndarray) and hexes[1] is None
    assert hexes[0] == listed.wkb_hex()[0]
    series = pd.Series(values, index=["a", "b", "c"], name="shape")
    serial = ed50_to_utm.transform_geometries(series)
    written = serial.wkt(decimals=0)
    assert isinstance(written, pd.Series) and list(written.index) == ["a", "b", "c"]
    assert written["a"] == listed.wkt(decimals=0)[0]
    assert [r.wkt(0) for r in listed] == listed.wkt(decimals=0)
    with pytest.raises(TypeError, match="transform_geometry"):
        ed50_to_utm.transform_geometries("POINT (2 60)")


def test_a_geoseries_is_checked_and_comes_back_with_the_target_crs(
    ed50_to_utm: Transformation,
) -> None:
    geopandas = pytest.importorskip("geopandas")
    series = geopandas.GeoSeries.from_wkt(["POINT (2 60)"], crs="EPSG:4230")
    result = ed50_to_utm.transform_geometries(series)
    assert result.geometries.crs == CRS.from_epsg(32631)
    with pytest.raises(GeometryError, match="EPSG:4326"):
        ed50_to_utm.transform_geometries(
            series.set_crs("EPSG:4326", allow_override=True)
        )
    stating_another = shapely.set_srid(shapely.Point(2, 60), 4326)
    with pytest.raises(GeometryError, match="geometry 0 is in EPSG:4326"):
        ed50_to_utm.transform_geometries(
            geopandas.GeoSeries([stating_another], crs="EPSG:4230")
        )


@pytest.mark.parametrize(
    "bad",
    [
        "GEOMETRYCOLLECTION (CIRCULARSTRING (0 0, 1 1, 2 0))",
        "GEOMETRYCOLLECTION (CIRCULARSTRING EMPTY)",
        "GEOMETRYCOLLECTION (POINT (3 60), GEOMETRYCOLLECTION (CURVEPOLYGON (CIRCULARSTRING (0 0, 4 0, 4 4, 0 4, 0 0))))",
        shapely.from_wkt("GEOMETRYCOLLECTION (CIRCULARSTRING (0 0, 1 1, 2 0))"),
        {"type": "GeometryCollection", "geometries": [None]},
        {"type": "GeometryCollection", "geometries": [{"type": None}]},
        {"type": "Point", "coordinates": [10**400, 60]},
        {"type": "Point", "coordinates": [3, 60, 10**400]},
        {"type": "LineString", "coordinates": [[10**400, 60], [3, 60]]},
        {"x": 10**400, "y": 60},
        {"x": 3, "y": 60, "z": 10**400},
        {"paths": [[[10**400, 60], [3, 60]]]},
    ],
)
def test_untrusted_batch_inputs_raise_geometry_error(bad: Any) -> None:
    utm = Transformation("EPSG:4326", "EPSG:32631")
    with pytest.raises(GeometryError, match="geometry 1"):
        utm.transform_geometries(["POINT (3 60)", bad])


def test_curved_collection_hitting_projection_seam_raises_geometry_error() -> None:
    merc = Transformation("EPSG:4326", "EPSG:3857")
    with pytest.raises(GeometryError, match="geometry 0: curved"):
        merc.transform_geometries(
            [
                "GEOMETRYCOLLECTION (CIRCULARSTRING (500000 6600000, 500100 6600100, 500200 6600000))"
            ]
        )


def test_multipoint_with_empty_member_transforms_to_geojson() -> None:
    utm = Transformation("EPSG:4326", "EPSG:32631")
    results = utm.transform_geometries(
        [
            "MULTIPOINT (EMPTY)",
            "MULTIPOINT (EMPTY, (3 60))",
            "GEOMETRYCOLLECTION (MULTIPOINT (EMPTY, (3 60)))",
        ]
    )
    geojson = results.geojson(decimals=2)
    assert geojson == [
        {"type": "MultiPoint", "coordinates": []},
        {"type": "MultiPoint", "coordinates": [[500000.0, 6651411.19]]},
        {
            "type": "GeometryCollection",
            "geometries": [
                {"type": "MultiPoint", "coordinates": [[500000.0, 6651411.19]]}
            ],
        },
    ]


_LONGITUDE = st.floats(min_value=0.5, max_value=5.5)
_LATITUDE = st.floats(min_value=56.0, max_value=71.0)


@given(st.lists(st.tuples(_LONGITUDE, _LATITUDE), min_size=2, max_size=10))
def test_there_and_back_stays_within_a_millimetre(
    points: list[tuple[float, float]],
) -> None:
    there = Transformation("EPSG:4230", "EPSG:32631", operation="EPSG:1612")
    back = Transformation("EPSG:32631", "EPSG:4230", operation="EPSG:1612")
    line = shapely.LineString(points)
    returned = back.transform_geometry(there.transform_geometry(line).geometry).geometry
    assert np.allclose(_flat(returned), _flat(line), rtol=0, atol=1e-8)
