"""Geometries in a geographic CRS, cut at the antimeridian and closed through a pole."""

from __future__ import annotations

import numpy as np
import pytest
import shapely

from geodetic_engine.geodesy import GeometryError, Transformation, cut_antimeridian
from geodetic_engine.geodesy.geometry import cut_antimeridian as cut_from_geometry

# UTM zone 60N has its central meridian at 177E: 800 km east of it, at 63N,
# is east of the antimeridian.
LINE = "LINESTRING (600000 7000000, 800000 7000000)"
STRIP = (
    "POLYGON ((600000 6990000, 800000 6990000, 800000 7010000, "
    "600000 7010000, 600000 6990000))"
)
# A square round the North Pole in NSIDC Polar Stereographic North.
ROUND_THE_POLE = (
    "POLYGON ((-1000000 -1000000, 1000000 -1000000, 1000000 1000000, "
    "-1000000 1000000, -1000000 -1000000))"
)


@pytest.fixture(scope="module")
def utm60() -> Transformation:
    return Transformation("EPSG:32660", "OGC:CRS84")


def _rows(geometry: shapely.Geometry) -> set[tuple[float, ...]]:
    return {tuple(row) for row in shapely.get_coordinates(geometry).tolist()}


def test_folding_preserves_repeated_input_vertices() -> None:
    line = cut_antimeridian(shapely.LineString([(190, 0), (190, 0)]))
    assert list(line.coords) == [(-170, 0), (-170, 0)]
    split = cut_antimeridian(
        shapely.LineString([(170, 0), (180, 0), (190, 0), (190, 0)])
    )
    assert list(split.geoms[1].coords) == [(-180, 0), (-170, 0), (-170, 0)]


def test_a_line_crossing_the_antimeridian_is_cut_there(utm60: Transformation) -> None:
    cut = utm60.transform_geometry(LINE).geometry
    assert cut.geom_type == "MultiLineString"
    west, east = (shapely.get_coordinates(part) for part in cut.geoms)
    assert (west[-1, 0], east[0, 0]) == (180.0, -180.0)
    assert west[-1, 1] == east[0, 1]
    assert cut.length == pytest.approx(3.95, abs=0.01)


def test_a_polygon_is_cut_into_parts_keeping_every_position(
    utm60: Transformation,
) -> None:
    dense = shapely.segmentize(shapely.from_wkt(STRIP), 10000)
    cut = utm60.transform_geometry(STRIP, densify=10000).geometry
    assert cut.geom_type == "MultiPolygon" and cut.is_valid
    expected = utm60.transform_arrays(shapely.get_coordinates(dense)).to_numpy()
    on_the_cut = {row for row in _rows(cut) if abs(row[0]) == 180.0}
    assert _rows(cut) - on_the_cut <= {tuple(row) for row in expected.tolist()}
    unwrapped = utm60.transform_geometry(STRIP, densify=10000, antimeridian="unwrap")
    assert unwrapped.geometry.geom_type == "Polygon"
    assert unwrapped.geometry.bounds[2] > 180.0
    assert cut.area == pytest.approx(unwrapped.geometry.area, rel=1e-12)


@pytest.mark.parametrize("ccw", [True, False])
def test_the_parts_are_wound_as_the_polygon_was(
    utm60: Transformation, ccw: bool
) -> None:
    polygon = shapely.from_wkt(STRIP)
    wound = shapely.orient_polygons(polygon, exterior_cw=not ccw)
    cut = utm60.transform_geometry(wound, densify=10000).geometry
    assert [part.exterior.is_ccw for part in cut.geoms] == [ccw, ccw]


def test_none_keeps_the_long_way_round(utm60: Transformation) -> None:
    kept = utm60.transform_geometry(STRIP, antimeridian=None).geometry
    assert kept.geom_type == "Polygon" and kept.area > 60


def test_a_segment_that_goes_the_long_way_round_is_kept() -> None:
    # In longitude and latitude this polygon is the band from 80S to 80N, not
    # a sliver across the antimeridian.
    world = "POLYGON ((-180 -80, 180 -80, 180 80, -180 80, -180 -80))"
    band = Transformation("OGC:CRS84", "EPSG:4326").transform_geometry(world)
    assert band.geometry.geom_type == "Polygon"
    assert band.geometry.area == pytest.approx(360 * 160)


def test_equal_spherical_caps_choose_north_regardless_of_winding() -> None:
    path = [(-135, 30), (-45, -30), (45, -30), (135, 30)]
    for ring in (path, path[::-1]):
        cap = cut_antimeridian(shapely.Polygon(ring))
        assert cap.bounds == pytest.approx((-180, -30, 180, 90))


def test_a_ring_round_the_north_pole_is_closed_through_it() -> None:
    cap = Transformation("EPSG:3413", "OGC:CRS84").transform_geometry(
        ROUND_THE_POLE, densify=20000
    )
    polygon = cap.geometry
    assert polygon.geom_type == "Polygon" and polygon.is_valid
    assert polygon.bounds[0] == -180.0 and polygon.bounds[2:] == (180.0, 90.0)
    assert polygon.contains(shapely.Point(0, 89.9))
    assert polygon.contains(shapely.Point(179.9, 84))
    assert not polygon.contains(shapely.Point(0, 70))


def test_a_hole_round_the_pole_leaves_a_band() -> None:
    annulus = (
        "POLYGON ((-2000000 -2000000, 2000000 -2000000, 2000000 2000000, "
        "-2000000 2000000, -2000000 -2000000), (-500000 -500000, 500000 -500000, "
        "500000 500000, -500000 500000, -500000 -500000))"
    )
    band = (
        Transformation("EPSG:3413", "OGC:CRS84")
        .transform_geometry(annulus, densify=20000)
        .geometry
    )
    assert band.is_valid
    assert not band.contains(shapely.Point(0, 89.9))
    assert band.contains(shapely.Point(10, 80))


def test_a_ring_round_the_south_pole_is_closed_through_it() -> None:
    cap = (
        Transformation("EPSG:3031", "OGC:CRS84")
        .transform_geometry(ROUND_THE_POLE, densify=20000)
        .geometry
    )
    assert cap.is_valid and cap.bounds[1] == -90.0
    assert cap.contains(shapely.Point(0, -89.9))


def test_a_batch_cuts_only_what_crosses(utm60: Transformation) -> None:
    near = "LINESTRING (600000 7000000, 650000 7000000)"
    results = utm60.transform_geometries([near, LINE, None])
    assert [g.geom_type if g else None for g in results.geometries] == [
        "LineString",
        "MultiLineString",
        None,
    ]


def test_every_encoding_is_written_from_the_cut_geometry() -> None:
    cut = Transformation("EPSG:32660", "EPSG:4326").transform_geometry(STRIP)
    assert cut.wkt(decimals=1).startswith("MULTIPOLYGON (((")
    assert cut.ewkt(decimals=1).startswith("SRID=4326;MULTIPOLYGON (((")
    assert shapely.from_wkb(cut.ewkb()).geom_type == "MultiPolygon"
    assert cut.geojson()["type"] == "MultiPolygon"
    assert len(cut.esrijson()["rings"]) == 2
    lat_first = Transformation("EPSG:32660", "EPSG:4326").transform_geometry(
        LINE, axis_order="crs"
    )
    west, east = shapely.from_wkt(lat_first.wkt()).geoms
    assert (west.coords[-1][1], east.coords[0][1]) == (180.0, -180.0)


def test_m_values_cannot_be_cut(utm60: Transformation) -> None:
    measured = "LINESTRING M (600000 7000000 1, 800000 7000000 2)"
    with pytest.raises(GeometryError, match="antimeridian=None"):
        utm60.transform_geometry(measured)
    kept = utm60.transform_geometry(measured, antimeridian=None)
    assert shapely.has_m(kept.geometry)


@pytest.mark.parametrize("mode", ["split", "unwrap"])
@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("kind", ["line", "polygon"])
def test_only_the_cut_member_must_be_unmeasured(
    mode: str, project: bool, kind: str, utm60: Transformation
) -> None:
    local = shapely.from_wkt(
        "LINESTRING M (1 1 7, 2 2 8)"
        if kind == "line"
        else "POLYGON M ((1 1 7, 1 2 8, 2 1 9, 1 1 7))"
    )
    crossing = shapely.from_wkt(LINE if project else "LINESTRING (175 10, -175 10)")
    collection = shapely.GeometryCollection(
        [shapely.GeometryCollection([local]), crossing]
    )
    if project:
        result = utm60.transform_geometry(collection, antimeridian=mode).geometry
        expected = utm60.transform_geometry(local).geometry
    else:
        result = cut_antimeridian(collection, mode=mode, orient=None)
        expected = local
    assert shapely.equals_identical(result.geoms[0].geoms[0], expected)
    assert result.geoms[1].geom_type == (
        "MultiLineString" if mode == "split" else "LineString"
    )
    if mode == "unwrap":
        assert result.geoms[1].coords[-1][0] > 180


def test_a_projected_target_is_never_cut() -> None:
    to_utm = Transformation("OGC:CRS84", "EPSG:32660")
    cut = to_utm.transform_geometry(
        "MULTILINESTRING ((179 63, 180 63), (-180 63, -179 63))"
    )
    assert cut.geometry.geom_type == "MultiLineString"
    rows = shapely.get_coordinates(cut.geometry)
    assert np.ptp(rows[:, 0]) < 110_000


def test_antimeridian_is_one_of_its_choices(utm60: Transformation) -> None:
    with pytest.raises(ValueError, match="antimeridian"):
        utm60.transform_geometry(LINE, antimeridian="wrap")  # type: ignore[arg-type]


# -- Public cut_antimeridian helper -------------------------------------------


def test_cut_antimeridian_is_exported_and_splits_lines_and_polygons() -> None:
    assert cut_antimeridian is cut_from_geometry

    line = shapely.LineString([(175.0, 10.0), (-175.0, 10.0)])
    split_line = cut_antimeridian(line)
    assert split_line.geom_type == "MultiLineString"
    west, east = (shapely.get_coordinates(part) for part in split_line.geoms)
    assert (west[-1, 0], east[0, 0]) == (180.0, -180.0)
    assert west[-1, 1] == east[0, 1] == 10.0

    # Polygon crossing ±180° defaults to RFC 7946 CCW exteriors, CW holes.
    poly_cw = shapely.Polygon(
        [(170.0, 10.0), (170.0, 20.0), (-170.0, 20.0), (-170.0, 10.0), (170.0, 10.0)],
        [[(175.0, 12.0), (-175.0, 12.0), (-175.0, 18.0), (175.0, 18.0), (175.0, 12.0)]],
    )
    split_poly = cut_antimeridian(poly_cw)
    assert split_poly.geom_type == "MultiPolygon" and split_poly.is_valid
    assert all(p.exterior.is_ccw for p in split_poly.geoms)
    assert split_poly.area == pytest.approx(20.0 * 10.0 - 10.0 * 6.0)

    # Unwrap -> split round-trip cuts already-unwrapped longitudes outside [-180, 180].
    unwrapped = cut_antimeridian(poly_cw, mode="unwrap", orient="cw")
    assert unwrapped.geom_type == "Polygon" and unwrapped.bounds[2] > 180.0
    assert not unwrapped.exterior.is_ccw
    resplit = cut_antimeridian(unwrapped, mode="split", orient="ccw")
    assert resplit.geom_type == "MultiPolygon" and resplit.is_valid
    assert resplit.area == pytest.approx(split_poly.area)
    assert all(p.exterior.is_ccw for p in resplit.geoms)

    # Unwrapped LineString splits across ±180° too.
    unwrapped_line = shapely.LineString([(170.0, 5.0), (190.0, 5.0)])
    split_unwrapped = cut_antimeridian(unwrapped_line, mode="split")
    assert split_unwrapped.geom_type == "MultiLineString"
    assert split_unwrapped.length == pytest.approx(20.0)


def test_cut_antimeridian_polar_annulus_with_rotated_hole_and_world_band() -> None:
    """Polar annulus subtracts holes across all sheets even when hole starts elsewhere."""
    outer_70_cw = [
        (-135.0, 70.0),
        (135.0, 70.0),
        (45.0, 70.0),
        (-45.0, 70.0),
        (-135.0, 70.0),
    ]
    hole_80_ccw = [
        (-180.0, 80.0),
        (-90.0, 80.0),
        (0.0, 80.0),
        (90.0, 80.0),
        (180.0, 80.0),
        (-180.0, 80.0),
    ]
    annulus = shapely.Polygon(outer_70_cw, [hole_80_ccw])
    cut_annulus = cut_antimeridian(annulus)
    assert cut_annulus.is_valid
    assert cut_annulus.bounds == pytest.approx((-180.0, 70.0, 180.0, 80.0))
    assert cut_annulus.area == pytest.approx(360.0 * 10.0)
    assert cut_annulus.contains(shapely.Point(0.0, 75.0))
    assert not cut_annulus.contains(shapely.Point(0.0, 85.0))
    assert not cut_annulus.contains(shapely.Point(100.0, 85.0))

    unwrapped_annulus = cut_antimeridian(annulus, mode="unwrap")
    assert unwrapped_annulus.is_valid
    assert unwrapped_annulus.area == pytest.approx(360.0 * 10.0)

    # Broad polar annulus (5°N outer, 80°N polar hole) in CCW/CW winding.
    broad_outer = [
        (-135.0, 5.0),
        (-45.0, 5.0),
        (45.0, 5.0),
        (135.0, 5.0),
        (-135.0, 5.0),
    ]
    broad_hole = [
        (-180.0, 80.0),
        (90.0, 80.0),
        (0.0, 80.0),
        (-90.0, 80.0),
        (-180.0, 80.0),
    ]
    cut_broad = cut_antimeridian(shapely.Polygon(broad_outer, [broad_hole]))
    assert cut_broad.is_valid
    assert cut_broad.bounds == pytest.approx((-180.0, 5.0, 180.0, 80.0))
    assert cut_broad.area == pytest.approx(360.0 * 75.0)
    assert cut_broad.contains(shapely.Point(0.0, 40.0))
    assert not cut_broad.contains(shapely.Point(0.0, 85.0))

    # Polar cap closing at 0°/360° with a non-polar hole crossing the 0° seam.
    cap_0 = [(0.0, 60.0), (90.0, 79.0), (180.0, 85.0), (-90.0, 80.0), (0.0, 60.0)]
    seam_hole = [
        (-10.0, 70.0),
        (10.0, 70.0),
        (10.0, 85.0),
        (-10.0, 85.0),
        (-10.0, 70.0),
    ]
    seam_split = cut_antimeridian(shapely.Polygon(cap_0, [seam_hole]), mode="split")
    seam_unwrapped = cut_antimeridian(
        shapely.Polygon(cap_0, [seam_hole]), mode="unwrap"
    )
    assert seam_split.is_valid and seam_unwrapped.is_valid
    assert seam_split.area == pytest.approx(seam_unwrapped.area)
    assert not seam_split.contains(shapely.Point(0.0, 75.0))
    assert seam_split.contains(shapely.Point(90.0, 85.0))

    # Planar world band [-180, 180] is NOT collapsed, and cuts an antimeridian hole.
    world = shapely.Polygon(
        [
            (-180.0, -80.0),
            (180.0, -80.0),
            (180.0, 80.0),
            (-180.0, 80.0),
            (-180.0, -80.0),
        ]
    )
    kept_world = cut_antimeridian(world)
    assert kept_world.geom_type == "Polygon" and kept_world.is_valid
    assert kept_world.area == pytest.approx(360.0 * 160.0)
    assert kept_world.exterior.is_ccw

    am_hole = [
        (175.0, -10.0),
        (-175.0, -10.0),
        (-175.0, 10.0),
        (175.0, 10.0),
        (175.0, -10.0),
    ]
    world_with_hole = cut_antimeridian(shapely.Polygon(world.exterior, [am_hole]))
    assert world_with_hole.is_valid
    assert world_with_hole.area == pytest.approx(360.0 * 160.0 - 10.0 * 20.0)


def test_cut_antimeridian_batch_orient_crs_and_errors() -> None:
    cw_box = shapely.Polygon([(0, 0), (0, 5), (5, 5), (5, 0), (0, 0)])
    pt = shapely.Point(10, 60)
    batch = cut_antimeridian([cw_box, None, pt, shapely.Polygon()], orient="ccw")
    assert isinstance(batch, np.ndarray)
    assert batch[0].exterior.is_ccw
    assert batch[1] is None
    assert batch[2].equals(pt)
    assert batch[3].is_empty

    assert cut_antimeridian(cw_box, orient=None).exterior.is_ccw is False
    assert cut_antimeridian(None) is None

    # Grad geographic CRS uses ±200 half-turn.
    grad_line = shapely.LineString([(195.0, 50.0), (-195.0, 50.0)])
    grad_cut = cut_antimeridian(grad_line, crs="EPSG:4807")
    assert grad_cut.geom_type == "MultiLineString"
    west, east = (shapely.get_coordinates(part) for part in grad_cut.geoms)
    assert west[-1, 0] == pytest.approx(200.0)
    assert east[0, 0] == pytest.approx(-200.0)

    # Non-crossing M polygon preserves M under orient; crossing M line raises.
    measured_ok = shapely.from_wkt("POLYGON M ((0 0 1, 0 5 2, 5 5 3, 5 0 4, 0 0 1))")
    oriented_m = cut_antimeridian(measured_ok, orient="ccw")
    assert shapely.has_m(oriented_m) and oriented_m.exterior.is_ccw

    measured_cross = shapely.from_wkt("LINESTRING M (175 10 1, -175 10 2)")
    with pytest.raises(GeometryError, match="M values"):
        cut_antimeridian(measured_cross)

    with pytest.raises(ValueError, match="geographic CRS"):
        cut_antimeridian(cw_box, crs="EPSG:32631")
    with pytest.raises(ValueError, match="mode"):
        cut_antimeridian(cw_box, mode="wrap")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="orient"):
        cut_antimeridian(cw_box, orient="left")  # type: ignore[arg-type]


def test_cut_antimeridian_polar_rotations_unwrapped_seam_srid_and_points() -> None:
    # Every cyclic rotation of the 80°N polar hole stays a polar hole.
    outer_70_cw = [
        (-135.0, 70.0),
        (135.0, 70.0),
        (45.0, 70.0),
        (-45.0, 70.0),
        (-135.0, 70.0),
    ]
    hole_verts = [
        (-180.0, 80.0),
        (-90.0, 80.0),
        (0.0, 80.0),
        (90.0, 80.0),
        (180.0, 80.0),
    ]
    for start in range(len(hole_verts)):
        rotated = [*hole_verts[start:], *hole_verts[:start], hole_verts[start]]
        ann = cut_antimeridian(shapely.Polygon(outer_70_cw, [rotated]))
        assert ann.is_valid
        assert ann.area == pytest.approx(360.0 * 10.0)
        assert not ann.contains(shapely.Point(0.0, 85.0))

    # Already-unwrapped wide line (0 -> 270) splits at 180° (270° length, not 90°).
    wide_line = shapely.LineString([(0.0, 5.0), (270.0, 5.0)])
    split_wide = cut_antimeridian(wide_line, mode="split")
    assert split_wide.geom_type == "MultiLineString" and split_wide.is_valid
    assert split_wide.length == pytest.approx(270.0)
    first, second = (shapely.get_coordinates(part) for part in split_wide.geoms)
    assert first.tolist() == [[0.0, 5.0], [180.0, 5.0]]
    assert second.tolist() == [[-180.0, 5.0], [-90.0, 5.0]]

    wide_poly = shapely.Polygon(
        [(0.0, 0.0), (270.0, 0.0), (270.0, 10.0), (0.0, 10.0), (0.0, 0.0)]
    )
    split_wide_poly = cut_antimeridian(wide_poly, mode="split")
    assert split_wide_poly.geom_type == "MultiPolygon" and split_wide_poly.is_valid
    assert split_wide_poly.area == pytest.approx(2700.0)

    # Seam-starting and seam-ending lines emit no zero-length stubs.
    seam_start = cut_antimeridian(shapely.LineString([(180.0, 0.0), (190.0, 0.0)]))
    assert seam_start.geom_type == "LineString" and seam_start.is_valid
    assert shapely.get_coordinates(seam_start).tolist() == [
        [-180.0, 0.0],
        [-170.0, 0.0],
    ]

    seam_end = cut_antimeridian(shapely.LineString([(190.0, 0.0), (180.0, 0.0)]))
    assert seam_end.geom_type == "LineString" and seam_end.is_valid
    assert shapely.get_coordinates(seam_end).tolist() == [[-170.0, 0.0], [-180.0, 0.0]]

    seam_neg = cut_antimeridian(shapely.LineString([(-180.0, 0.0), (-190.0, 0.0)]))
    assert seam_neg.geom_type == "LineString" and seam_neg.is_valid
    assert shapely.get_coordinates(seam_neg).tolist() == [[180.0, 0.0], [170.0, 0.0]]

    seam_mid = cut_antimeridian(
        shapely.LineString([(170.0, 0.0), (180.0, 0.0), (190.0, 0.0)])
    )
    assert seam_mid.geom_type == "MultiLineString" and seam_mid.is_valid
    assert seam_mid.length == pytest.approx(20.0)

    # Input SRIDs are preserved on both cut and untouched geometries.
    srid_line = shapely.set_srid(
        shapely.LineString([(175.0, 10.0), (-175.0, 10.0)]), 4326
    )
    srid_pt = shapely.set_srid(shapely.Point(190.0, 5.0), 4326)
    assert shapely.get_srid(cut_antimeridian(srid_line)) == 4326
    srid_batch = cut_antimeridian([srid_line, srid_pt, None])
    assert int(shapely.get_srid(srid_batch[0])) == 4326
    assert int(shapely.get_srid(srid_batch[1])) == 4326
    assert srid_batch[2] is None

    # Out-of-range Points, MultiPoints, and Points in GeometryCollections fold in split mode.
    assert cut_antimeridian(shapely.Point(190.0, 5.0), mode="split").coords[0] == (
        -170.0,
        5.0,
    )
    assert cut_antimeridian(shapely.Point(190.0, 5.0), mode="unwrap").coords[0] == (
        190.0,
        5.0,
    )
    pt_zm = shapely.from_wkt("POINT ZM (190 5 10 20)")
    pt_zm_cut = cut_antimeridian(pt_zm, mode="split")
    assert shapely.has_z(pt_zm_cut) and shapely.has_m(pt_zm_cut)
    assert shapely.get_coordinates(
        pt_zm_cut, include_z=True, include_m=True
    ).tolist() == [[-170.0, 5.0, 10.0, 20.0]]
    mp_cut = cut_antimeridian(
        shapely.MultiPoint([(190.0, 5.0), (-190.0, 6.0), (10.0, 7.0)]), mode="split"
    )
    assert shapely.get_coordinates(mp_cut).tolist() == [
        [-170.0, 5.0],
        [170.0, 6.0],
        [10.0, 7.0],
    ]
    gc = shapely.GeometryCollection(
        [
            shapely.Point(190.0, 5.0),
            shapely.LineString([(175.0, 10.0), (-175.0, 10.0)]),
        ]
    )
    gc_cut = cut_antimeridian(gc, mode="split")
    assert gc_cut.geoms[0].coords[0] == (-170.0, 5.0)
    assert gc_cut.geoms[1].geom_type == "MultiLineString"


def test_cut_antimeridian_backtracking_polar_rings_are_rotation_invariant() -> None:
    """Backtracking polar caps and holes clip identically under every cyclic rotation."""
    straddling = [
        (0.0, 70.0),
        (120.0, 70.0),
        (-160.0, 70.0),
        (150.0, 75.0),
        (-160.0, 80.0),
        (-90.0, 80.0),
    ]
    touching = [
        (0.0, 70.0),
        (90.0, 70.0),
        (180.0, 70.0),
        (90.0, 75.0),
        (180.0, 80.0),
        (-90.0, 80.0),
    ]
    outer_bt = [
        (0.0, 60.0),
        (-90.0, 60.0),
        (-160.0, 80.0),
        (150.0, 75.0),
        (-160.0, 70.0),
        (120.0, 60.0),
    ]
    south_bt = [(x, -y) for x, y in straddling]

    for verts, expected_area in (
        (touching, 5400.0),
        (straddling, 5800.0),
        (outer_bt, 9450.0),
        (south_bt, 5800.0),
    ):
        ref_split = None
        for start in range(len(verts)):
            rot = [*verts[start:], *verts[:start], verts[start]]
            poly = shapely.Polygon(rot)
            split = cut_antimeridian(poly, mode="split")
            assert split.is_valid and split.area == pytest.approx(expected_area)
            if ref_split is None:
                ref_split = split
            else:
                assert shapely.equals(split, ref_split)
            unwrapped = cut_antimeridian(poly, mode="unwrap")
            assert unwrapped.is_valid and unwrapped.area == pytest.approx(expected_area)

    # Polar annulus with a backtracking hole gives exact net area under every rotation.
    outer_60_cw = [
        (0.0, 60.0),
        (-90.0, 60.0),
        (-180.0, 60.0),
        (90.0, 60.0),
        (0.0, 60.0),
    ]
    expected_net = 360.0 * 30.0 - 5800.0
    for start in range(len(straddling)):
        rot_hole = [*straddling[start:], *straddling[:start], straddling[start]]
        ann_split = cut_antimeridian(shapely.Polygon(outer_60_cw, [rot_hole]))
        assert ann_split.is_valid and ann_split.area == pytest.approx(expected_net)
        assert ann_split.contains(shapely.Point(0.0, 65.0))
        assert not ann_split.contains(shapely.Point(0.0, 85.0))
        ann_unw = cut_antimeridian(
            shapely.Polygon(outer_60_cw, [rot_hole]), mode="unwrap"
        )
        assert ann_unw.is_valid and ann_unw.area == pytest.approx(expected_net)


def test_cut_antimeridian_polar_ring_in_0_to_360_range() -> None:
    """Polar rings parameterized in 0..360° still detect pole winding and close."""
    ring_0_360 = [
        (0.0, 70.0),
        (90.0, 70.0),
        (180.0, 70.0),
        (270.0, 70.0),
        (360.0, 70.0),
        (0.0, 70.0),
    ]
    cap = cut_antimeridian(shapely.Polygon(ring_0_360))
    assert not cap.is_empty and cap.is_valid
    assert cap.area == pytest.approx(360.0 * 20.0)
    assert cap.contains(shapely.Point(0.0, 85.0))
    assert cap.contains(shapely.Point(179.0, 75.0))
    assert cap.contains(shapely.Point(-179.0, 75.0))

    # Cyclic rotation of 0..360° polar ring (seam off closing edge) also closes.
    rotated_0_360 = [
        (90.0, 70.0),
        (180.0, 70.0),
        (270.0, 70.0),
        (360.0, 70.0),
        (0.0, 70.0),
        (90.0, 70.0),
    ]
    cap_rot = cut_antimeridian(shapely.Polygon(rotated_0_360))
    assert cap_rot.is_valid and cap_rot.area == pytest.approx(360.0 * 20.0)

    # Explicit already-unwrapped triangle [(0, 0), (270, 0), (135, 10), (0, 0)]
    # must NOT be classified as polar; cutting preserves its 1350 deg^2 area.
    unw_tri = shapely.Polygon([(0.0, 0.0), (270.0, 0.0), (135.0, 10.0), (0.0, 0.0)])
    for mode in ("split", "unwrap"):
        tri_cut = cut_antimeridian(unw_tri, mode=mode)
        assert tri_cut.is_valid and tri_cut.area == pytest.approx(1350.0)
        assert not tri_cut.contains(shapely.Point(0.0, 85.0))


def test_cut_antimeridian_polar_cap_with_antimeridian_crossing_hole() -> None:
    """Non-polar holes straddling ±180° subtract cleanly from simple & backtracking polar caps."""
    outer_60 = [
        (-135.0, 60.0),
        (-45.0, 60.0),
        (45.0, 60.0),
        (135.0, 60.0),
        (-135.0, 60.0),
    ]
    hole_am = [
        (170.0, 75.0),
        (-170.0, 75.0),
        (-170.0, 82.0),
        (170.0, 82.0),
        (170.0, 75.0),
    ]
    expected_simple = 360.0 * 30.0 - 20.0 * 7.0
    for mode in ("split", "unwrap"):
        res = cut_antimeridian(shapely.Polygon(outer_60, [hole_am]), mode=mode)
        assert res.is_valid and res.area == pytest.approx(expected_simple)
        assert res.contains(shapely.Point(0.0, 85.0))
        assert not res.contains(shapely.Point(175.0, 78.0))
        assert not res.contains(shapely.Point(-175.0, 78.0))

    # Multi-piece backtracking polar outer with the same seam-straddling hole.
    outer_bt = [
        (0.0, 60.0),
        (-90.0, 60.0),
        (-160.0, 80.0),
        (150.0, 75.0),
        (-160.0, 70.0),
        (120.0, 60.0),
        (0.0, 60.0),
    ]
    split_bt = cut_antimeridian(shapely.Polygon(outer_bt, [hole_am]), mode="split")
    unwrap_bt = cut_antimeridian(shapely.Polygon(outer_bt, [hole_am]), mode="unwrap")
    assert split_bt.is_valid and unwrap_bt.is_valid
    assert split_bt.area == pytest.approx(unwrap_bt.area)
    assert split_bt.contains(shapely.Point(0.0, 85.0))
    assert not split_bt.contains(shapely.Point(175.0, 78.0))
    assert not split_bt.contains(shapely.Point(-175.0, 78.0))


def test_cut_antimeridian_rejects_unbounded_multiturn_longitudes() -> None:
    """Wildly multi-turn or accidental projected coordinates fail fast instead of OOMing."""
    for geom in (
        shapely.LineString([(-1e10, 0.0), (1e10, 0.0)]),
        shapely.LineString([(-20_037_508.0, 0.0), (20_037_508.0, 0.0)]),
        shapely.box(-1e10, -20.0, 1e10, 20.0),
        shapely.box(-20_037_508.0, -10.0, 20_037_508.0, 10.0),
    ):
        with pytest.raises(GeometryError, match="full turns"):
            cut_antimeridian(geom)


def test_cut_antimeridian_multiturn_polar_ring_and_offcentre_holes() -> None:
    """Multi-turn backtracking polar rings clip sparsely in O(N); off-centre holes match."""
    # 500 forward turns then 499 reverse turns (net +360°): sparse clipping.
    ring: list[tuple[float, float]] = []
    lon = 0.0
    for step in range(1500):
        ring.append((((lon + 180.0) % 360.0) - 180.0, 70.0 + 1e-3 * step))
        lon += 120.0
    for step in range(1497):
        ring.append((((lon + 180.0) % 360.0) - 180.0, 75.0 + 1e-3 * step))
        lon -= 120.0
    ring.append(ring[0])
    for mode in ("split", "unwrap"):
        clipped = cut_antimeridian(shapely.Polygon(ring), mode=mode)
        assert clipped.is_valid and not clipped.is_empty
        assert clipped.contains(shapely.Point(10.0, 85.0))

    # Wide antimeridian outer [150..-150] with off-centre holes on both sides of ±180°.
    outer = [
        (150.0, 10.0),
        (150.0, 30.0),
        (-150.0, 30.0),
        (-150.0, 10.0),
        (150.0, 10.0),
    ]
    hole_e = [
        (-170.0, 15.0),
        (-160.0, 15.0),
        (-160.0, 25.0),
        (-170.0, 25.0),
        (-170.0, 15.0),
    ]
    hole_w = [(160.0, 15.0), (170.0, 15.0), (170.0, 25.0), (160.0, 25.0), (160.0, 15.0)]
    expected = 60.0 * 20.0 - 2.0 * (10.0 * 10.0)
    for mode in ("split", "unwrap"):
        res = cut_antimeridian(shapely.Polygon(outer, [hole_e, hole_w]), mode=mode)
        assert res.is_valid and res.area == pytest.approx(expected)


def test_cut_antimeridian_multiturn_jump_densification_invariance_and_3d_polar() -> (
    None
):
    """Multi-turn explicit jumps stay non-polar; densification preserves pole; XYZ keeps Z."""
    # 1. Explicit 720° segment is not a single-turn seam return.
    wide_720 = shapely.Polygon([(0.0, 0.0), (720.0, 0.0), (300.0, 10.0), (0.0, 0.0)])
    unw_720 = cut_antimeridian(wide_720, mode="unwrap")
    assert unw_720.is_valid and unw_720.area == pytest.approx(3600.0)

    # 2. Densifying a collinear edge must NOT flip the selected pole.
    coarse = [
        (-135.0, 80.0),
        (-45.0, -10.0),
        (45.0, -10.0),
        (135.0, 80.0),
        (-135.0, 80.0),
    ]
    dense_edge = [(-45.0 + 90.0 * k / 20.0, -10.0) for k in range(1, 20)]
    dense = [
        (-135.0, 80.0),
        (-45.0, -10.0),
        *dense_edge,
        (45.0, -10.0),
        (135.0, 80.0),
        (-135.0, 80.0),
    ]
    cap_coarse = cut_antimeridian(shapely.Polygon(coarse))
    cap_dense = cut_antimeridian(shapely.Polygon(dense))
    assert cap_coarse.is_valid and cap_dense.is_valid
    assert cap_coarse.contains(shapely.Point(0.0, 85.0))
    assert cap_dense.contains(shapely.Point(0.0, 85.0))
    assert cap_dense.area == pytest.approx(cap_coarse.area)

    # 3. Bounded multi-turn XYZ polar ring (12 turns > sparse threshold 8, <= 64)
    # stays on the height-preserving dense path; huge 500-turn XYZ raises GeometryError.
    ring_12_z: list[tuple[float, float, float]] = []
    lon = 0.0
    for step in range(36):
        ring_12_z.append(
            (((lon + 180.0) % 360.0) - 180.0, 70.0 + 0.01 * step, 100.0 + step)
        )
        lon += 120.0
    for step in range(33):
        ring_12_z.append(
            (((lon + 180.0) % 360.0) - 180.0, 75.0 + 0.01 * step, 200.0 + step)
        )
        lon -= 120.0
    ring_12_z.append(ring_12_z[0])
    for mode in ("split", "unwrap"):
        c_z = cut_antimeridian(shapely.Polygon(ring_12_z), mode=mode)
        assert c_z.is_valid and shapely.has_z(c_z)

    ring_500_z: list[tuple[float, float, float]] = []
    lon = 0.0
    for step in range(1500):
        ring_500_z.append((((lon + 180.0) % 360.0) - 180.0, 70.0 + 1e-3 * step, 50.0))
        lon += 120.0
    for step in range(1497):
        ring_500_z.append((((lon + 180.0) % 360.0) - 180.0, 75.0 + 1e-3 * step, 50.0))
        lon -= 120.0
    ring_500_z.append(ring_500_z[0])
    with pytest.raises(GeometryError, match="full turns"):
        cut_antimeridian(shapely.Polygon(ring_500_z))


def test_cut_antimeridian_planar_360_triangle_nw_crs_and_same_crs_esri_split() -> None:
    """Planar 360° triangle stays non-polar; (N, W) CRS works; same-CRS Esri splits."""
    import json

    # 1. Explicitly unwrapped planar triangle [(0,0),(180,10),(360,0),(0,0)] has area 1800,
    # and a world band with a densified top edge + single -360° bottom edge stays planar.
    tri_360 = shapely.Polygon([(0.0, 0.0), (180.0, 10.0), (360.0, 0.0), (0.0, 0.0)])
    for mode in ("split", "unwrap"):
        res = cut_antimeridian(tri_360, mode=mode)
        assert res.is_valid and res.area == pytest.approx(1800.0)
        assert not res.contains(shapely.Point(0.0, 85.0))
    densified_top_band = shapely.Polygon(
        [
            (-180.0, 80.0),
            (-90.0, 80.0),
            (0.0, 80.0),
            (90.0, 80.0),
            (180.0, 80.0),
            (180.0, 60.0),
            (-180.0, 60.0),
            (-180.0, 80.0),
        ]
    )
    for mode in ("split", "unwrap"):
        band_res = cut_antimeridian(densified_top_band, mode=mode)
        assert band_res.is_valid and band_res.area == pytest.approx(360.0 * 20.0)
        assert not band_res.contains(shapely.Point(0.0, 85.0))

    # 2. (Lat N, Lon W) geographic CRS is accepted by cut_antimeridian(..., crs=...).
    nw_json = json.dumps(
        {
            "type": "GeographicCRS",
            "name": "WGS 84 (Lat N, Lon W)",
            "datum": {
                "type": "GeodeticReferenceFrame",
                "name": "World Geodetic System 1984",
                "ellipsoid": {
                    "name": "WGS 84",
                    "semi_major_axis": 6378137,
                    "inverse_flattening": 298.257223563,
                },
            },
            "coordinate_system": {
                "subtype": "ellipsoidal",
                "axis": [
                    {
                        "name": "Geodetic latitude",
                        "abbreviation": "Lat",
                        "direction": "north",
                        "unit": "degree",
                    },
                    {
                        "name": "Geodetic longitude",
                        "abbreviation": "Lon",
                        "direction": "west",
                        "unit": "degree",
                    },
                ],
            },
        }
    )
    cut_nw = cut_antimeridian(
        shapely.LineString([(10.0, 175.0), (10.0, -175.0)]), crs=nw_json
    )
    assert cut_nw.geom_type == "MultiLineString" and len(cut_nw.geoms) == 2
    assert cut_nw.geoms[0].coords[-1] == (10, 180)
    assert cut_nw.geoms[1].coords[0] == (10, -180)
    point = shapely.from_wkt("POINT ZM (10 185 7 11)")
    folded = cut_antimeridian(point, crs=nw_json)
    assert folded.coords[0] == (10, -175, 7, 11)
    assert (
        cut_antimeridian(point, mode="unwrap", crs=nw_json).coords[0] == point.coords[0]
    )

    # 3. Same-CRS Transformation('EPSG:4326', 'EPSG:4326') splits an unwrapped
    # 170°/-170° Esri polygon into [-180, 180] under default antimeridian="split".
    outer_am = [
        [170.0, 10.0],
        [170.0, 20.0],
        [-170.0, 20.0],
        [-170.0, 10.0],
        [170.0, 10.0],
    ]
    same_tfm = Transformation("EPSG:4326", "EPSG:4326")
    split_res = same_tfm.transform_geometry({"rings": [outer_am]})
    assert split_res.geometry.geom_type == "MultiPolygon"
    assert split_res.geometry.is_valid
    assert split_res.geometry.area == pytest.approx(200.0)
    minx, _, maxx, _ = split_res.geometry.bounds
    assert minx >= -180.0 and maxx <= 180.0
