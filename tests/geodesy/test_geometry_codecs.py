"""Reading, writing and rounding geometries in every encoding."""

from __future__ import annotations

import json
import warnings
from typing import Any

import numpy as np
import pytest
import shapely
from hypothesis import given
from hypothesis import strategies as st
from pyproj import CRS
from pyproj.crs import BoundCRS, CoordinateOperation, ProjectedCRS
from pyproj.crs.coordinate_operation import MercatorAConversion
from pyproj.transformer import TransformerGroup

from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    CoordinateOutOfRangeError,
    CoordinateReferenceSystem,
    CRSNotFoundError,
    GeometryError,
    GeometryValidityWarning,
    Transformation,
    UnresolvableCRSError,
    _shapely,
    cut_antimeridian,
)
from geodetic_engine.geodesy._wkb import replace_coordinates
from geodetic_engine.geodesy.geometry import (
    FORMATS,
    EsriBatch,
    GeographicCoverage,
    read_esri_batch,
    read_geometry,
    round_geometry,
    write_geometry,
)

POSTGIS_EWKB = "0101000020E6100000C7726EBA353F24405B39F0746B7E4E40"
POSTGIS_POINT = (10.123456789, 60.987654321)

# Coordinates of each geometry type, as nested lists of (x, y) pairs.
_SQUARE = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]
_HOLE = [(2, 2), (2, 4), (4, 4), (4, 2), (2, 2)]
_SHAPES: dict[str, Any] = {
    "POINT": (1.5, 2.5),
    "LINESTRING": [(1, 2), (3, 4), (5, 6)],
    "POLYGON": [_SQUARE, _HOLE],
    "MULTIPOINT": [(1, 2), (3, 4)],
    "MULTILINESTRING": [[(1, 2), (3, 4)], [(5, 6), (7, 8), (9, 10)]],
    "MULTIPOLYGON": [[_SQUARE, _HOLE], [[(20, 20), (30, 20), (30, 30), (20, 20)]]],
}
_DIMENSIONS = ("", " Z", " M", " ZM")


def _position(pair: tuple[float, float], dimension: str) -> str:
    x, y = pair
    extra = {"": [], " Z": [x + y], " M": [x * 2], " ZM": [x + y, x * 2]}[dimension]
    return " ".join(repr(float(value)) for value in (x, y, *extra))


def _body(value: Any, dimension: str) -> str:
    if isinstance(value, tuple):
        return _position(value, dimension)
    parts = [_body(item, dimension) for item in value]
    if value and isinstance(value[0], tuple):
        return ", ".join(parts)
    return ", ".join(f"({part})" for part in parts)


def _wkt(kind: str, dimension: str) -> str:
    shape = _SHAPES[kind]
    if kind == "POINT":
        return f"POINT{dimension} ({_position(shape, dimension)})"
    if kind == "MULTIPOINT":
        points = ", ".join(f"({_position(p, dimension)})" for p in shape)
        return f"MULTIPOINT{dimension} ({points})"
    return f"{kind}{dimension} ({_body(shape, dimension)})"


def _geometries() -> list[Any]:
    cases = []
    for dimension in _DIMENSIONS:
        for kind in _SHAPES:
            cases.append(pytest.param(_wkt(kind, dimension), id=f"{kind}{dimension}"))
            cases.append(
                pytest.param(f"{kind}{dimension} EMPTY", id=f"{kind}{dimension} EMPTY")
            )
        members = ", ".join(
            _wkt(kind, dimension) for kind in ("POINT", "LINESTRING", "POLYGON")
        )
        cases.append(
            pytest.param(
                f"GEOMETRYCOLLECTION{dimension} ({members})",
                id=f"GEOMETRYCOLLECTION{dimension}",
            )
        )
        cases.append(
            pytest.param(
                f"GEOMETRYCOLLECTION{dimension} EMPTY",
                id=f"GEOMETRYCOLLECTION{dimension} EMPTY",
            )
        )
    return cases


def _same(first: Any, second: Any) -> bool:
    return bool(shapely.equals_identical(first, second))


@pytest.mark.parametrize("wkt", _geometries())
@pytest.mark.parametrize(
    "format", ["wkt", "wkb", "wkb_hex", "ewkt", "ewkb", "ewkb_hex"]
)
def test_every_type_and_dimension_round_trips(wkt: str, format: str) -> None:
    geometry = shapely.from_wkt(wkt)
    for byte_order in ("little", "big"):
        written = write_geometry(
            geometry, format, crs="EPSG:4326", byte_order=byte_order
        )  # type: ignore[arg-type]
        read, crs = read_geometry(written)
        assert _same(read, geometry), (written, read)
        expected = "EPSG:4326" if format.startswith("e") else None
        assert (crs.authority_code if crs else None) == expected


@pytest.mark.parametrize(
    "wkt", [p for p in _geometries() if " M" not in p.id and " ZM" not in p.id]
)
def test_geojson_round_trips_without_measures(wkt: str) -> None:
    geometry = shapely.from_wkt(wkt)
    written = write_geometry(geometry, "geojson")
    json.dumps(written, allow_nan=False)
    read, crs = read_geometry(written)
    assert crs is None
    assert shapely.equals_identical(read, geometry) or (
        read.is_empty and geometry.is_empty
    )


def test_geojson_has_no_place_for_measures() -> None:
    with pytest.raises(GeometryError, match="M values"):
        write_geometry(shapely.from_wkt("POINT M (1 2 3)"), "geojson")


def test_wkb_is_iso_and_ewkb_extended() -> None:
    point = shapely.from_wkt("POINT Z (1 2 3)")
    assert write_geometry(point, "wkb_hex").startswith("01E9030000")
    assert write_geometry(point, "wkb_hex", byte_order="big").startswith("00000003E9")
    assert write_geometry(point, "ewkb_hex", crs="EPSG:4326").startswith(
        "01010000A0E6100000"
    )
    assert isinstance(write_geometry(point, "wkb"), bytes)


def test_ewkb_matches_postgis() -> None:
    point = shapely.Point(*POSTGIS_POINT)
    assert write_geometry(point, "ewkb_hex", crs="EPSG:4326") == POSTGIS_EWKB
    for text in (POSTGIS_EWKB, POSTGIS_EWKB.lower(), bytes.fromhex(POSTGIS_EWKB)):
        geometry, crs = read_geometry(text)
        assert geometry.coords[0] == POSTGIS_POINT
        assert crs == CoordinateReferenceSystem.from_user_input("EPSG:4326")


def test_ewkt_states_and_reads_the_srid() -> None:
    point = shapely.Point(1, 2)
    assert write_geometry(point, "ewkt", crs="EPSG:23031") == "SRID=23031;POINT (1 2)"
    geometry, crs = read_geometry(" srid=23031; POINT (1 2)")
    assert crs.authority_code == "EPSG:23031"
    assert _same(geometry, point)
    assert read_geometry("SRID=0;POINT (1 2)")[1] is None


@pytest.mark.parametrize(
    ("authority", "srid", "code"),
    [("ESRI", 102100, "ESRI:102100"), ("IAU_2015", 49900, "IAU_2015:49900")],
)
def test_an_srid_is_a_code_of_any_authority(
    authority: str, srid: int, code: str
) -> None:
    geometry, crs = read_geometry(f"SRID={srid};POINT (1 2)", srid_authority=authority)
    assert crs.authority_code == code
    assert write_geometry(geometry, "ewkt", crs=crs) == f"SRID={srid};POINT (1 2)"


def test_a_crs_without_an_integer_code_has_no_srid() -> None:
    bound = "+proj=utm +zone=31 +ellps=intl +towgs84=-87,-98,-121 +units=m +no_defs +type=crs"
    with pytest.raises(GeometryError, match="no integer code"):
        write_geometry(shapely.Point(1, 2), "ewkb_hex", crs=bound)
    with pytest.raises(GeometryError, match="give the crs"):
        write_geometry(shapely.Point(1, 2), "ewkt")


@pytest.mark.parametrize(
    "value",
    [
        "CIRCULARSTRING (0 0, 1 1, 2 0)",
        "010800000003000000" + "0" * 96,
        "GEOMETRYCOLLECTION (CIRCULARSTRING (0 0, 1 1, 2 0))",
        "GEOMETRYCOLLECTION (CIRCULARSTRING EMPTY)",
        "GEOMETRYCOLLECTION (COMPOUNDCURVE ((0 0, 1 0), CIRCULARSTRING (1 0, 2 1, 3 0)))",
        "GEOMETRYCOLLECTION (CURVEPOLYGON (CIRCULARSTRING (0 0, 4 0, 4 4, 0 4, 0 0)))",
        "GEOMETRYCOLLECTION (MULTICURVE ((0 0, 5 5), CIRCULARSTRING (4 0, 4 4, 8 4)))",
        "GEOMETRYCOLLECTION (MULTISURFACE (CURVEPOLYGON (CIRCULARSTRING (0 0, 4 0, 4 4, 0 4, 0 0))))",
        "GEOMETRYCOLLECTION (POINT (0 0), GEOMETRYCOLLECTION (CIRCULARSTRING (0 0, 1 1, 2 0)))",
        "010700000001000000010800000003000000" + "0" * 96,
        "POINT (1",
        {"type": "Feature", "geometry": None, "properties": {}},
        {"type": []},
        {"type": 10**5000},
        {"type": "GeometryCollection"},
        {"type": "GeometryCollection", "geometries": None},
        {"type": "GeometryCollection", "geometries": "abc"},
        {"type": "GeometryCollection", "geometries": [None]},
        {"type": "GeometryCollection", "geometries": [{"type": None}]},
        {"type": "GeometryCollection", "geometries": [{"type": []}]},
        {
            "type": "GeometryCollection",
            "geometries": [{"type": "Feature", "geometry": None}],
        },
        {
            "type": "GeometryCollection",
            "geometries": [{"type": "GeometryCollection", "geometries": [None]}],
        },
        {"type": "Point", "coordinates": [10**400, 60]},
        {"type": "Point", "coordinates": [-(10**400), 60]},
        {"type": "Point", "coordinates": [3, 60, 10**400]},
        {"type": "Point", "coordinates": [10**5000, 60]},
        {"type": "LineString", "coordinates": [[10**400, 60], [3, 60]]},
        {
            "type": "GeometryCollection",
            "geometries": [{"type": "Point", "coordinates": [10**400, 60]}],
        },
        {"x": 10**400, "y": 60},
        {"x": 3, "y": -(10**400)},
        {"x": 3, "y": 60, "z": 10**400},
        {"x": 3, "y": 60, "m": 10**400},
        {"x": 10**5000, "y": 60},
        {"points": [[10**400, 60]]},
        {"paths": [[[10**400, 60], [3, 60]]]},
        {"rings": [[[10**400, 0], [1, 0], [1, 1], [10**400, 0]]]},
        {"xmin": 10**400, "ymin": 0, "xmax": 1, "ymax": 1},
        '{"type": "Point", "coordinates": [' + "9" * 5000 + ", 60]}",
        '{"x": ' + "9" * 5000 + ', "y": 60}',
        "SRID=" + "9" * 5000 + ";POINT (1 2)",
        {"paths": [], "curvePaths": []},
    ],
)
def test_what_cannot_be_read_is_a_geometry_error(value: object) -> None:
    with pytest.raises(GeometryError):
        read_geometry(value)


def test_curved_collection_shapely_object_is_rejected() -> None:
    curved = shapely.from_wkt("GEOMETRYCOLLECTION (CIRCULARSTRING (0 0, 1 1, 2 0))")
    with pytest.raises(GeometryError, match="curved"):
        read_geometry(curved)
    with pytest.raises(GeometryError, match="curved"):
        write_geometry(curved, "wkt")
    with pytest.raises(GeometryError, match="curved"):
        round_geometry(curved, 2)
    with pytest.raises(GeometryError, match="curved"):
        cut_antimeridian(curved)


def test_deeply_nested_geojson_collection_is_a_geometry_error() -> None:
    nested: dict[str, Any] = {"type": "Point", "coordinates": [1, 2]}
    for _ in range(1500):
        nested = {"type": "GeometryCollection", "geometries": [nested]}
    with pytest.raises(GeometryError, match="nests too deeply"):
        read_geometry(nested)


def test_deeply_nested_json_text_is_a_geometry_error() -> None:
    deep = "[" * 1_000_000 + "]" * 1_000_000
    with pytest.raises(GeometryError):
        read_geometry('{"type": "Point", "coordinates": ' + deep + "}")
    with pytest.raises(GeometryError, match="geometry 0"):
        read_esri_batch(['{"paths": ' + deep + "}"])


def test_a_wkid_too_large_for_any_crs_is_not_found() -> None:
    point = {"x": 3, "y": 60, "spatialReference": {"wkid": 10**5000}}
    with pytest.raises(CRSNotFoundError, match="too large"):
        read_geometry(point)
    with pytest.raises(CRSNotFoundError, match="too large"):
        read_esri_batch([point])


@pytest.mark.parametrize(
    "items",
    [
        [{"x": 3, "y": 60}, {"x": 10**400, "y": 60}],
        [{"x": 3, "y": 60, "z": 10**400}],
        [{"points": [[10**400, 60]]}],
        [{"paths": [[[10**400, 60], [3, 60]]]}],
        [{"rings": [[[10**400, 0], [1, 0], [1, 1], [10**400, 0]]]}],
        ['{"x": ' + "9" * 5000 + ', "y": 60}'],
    ],
)
def test_esri_batch_rejects_overflow_integers_as_geometry_error(
    items: list[Any],
) -> None:
    with pytest.raises(GeometryError):
        read_esri_batch(items)


def test_a_feature_is_sent_to_convert_geojson() -> None:
    with pytest.raises(GeometryError, match="convert_geojson"):
        read_geometry({"type": "Feature", "geometry": None, "properties": {}})


def test_the_format_can_be_named() -> None:
    assert read_geometry("POINT (1 2)", format="wkt")[0].wkt == "POINT (1 2)"
    with pytest.raises(GeometryError, match="format='ewkt'"):
        read_geometry("SRID=4326;POINT (1 2)", format="wkt")
    with pytest.raises(TypeError):
        read_geometry("0101", format="wkb")
    with pytest.raises(ValueError, match="format must be one of"):
        read_geometry("POINT (1 2)", format="kml")  # type: ignore[arg-type]
    assert set(FORMATS) >= {"wkt", "ewkb_hex", "esrijson"}


def test_geo_interface_objects_are_read() -> None:
    class Located:
        @property
        def __geo_interface__(self) -> dict[str, Any]:
            return {"type": "Point", "coordinates": [1.0, 2.0]}

    assert read_geometry(Located())[0].wkt == "POINT (1 2)"
    with pytest.raises(TypeError, match="__geo_interface__"):
        read_geometry(42)


@pytest.mark.parametrize(
    "reference", [{"wkid": 102113}, {"wkid": 102113, "latestWkid": 3857}]
)
def test_legacy_web_mercator_is_an_esri_json_alias(reference: dict[str, int]) -> None:
    raw = {
        "x": 1113194.9079327357,
        "y": 8399737.889818357,
        "spatialReference": reference,
    }
    point, crs = read_geometry(raw)
    assert crs.authority_code == "EPSG:3857"
    transform = Transformation(crs, 4326)
    assert transform.transform_geometry(raw).geometry.coords[0] == pytest.approx(
        (10, 60)
    )
    batch = read_esri_batch([raw, dict(raw, spatialReference={"wkid": 3857})])
    moved = batch.transform(transform)
    np.testing.assert_allclose(moved.coordinates, [[10, 60], [10, 60]])
    assert moved.provenance is not None
    for source in (crs, batch.crs, moved.provenance.source_crs):
        assert write_geometry(point, "esrijson", crs=source)["spatialReference"] == {
            "wkid": 102113,
            "latestWkid": 3857,
        }
    assert write_geometry(point, "esrijson", crs=3857)["spatialReference"] == {
        "wkid": 3857
    }


def test_legacy_alias_keeps_vertical_crs_and_respects_wkt() -> None:
    raw = {
        "x": 0,
        "y": 0,
        "z": 12,
        "spatialReference": {"wkid": 102113, "vcsWkid": 3855},
    }
    point, crs = read_geometry(raw)
    assert write_geometry(point, "esrijson", crs=crs)["spatialReference"] == {
        "wkid": 102113,
        "latestWkid": 3857,
        "vcsWkid": 3855,
    }
    explicit = CoordinateReferenceSystem.from_user_input(23031)
    _, stated = read_geometry(
        {
            "x": 0,
            "y": 0,
            "spatialReference": {"wkid": 102113, "wkt2": explicit.crs.to_wkt()},
        }
    )
    assert stated == explicit
    with pytest.raises(AmbiguousOperationError):
        Transformation("ESRI:102113", 4326)


@pytest.mark.parametrize(
    "reference",
    [
        {"wkt": "+proj=longlat +ellps=WGS84 +no_defs"},
        {"wkt": "+proj=longlat +nadgrids=/etc/passwd"},
        {"wkt2": "+proj=longlat +ellps=WGS84 +no_defs"},
        {"wkt2": "", "wkt": "+proj=longlat +ellps=WGS84 +no_defs"},
        {"wkt": "EPSG:4326"},
        {"wkt2": "EPSG:4326"},
        {"wkt": "/etc/passwd"},
        {"wkt": '{"authCode":{"auth":"EPSG","code":"4326"},"wkt":"GEOGCS[...]"}'},
        {"wkt": ""},
        {"wkt": "   "},
        {"wkt2": ""},
        {"wkt2": "", "wkt": ""},
    ],
)
def test_esri_spatial_reference_wkt_rejects_non_wkt(
    reference: dict[str, Any],
) -> None:
    with pytest.raises(UnresolvableCRSError):
        read_geometry({"x": 1, "y": 2, "spatialReference": reference})


def test_esri_spatial_reference_wkt_type_and_empty_fallback() -> None:
    for bad in ({"wkt2": 123, "wkt": "+proj=longlat"}, {"wkt": 123, "wkid": 4326}):
        with pytest.raises(GeometryError, match="is text"):
            read_geometry({"x": 1, "y": 2, "spatialReference": bad})
    for fallback in ({"wkt": "", "wkid": 4326}, {"wkt2": "", "wkid": 4326}):
        _, crs = read_geometry({"x": 1, "y": 2, "spatialReference": fallback})
        assert crs is not None and crs.authority_code == "EPSG:4326"


def test_read_preserves_caller_bound_crs_when_geometry_states_base_crs() -> None:
    bound = BoundCRS(
        CRS.from_epsg(23031),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", 1612),
    )
    geom, crs = read_geometry("SRID=23031;POINT (500000 6650000)", crs=bound)
    assert geom is not None and crs is not None and crs.crs.is_bound
    batch = read_esri_batch(
        [{"x": 500000, "y": 6650000, "spatialReference": {"wkid": 23031}}],
        crs=bound,
    )
    assert batch.crs is not None and batch.crs.crs.is_bound

    # Mixing items stating the bound CRS and its unbound base CRS succeeds when
    # the caller supplies the bound CRS, and still fails when crs is omitted.
    mixed_items = [
        {
            "x": 500000,
            "y": 6650000,
            "spatialReference": {"wkt2": bound.to_wkt("WKT2_2019")},
        },
        {"x": 500001, "y": 6650001, "spatialReference": {"wkid": 23031}},
    ]
    mixed_batch = read_esri_batch(mixed_items, crs=bound)
    assert mixed_batch.crs is not None and mixed_batch.crs.crs.is_bound
    with pytest.raises(GeometryError, match="EPSG:23031"):
        read_esri_batch(mixed_items)


def test_esri_batch_resolves_database_identity_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import geodetic_engine.geodesy._esri as esri_module

    calls = 0
    real_identity = esri_module.database_identity

    def counting_identity() -> Any:
        nonlocal calls
        calls += 1
        return real_identity()

    monkeypatch.setattr(esri_module, "database_identity", counting_identity)
    items = [
        {"x": 2.0 + i * 0.01, "y": 60.0, "spatialReference": {"wkid": 4230}}
        for i in range(50)
    ]
    batch = read_esri_batch(items)
    assert batch.feature_count == 50
    assert calls == 1

    calls = 0
    tfm = Transformation("EPSG:4230", "EPSG:32631", operation="EPSG:1612")
    moved = tfm.transform_geometries(items)
    assert len(moved) == 50
    assert calls == 1


def test_esri_json_geometries_are_read() -> None:
    point, crs = read_geometry(
        {
            "x": 1,
            "y": 2,
            "z": 3,
            "m": 4,
            "spatialReference": {"wkid": 102100, "latestWkid": 3857},
        }
    )
    assert point.wkt == "POINT ZM (1 2 3 4)"
    assert crs.authority_code == "EPSG:3857"
    assert read_geometry({"x": None, "spatialReference": {"wkid": 4326}})[0].is_empty
    assert (
        read_geometry({"points": [[1, 2], [3, 4]]})[0].wkt
        == "MULTIPOINT ((1 2), (3 4))"
    )
    line, _ = read_geometry({"paths": [[[0, 0, 5], [1, 1, 6]]], "hasM": True})
    assert line.wkt == "LINESTRING M (0 0 5, 1 1 6)"
    assert (
        read_geometry({"paths": [[[0, 0], [1, 1]], [[2, 2], [3, 3]]]})[0].geom_type
        == "MultiLineString"
    )
    assert read_geometry({"xmin": 0, "ymin": 1, "xmax": 2, "ymax": 3})[0].bounds == (
        0,
        1,
        2,
        3,
    )


def test_esri_rings_are_exteriors_clockwise_and_holes_inside_them() -> None:
    clockwise = [[0, 0], [0, 10], [10, 10], [10, 0], [0, 0]]
    hole = [[2, 2], [4, 2], [4, 4], [2, 4], [2, 2]]
    other = [[20, 20], [20, 30], [30, 30], [20, 20]]
    geometry, _ = read_geometry({"rings": [clockwise, hole, other]})
    assert geometry.geom_type == "MultiPolygon"
    first, second = geometry.geoms
    assert len(first.interiors) == 1 and len(second.interiors) == 0
    with pytest.raises(GeometryError, match="inside no clockwise ring"):
        read_geometry({"rings": [clockwise, [[50, 50], [52, 50], [52, 52], [50, 50]]]})


def test_esri_json_is_written_with_its_spatial_reference() -> None:
    polygon = shapely.from_wkt(
        "POLYGON ((0 0, 10 0, 10 10, 0 10, 0 0), (2 2, 2 4, 4 4, 2 2))"
    )
    written = write_geometry(polygon, "esrijson", crs="EPSG:23031")
    assert written["spatialReference"] == {"wkid": 23031}
    exterior, interior = written["rings"]
    assert not shapely.LinearRing(exterior).is_ccw
    assert shapely.LinearRing(interior).is_ccw
    read, crs = read_geometry(written)
    assert read.equals(polygon) and crs.authority_code == "EPSG:23031"
    point = write_geometry(shapely.from_wkt("POINT ZM (1 2 3 4)"), "esrijson")
    assert point == {"x": 1.0, "y": 2.0, "z": 3.0, "m": 4.0}
    compound = write_geometry(shapely.Point(1, 2), "esrijson", crs="EPSG:4326+3855")
    assert compound["spatialReference"] in (
        {"wkid": 9518},
        {"wkid": 4326, "vcsWkid": 3855},
    )
    with pytest.raises(GeometryError, match="GeometryCollection"):
        write_geometry(shapely.from_wkt("GEOMETRYCOLLECTION (POINT (1 2))"), "esrijson")


def test_a_vertical_wkid_makes_the_crs_compound() -> None:
    _, crs = read_geometry(
        {"x": 1, "y": 2, "z": 3, "spatialReference": {"wkid": 4326, "vcsWkid": 3855}}
    )
    assert crs.crs.is_compound


def test_axis_order_crs_reads_and_writes_the_declared_order() -> None:
    geometry, crs = read_geometry("POINT (60 10)", axis_order="crs", crs="EPSG:4326")
    assert geometry.wkt == "POINT (10 60)"
    assert write_geometry(geometry, "wkt", axis_order="crs", crs=crs) == "POINT (60 10)"
    projected, _ = read_geometry(
        "POINT (500000 6600000)", axis_order="crs", crs="EPSG:23031"
    )
    assert projected.wkt == "POINT (500000 6600000)"
    with pytest.raises(ValueError, match="needs the CRS"):
        read_geometry("POINT (60 10)", axis_order="crs")
    with pytest.raises(GeometryError, match="not crs"):
        read_geometry("SRID=4326;POINT (60 10)", crs="EPSG:23031")


@pytest.mark.parametrize(
    ("wkt", "decimals", "expected"),
    [
        ("POINT (2.675 -0.125)", 2, "POINT (2.68 -0.13)"),
        ("POINT (123456.785 0.0001)", 2, "POINT (123456.79 0)"),
        ("POINT (2.5 1.5)", 0, "POINT (3 2)"),
        (
            "POINT Z (10.123456789 60.987654321 2.345)",
            (8, 8, 2),
            "POINT Z (10.12345679 60.98765432 2.35)",
        ),
        ("POINT M (1.25 2.25 3.25)", (1, 1, None, 0), "POINT M (1.3 2.3 3)"),
        ("POINT (597868.38123456 1e-7)", None, "POINT (597868.38123456 1e-7)"),
    ],
)
def test_rounding_gives_exactly_the_decimals_asked_for(
    wkt: str, decimals: Any, expected: str
) -> None:
    assert write_geometry(shapely.from_wkt(wkt), "wkt", decimals=decimals) == expected


def test_every_encoding_holds_the_same_rounded_values() -> None:
    geometry = shapely.from_wkt("LINESTRING (2.675 -0.125, 123456.785 1.005)")
    rounded = round_geometry(geometry, 2)
    for format in ("wkt", "wkb", "wkb_hex", "geojson"):
        read, _ = read_geometry(write_geometry(geometry, format, decimals=2))  # type: ignore[arg-type]
        assert _same(read, rounded)
    assert _same(round_geometry(rounded, 2), rounded)


def test_minus_zero_is_written_as_zero() -> None:
    small = write_geometry(shapely.Point(-0.001, 1), "wkb_hex", decimals=2)
    assert small == write_geometry(shapely.Point(0, 1), "wkb_hex")


def test_collection_members_are_rounded_in_their_own_dimensions() -> None:
    mixed = shapely.from_wkt(
        "GEOMETRYCOLLECTION (POINT (1.234 2.345), POINT M (1.234 2.345 3.456))"
    )
    assert write_geometry(mixed, "wkt", decimals=1) == (
        "GEOMETRYCOLLECTION M (POINT (1.2 2.3), POINT M (1.2 2.3 3.5))"
    )
    rounded = round_geometry(np.array([None, mixed], dtype=object), 1)
    assert rounded[0] is None
    assert write_geometry(rounded[1], "wkt") == write_geometry(mixed, "wkt", decimals=1)


def test_wkb_rewriting_writes_each_member_its_own_values() -> None:
    mixed = shapely.from_wkt("GEOMETRYCOLLECTION (POINT (1 2), POINT M (3 4 5))")
    wkb = shapely.to_wkb(mixed, flavor="iso", output_dimension=4)
    rows = np.array([[10.0, 20.0, np.nan], [30.0, 40.0, 5.0]])
    rewritten = replace_coordinates(wkb, rows, has_z=False, has_m=True)
    assert shapely.from_wkb(rewritten).wkt == (
        "GEOMETRYCOLLECTION M (POINT (10 20), POINT M (30 40 5))"
    )
    with pytest.raises(ValueError, match="z or m value that the rows do not"):
        replace_coordinates(wkb, rows[:, :2], has_z=False, has_m=False)


@pytest.mark.parametrize(
    "wkt",
    [
        "GEOMETRYCOLLECTION (POINT EMPTY, LINESTRING EMPTY)",
        "GEOMETRYCOLLECTION (GEOMETRYCOLLECTION EMPTY)",
        "MULTIPOINT (EMPTY, (1 2))",
        "MULTIPOLYGON (EMPTY)",
    ],
)
def test_collections_of_empty_members_keep_them(wkt: str) -> None:
    assert write_geometry(shapely.from_wkt(wkt), "wkt") == wkt


@pytest.mark.parametrize(
    ("wkt", "expected"),
    [
        ("MULTIPOINT (EMPTY)", {"type": "MultiPoint", "coordinates": []}),
        ("MULTIPOINT (EMPTY, EMPTY)", {"type": "MultiPoint", "coordinates": []}),
        (
            "MULTIPOINT (EMPTY, (3 60))",
            {"type": "MultiPoint", "coordinates": [[3.0, 60.0]]},
        ),
        (
            "MULTIPOINT ((3 60), EMPTY)",
            {"type": "MultiPoint", "coordinates": [[3.0, 60.0]]},
        ),
        (
            "MULTIPOINT Z (EMPTY, (3 60 10))",
            {"type": "MultiPoint", "coordinates": [[3.0, 60.0, 10.0]]},
        ),
        (
            "GEOMETRYCOLLECTION (MULTIPOINT (EMPTY), MULTIPOINT (EMPTY, (3 60)))",
            {
                "type": "GeometryCollection",
                "geometries": [
                    {"type": "MultiPoint", "coordinates": []},
                    {"type": "MultiPoint", "coordinates": [[3.0, 60.0]]},
                ],
            },
        ),
    ],
)
def test_multipoint_with_empty_members_writes_geojson(
    wkt: str, expected: dict[str, Any]
) -> None:
    written = write_geometry(shapely.from_wkt(wkt), "geojson")
    assert written == expected
    json.dumps(written, allow_nan=False)
    read, _ = read_geometry(written)
    assert read is not None


def test_multipoint_with_empty_member_and_m_still_rejects_geojson() -> None:
    with pytest.raises(GeometryError, match="M values"):
        write_geometry(shapely.from_wkt("MULTIPOINT M (EMPTY, (3 60 1))"), "geojson")


def test_rounding_reports_a_geometry_it_made_invalid() -> None:
    sliver = shapely.from_wkt("POLYGON ((0 0, 10 0, 10 1, 5 0.004, 0 1, 0 0))")
    assert sliver.is_valid
    with pytest.warns(GeometryValidityWarning, match="invalid"):
        round_geometry(sliver, 2)
    with pytest.raises(GeometryError, match="grid_size"):
        round_geometry(sliver, 2, validate="raise")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        round_geometry(sliver, 2, validate="off")
        snapped = round_geometry(sliver, grid_size=0.01)
    assert snapped.is_valid and not snapped.is_empty


def test_rounding_options_are_checked() -> None:
    point = shapely.Point(1, 2)
    with pytest.raises(ValueError, match="not both"):
        round_geometry(point, 2, grid_size=0.1)
    with pytest.raises(ValueError, match="grid_size"):
        round_geometry(point, grid_size=True)
    with pytest.raises(GeometryError, match="M values"):
        round_geometry(shapely.from_wkt("POINT M (1 2 3)"), grid_size=0.1)
    with pytest.raises(ValueError, match="m value"):
        round_geometry(shapely.from_wkt("POINT M (1 2 3)"), (2, 2, 2))
    assert round_geometry(None, 2) is None
    assert round_geometry(None, (2, 2, None, 1)) is None
    assert write_geometry(shapely.Point(), "wkt", decimals=(2, 2)) == "POINT EMPTY"
    rounded = round_geometry([point, None], 0)
    assert isinstance(rounded, np.ndarray) and rounded[1] is None


@pytest.mark.parametrize(
    "bad_decimals",
    [
        -1,
        401,
        True,
        "2",
        1.5,
        [],
        [2],
        [2, 2, 2, 2, 2],
        [2, 2, 2, 2, -1],
        [2, -1],
        [2, True],
    ],
)
@pytest.mark.parametrize("target", [None, [None], shapely.Point()])
def test_decimals_are_validated_eagerly(bad_decimals: Any, target: Any) -> None:
    with pytest.raises(ValueError):
        round_geometry(target, bad_decimals)
    if not isinstance(target, list):
        with pytest.raises(ValueError):
            write_geometry(target, "wkt", decimals=bad_decimals)


_FINITE = st.floats(allow_nan=False, allow_infinity=False, width=64)


@given(st.lists(st.tuples(_FINITE, _FINITE, _FINITE), min_size=2, max_size=20))
def test_wkt_wkb_and_hex_are_lossless(
    positions: list[tuple[float, float, float]],
) -> None:
    line = shapely.LineString(positions)
    for format in ("wkt", "wkb", "wkb_hex", "ewkb_hex"):
        read, _ = read_geometry(write_geometry(line, format, crs="EPSG:4979"))  # type: ignore[arg-type]
        assert _same(read, line)


# -- Fast Esri JSON parsing, STRtree hole pairing, and EsriBatch --------------

_ESRI_SQUARE = [[0, 0], [0, 10], [10, 10], [10, 0], [0, 0]]  # CW: outer
_ESRI_HOLE = [[2, 2], [4, 2], [4, 4], [2, 4], [2, 2]]  # CCW: hole
_ESRI_ISLAND = [[3, 3], [3, 3.5], [3.5, 3.5], [3.5, 3], [3, 3]]  # CW: island


def test_raw_rings_can_be_normalized_after_reading() -> None:
    rings = [_ESRI_HOLE[:-1], _ESRI_SQUARE[:-1]]
    raw, crs = read_geometry({"rings": rings}, crs=4326, preserve=True)
    assert raw.crs is crs and raw.vertex_count == 8
    np.testing.assert_array_equal(raw.coordinates, np.vstack(rings))
    with pytest.raises(GeometryError, match="normalization"):
        raw.to_shapely()
    normalized = raw.normalize()
    assert normalized.offsets[1].tolist() == [0, 2]
    assert normalized.to_shapely()[0].area == 96
    assert raw.vertex_count == 8
    polar = [
        [[x, y] for x in order]
        for y, order in ((70, [0, -90, -180, 90, 0]), (80, [0, 90, -180, -90, 0]))
    ]
    batch = read_esri_batch(
        [None, {"rings": polar}, {"rings": []}], crs=4326, preserve=True
    )
    assert batch.feature_offsets.tolist() == [0, 0, 2, 2]
    np.testing.assert_array_equal(batch.coordinates, np.vstack(polar))
    assert batch.normalize().bounds == (-180, 70, 180, 80)
    moved = batch.transform(Transformation(4326, 3413))
    assert moved.vertex_count == 10 and moved.preserve
    assert moved.offsets[0].tolist() == [0, 5, 10]


def test_normalization_cannot_mix_transformed_features_in_provenance() -> None:
    raw = read_esri_batch(
        [{"rings": [[[0, 0], [0, 10], [10, 0]]]}, {"rings": [[[80, 50]]]}],
        crs=4326,
        preserve=True,
    )
    moved = raw.transform(Transformation(4326, 3857))
    # Closing the triangle and dropping the singleton cancel in the total count.
    with pytest.raises(GeometryError, match="normalize before"):
        moved.normalize(rings="lenient")
    with pytest.raises(GeometryError, match="normalize before"):
        moved.slice(0, 1).normalize()
    paths = read_esri_batch(
        [{"paths": [[[80, 50]]]}, {"paths": [[[1, 2], [3, 4]]]}],
        crs=4326,
        preserve=True,
    ).transform(Transformation(4326, 3857))
    filtered = paths.normalize(rings="lenient").slice(1)
    np.testing.assert_array_equal(filtered.provenance.to_numpy(), filtered.coordinates)


@pytest.mark.parametrize(
    "item",
    [
        {"x": None, "y": None},
        {"points": [], "hasZ": True},
        {"paths": [[]], "hasM": True},
        {"rings": [], "hasZ": True, "hasM": True},
    ],
)
def test_single_esri_options_preserve_typed_empty_geometries(
    item: dict[str, Any],
) -> None:
    expected, _ = read_geometry(item)
    actual, _ = read_geometry(
        json.dumps(item), crs=4326, edges="planar", containment="valid"
    )
    assert actual is not None and actual.is_empty
    assert actual.wkb == expected.wkb
    assert read_geometry(None, edges="planar")[0] is None


def test_single_empty_keeps_the_selected_edge_policy() -> None:
    band = {"rings": [[[0, 0], [0, 1], [360, 1], [360, 0], [0, 0]]]}
    shape, _ = read_geometry(band, crs=4326, edges="shortest", esri_rings="lenient")
    assert shape is not None and shape.is_empty and shape.geom_type == "Polygon"


def test_representative_ownership_requires_a_larger_shell_area() -> None:
    # A thin concave CW shell (area 36.3) must not claim a larger CCW ring
    # (area 57.0) even when the hole's representative point lies in the shell.
    shell = [
        [0, 0],
        [0, 10],
        [0.1, 10],
        [0.1, 3.5],
        [9.9, 3.5],
        [9.9, 10],
        [10, 10],
        [10, 0],
    ]
    hole = [[0.25, 0.25], [9.75, 0.25], [9.75, 6.25], [0.25, 6.25]]
    data = {"rings": [shell, hole]}
    with pytest.raises(GeometryError, match="inside no clockwise"):
        read_esri_batch([data])
    with pytest.raises(GeometryError, match="inside no clockwise"):
        read_esri_batch([data], containment="representative")

    # Reproducer from #85 Gap 5: valid concave CW shell (area 45.5) vs larger
    # CCW ring (area 64.0) with representative point (5, 5) inside the shell.
    cw_thin = [
        [0, 0],
        [0, 10],
        [10, 10],
        [10, 0],
        [9, 0],
        [9, 4],
        [4, 4],
        [4, 6],
        [9, 6],
        [9, 9],
        [1, 9],
        [1, 1],
        [8.5, 1],
        [8.5, 0],
        [0, 0],
    ]
    ccw_big = [[1, 1], [9, 1], [9, 9], [1, 9], [1, 1]]
    raw = read_esri_batch(
        [{"rings": [cw_thin, ccw_big]}], kind="polygon", preserve=True
    )
    for grouped in (
        raw.normalize(rings="lenient", containment="representative", edges="planar"),
        raw.group_rings(rings="lenient", containment="representative", edges="planar"),
    ):
        assert grouped.offsets[1].tolist() == [0, 1, 2]


def test_promoted_ccw_rings_preserve_input_part_order() -> None:
    raw = {
        "rings": [
            [[20, 0], [30, 0], [30, 10], [20, 10], [20, 0]],  # unenclosed CCW
            [[0, 0], [0, 10], [10, 10], [10, 0], [0, 0]],  # CW shell
            [[40, 0], [50, 0], [50, 10], [40, 10], [40, 0]],  # unenclosed CCW
        ]
    }
    batch = read_esri_batch([raw], kind="polygon", preserve=True)
    for res in (
        batch.normalize(rings="lenient", containment="representative", edges="planar"),
        batch.group_rings(
            rings="lenient", containment="representative", edges="planar"
        ),
    ):
        r_off, p_off, _ = res.offsets
        first_xs = [
            float(res.coordinates[r_off[p_off[i]], 0]) for i in range(len(p_off) - 1)
        ]
        assert first_xs == [20.0, 0.0, 40.0]


def test_group_rings_preserves_open_and_zero_area_rings() -> None:
    # Gap 1: open ring vertex count is preserved without appending closing vertex.
    open_ring = {"rings": [[[0, 0], [0, 10], [10, 10], [10, 0]]]}
    b1 = read_esri_batch([open_ring], kind="polygon", preserve=True)
    g1 = b1.group_rings(rings="lenient", containment="representative", edges="planar")
    assert g1.preserve is True
    assert g1.vertex_count == 4
    assert g1.offsets[0].tolist() == [0, 4]
    assert g1.offsets[1].tolist() == [0, 1]
    with pytest.raises(GeometryError, match="require normalization"):
        g1.to_shapely()
    # Idempotent on an already-grouped preserve=True batch.
    assert g1.group_rings(rings="lenient", edges="planar").vertex_count == 4

    # Gap 2: >= 3-vertex zero-area rings (open collinear, bowtie, closed 3-pt)
    # are retained as standalone parts under rings="lenient", while < 3-vertex
    # rings are dropped; strict rejects them.
    zero_area = {
        "rings": [
            [[0, 0], [5, 0], [10, 0]],
            [[0, 0], [2, 2], [2, 0], [0, 2], [0, 0]],
            [[0, 0], [5, 0], [0, 0]],
            [[0, 0], [1, 0]],
        ]
    }
    b2 = read_esri_batch([zero_area], kind="polygon", preserve=True)
    g2 = b2.group_rings(rings="lenient", containment="representative", edges="planar")
    assert g2.offsets[1].tolist() == [0, 1, 2, 3]
    assert g2.offsets[0].tolist() == [0, 3, 8, 11]
    assert g2.vertex_count == 11
    with pytest.raises(GeometryError):
        b2.group_rings(rings="strict", edges="planar")
    # "valid" skips the zero-area rings lenient grouping keeps, whether they
    # share a feature with other rings or stand alone.
    lone = {"rings": [[[0, 0], [5, 0], [10, 0]]]}
    valid = read_esri_batch(
        [zero_area, lone, {"rings": [_ESRI_SQUARE]}], kind="polygon", preserve=True
    ).group_rings(rings="lenient", containment="valid", edges="planar")
    assert valid.offsets[1].tolist() == [0, 1, 2, 3, 4, 5]
    assert valid.offsets[2].tolist() == [0, 3, 4, 5]

    # Open shell + open hole in reversed order are paired without closing either.
    open_hole = [[2, 2], [8, 2], [8, 8], [2, 8]]
    open_shell = [[0, 0], [0, 10], [10, 10], [10, 0]]
    b3 = read_esri_batch(
        [{"rings": [open_hole, open_shell]}], kind="polygon", crs=4326, preserve=True
    )
    g3 = b3.group_rings(rings="strict", containment="covers", edges="planar")
    assert g3.offsets[1].tolist() == [0, 2]
    assert g3.offsets[0].tolist() == [0, 4, 8]
    assert g3.coordinates[0].tolist() == [0.0, 0.0]
    assert g3.coordinates[4].tolist() == [2.0, 2.0]

    # Post-transform group_rings keeps provenance columns aligned after reorder.
    moved = b3.transform(Transformation(4326, 3857))
    grouped_moved = moved.group_rings(rings="strict", containment="covers")
    assert grouped_moved.provenance is not None
    np.testing.assert_array_equal(
        grouped_moved.coordinates, grouped_moved.provenance.to_numpy()
    )

    # Validation and precondition errors.
    with pytest.raises(GeometryError, match="preserve=True"):
        b1.normalize().group_rings()
    with pytest.raises(GeometryError, match="polygon batch"):
        read_esri_batch(
            [{"paths": [[[0, 0], [1, 1]]]}], kind="polyline", preserve=True
        ).group_rings()
    overlap = read_esri_batch(
        [{"rings": [_ESRI_SQUARE, [[x + 1, y] for x, y in _ESRI_SQUARE]]}],
        kind="polygon",
        preserve=True,
    )
    with pytest.raises(GeometryError, match="invalid polygon"):
        overlap.group_rings(containment="valid", edges="planar")
    with pytest.raises(GeometryError, match="invalid polygon"):
        overlap.group_rings(rings="lenient", containment="valid", edges="planar")

    # Empty polygon batch passes through cleanly.
    empty_b = read_esri_batch([None], kind="polygon", preserve=True)
    empty_g = empty_b.group_rings(rings="lenient", edges="planar")
    assert empty_g.preserve is True and empty_g.vertex_count == 0


@pytest.mark.parametrize("open_rings", [False, True])
@pytest.mark.parametrize("reversed_order", [False, True])
@pytest.mark.parametrize("edges", ["auto", "shortest"])
def test_group_rings_groups_polar_annuli_without_seam_cutting(
    open_rings: bool, reversed_order: bool, edges: Any
) -> None:
    cap = [[lon, 70.0] for lon in (150, 90, 30, -30, -90, -150)]
    hole = [[lon, 80.0] for lon in (-150, -90, -30, 30, 90, 150)]
    if not open_rings:
        cap.append(cap[0])
        hole.append(hole[0])
    rings = [hole, cap] if reversed_order else [cap, hole]
    batch = read_esri_batch([{"rings": rings}], kind="polygon", crs=4326, preserve=True)
    grouped = batch.group_rings(
        rings="lenient", containment="representative", edges=edges
    )
    expected_n = len(cap)
    assert grouped.preserve is True
    assert grouped.offsets[2].tolist() == [0, 1]
    assert grouped.offsets[1].tolist() == [0, 2]
    assert grouped.offsets[0].tolist() == [0, expected_n, 2 * expected_n]
    assert grouped.vertex_count == 2 * expected_n
    # Outer ring (lat 70) precedes hole ring (lat 80) with original coordinates intact.
    assert np.all(grouped.coordinates[:expected_n, 1] == 70.0)
    assert np.all(grouped.coordinates[expected_n:, 1] == 80.0)

    # Under edges="planar", both constant-latitude rings are zero-area and retained.
    planar = batch.group_rings(
        rings="lenient", containment="representative", edges="planar"
    )
    assert planar.offsets[1].tolist() == [0, 1, 2]
    assert planar.vertex_count == 2 * expected_n


def test_group_rings_geographic_valid_south_pole_and_normalize_chain() -> None:
    # Dateline polygon + hole under containment="valid" validates materialized
    # working footprints while preserving original open raw ring coordinates.
    dl_outer = [[170, 0], [170, 10], [-170, 10], [-170, 0]]
    dl_hole = [[175, 2], [-175, 2], [-175, 8], [175, 8]]
    dl_batch = read_esri_batch(
        [{"rings": [dl_hole, dl_outer]}], kind="polygon", crs=4326, preserve=True
    )
    for edge_policy in ("auto", "shortest"):
        grouped = dl_batch.group_rings(containment="valid", edges=edge_policy)
        assert grouped.preserve is True
        assert grouped.offsets[1].tolist() == [0, 2]
        assert grouped.offsets[0].tolist() == [0, 4, 8]
        assert grouped.coordinates[0].tolist() == [170.0, 0.0]

    # South Pole polar annulus + polar island without seam cutting.
    sp_cap = [[lon, -70.0] for lon in (-150, -90, -30, 30, 90, 150, -150)]
    sp_hole = [[lon, -80.0] for lon in (150, 90, 30, -30, -90, -150, 150)]
    sp_island = [[lon, -85.0] for lon in (-150, -90, -30, 30, 90, 150, -150)]
    sp_batch = read_esri_batch(
        [{"rings": [sp_cap, sp_hole, sp_island]}],
        kind="polygon",
        crs=4326,
        preserve=True,
    )
    sp_grouped = sp_batch.group_rings(
        rings="lenient", containment="valid", edges="auto"
    )
    assert sp_grouped.offsets[1].tolist() == [0, 2, 3]
    assert sp_grouped.vertex_count == 21

    # Chaining preserve=True + edges="shortest" -> group_rings() -> normalize()
    # preserves ring metadata alignment after reordering.
    open_hole = [[2, 2], [8, 2], [8, 8], [2, 8]]
    open_shell = [[0, 0], [0, 10], [10, 10], [10, 0]]
    chained = (
        read_esri_batch(
            [{"rings": [open_hole, open_shell]}],
            kind="polygon",
            crs=4326,
            preserve=True,
            edges="shortest",
        )
        .group_rings()
        .normalize()
    )
    assert chained.preserve is False
    assert chained.offsets[1].tolist() == [0, 2]
    assert chained.vertex_count == 10


def test_representative_bounds_follow_each_query_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from geodetic_engine.geodesy import _esri

    monkeypatch.setattr(_esri, "_MAX_RING_PAIRS", 2)
    shell = [[0, 0], [0, 10], [10, 10], [10, 0]]
    hole = [[2, 2], [8, 2], [8, 8], [2, 8]]
    rings = [
        shell,
        [[x + 20, y] for x, y in shell],
        hole,
        [[x + 20, y] for x, y in hole],
    ]
    batch = read_esri_batch([{"rings": rings}], containment="representative")
    assert batch.offsets[1].tolist() == [0, 2, 4]
    rings[-1] = [[x + 3, y] for x, y in hole]
    with pytest.raises(GeometryError, match=r"ring 3 .*inside no clockwise"):
        read_esri_batch([{"rings": rings}], containment="representative")


@pytest.mark.parametrize("center,scale", [(0, 32), (180, 2)])
def test_auto_edges_respect_representative_ownership(center: int, scale: int) -> None:
    def point(x: int, y: int) -> list[int]:
        return [(center + x * scale + 180) % 360 - 180, y]

    shell = [
        point(-5, 0),
        point(-5, 10),
        point(-1, 10),
        point(-1, 6),
        point(1, 6),
        point(1, 10),
        point(5, 10),
        point(5, 0),
        point(0, 0),
    ]
    hole = [point(-3, 2), point(3, 2), point(3, 8), point(-3, 8)]
    data = [{"rings": [shell, hole]}]
    assert read_esri_batch(data, crs=4326).offsets[1].tolist() == [0, 1, 2]
    batch = read_esri_batch(data, crs=4326, containment="representative")
    assert batch.offsets[1].tolist() == [0, 2]


def test_ownership_by_representative_point_is_opt_in_and_rotation_invariant() -> None:
    shell = [
        [0, 0],
        [0, 10],
        [4, 10],
        [4, 6],
        [6, 6],
        [6, 10],
        [10, 10],
        [10, 0],
        [0, 0],
    ]
    hole = [[2, 2], [8, 2], [8, 8], [2, 8]]
    for i in range(len(hole)):
        data = {"rings": [shell, hole[i:] + hole[:i]]}
        with pytest.raises(GeometryError, match="inside no clockwise"):
            read_esri_batch([data])
        batch = read_esri_batch([data], containment="representative")
        assert batch.offsets[1].tolist() == [0, 2]
        geom, _ = read_geometry(data, containment="representative")
        assert len(geom.interiors) == 1
    overlap = {"rings": [_ESRI_SQUARE, [[x + 1, y] for x, y in _ESRI_SQUARE]]}
    with pytest.raises(GeometryError, match="invalid polygon"):
        read_esri_batch([overlap], containment="valid")
    raw = read_esri_batch(
        [{"rings": [[[0, 0], [1, 1], [2, 2]], [[0, 1], [1, 0], [1, 1], [0, 0]]]}],
        preserve=True,
    )
    assert raw.vertex_count == 7
    assert raw.normalize(rings="lenient").vertex_count == 0


def test_explicit_geographic_edge_directions() -> None:
    wide = [[-100, -20], [-100, 20], [100, 20], [100, -20], [-100, -20]]
    hole = [[-10, -5], [10, -5], [10, 5], [-10, 5], [-10, -5]]
    planar = read_esri_batch([{"rings": [wide, hole]}], crs=4326, edges="planar")
    assert planar.bounds == (-100, -20, 100, 20)
    dense = planar.transform(Transformation(4326, 4326), max_source_step=100)
    assert dense.to_shapely()[0].equals(planar.to_shapely()[0])
    assert [0, 20] in dense.coordinates.tolist()
    paths = [[[175, 0], [-175, 0]], [[0, 0], [180, 0], [0, 0]], [[350, 1], [10, 1]]]
    short = read_esri_batch([{"paths": paths}], crs=4326, edges="shortest")
    assert short.coordinates[:, 0].tolist() == [175, 185, 0, 180, 0, -10, 10]
    crossing = [
        [[170, 0], [170, 20], [-170, 20], [-170, 0]],
        [[175, 5], [-175, 5], [-175, 10], [175, 10]],
    ]
    wrapped = read_esri_batch([{"rings": crossing}], crs=4326, edges="shortest")
    assert wrapped.bounds == (170, 0, -170, 20)
    assert wrapped.to_shapely()[0].area == 350


@pytest.mark.parametrize("invalid", [400, -400, 720, 1_000_000])
def test_shortest_edges_validate_the_original_longitudes(invalid: int) -> None:
    ring = [[10, 0], [10, 5], [invalid, 5], [invalid, 0]]
    for i in range(len(ring)):
        item = {"rings": [ring[i:] + ring[:i]]}
        with pytest.raises(CoordinateOutOfRangeError, match="longitude"):
            read_esri_batch([item], crs=4326, edges="shortest")
    paths = {"paths": [[[10, 0], [invalid, 0]]]}
    with pytest.raises(CoordinateOutOfRangeError, match="point 1"):
        read_geometry(paths, crs=4326, edges="shortest")
    raw = read_esri_batch([paths], crs=4326, preserve=True)
    with pytest.raises(CoordinateOutOfRangeError, match="point 1"):
        raw.normalize(edges="shortest")
    assert raw.coordinates[1, 0] == invalid


def test_shortest_edges_across_greenwich_transform_regardless_of_ring_start() -> None:
    tfm = Transformation(4326, 3857)
    line = read_esri_batch(
        [{"paths": [[[350, 0], [10, 0]]]}], crs=4326, edges="shortest"
    )
    expected = tfm.transform_arrays([[-10, 0], [10, 0]]).to_numpy()
    np.testing.assert_allclose(line.transform(tfm).coordinates, expected)
    ring = [[350, 0], [350, 5], [10, 5], [10, 0]]
    hole = [[355, 1], [5, 1], [5, 4], [355, 4]]
    reference = None
    for i in range(len(ring)):
        data = {"rings": [ring[i:] + ring[:i], hole]}
        batch = read_esri_batch([data], crs=4326, edges="shortest")
        assert batch.bounds == (-10, 0, 10, 5)
        projected = batch.transform(tfm).to_shapely()[0]
        assert len(projected.interiors) == 1
        if reference is not None:
            assert reference.equals(projected)
        reference = projected


@pytest.mark.parametrize("start", [0, -360])
def test_shortest_implicit_half_turn_keeps_the_polar_cap(start: int) -> None:
    data = [{"rings": [[[start, 70], [-90, 70], [180, 70]]]}]
    direct = read_esri_batch(data, crs=4326, edges="shortest")
    raw = read_esri_batch(data, crs=4326, preserve=True, edges="shortest")
    assert raw.coordinates[:, 0].tolist() == [0, -90, -180]
    page = EsriBatch.concatenate([raw, raw]).slice(1)
    cap = page.normalize(edges="shortest")
    assert cap.bounds == (-180, 70, 180, 90)
    assert cap.to_shapely()[0].equals(direct.to_shapely()[0])
    assert page.normalize().bounds == cap.bounds
    with pytest.raises(GeometryError, match="zero area"):
        page.normalize(edges="planar")


def test_edited_raw_endpoints_invalidate_the_implicit_half_turn() -> None:
    raw = read_esri_batch(
        [{"rings": [[[0, 70], [-90, 70], [180, 70]]]}],
        crs=4326,
        preserve=True,
        edges="shortest",
    )
    raw.coordinates[:, 0] = [180, 90, 0]
    with pytest.raises(GeometryError, match="zero area"):
        raw.normalize(edges="shortest")


def test_deferred_shortest_normalization_restores_exact_zero_closing_step() -> None:
    shell = [[-0.1, 0], [-1, 0], [-1, 1], [359.9, 1]]
    hole = [[-0.1, 0.5], [-0.5, 0.3], [-0.5, 0.7]]
    item = {"rings": [shell, hole]}
    direct = read_esri_batch([item], crs=4326, edges="shortest")
    raw = read_esri_batch([item], crs=4326, edges="shortest", preserve=True)
    normalized = raw.normalize()
    np.testing.assert_array_equal(normalized.coordinates, direct.coordinates)
    assert normalized.to_shapely()[0].equals(direct.to_shapely()[0])

    # Concatenating with a page that has no saved closing step keeps inactive markers NaN.
    plain = read_esri_batch(
        [{"rings": [[[0, 0], [0, 1], [1, 1], [1, 0]]]}],
        crs=4326,
        edges="shortest",
        preserve=True,
    )
    combined = EsriBatch.concatenate([plain, raw]).normalize()
    np.testing.assert_array_equal(combined.slice(1).coordinates, direct.coordinates)
    assert combined.slice(0).coordinates[3, 0] == 1.0

    # Editing an endpoint clears the saved exact zero closing step.
    edited = read_esri_batch(
        [{"rings": [shell]}], crs=4326, edges="shortest", preserve=True
    )
    edited.coordinates[3, 0] = -0.2
    assert edited.normalize().coordinates[3, 0] == -0.2


def test_raw_geographic_transform_preserves_resolved_half_turn_markers() -> None:
    raw = read_esri_batch(
        [{"paths": [[[100, 0], [-255.9, 0], [-75.9, 0]]]}],
        crs=4326,
        preserve=True,
        edges="shortest",
    )
    expected = raw.normalize()
    moved = raw.transform(Transformation(4326, 4326))
    np.testing.assert_array_equal(moved.normalize().coordinates, expected.coordinates)

    # Genuine datum-wrapped jumps and edited >180 jumps must not be falsely locked.
    crossing = read_esri_batch(
        [{"paths": [[[179, 50], [-179, 50]]]}],
        crs=4326,
        preserve=True,
        edges="shortest",
    )
    datum_moved = crossing.transform(Transformation(4326, 4807, operation=8094))
    datum_norm = datum_moved.normalize()
    assert abs(datum_norm.coordinates[1, 0] - datum_norm.coordinates[0, 0]) < 10.0

    edited = read_esri_batch(
        [{"paths": [[[0, 0], [10, 0]]]}],
        crs=4326,
        preserve=True,
        edges="shortest",
    )
    edited.coordinates[1, 0] = 300.0
    assert (
        edited.transform(Transformation(4326, 4326)).normalize().coordinates[1, 0]
        == -60.0
    )

    # Two locked half-turns separated by one unlocked edge must not lock the middle edge.
    tfm_paris = Transformation("EPSG:4275", "EPSG:4807", operation="EPSG:1763")
    pts_two = [
        [-0.12999999999999545, 45.0],
        [179.87, 45.0],
        [-62.849999999999994, 45.0],
        [117.15, 45.0],
    ]
    raw_two = read_esri_batch(
        [{"paths": [pts_two]}], crs=4275, preserve=True, edges="shortest"
    )
    norm_two = raw_two.transform(tfm_paris).normalize()
    truth_two = raw_two.normalize().transform(tfm_paris)
    np.testing.assert_allclose(
        np.diff(norm_two.coordinates[:, 0]), np.diff(truth_two.coordinates[:, 0])
    )


def test_concatenate_caches_first_page_provenance_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from geodetic_engine.geodesy.result import ArrayTransformationResult

    tfm = Transformation(4326, 3857)
    pages = [
        read_esri_batch([{"x": float(i), "y": 1.0}], crs=4326).transform(tfm)
        for i in range(4)
    ]
    seen: list[int] = []
    original = ArrayTransformationResult.metadata_json_dict

    def spy(self: ArrayTransformationResult) -> dict[str, Any]:
        seen.append(id(self))
        return original(self)

    monkeypatch.setattr(ArrayTransformationResult, "metadata_json_dict", spy)
    joined = EsriBatch.concatenate(pages)
    assert joined.feature_count == 4
    assert seen.count(id(pages[0].provenance)) == 1
    assert len(seen) == 4

    seen.clear()
    same = EsriBatch.concatenate([pages[0], pages[0], pages[0]])
    assert same.feature_count == 3
    assert seen == []


def test_shortest_half_turn_boundaries_and_distant_sheet_directions() -> None:
    just_over = float(np.nextafter(180.0, np.inf))
    line = read_esri_batch(
        [{"paths": [[[0.0, 0.0], [just_over, 0.0]]]}], crs=4326, edges="shortest"
    )
    assert line.coordinates[1, 0] < 0 and abs(line.coordinates[1, 0]) < 180
    ring = [[0.0, 70.0], [-90.0, 70.0], [-just_over, 70.0]]
    direct_ring = read_esri_batch([{"rings": [ring]}], crs=4326, edges="shortest")
    raw_ring = read_esri_batch(
        [{"rings": [ring]}], crs=4326, preserve=True, edges="shortest"
    )
    assert raw_ring.normalize().to_shapely()[0].equals(direct_ring.to_shapely()[0])

    # An exact eastward half-turn shifted onto another sheet rounds past 180.
    for xs in (
        [0.0, 120.0, -120.0, 0.0, 120.0, -120.0, -179.9, 0.1],
        [100.0, -255.9, -75.9],
    ):
        raw = read_esri_batch(
            [{"paths": [[[x, 5.0] for x in xs]]}],
            crs=4326,
            preserve=True,
            edges="shortest",
        )
        other = read_esri_batch(
            [{"paths": [[[0.0, 0.0], [1.0, 0.0]]]}],
            crs=4326,
            preserve=True,
            edges="shortest",
        )
        page = EsriBatch.concatenate([other, raw]).slice(1)
        norm = page.normalize()
        assert norm.coordinates[-1, 0] - norm.coordinates[-2, 0] > 0
        page.coordinates[-1, 0] = xs[-1] + 0.1
        edited = page.normalize()
        assert edited.coordinates[-1, 0] - edited.coordinates[-2, 0] < 0

    shifted_ring = [
        [100.0, 0.0],
        [100.0, 10.0],
        [-255.9, 10.0],
        [-75.9, 10.0],
        [-75.9, 0.0],
        [-170.0, 0.0],
        [100.0, 0.0],
    ]
    direct_poly = read_esri_batch(
        [{"rings": [shifted_ring]}], crs=4326, edges="shortest"
    )
    raw_poly = read_esri_batch(
        [{"rings": [shifted_ring]}], crs=4326, preserve=True, edges="shortest"
    )
    assert raw_poly.normalize().to_shapely()[0].equals(direct_poly.to_shapely()[0])


def test_representative_containment_keeps_wide_planar_island_in_notched_hole() -> None:
    world = [[-180, -50], [-180, 50], [0, 50], [180, 50], [180, -50], [0, -50]]
    hole = [
        [-150, -30],
        [0, -30],
        [150, -30],
        [150, 30],
        [20, 30],
        [20, 10],
        [-20, 10],
        [-20, 30],
        [-150, 30],
    ]
    island = [[-100, -20], [-100, 20], [100, 20], [100, -20]]
    batch = read_esri_batch(
        [{"rings": [world, hole, island]}], crs=4326, containment="representative"
    )
    shape = batch.to_shapely()[0]
    assert len(shape.geoms) == 2
    assert len(shape.geoms[0].interiors) == 1
    assert shape.geoms[1].bounds == (-100, -20, 100, 20)


def test_equal_area_shells_break_ties_by_input_order_across_sheets() -> None:
    shell = [[170, 0], [170, 10], [-170, 10], [-170, 0]]
    rotated = shell[2:] + shell[:2]
    hole = [[172, 2], [178, 2], [178, 8], [172, 8]]
    direct = read_esri_batch(
        [{"rings": [shell, shell, hole]}], crs=4326, edges="shortest"
    )
    shifted = read_esri_batch(
        [{"rings": [rotated, shell, hole]}], crs=4326, edges="shortest"
    )
    assert np.diff(direct.offsets[1]).tolist() == [2, 1]
    assert np.diff(shifted.offsets[1]).tolist() == [2, 1]

    tri = [[0.1, 0.1], [0.2, 1.1], [1.1, 0.3]]
    inner = [[0.3, 0.3], [0.5, 0.3], [0.4, 0.5]]
    for r0 in range(len(tri)):
        for r1 in range(len(tri)):
            s0 = tri[r0:] + tri[:r0]
            s1 = tri[r1:] + tri[:r1]
            batch = read_esri_batch([{"rings": [s0, s1, inner]}])
            assert np.diff(batch.offsets[1]).tolist() == [2, 1]
            geom, _ = read_geometry({"rings": [s0, s1, inner]})
            assert len(geom.geoms[0].interiors) == 1
            assert len(geom.geoms[1].interiors) == 0

    # Extreme finite planar rings scale by exact powers of two without inf/NaN or fsum errors.
    huge_shell = [[0, 0], [0, 1.2e154], [1.2e154, 1.2e154], [1.2e154, 0]]
    huge_hole = [
        [1e153, 1e153],
        [2e153, 1e153],
        [2e153, 2e153],
        [1e153, 2e153],
    ]
    with np.errstate(over="ignore", invalid="ignore"):
        huge_batch = read_esri_batch(
            [{"rings": [huge_shell, huge_hole]}], rings="strict"
        )
    assert len(huge_batch.to_shapely()[0].interiors) == 1

    diag_ring = [[0, 0], [1e154, 1.5e154], [1.5e154, 1e154], [0, 0]]
    small_shell = [[0, 0], [0, 10], [10, 10], [10, 0]]
    small_hole = [[1, 1], [2, 1], [2, 2], [1, 2]]
    diag_batch = read_esri_batch(
        [{"rings": [diag_ring, small_shell, small_hole]}], rings="strict"
    )
    assert diag_batch.vertex_count == 14
    assert len(diag_batch.to_shapely()[0].geoms) == 2

    with pytest.raises(GeometryError, match="counterclockwise"):
        read_esri_batch(
            [{"rings": [[[0, 0], [2e200, 1e200], [1e200, 2e200], [0, 0]]]}],
            rings="strict",
        )

    # Disjoint huge (1e200) and unit squares scale independently without underflow,
    # and nested huge shells preserve exact area ranking.
    big_200 = [[1e200, 0], [1e200, 1e200], [2e200, 1e200], [2e200, 0]]
    unit_sq = [[0, 0], [0, 1], [1, 1], [1, 0]]
    mixed_strict = read_esri_batch([{"rings": [big_200, unit_sq]}], rings="strict")
    mixed_lenient = read_esri_batch([{"rings": [big_200, unit_sq]}], rings="lenient")
    assert len(mixed_strict.to_shapely()[0].geoms) == 2
    assert len(mixed_lenient.to_shapely()[0].geoms) == 2
    outer_2e200 = [[0, 0], [0, 2e200], [2e200, 2e200], [2e200, 0]]
    inner_1e200 = [[0, 0], [0, 1e200], [1e200, 1e200], [1e200, 0]]
    hole_1e199 = [[1e199, 1e199], [2e199, 1e199], [2e199, 2e199], [1e199, 2e199]]
    with np.errstate(over="ignore", invalid="ignore"):
        nested_huge = read_esri_batch(
            [{"rings": [outer_2e200, inner_1e200, hole_1e199]}], rings="strict"
        )
    assert np.diff(nested_huge.offsets[1]).tolist() == [1, 2]

    h = 1e155
    unit_shell = [[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]
    bowtie = [[0, 0], [h, h], [h, 0], [0, h], [0, 0]]
    with pytest.raises(GeometryError, match="zero area"):
        read_esri_batch([{"rings": [unit_shell, bowtie]}], rings="strict")
    pair_geom, _ = read_geometry({"rings": [unit_shell, bowtie]}, esri_rings="lenient")
    pair_batch = read_esri_batch([{"rings": [unit_shell, bowtie]}], rings="lenient")
    assert pair_geom.is_valid and pair_geom.area == 1.0
    assert pair_batch.to_shapely()[0].area == 1.0

    # Independent X/Y scaling preserves nonzero area on extreme aspect ratios
    # and ultra-tiny rings without underflowing the smaller axis to zero.
    thin_cw = [[0.0, 0.0], [0.0, 1e-200], [1e200, 1e-200], [1e200, 0.0], [0.0, 0.0]]
    for mode in ("strict", "lenient"):
        thin_batch = read_esri_batch([{"rings": [thin_cw]}], rings=mode)
        assert thin_batch.vertex_count == 5
    unit_ccw = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0], [0.0, 0.0]]
    big_cw = [[0.0, 0.0], [0.0, 2.0], [2.0, 2.0], [2.0, 0.0], [0.0, 0.0]]
    tiny_cw = [[0.0, 0.0], [0.0, 1e-200], [1e-200, 1e-200], [1e-200, 0.0], [0.0, 0.0]]
    from geodetic_engine.geodesy._esri import _canonical_signed_areas2

    ranked_xy = np.array(big_cw + thin_cw + unit_ccw + tiny_cw, dtype=np.float64)
    ranked_off = np.array([0, 5, 10, 15, 20], dtype=np.int64)
    areas = _canonical_signed_areas2(ranked_xy, ranked_off)
    assert areas[0] == -8.0
    assert areas[1] == -2.0
    assert areas[2] == 2.0
    assert areas[3] < 0.0 and abs(areas[3]) < abs(areas[1])
    assert read_esri_batch([{"rings": [tiny_cw]}], rings="strict").vertex_count == 5


@pytest.mark.parametrize("start", [0, 2])
def test_multiturn_shell_finds_hole_on_either_sheet(start: int) -> None:
    shell = [
        [-10, 10],
        [120, 10],
        [-120, 10],
        [10, 10],
        [-30, 9],
        [-30, 0],
        [-120, 0],
        [120, 0],
        [-10, 0],
    ]
    hole = [[354, 2], [356, 2], [356, 8], [354, 8]]
    item = {"rings": [shell[start:] + shell[:start], hole]}
    batch = read_esri_batch([item], crs=4326, edges="shortest")
    polygon = batch.to_shapely()[0]
    assert polygon.is_valid and len(polygon.interiors) == 1
    assert polygon.area == 3408


@pytest.mark.parametrize("west", [-5, 355])
def test_validity_rejects_shared_edges_but_allows_point_contacts(west: int) -> None:
    shell = [[-10, 0], [-10, 5], [-5, 5], [-5, 0]]
    other = [[west, 0], [west, 5], [west + 5, 5], [west + 5, 0]]
    item = {"rings": [shell, other]}
    with pytest.raises(GeometryError, match="invalid polygon"):
        read_esri_batch([item], crs=4326, edges="shortest", containment="valid")
    item["rings"][1] = [[x, y + 5] for x, y in other]
    valid = read_esri_batch([item], crs=4326, edges="shortest", containment="valid")
    assert valid.to_shapely()[0].is_valid


@pytest.mark.parametrize("containment", ["covers", "valid"])
def test_periodic_checks_skip_unrelated_sheets(
    containment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from geodetic_engine.geodesy import _esri

    xs = [0, 120, -120] * 32 + [0]
    wide = [[x, 10] for x in xs] + [[x, 0] for x in reversed(xs)]
    local = [[0, 20], [0, 30], [10, 30], [10, 20]]
    holes = [
        [[x, 22], [x + 0.1, 22], [x + 0.1, 24], [x, 24]]
        for x in np.linspace(1, 9, 32).tolist()
    ]

    def unexpected_shift(geometries: np.ndarray, shift: float) -> None:
        pytest.fail(f"shifted {len(geometries)} disjoint geometries by {shift}")

    monkeypatch.setattr(_esri, "_shift_x", unexpected_shift)
    if containment == "valid":
        holes = []
    item = {"rings": [wide, local, *holes]}
    result = read_esri_batch(
        [item], crs=4326, edges="shortest", containment=containment
    )
    assert result.offsets[1].tolist() == [0, 1, 2 + len(holes)]


def test_validity_checks_periodic_overlap_without_rewriting_coordinates() -> None:
    shell = [[-10, 0], [-10, 5], [-5, 5], [-5, 0]]
    shifted = [[x + 360, y] for x, y in shell]
    item = {"rings": [shell, shifted]}
    with pytest.raises(GeometryError, match="invalid polygon"):
        read_geometry(item, crs=4326, edges="shortest", containment="valid")
    raw = read_esri_batch([item], crs=4326, preserve=True, edges="shortest")
    with pytest.raises(GeometryError, match="invalid polygon"):
        raw.normalize(containment="valid")
    raw.coordinates[4:, 1] += 10
    result = raw.normalize(containment="valid")
    assert result.coordinates[5, 0] == 350
    assert len(result.to_shapely()[0].geoms) == 2


def test_coverage_coalesces_repeated_pages_and_prefers_nonwrapping_ties() -> None:
    batch = read_esri_batch([{"points": [[-180, 0], [0, 1], [180, 2]]}], crs=4326)
    assert batch.bounds == (0, 0, -180, 2)
    coverage = GeographicCoverage(4326)
    for _ in range(8):
        coverage.add(batch)
    assert coverage.bounds() == (0, 0, 180, 2)
    coverage.add(read_esri_batch([{"paths": [[[-100, 0], [180, 1]]]}], crs=4326))
    assert coverage.bounds() == (-100, 0, 180, 2)
    # Exact wrapped half-turn ties prefer non-wrapping, including across pages.
    for pts in ([[179.75, 0], [359.75, 0]], [[0.25, 0], [180.25, 0]]):
        tie = GeographicCoverage(4326)
        tie.add(read_esri_batch([{"points": pts}], crs=4326))
        west, _, east, _ = tie.bounds()
        assert west < east
    paged_tie = GeographicCoverage(4326)
    paged_tie.add(read_esri_batch([{"x": 359.75, "y": 0}], crs=4326))
    assert paged_tie.bounds() is not None
    paged_tie.add(read_esri_batch([{"x": 179.75, "y": 0}], crs=4326))
    west, _, east, _ = paged_tie.bounds()
    assert west < east
    # Strictly unequal gaps pick the tighter envelope, even with wrapped longitudes.
    unequal = GeographicCoverage(4326)
    unequal.add(
        read_esri_batch([{"points": [[-90.0, 0], [90.00000000000003, 0]]}], crs=4326)
    )
    assert unequal.bounds() == (90.00000000000003, 0.0, -90.0, 0.0)
    wrapped_unequal = GeographicCoverage(4326)
    wrapped_unequal.add(
        read_esri_batch(
            [{"points": [[300.0, 0], [60.00000000000001, 0], [180.0, 0]]}], crs=4326
        )
    )
    assert wrapped_unequal.bounds() == (60.00000000000001, 0.0, -60.0, 0.0)
    # Exact canonical and wrapped 3-way ties prefer the non-wrapping envelope.
    for pts, expected in (
        ([[-90.0, 0], [90.0, 0]], (-90.0, 0.0, 90.0, 0.0)),
        ([[300.0, 0], [60.0, 0], [180.0, 0]], (-60.0, 0.0, 180.0, 0.0)),
    ):
        exact_tie = GeographicCoverage(4326)
        exact_tie.add(read_esri_batch([{"points": pts}], crs=4326))
        assert exact_tie.bounds() == expected
    # Latitude extrema still update after full-world longitude coverage is reached.
    world = GeographicCoverage(4326)
    world.add(read_esri_batch([{"paths": [[[-180, 10], [180, 20]]]}], crs=4326))
    world.add(read_esri_batch([{"x": 0, "y": -5}, {"x": 10, "y": 35}], crs=4326))
    assert world.bounds() == (-180, -5, 180, 35)


def test_coverage_preserves_positive_gaps_while_legacy_bounds_keep_tolerance() -> None:
    almost = read_esri_batch([{"paths": [[[-180, 0], [179.9999999995, 0]]]}], crs=4326)
    coverage = GeographicCoverage(4326)
    coverage.add(almost)
    assert coverage.bounds() == (-180.0, 0.0, 179.9999999995, 0.0)
    assert almost.bounds == (-180.0, 0.0, 180.0, 0.0)
    assert EsriBatch.merge_bounds([(-180.0, 0.0, 179.9999999995, 0.0)], crs=4326) == (
        -180.0,
        0.0,
        180.0,
        0.0,
    )

    # Positive gaps smaller than the tie margin must not collapse to full world.
    greenwich = GeographicCoverage(4326)
    greenwich.add(
        read_esri_batch(
            [{"paths": [[[-180, 0], [-1e-13, 0]], [[1e-13, 0], [180, 0]]]}], crs=4326
        )
    )
    assert greenwich.bounds() == (1e-13, 0.0, -1e-13, 0.0)

    east_edge = GeographicCoverage(4326)
    east_edge.add(
        read_esri_batch([{"paths": [[[-180, 0], [180 - 5e-13, 0]]]}], crs=4326)
    )
    east_edge.add(read_esri_batch([{"x": 180, "y": 0}], crs=4326))
    assert east_edge.bounds() == (-180.0, 0.0, 180 - 5e-13, 0.0)

    west_edge = GeographicCoverage(4326)
    west_edge.add(read_esri_batch([{"x": -180, "y": 0}], crs=4326))
    west_edge.add(
        read_esri_batch([{"paths": [[[-180 + 5e-13, 0], [180, 0]]]}], crs=4326)
    )
    assert west_edge.bounds() == (-180 + 5e-13, 0.0, 180.0, 0.0)

    # A 1-ULP gap at ±180 must not round up to a full turn.
    near_east = float(np.nextafter(180.0, 0.0))
    one_ulp_east = GeographicCoverage(4326)
    one_ulp_east.add(
        read_esri_batch([{"paths": [[[-180.0, 0], [near_east, 0]]]}], crs=4326)
    )
    assert one_ulp_east.bounds() == (-180.0, 0.0, near_east, 0.0)

    near_west = float(np.nextafter(-180.0, 0.0))
    one_ulp_west = GeographicCoverage(4326)
    one_ulp_west.add(
        read_esri_batch([{"paths": [[[near_west, 0], [180.0, 0]]]}], crs=4326)
    )
    assert one_ulp_west.bounds() == (near_west, 0.0, 180.0, 0.0)

    # Distinct tiny gaps keep the larger gap rather than tie-breaking to the smaller one.
    distinct_tiny = GeographicCoverage(4326)
    distinct_tiny.add(
        read_esri_batch(
            [{"paths": [[[-180 + 1e-13, 0], [0, 0]], [[5e-13, 0], [180, 0]]]}],
            crs=4326,
        )
    )
    assert distinct_tiny.bounds() == (5e-13, 0.0, 0.0, 0.0)

    # Extreme finite planar longitudes cover the full turn without overflowing fsum.
    extreme = GeographicCoverage(4326)
    extreme.add(read_esri_batch([{"paths": [[[-1e308, 0], [1e308, 0]]]}], crs=4326))
    assert extreme.bounds() == (-180.0, 0.0, 180.0, 0.0)

    # 1-ULP antimeridian-crossing extents in merge_bounds must not explode to full world.
    assert EsriBatch.merge_bounds([(180.0, 0.0, near_west, 10.0)], crs=4326) == (
        180.0,
        0.0,
        near_west,
        10.0,
    )
    assert EsriBatch.merge_bounds([(near_east, 0.0, -180.0, 10.0)], crs=4326) == (
        near_east,
        0.0,
        -180.0,
        10.0,
    )
    assert EsriBatch.merge_bounds([(180.0, 0.0, -180.0, 10.0)], crs=4326) == (
        -180.0,
        0.0,
        180.0,
        10.0,
    )


def test_read_geometry_enforces_containment_valid_on_esri_envelopes() -> None:
    for envelope in (
        {"xmin": 0, "ymin": 0, "xmax": 0, "ymax": 1},
        {"xmin": 0, "ymin": 1, "xmax": 2, "ymax": 1},
    ):
        with pytest.raises(GeometryError, match="invalid polygon"):
            read_geometry(envelope, containment="valid")
        fallback, _ = read_geometry(envelope)
        assert not fallback.is_valid
    valid, _ = read_geometry(
        {"xmin": 0, "ymin": 0, "xmax": 1, "ymax": 1}, containment="valid"
    )
    assert valid.is_valid
    with pytest.raises(GeometryError):
        read_geometry({"xmin": 0, "ymin": 0, "xmax": 1, "ymax": 1}, preserve=True)

    for bad, kind_name in (("[1, 2]", "list"), ("null", "NoneType"), ([1, 2], "list")):
        expected = f"esrijson is a JSON object, not {kind_name}"
        with pytest.raises(TypeError, match=expected):
            read_geometry(bad, format="esrijson")
        for opts in (
            {"preserve": True},
            {"containment": "valid"},
            {"edges": "planar"},
        ):
            with pytest.raises(TypeError, match=expected):
                read_geometry(bad, format="esrijson", **opts)


@pytest.mark.parametrize(
    "value",
    [
        "POINT (1 2)",
        '{"type": "Point", "coordinates": [1, 2]}',
        {"type": "Point", "coordinates": [1, 2]},
        shapely.Point(1, 2),
        shapely.Point(1, 2).wkb,
    ],
)
def test_detected_non_esri_input_rejects_esri_options(value: object) -> None:
    for opts in ({"preserve": True}, {"containment": "valid"}, {"edges": "planar"}):
        with pytest.raises(ValueError, match="require Esri JSON"):
            read_geometry(value, **opts)


@pytest.mark.parametrize("item", [{"x": 1, "y": 2}, {"points": [[1, 2], [3, 4]]}])
def test_raw_points_retain_the_shortest_policy_after_edits(
    item: dict[str, Any],
) -> None:
    direct = read_esri_batch([item], crs=4326, edges="shortest")
    raw = read_esri_batch([item], crs=4326, preserve=True, edges="shortest")
    assert EsriBatch.concatenate([direct, raw.normalize()]).feature_count == 2
    page = EsriBatch.concatenate([raw, raw]).slice(1)
    page.coordinates[-1, 0] = 400
    with pytest.raises(CoordinateOutOfRangeError, match="longitude"):
        page.normalize()
    assert page.normalize(edges="planar").coordinates[-1, 0] == 400


def test_planar_normalize_override_preserves_edited_multiturn_longitudes() -> None:
    path = [[-10, 0], [120, 0], [-120, 0], [10, 0]]
    raw = read_esri_batch(
        [{"paths": [path]}], crs=4326, preserve=True, edges="shortest"
    )
    assert raw.coordinates[-1, 0] == 370.0
    raw.coordinates[-1, 0] = 400.0
    with pytest.raises(CoordinateOutOfRangeError, match="longitude"):
        raw.normalize()
    planar = raw.normalize(edges="planar")
    assert planar.coordinates[-1, 0] == 400.0
    with pytest.raises(CoordinateOutOfRangeError, match="longitude"):
        planar.transform(Transformation(4326, 3857))

    # An unedited multi-turn batch keeps saved-turn bookkeeping across planar override,
    # including when concatenated with a local raw page whose _extended is NaN-padded.
    clean = read_esri_batch(
        [{"paths": [path]}], crs=4326, preserve=True, edges="shortest"
    )
    moved = clean.normalize(edges="planar").transform(Transformation(4326, 3413))
    assert moved.vertex_count == 4

    local_poly = read_esri_batch(
        [{"rings": [[[0, 0], [0, 1], [1, 1], [1, 0]]]}],
        crs=4326,
        preserve=True,
        edges="shortest",
    )
    xs = [-10, 120, -120, 10]
    multi_ring = [[x, 10] for x in xs] + [[x, 0] for x in reversed(xs)]
    multi_poly = read_esri_batch(
        [{"rings": [multi_ring]}], crs=4326, preserve=True, edges="shortest"
    )
    joined_poly = EsriBatch.concatenate([local_poly, multi_poly])
    projected_poly = joined_poly.normalize(edges="planar").transform(
        Transformation(4326, 3857)
    )
    assert projected_poly.feature_count == 2

    edited_local = EsriBatch.concatenate([local_poly, multi_poly])
    edited_local.coordinates[2, 0] = 400.0
    edited_local.coordinates[3, 0] = 400.0
    planar_edited = edited_local.normalize(edges="planar")
    assert planar_edited.coordinates[2, 0] == 400.0
    with pytest.raises(CoordinateOutOfRangeError, match="longitude"):
        planar_edited.transform(Transformation(4326, 3857))


def test_shortest_edges_require_geographic_crs_and_finite_longitudes() -> None:
    with pytest.raises(GeometryError, match="geographic CRS"):
        read_esri_batch([{"x": 0, "y": 0}], crs=3857, edges="shortest")
    with pytest.raises(GeometryError, match="geographic CRS"):
        read_geometry({"x": 0, "y": 0}, crs=3857, edges="shortest")
    raw = EsriBatch(
        "polyline",
        np.array([[0.0, 0.0], [float("inf"), 0.0]]),
        (np.array([0, 2]), np.array([0, 1])),
        crs=CoordinateReferenceSystem.from_user_input(4326),
        preserve=True,
    )
    with pytest.raises(GeometryError, match="finite longitudes"):
        raw.normalize(edges="shortest")
    xs = [-10, 120, -120, 10]
    ring_m = [[x, 10, i] for i, x in enumerate(xs)] + [
        [x, 0, i] for i, x in enumerate(reversed(xs))
    ]
    with pytest.raises(GeometryError, match="antimeridian"):
        read_geometry({"rings": [ring_m], "hasM": True}, crs=4326, edges="shortest")


@pytest.mark.parametrize("kind", ["paths", "rings"])
@pytest.mark.parametrize("column", [0, 1])
def test_normalization_rejects_nonfinite_edits(kind: str, column: int) -> None:
    raw = read_esri_batch([{kind: [_ESRI_SQUARE]}], crs=4326, preserve=True)
    raw.coordinates[1, column] = np.nan
    for edges in ("auto", "planar", "shortest"):
        with pytest.raises(GeometryError, match="finite"):
            raw.normalize(edges=edges)


@pytest.mark.parametrize("item", [{"x": 400, "y": 0}, {"points": [[1, 0], [400, 0]]}])
def test_shortest_point_readers_validate_longitude(item: dict[str, Any]) -> None:
    with pytest.raises(CoordinateOutOfRangeError, match="longitude"):
        read_geometry(item, crs=4326, edges="shortest")
    with pytest.raises(CoordinateOutOfRangeError, match="longitude"):
        read_esri_batch([item], crs=4326, edges="shortest", preserve=True)


@pytest.mark.parametrize(
    "item",
    [{"paths": [[[400, 0]]]}, {"rings": [[[400, 0], [401, 0]]]}],
)
def test_shortest_lenient_reader_validates_dropped_short_parts(
    item: dict[str, Any],
) -> None:
    with pytest.raises(CoordinateOutOfRangeError, match="longitude"):
        read_esri_batch([item], crs=4326, edges="shortest", rings="lenient")


@pytest.mark.parametrize("sign", [-1, 1])
def test_coverage_preserves_first_float_beyond_the_seam(sign: int) -> None:
    x = sign * float(np.nextafter(180.0, np.inf))
    expected = x - sign * 360
    coverage = GeographicCoverage(4326)
    coverage.add(read_esri_batch([{"x": x, "y": 0}], crs=4326))
    assert coverage.bounds() == (expected, 0, expected, 0)


@pytest.mark.parametrize("sign", [-1, 1])
def test_coverage_keeps_endpoints_next_to_the_antimeridian(sign: int) -> None:
    near = float(np.nextafter(180.0, 0.0))
    coverage = GeographicCoverage(4326)
    for x in [170 * sign, -near * sign]:
        coverage.add(read_esri_batch([{"x": x, "y": 0}], crs=4326))
    assert coverage.bounds() == (
        (170, 0, -near, 0) if sign == 1 else (near, 0, -170, 0)
    )


def test_grad_coverage_prefers_a_nonwrapping_half_turn_across_pages() -> None:
    for points in ([[-200, 0, 200]], [[200], [0, -200]], [[-200, 0], [200]]):
        coverage = GeographicCoverage(4807)
        for page in points:
            coverage.add(read_esri_batch([{"x": x, "y": 50} for x in page], crs=4807))
        assert coverage.bounds() == (0, 50, 200, 50)


@pytest.mark.parametrize("turn", [-400, 400])
def test_grad_full_turn_collapses_in_shortest_mode(turn: int) -> None:
    data = {"rings": [[[0, 0], [0, 1], [turn, 1], [turn, 0], [0, 0]]]}
    with pytest.raises(GeometryError, match="zero area"):
        read_esri_batch([data], crs=4807, edges="shortest")
    raw = read_esri_batch([data], crs=4807, edges="shortest", preserve=True)
    assert raw.normalize(rings="lenient").vertex_count == 0
    shape, _ = read_geometry(data, crs=4807, edges="shortest", esri_rings="lenient")
    assert shape.is_empty


@pytest.mark.parametrize("crs,turn", [(4326, 360), (4807, 400)])
def test_fractional_full_turn_collapse_is_rotation_invariant(
    crs: int, turn: int
) -> None:
    west, east = -0.1, turn - 0.1
    ring = [[west, 0], [west, 1], [east, 1], [east, 0]]
    for i in range(len(ring)):
        item = {"rings": [ring[i:] + ring[:i]]}
        with pytest.raises(GeometryError, match="zero area"):
            read_esri_batch([item], crs=crs, edges="shortest")
        raw = read_esri_batch([item], crs=crs, edges="shortest", preserve=True)
        assert raw.normalize(rings="lenient").vertex_count == 0
        assert (
            read_esri_batch(
                [item], crs=crs, edges="shortest", rings="lenient"
            ).vertex_count
            == 0
        )
    # An actual small displacement is not a full turn.
    near = float(np.nextafter(east, west))
    data = {"paths": [[[west, 0], [near, 0]]]}
    batch = read_esri_batch([data], crs=crs, edges="shortest")
    assert batch.coordinates[0, 0] != batch.coordinates[1, 0]


def test_coverage_is_partition_independent_and_snapshots_inputs() -> None:
    points = [{"x": x, "y": 0} for x in [0, 100, 160, 210, 290]]
    for split in range(6):
        coverage = GeographicCoverage(crs=4326)
        assert coverage.bounds() is None
        for chunk in (points[split:], points[:split]):
            batch = read_esri_batch(chunk, crs=4326)
            coverage.add(batch)
            batch.coordinates[:] = 0
        assert coverage.bounds() == (100, 0, 0, 0)
    coverage = GeographicCoverage(4326)
    coverage.add(read_esri_batch([{"points": [[0, 0], [180, 1]]}], crs=4326))
    assert coverage.bounds() == (0, 0, 180, 1)
    coverage.add(read_esri_batch([{"paths": [[[-180, 0], [180, 2]]]}], crs=4326))
    assert coverage.bounds() == (-180, 0, 180, 2)
    paris = GeographicCoverage(4807)
    paris.add(read_esri_batch([{"paths": [[[190, 40], [210, 50]]]}], crs=4807))
    assert paris.bounds() == pytest.approx((190, 40, -190, 50))
    with pytest.raises(GeometryError, match="CRS"):
        paris.add(batch)


def test_polar_overlay_slices_use_original_feature_provenance() -> None:
    def cap(t: int, repeats: int) -> dict[str, Any]:
        return {
            "rings": [[[-t, -t]] * (repeats + 1) + [[-t, t], [t, t], [t, -t], [-t, -t]]]
        }

    tfm = Transformation(3413, 4326)
    raw = read_esri_batch([cap(100000, 0), None, cap(1000000, 6)], crs=3413)
    # The first overlay gains three rows while the second loses three.
    whole = raw.transform(tfm)
    pages = [raw.slice(i, i + 1).transform(tfm) for i in range(3)]
    for batch in (whole, EsriBatch.concatenate(pages)):
        assert batch.vertex_count == batch.provenance.count
        for i, page in enumerate(pages):
            sliced = batch.slice(i).slice(stop=1)
            np.testing.assert_array_equal(sliced.coordinates, page.coordinates)
            np.testing.assert_array_equal(
                sliced.provenance.to_numpy(), page.provenance.to_numpy()
            )
        again = batch.transform(Transformation(4326, 4326))
        assert again.slice(0, 1).provenance.count == pages[0].vertex_count


def test_batch_slices_and_concatenation_preserve_offsets_and_provenance() -> None:
    raw = {"rings": [_ESRI_SQUARE, _ESRI_HOLE]}
    batch = read_esri_batch([raw, None, raw, raw], crs=4326).transform(
        Transformation(4326, 3857)
    )
    subset = batch.slice(1, -1)
    assert np.shares_memory(subset.coordinates, batch.coordinates)
    assert subset.feature_offsets.tolist() == [0, 0, 1]
    joined = EsriBatch.concatenate([batch.slice(stop=1), subset, batch.slice(3)])
    for actual, expected in zip(joined.offsets, batch.offsets, strict=True):
        np.testing.assert_array_equal(actual, expected)
        assert not actual.flags.writeable
    np.testing.assert_array_equal(joined.coordinates, batch.coordinates)
    np.testing.assert_array_equal(
        joined.provenance.to_numpy(), batch.provenance.to_numpy()
    )
    with pytest.raises(GeometryError, match="provenance"):
        EsriBatch.concatenate([batch, read_esri_batch([raw], crs=3857)])


def test_esri_parsing_uses_no_wkt_round_trips(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every Esri geometry type and dimension parses directly without WKT."""

    def forbid_wkt(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("shapely.from_wkt must not be called for Esri JSON")

    monkeypatch.setattr(_shapely, "from_wkt", forbid_wkt)
    cases: list[dict[str, Any]] = [
        {"x": 1.5, "y": 2.5},
        {"x": 1.5, "y": 2.5, "z": 3.5},
        {"x": 1.5, "y": 2.5, "m": 4.5},
        {"x": 1.5, "y": 2.5, "z": 3.5, "m": 4.5},
        {"x": None},
        {"x": "NaN", "y": 1.0},
        {"x": float("nan"), "y": 1.0},
        {"x": None, "z": 1.0, "m": 2.0},
        {"points": []},
        {"points": [[1, 2], [3, 4]]},
        {"points": [[1, 2, 3], [4, 5, 6]], "hasZ": True},
        {"points": [[1, 2, 3, 4], [5, 6, 7, 8]], "hasZ": True, "hasM": True},
        {"paths": []},
        {"paths": [[[0, 0], [1, 1]]]},
        {"paths": [[[0, 0, 5], [1, 1, 6]], [[2, 2, 7], [3, 3, 8]]], "hasM": True},
        {"rings": []},
        {"rings": [_ESRI_SQUARE, _ESRI_HOLE]},
        {
            "rings": [
                [
                    [0, 0, 1, 2],
                    [0, 10, 1, 2],
                    [10, 10, 1, 2],
                    [10, 0, 1, 2],
                    [0, 0, 1, 2],
                ],
                [[2, 2, 1, 2], [4, 2, 1, 2], [4, 4, 1, 2], [2, 4, 1, 2], [2, 2, 1, 2]],
            ],
            "hasZ": True,
            "hasM": True,
        },
        {"xmin": 0, "ymin": 1, "xmax": 2, "ymax": 3},
    ]
    for raw in cases:
        geom, _ = read_geometry(raw)
        assert isinstance(geom, shapely.Geometry)
        # Round-trip back through the Esri writer and verify equality.
        if "xmin" not in raw:
            written = write_geometry(geom, "esrijson")
            reread, _ = read_geometry(written)
            assert _same(reread, geom) or (reread.is_empty and geom.is_empty)


def test_esri_hole_pairing_topology_edge_cases() -> None:
    """Touching holes under all rotations, concave holes, islands, nested outers."""
    adjacent = [[10, 0], [10, 10], [15, 10], [15, 0], [10, 0]]
    verts = [[10, 5], [8, 6], [8, 4]]
    for start in range(len(verts)):
        rotated = verts[start:] + verts[:start] + [verts[start]]
        geom, _ = read_geometry({"rings": [_ESRI_SQUARE, adjacent, rotated]})
        assert geom.geom_type == "MultiPolygon"
        assert [len(p.interiors) for p in geom.geoms] == [1, 0]

    diamond = [[5, 0], [10, 5], [5, 10], [0, 5], [5, 0]]
    geom, _ = read_geometry({"rings": [_ESRI_SQUARE, diamond]})
    assert geom.geom_type == "Polygon" and len(geom.interiors) == 1

    concave = [[10, 5], [7, 8], [2, 8], [2, 2], [7, 2], [4, 4], [4, 6], [7, 6], [10, 5]]
    geom, _ = read_geometry({"rings": [_ESRI_SQUARE, concave]})
    assert geom.geom_type == "Polygon" and len(geom.interiors) == 1

    # Island inside a hole never claims its enclosing hole, and keeps its own hole.
    big_hole = [[2, 2], [8, 2], [8, 8], [2, 8], [2, 2]]
    island = [[3, 3], [3, 7], [7, 7], [7, 3], [3, 3]]
    island_hole = [[4, 4], [6, 4], [6, 6], [4, 6], [4, 4]]
    geom, _ = read_geometry({"rings": [_ESRI_SQUARE, big_hole, island, island_hole]})
    assert geom.geom_type == "MultiPolygon"
    assert [len(p.interiors) for p in geom.geoms] == [1, 1]
    assert geom.geoms[0].area == pytest.approx(100.0 - 36.0)
    assert geom.geoms[1].area == pytest.approx(16.0 - 4.0)

    # Smallest enclosing outer ring wins.
    big = [[-10, -10], [-10, 20], [20, 20], [20, -10], [-10, -10]]
    geom, _ = read_geometry({"rings": [big, _ESRI_SQUARE, _ESRI_HOLE]})
    assert [len(p.interiors) for p in geom.geoms] == [0, 1]


@pytest.mark.parametrize(
    ("ox", "oy", "size"),
    [
        (129.0, 65.0, 1e-6),
        (450000.0, 6500000.0, 0.5),
    ],
)
def test_esri_small_rings_at_large_offsets_keep_winding(
    ox: float, oy: float, size: float
) -> None:
    s3, s2 = 3.0 * size, 2.0 * size
    outer = [[ox, oy], [ox, oy + s3], [ox + s3, oy + s3], [ox + s3, oy], [ox, oy]]
    hole = [
        [ox + size, oy + size],
        [ox + s2, oy + size],
        [ox + s2, oy + s2],
        [ox + size, oy + s2],
        [ox + size, oy + size],
    ]
    geom, _ = read_geometry({"rings": [outer, hole]})
    assert geom.geom_type == "Polygon" and len(geom.interiors) == 1


@pytest.mark.parametrize("multipart", [False, True])
def test_esri_many_holes_share_prepared_shell(
    monkeypatch: pytest.MonkeyPatch, multipart: bool
) -> None:
    shell = [(-120, -50), (-120, 50), (120, 50), (120, -50)]
    shell.extend((x, -50) for x in range(119, -121, -1))
    holes = [
        [(x, 0), (x + 1, 0), (x + 1, 1), (x, 1), (x, 0)] for x in range(-90, 90, 2)
    ]
    rings = [shell, *holes]
    if multipart:
        rings.append([(200, 0), (200, 1), (201, 1), (201, 0), (200, 0)])
    covers = shapely.covers
    prepared = []

    def check_covers(outer: Any, inner: Any, **kwargs: Any) -> Any:
        if np.size(inner) == len(holes):
            prepared.append(bool(np.all(shapely.is_prepared(outer))))
        return covers(outer, inner, **kwargs)

    monkeypatch.setattr(_shapely, "covers", check_covers)
    geom = read_esri_batch([{"rings": rings}], crs=3857).to_shapely()[0]
    assert prepared and all(prepared)
    polygon = geom.geoms[0] if multipart else geom
    assert polygon.is_valid and len(polygon.interiors) == len(holes)
    assert polygon.area == 240 * 100 - len(holes)


def test_esri_dense_overlap_bounds_pairs_and_keeps_smallest_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from geodetic_engine.geodesy import _esri

    # Force both axes to split, including a better owner in the last tree.
    monkeypatch.setattr(_esri, "_MAX_RING_PAIRS", 4)
    query = shapely.STRtree.query
    sizes = []

    def bounded(tree: shapely.STRtree, geometries: Any, **kwargs: Any) -> Any:
        result = query(tree, geometries, **kwargs)
        sizes.append(result.shape[1])
        return result

    monkeypatch.setattr(shapely.STRtree, "query", bounded)
    shells = [
        [(-r, -r), (-r, r), (r, r), (r, -r), (-r, -r)] for r in (20, 18, 16, 14, 12, 10)
    ]
    holes = [[(x, 0), (x + 1, 0), (x + 1, 1), (x, 1), (x, 0)] for x in range(-8, 9, 2)]
    geom, _ = read_geometry({"rings": [*shells, *holes]})
    assert sizes and max(sizes) <= 4
    assert [len(p.interiors) for p in geom.geoms] == [0, 0, 0, 0, 0, len(holes)]
    with pytest.raises(GeometryError, match="ring 6 coincides"):
        read_geometry({"rings": [*shells, shells[-1][::-1]]})


def test_esri_10k_outer_hole_rings_indexed_under_one_second() -> None:
    """Acceptance benchmark: 10,000 outer+hole rings (20,000 rings) in < 1 s."""
    rings: list[list[list[float]]] = []
    for k in range(10_000):
        x = 500_000.0 + float(k * 10)
        rings.append([[x, 0.0], [x, 8.0], [x + 8.0, 8.0], [x + 8.0, 0.0], [x, 0.0]])
        rings.append(
            [
                [x + 2.0, 2.0],
                [x + 6.0, 2.0],
                [x + 6.0, 6.0],
                [x + 2.0, 6.0],
                [x + 2.0, 2.0],
            ]
        )
    geom, crs = read_geometry({"rings": rings, "spatialReference": {"wkid": 23031}})
    assert crs.authority_code == "EPSG:23031"
    assert geom.geom_type == "MultiPolygon"
    assert len(geom.geoms) == 10_000
    assert all(len(p.interiors) == 1 for p in geom.geoms)


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("crs,scale", [(4326, 1.0), (4807, 100 / 90)])
def test_smaller_spherical_cap_with_narrow_excursion(
    sign: int, crs: int, scale: float
) -> None:
    # The long meridional edges contribute no area, but dominate perimeter.
    ring = np.array(
        [(0, 10), (0, -85), (1, -85), (1, 10), (120, 10), (-120, 10)], dtype=float
    )
    ring *= [scale, sign * scale]
    if sign == 1:
        ring = ring[::-1]
    expected = (
        np.array([-180, -85, 180, 90] if sign == 1 else [-180, -90, 180, 85]) * scale
    )
    for rotation in (0, 2):
        rotated = np.roll(ring, rotation, axis=0)
        raw = {"rings": [np.vstack((rotated, rotated[0])).tolist()]}
        polygon, _ = read_geometry(raw, crs=crs)
        batch = read_esri_batch([raw], crs=crs)
        assert polygon.bounds == pytest.approx(expected)
        assert batch.bounds == pytest.approx(expected)
        assert batch.to_shapely()[0].equals(polygon)
        if crs == 4326:
            for path in (rotated, rotated[::-1]):
                assert cut_antimeridian(shapely.Polygon(path)).bounds == pytest.approx(
                    expected
                )


def test_esri_geographic_polar_annulus_and_antimeridian_holes() -> None:
    """Geographic-degree polygons unwrap antimeridian holes and close polar caps."""
    outer_70_cw = [
        [-135.0, 70.0],
        [135.0, 70.0],
        [45.0, 70.0],
        [-45.0, 70.0],
        [-135.0, 70.0],
    ]
    hole_80_ccw = [
        [-180.0, 80.0],
        [-90.0, 80.0],
        [0.0, 80.0],
        [90.0, 80.0],
        [180.0, 80.0],
        [-180.0, 80.0],
    ]
    # Embedded spatialReference — materialized as a valid 70°..80°N annulus.
    geom, crs = read_geometry(
        {"rings": [outer_70_cw, hole_80_ccw], "spatialReference": {"wkid": 4326}}
    )
    assert crs.authority_code == "EPSG:4326"
    assert geom.geom_type == "Polygon" and geom.is_valid
    assert geom.area == pytest.approx(360.0 * 10.0)
    assert geom.contains(shapely.Point(0.0, 75.0))
    assert not geom.contains(shapely.Point(0.0, 85.0))
    # Caller-supplied crs= without embedded spatialReference
    geom_crs, _ = read_geometry({"rings": [outer_70_cw, hole_80_ccw]}, crs="EPSG:4326")
    assert geom_crs.is_valid and geom_crs.area == pytest.approx(360.0 * 10.0)
    # Same-CRS transform_geometry preserves the valid materialized footprint.
    same_tfm = Transformation("EPSG:4326", "EPSG:4326")
    same_res = same_tfm.transform_geometry({"rings": [outer_70_cw, hole_80_ccw]})
    assert same_res.geometry.is_valid
    assert same_res.geometry.area == pytest.approx(360.0 * 10.0)

    # South Pole annulus: CW outer walks east along -70°, CCW hole walks west along -80°.
    south_outer_cw = [
        [-180.0, -70.0],
        [-90.0, -70.0],
        [0.0, -70.0],
        [90.0, -70.0],
        [180.0, -70.0],
        [-180.0, -70.0],
    ]
    south_hole_ccw = [
        [135.0, -80.0],
        [45.0, -80.0],
        [-45.0, -80.0],
        [-135.0, -80.0],
        [135.0, -80.0],
    ]
    south_geom, _ = read_geometry(
        {"rings": [south_outer_cw, south_hole_ccw]}, crs="EPSG:4326"
    )
    assert south_geom.geom_type == "Polygon" and south_geom.is_valid
    assert south_geom.area == pytest.approx(360.0 * 10.0)
    assert south_geom.contains(shapely.Point(0.0, -75.0))
    assert not south_geom.contains(shapely.Point(0.0, -85.0))

    # Antimeridian-crossing hole under every starting-vertex rotation (single & STRtree).
    outer_am = [
        [170.0, 10.0],
        [170.0, 20.0],
        [-170.0, 20.0],
        [-170.0, 10.0],
        [170.0, 10.0],
    ]
    hole_verts = [[175.0, 12.0], [-175.0, 12.0], [-175.0, 18.0], [175.0, 18.0]]
    other_outer = [[0.0, 0.0], [0.0, 5.0], [5.0, 5.0], [5.0, 0.0], [0.0, 0.0]]
    for start in range(len(hole_verts)):
        rotated = hole_verts[start:] + hole_verts[:start] + [hole_verts[start]]
        single, _ = read_geometry({"rings": [outer_am, rotated]}, crs="EPSG:4326")
        assert single.geom_type == "Polygon" and len(single.interiors) == 1
        assert single.is_valid and single.area == pytest.approx(
            20.0 * 10.0 - 10.0 * 6.0
        )
        multi, _ = read_geometry(
            {"rings": [outer_am, other_outer, rotated]}, crs="EPSG:4326"
        )
        assert multi.geom_type == "MultiPolygon" and multi.is_valid
        assert sorted(len(p.interiors) for p in multi.geoms) == [0, 1]

    # Non-polar antimeridian-crossing hole inside a polar cap AND inside a world band.
    polar_hole = [
        [175.0, 75.0],
        [-175.0, 75.0],
        [-175.0, 85.0],
        [175.0, 85.0],
        [175.0, 75.0],
    ]
    polar_with_am_hole, _ = read_geometry(
        {"rings": [outer_70_cw, polar_hole]}, crs="EPSG:4326"
    )
    assert polar_with_am_hole.is_valid
    assert polar_with_am_hole.area == pytest.approx(360.0 * 20.0 - 10.0 * 10.0)
    assert not polar_with_am_hole.contains(shapely.Point(178.0, 80.0))
    assert not polar_with_am_hole.contains(shapely.Point(-178.0, 80.0))

    world_band_cw = [
        [-180.0, -80.0],
        [-180.0, 80.0],
        [180.0, 80.0],
        [180.0, -80.0],
        [-180.0, -80.0],
    ]
    band_geom, _ = read_geometry(
        {"rings": [world_band_cw, [*hole_verts, hole_verts[0]]]}, crs="EPSG:4326"
    )
    assert band_geom.is_valid
    assert band_geom.area == pytest.approx(360.0 * 160.0 - 10.0 * 6.0)
    assert not band_geom.contains(shapely.Point(178.0, 15.0))
    assert not band_geom.contains(shapely.Point(-178.0, 15.0))


def test_esri_projected_and_grad_rings_near_origin_are_not_wrapped() -> None:
    """Non-degree CRSs near (0, 0) keep planar winding without ±180° wrapping."""
    outer = [
        [-100.0, -20.0],
        [-100.0, 20.0],
        [100.0, 20.0],
        [100.0, -20.0],
        [-100.0, -20.0],
    ]
    hole = [[-10.0, -5.0], [10.0, -5.0], [10.0, 5.0], [-10.0, 5.0], [-10.0, -5.0]]
    ed50_grad_wkt = (
        'GEOGCS["ED50_grad",DATUM["European_Datum_1950",'
        'SPHEROID["International 1924",6378388,297]],PRIMEM["Greenwich",0],'
        'UNIT["grad",0.015707963267948967]]'
    )
    for crs in (None, "EPSG:23031", "EPSG:4807", ed50_grad_wkt):
        geom, _ = read_geometry({"rings": [outer, hole]}, crs=crs)
        assert geom.geom_type == "Polygon" and len(geom.interiors) == 1
    paths = [[[0, 0], [200, 0], [0, 0], [-200, 0]]]
    batch = read_esri_batch([{"paths": paths}], crs=ed50_grad_wkt, edges="shortest")
    np.testing.assert_array_equal(batch.coordinates, paths[0])
    coverage = GeographicCoverage(ed50_grad_wkt)
    coverage.add(read_esri_batch([{"points": paths[0][:2]}], crs=ed50_grad_wkt))
    assert coverage.bounds() == (0, 0, 200, 0)


@pytest.mark.parametrize("west,shift", [(0, 0), (170, -360)])
@pytest.mark.parametrize("overhang", [1, 1e-6])
def test_protruding_ring_is_not_a_hole(west: int, shift: int, overhang: float) -> None:
    x = west + shift
    east = x + 10 + overhang
    raw = {
        "rings": [
            [[west, 0], [west, 10], [west + 10, 10], [west + 10, 0], [west, 0]],
            [[x + 8, 2], [east, 2], [east, 4], [x + 8, 4], [x + 8, 2]],
        ]
    }
    with pytest.raises(GeometryError, match="inside no clockwise ring"):
        read_geometry(raw, crs=4326)
    with pytest.raises(GeometryError, match="inside no clockwise ring"):
        read_esri_batch([raw], crs=4326)
    single, _ = read_geometry(raw, crs=4326, esri_rings="lenient")
    batch = read_esri_batch([raw], crs=4326, rings="lenient")
    for geom in (single, batch.to_shapely()[0]):
        assert geom.geom_type == "MultiPolygon"
        assert [part.area for part in geom.geoms] == pytest.approx(
            [100, 4 + 2 * overhang], abs=1e-12
        )


def test_empty_esri_rings_are_skipped() -> None:
    empty = {"rings": [[]]}
    mixed = {"rings": [[], _ESRI_SQUARE, [], _ESRI_HOLE]}
    geom, _ = read_geometry(empty)
    assert geom.geom_type == "Polygon" and geom.is_empty
    moved = Transformation(3857, 3857).transform_geometries([empty, mixed]).geometries
    assert moved[0].geom_type == "Polygon" and moved[0].is_empty
    assert moved[1].area == 96
    assert read_esri_batch([empty]).vertex_count == 0
    batch = read_esri_batch([empty, mixed]).to_shapely()
    assert batch[0] is None and batch[1].equals(moved[1])


def test_world_hole_matching_does_not_clip_invalid_latitudes() -> None:
    raw = {
        "rings": [
            [[-180, -90], [-180, 90], [180, 90], [180, -90], [-180, -90]],
            [[175, 85], [185, 85], [185, 95], [175, 95], [175, 85]],
        ]
    }
    with pytest.raises(GeometryError, match="inside no clockwise ring"):
        read_geometry(raw, crs=4326)
    with pytest.raises(GeometryError, match="inside no clockwise ring"):
        read_esri_batch([raw], crs=4326)
    batch = read_esri_batch([raw], crs=4326, rings="lenient")
    with pytest.raises(CoordinateOutOfRangeError, match="95"):
        batch.transform(Transformation(4326, 3857))


def test_esri_lenient_rings_mode() -> None:
    """Lenient mode promotes unenclosed CCW rings and drops degenerate rings/paths."""
    reversed_square = _ESRI_SQUARE[::-1]
    far_hole = [[50, 50], [52, 50], [52, 52], [50, 52], [50, 50]]

    with pytest.raises(GeometryError, match="inside no clockwise ring"):
        read_geometry({"rings": [reversed_square, _ESRI_HOLE]})
    with pytest.raises(GeometryError, match="not a ring"):
        read_geometry({"rings": [_ESRI_SQUARE, [[0, 0], [1, 1]]]})

    all_ccw, _ = read_geometry(
        {"rings": [reversed_square, _ESRI_HOLE]}, esri_rings="lenient"
    )
    assert all_ccw.geom_type == "MultiPolygon" and len(all_ccw.geoms) == 2

    with_lonely, _ = read_geometry(
        {"rings": [_ESRI_SQUARE, far_hole, [[0, 0], [1, 1]]]}, esri_rings="lenient"
    )
    assert with_lonely.geom_type == "MultiPolygon" and len(with_lonely.geoms) == 2

    line, _ = read_geometry(
        {"paths": [[[0, 0], [1, 1]], [[5, 5]]]}, esri_rings="lenient"
    )
    assert line.geom_type == "LineString" and len(line.coords) == 2

    tfm = Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1613")
    utm_ccw = [
        [450000, 6500000],
        [460000, 6500000],
        [460000, 6510000],
        [450000, 6510000],
        [450000, 6500000],
    ]
    moved = tfm.transform_geometries([{"rings": [utm_ccw]}], esri_rings="lenient")
    assert moved.geometries[0].geom_type == "Polygon"


@pytest.mark.parametrize("has_z", [False, True])
@pytest.mark.parametrize("has_m", [False, True])
@pytest.mark.parametrize("crs", [4326, 3857])
def test_esri_three_position_ring(has_z: bool, has_m: bool, crs: int) -> None:
    def position(x: int, y: int, value: int) -> list[int]:
        return [x, y] + [value] * (has_z + has_m)

    # Closure is determined by XY alone, even if the final Z/M differs.
    ring = [position(0, 0, 1), position(0, 1, 2), position(0, 0, 3)]
    raw = {"rings": [ring], "hasZ": has_z, "hasM": has_m}
    with pytest.raises(GeometryError, match=r"ring 0 .*closed ring needs at least 4"):
        read_geometry(raw, crs=crs)
    with pytest.raises(GeometryError, match=r"geometry 1: ring 0 .*closed ring"):
        read_esri_batch([None, raw], crs=crs)
    single, _ = read_geometry(raw, crs=crs, esri_rings="lenient")
    assert isinstance(single, shapely.Polygon) and single.is_empty
    batch = read_esri_batch([None, raw], crs=crs, rings="lenient")
    assert batch.to_shapely().tolist() == [None, None]

    ring[-1] = position(1, 0, 3)
    triangle, _ = read_geometry(raw, crs=crs)
    assert isinstance(triangle, shapely.Polygon) and triangle.area == 0.5
    assert _same(read_esri_batch([raw], crs=crs).to_shapely()[0], triangle)


@given(st.lists(st.integers(0, 5), max_size=20), st.booleans(), st.booleans())
def test_esri_batch_normalizes_strided_rows_and_owns_offsets(
    counts: list[int], has_z: bool, has_m: bool
) -> None:
    offsets = np.cumsum([0, *counts], dtype=np.int64)
    width = 2 + has_z + has_m
    rows = np.zeros((sum(counts), width * 2))[:, ::2]
    batch = EsriBatch("multipoint", rows, (offsets,), has_z, has_m)
    rows[:] = 1
    offsets[:] = -1
    assert batch.coordinates.flags.c_contiguous and not batch.coordinates.any()
    assert not batch.feature_offsets.flags.writeable
    assert np.diff(batch.feature_offsets).tolist() == counts
    batch.coordinates[:] = 2
    assert np.all(rows == 1)
    with pytest.raises(GeometryError, match="coordinates"):
        EsriBatch("multipoint", rows[:, :-1], batch.offsets, has_z, has_m)


@pytest.mark.parametrize("level", [0, 1, 2])
@pytest.mark.parametrize(
    "bad", [[], [[0, 1]], [0.0, 1.0], [True], [1, 1], [0, 2, 1], [0, 0]]
)
def test_esri_batch_rejects_invalid_offsets(level: int, bad: list[Any]) -> None:
    offsets = [np.array([0, 5]), np.array([0, 1]), np.array([0, 1])]
    offsets[level] = np.array(bad)
    with pytest.raises(GeometryError, match=rf"offsets\[{level}\]"):
        EsriBatch("polygon", np.array(_ESRI_SQUARE), tuple(offsets))


@pytest.mark.parametrize("has_z", [False, True])
@pytest.mark.parametrize("has_m", [False, True])
def test_direct_polygon_batch_requires_xy_closure(has_z: bool, has_m: bool) -> None:
    rows = np.zeros((10, 2 + has_z + has_m))
    rows[:, :2] = [*_ESRI_SQUARE, *_ESRI_HOLE]
    rows[:, 2:] = np.arange(10)[:, None]
    offsets = (np.array([0, 5, 10]), np.array([0, 2]), np.array([0, 1]))
    # Different closing heights or measures do not change XY closure.
    batch = EsriBatch("polygon", rows, offsets, has_z, has_m)
    assert batch.to_shapely()[0].area == 96
    rows[-1, 1] += 1
    with pytest.raises(GeometryError, match="ring 1 must be closed in XY"):
        EsriBatch("polygon", rows, offsets, has_z, has_m)


@pytest.mark.parametrize("crs", [4326, 3857])
@pytest.mark.parametrize(("column", "value"), [(0, np.nan), (1, np.inf)])
def test_batch_bounds_reject_nonfinite_edits(
    crs: int, column: int, value: float
) -> None:
    batch = read_esri_batch([{"points": [[1, 2], [3, 4]]}], crs=crs)
    batch.coordinates[-1, column] = value
    with pytest.raises(GeometryError, match="finite horizontal coordinates"):
        _ = batch.bounds
    with pytest.raises(ValueError, match="finite"):
        EsriBatch.merge_bounds([(1, 2, 3, 4), (value, 2, 3, 4)], crs=crs)


@pytest.mark.parametrize("key", ["points", "paths", "rings"])
@pytest.mark.parametrize("flag", ["hasZ", "hasM"])
def test_empty_features_do_not_set_batch_dimensions(key: str, flag: str) -> None:
    points = [[0, 0, 1], [0, 1, 2], [1, 0, 3], [0, 0, 1]]
    feature = {key: points if key == "points" else [points], flag: True}
    other = "hasZ" if flag == "hasM" else "hasM"
    batch = read_esri_batch([{key: []}, feature, {key: [], other: True}])
    assert (batch.has_z, batch.has_m) == (flag == "hasZ", flag == "hasM")
    assert np.diff(batch.feature_offsets)[[0, 2]].tolist() == [0, 0]
    empty = read_esri_batch([{key: []}, {key: [], flag: True}])
    assert (empty.has_z, empty.has_m) == (batch.has_z, batch.has_m)
    with pytest.raises(GeometryError, match="different Z/M"):
        read_esri_batch([feature, {key: feature[key], other: True}])


def test_esri_batch_rejects_invalid_layout() -> None:
    rows = np.zeros((2, 2))
    offsets = (np.array([0, 2]),)
    with pytest.raises(GeometryError, match="kind"):
        EsriBatch("unknown", rows, offsets)  # type: ignore[arg-type]
    with pytest.raises(GeometryError, match="booleans"):
        EsriBatch("multipoint", rows, offsets, has_z=0)  # type: ignore[arg-type]
    with pytest.raises(GeometryError, match="booleans"):
        EsriBatch("multipoint", rows, offsets, has_m=None)  # type: ignore[arg-type]
    with pytest.raises(GeometryError, match="levels"):
        EsriBatch("polyline", rows, offsets)
    with pytest.raises(GeometryError, match="one vertex"):
        EsriBatch("point", rows, offsets)
    with pytest.raises(GeometryError, match="spans"):
        EsriBatch("polyline", rows, (np.array([0, 1, 2]), *offsets))


def test_read_esri_batch_and_transform() -> None:
    """Ragged EsriBatch parses, transforms without per-feature Shapely, and converts."""
    tfm = Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1613")

    # Points with None and NaN empty entries
    pts = read_esri_batch(
        [
            {"x": 450000.0, "y": 6500000.0, "spatialReference": {"wkid": 23031}},
            None,
            {"x": "NaN", "y": 1.0, "spatialReference": {"wkid": 23031}},
            {"x": 460000.0, "y": 6510000.0, "spatialReference": {"wkid": 23031}},
        ]
    )
    assert isinstance(pts, EsriBatch)
    assert pts.kind == "point" and pts.feature_count == 4 and pts.vertex_count == 2
    assert pts.bounds == (450000.0, 6500000.0, 460000.0, 6510000.0)
    assert read_esri_batch([None, {"x": None}], kind="point").bounds is None
    assert pts.crs.authority_code == "EPSG:23031"
    moved_pts = pts.transform(tfm)
    assert moved_pts.within_area_of_use is True
    assert moved_pts.crs.authority_code == "EPSG:4326"
    shapely_pts = moved_pts.to_shapely()
    assert shapely_pts[1] is None and shapely_pts[2] is None
    assert 2.0 < shapely_pts[0].x < 2.2 and 58.6 < shapely_pts[0].y < 58.7

    # Polygons with holes, empty features, and lenient mode
    outer = [
        [450000, 6500000],
        [450000, 6510000],
        [460000, 6510000],
        [460000, 6500000],
        [450000, 6500000],
    ]
    hole = [
        [452000, 6502000],
        [456000, 6502000],
        [456000, 6506000],
        [452000, 6506000],
        [452000, 6502000],
    ]
    island = [
        [453000, 6503000],
        [453000, 6504000],
        [454000, 6504000],
        [454000, 6503000],
        [453000, 6503000],
    ]
    polys = read_esri_batch(
        [
            {"rings": [outer, hole, island]},
            None,
            {"rings": [outer[::-1]]},
            {"rings": []},
        ],
        crs="EPSG:23031",
        rings="lenient",
    )
    assert polys.kind == "polygon" and polys.feature_count == 4
    moved_polys = polys.transform(tfm)
    assert moved_polys.within_area_of_use is True
    geoms = moved_polys.to_shapely()
    assert geoms[0].geom_type == "MultiPolygon" and len(geoms[0].geoms) == 2
    assert len(geoms[0].geoms[0].interiors) == 1
    assert geoms[1] is None and geoms[3] is None
    assert geoms[2].geom_type == "Polygon"

    # Polylines with M values carry M unchanged through transform
    lines = read_esri_batch(
        [{"paths": [[[450000, 6500000, 10.0], [460000, 6510000, 20.0]]], "hasM": True}],
        crs="EPSG:23031",
    )
    moved_lines = lines.transform(tfm)
    np.testing.assert_array_equal(moved_lines.coordinates[:, 2], [10.0, 20.0])
    assert shapely.has_m(moved_lines.to_shapely()[0])

    # CRS conflict raises GeometryError
    with pytest.raises(GeometryError, match="not crs"):
        read_esri_batch(
            [{"x": 1, "y": 2, "spatialReference": {"wkid": 4326}}], crs="EPSG:23031"
        )
    with pytest.raises(GeometryError, match="expected point"):
        read_esri_batch([{"x": 1, "y": 2}, {"paths": [[[0, 0], [1, 1]]]}])


def test_esri_polar_hole_cyclic_rotations_in_single_and_batch() -> None:
    """Every cyclic rotation of a polar hole (including seam off closing edge) stays a hole."""
    outer_70_cw = [
        [-135.0, 70.0],
        [135.0, 70.0],
        [45.0, 70.0],
        [-45.0, 70.0],
        [-135.0, 70.0],
    ]
    hole_verts = [
        [-180.0, 80.0],
        [-90.0, 80.0],
        [0.0, 80.0],
        [90.0, 80.0],
        [180.0, 80.0],
    ]
    for start in range(len(hole_verts)):
        rotated = [*hole_verts[start:], *hole_verts[:start], hole_verts[start]]
        single, _ = read_geometry({"rings": [outer_70_cw, rotated]}, crs="EPSG:4326")
        assert single.geom_type == "Polygon" and single.is_valid
        assert single.area == pytest.approx(360.0 * 10.0)
        batch = read_esri_batch([{"rings": [outer_70_cw, rotated]}], crs="EPSG:4326")
        geom = batch.to_shapely()[0]
        assert geom.geom_type == "Polygon" and geom.is_valid
        assert geom.area == pytest.approx(360.0 * 10.0)


def test_esri_wide_planar_degree_polygon_keeps_winding_and_holes() -> None:
    """Wide planar geographic boxes ([-100..100]) stay exteriors with their holes."""
    wide_cw = [
        [-100.0, -20.0],
        [-100.0, 20.0],
        [100.0, 20.0],
        [100.0, -20.0],
        [-100.0, -20.0],
    ]
    hole_ccw = [
        [-10.0, -5.0],
        [10.0, -5.0],
        [10.0, 5.0],
        [-10.0, 5.0],
        [-10.0, -5.0],
    ]
    for mode in ("strict", "lenient"):
        alone, _ = read_geometry({"rings": [wide_cw]}, crs="EPSG:4326", esri_rings=mode)
        assert alone.geom_type == "Polygon" and len(alone.interiors) == 0

        with_hole, _ = read_geometry(
            {"rings": [wide_cw, hole_ccw]}, crs="EPSG:4326", esri_rings=mode
        )
        assert with_hole.geom_type == "Polygon" and len(with_hole.interiors) == 1

        batch = read_esri_batch(
            [{"rings": [wide_cw]}, {"rings": [wide_cw, hole_ccw]}],
            crs="EPSG:4326",
            rings=mode,
        )
        geoms = batch.to_shapely()
        assert geoms[0].geom_type == "Polygon" and len(geoms[0].interiors) == 0
        assert geoms[1].geom_type == "Polygon" and len(geoms[1].interiors) == 1


def test_esri_geographic_write_and_reread_round_trip() -> None:
    """Geographic Esri export uses consistent geographic winding (2D and M)."""
    outer_am = [
        [170.0, 10.0],
        [170.0, 20.0],
        [-170.0, 20.0],
        [-170.0, 10.0],
        [170.0, 10.0],
    ]
    hole_am = [
        [175.0, 12.0],
        [-175.0, 12.0],
        [-175.0, 18.0],
        [175.0, 18.0],
        [175.0, 12.0],
    ]
    for raw in (
        {"rings": [outer_am]},
        {"rings": [outer_am, hole_am]},
        {
            "rings": [
                [[*p, 1.0] for p in outer_am],
                [[*p, 2.0] for p in hole_am],
            ],
            "hasM": True,
        },
    ):
        geom, _ = read_geometry(raw, crs="EPSG:4326")
        written = write_geometry(geom, "esrijson", crs="EPSG:4326")
        reread, crs = read_geometry(written)
        assert crs.authority_code == "EPSG:4326"
        assert _same(reread, geom)
        # Circular bounds stay 20° across the dateline (never flipped to 340°).
        assert read_esri_batch([written]).bounds == pytest.approx(
            (170.0, 10.0, -170.0, 20.0)
        )


@pytest.mark.parametrize(
    "hole_open",
    [
        # Backtracks across 180° (touches seam at 70°N and crosses at 80°N).
        [
            [0.0, 70.0],
            [90.0, 70.0],
            [180.0, 70.0],
            [90.0, 75.0],
            [180.0, 80.0],
            [-90.0, 80.0],
        ],
        # Backtracks strictly across ±180° into two clipped pieces.
        [
            [0.0, 70.0],
            [120.0, 70.0],
            [-160.0, 70.0],
            [150.0, 75.0],
            [-160.0, 80.0],
            [-90.0, 80.0],
        ],
    ],
)
def test_esri_backtracking_polar_hole_stays_hole_under_every_rotation(
    hole_open: list[list[float]],
) -> None:
    """Backtracking polar holes clip periodically into [-180, 180] without overhangs."""
    outer_60_cw = [
        [0.0, 60.0],
        [-90.0, 60.0],
        [-180.0, 60.0],
        [90.0, 60.0],
        [0.0, 60.0],
    ]
    first_area: float | None = None
    for start in range(len(hole_open)):
        rotated = [*hole_open[start:], *hole_open[:start], hole_open[start]]
        geom, _ = read_geometry({"rings": [outer_60_cw, rotated]}, crs="EPSG:4326")
        assert geom.is_valid and geom.area > 0.0
        assert geom.contains(shapely.Point(0.0, 65.0))
        assert not geom.contains(shapely.Point(0.0, 85.0))
        if first_area is None:
            first_area = geom.area
        else:
            assert geom.area == pytest.approx(first_area)
        batch = read_esri_batch([{"rings": [outer_60_cw, rotated]}], crs="EPSG:4326")
        b_geom = batch.to_shapely()[0]
        assert b_geom.is_valid and b_geom.area == pytest.approx(first_area)
        written = write_geometry(geom, "esrijson", crs="EPSG:4326")
        reread, _ = read_geometry(written)
        assert reread.is_valid and bool(shapely.equals(reread, geom))

    # Backtracking polar outer cap with a hole inside its clipped lobe vs. outside bay.
    outer_bt_open = [
        [0.0, 60.0],
        [-90.0, 60.0],
        [-160.0, 80.0],
        [150.0, 75.0],
        [-160.0, 70.0],
        [120.0, 60.0],
    ]
    lobe_hole = [
        [168.0, 71.5],
        [172.0, 71.5],
        [172.0, 72.5],
        [168.0, 72.5],
        [168.0, 71.5],
    ]
    bay_hole = [
        [-175.0, 71.0],
        [-165.0, 71.0],
        [-165.0, 73.0],
        [-175.0, 73.0],
        [-175.0, 71.0],
    ]
    for start in range(len(outer_bt_open)):
        rot_outer = [
            *outer_bt_open[start:],
            *outer_bt_open[:start],
            outer_bt_open[start],
        ]
        inside, _ = read_geometry({"rings": [rot_outer, lobe_hole]}, crs="EPSG:4326")
        assert inside.is_valid
        assert sum(len(p.interiors) for p in shapely.get_parts(inside)) == 1
        assert not inside.contains(shapely.Point(170.0, 72.0))
        with pytest.raises(GeometryError, match="inside no clockwise ring"):
            read_geometry({"rings": [rot_outer, bay_hole]}, crs="EPSG:4326")


def test_esri_point_missing_y_and_mixed_bool_coords_rejected() -> None:
    """Valid x with missing/null y raises GeometryError; bools mixed with numbers fail."""
    for bad_point in ({"x": 5.0}, {"x": 5.0, "y": None}, {"x": 5.0, "y": "NaN"}):
        with pytest.raises(GeometryError):
            read_geometry(bad_point)
        with pytest.raises(GeometryError):
            read_esri_batch([bad_point])

    # Null x remains an empty point in both single and batch readers.
    empty_pt, _ = read_geometry({"x": None, "y": 5.0})
    assert empty_pt.is_empty and empty_pt.geom_type == "Point"
    empty_batch = read_esri_batch([{"x": None, "y": 5.0}])
    assert empty_batch.to_shapely()[0] is None

    # Booleans mixed with numbers must not coerce through np.asarray.
    for bad_coords in (
        {"points": [[True, 2.0]]},
        {"points": [[np.bool_(False), 2.0]]},
        {"paths": [[[0.0, 0.0], [True, 1.0]]]},
        {"rings": [[[0.0, 0.0], [1.0, 0.0], [1.0, True], [0.0, 0.0]]]},
    ):
        with pytest.raises(GeometryError, match="not a number"):
            read_geometry(bad_coords)
        with pytest.raises(GeometryError, match="not a number"):
            read_esri_batch([bad_coords])


@pytest.mark.parametrize(
    "geometry",
    [
        shapely.MultiPoint([(1, 2), (3, 4, 5)]),
        shapely.MultiLineString([[(1, 2), (2, 3)], [(4, 5, 6), (7, 8, 9)]]),
        shapely.from_wkt("POLYGON M ((0 0 1, 0 1 NaN, 1 0 3, 0 0 1))"),
        shapely.from_wkt("POLYGON Z ((0 0 1, 0 1 NaN, 1 0 3, 0 0 1))"),
    ],
)
def test_esri_output_cannot_encode_nonfinite_ordinates(
    geometry: shapely.Geometry,
) -> None:
    with pytest.raises(GeometryError, match="finite coordinates"):
        write_geometry(geometry, "esrijson")


def test_esri_measured_multilinestring_drops_empty_parts() -> None:
    """Measured MultiLineString skips empty parts so Esri JSON round-trips strictly."""
    mlm = shapely.from_wkt("MULTILINESTRING M ((0 0 1, 1 1 2), EMPTY, (2 2 3, 3 3 4))")
    written = write_geometry(mlm, "esrijson")
    assert written["paths"] == [
        [[0.0, 0.0, 1.0], [1.0, 1.0, 2.0]],
        [[2.0, 2.0, 3.0], [3.0, 3.0, 4.0]],
    ]
    reread, _ = read_geometry(written)
    assert reread.geom_type == "MultiLineString" and len(reread.geoms) == 2


def test_esri_mixed_wide_planar_dateline_and_polar_multipart() -> None:
    """Per-component winding handles wide planar, dateline, and polar parts together."""
    wide_outer = [
        [-100.0, -20.0],
        [-100.0, 20.0],
        [100.0, 20.0],
        [100.0, -20.0],
        [-100.0, -20.0],
    ]
    wide_hole = [
        [-10.0, -5.0],
        [10.0, -5.0],
        [10.0, 5.0],
        [-10.0, 5.0],
        [-10.0, -5.0],
    ]
    am_outer = [
        [170.0, 30.0],
        [170.0, 40.0],
        [-170.0, 40.0],
        [-170.0, 30.0],
        [170.0, 30.0],
    ]
    am_hole = [
        [175.0, 32.0],
        [-175.0, 32.0],
        [-175.0, 38.0],
        [175.0, 38.0],
        [175.0, 32.0],
    ]
    polar_outer = [
        [-135.0, 70.0],
        [135.0, 70.0],
        [45.0, 70.0],
        [-45.0, 70.0],
        [-135.0, 70.0],
    ]
    polar_hole = [
        [-180.0, 80.0],
        [-90.0, 80.0],
        [0.0, 80.0],
        [90.0, 80.0],
        [180.0, 80.0],
        [-180.0, 80.0],
    ]

    # Single wide planar polygon with central hole round-trips in 2D and M.
    wide_poly = shapely.Polygon(wide_outer, [wide_hole])
    written_wide = write_geometry(wide_poly, "esrijson", crs="EPSG:4326")
    reread_wide, _ = read_geometry(written_wide)
    assert reread_wide.geom_type == "Polygon" and len(reread_wide.interiors) == 1
    assert _same(reread_wide, wide_poly)

    wide_m = shapely.from_wkt(
        "POLYGON M ((-100 -20 1, -100 20 1, 100 20 1, 100 -20 1, -100 -20 1), "
        "(-10 -5 2, 10 -5 2, 10 5 2, -10 5 2, -10 -5 2))"
    )
    written_wide_m = write_geometry(wide_m, "esrijson", crs="EPSG:4326")
    reread_wide_m, _ = read_geometry(written_wide_m)
    assert reread_wide_m.geom_type == "Polygon" and len(reread_wide_m.interiors) == 1

    # Mixed multipart: wide planar + dateline (with holes) + polar annulus.
    wide_area = 200.0 * 40.0
    wide_hole_area = 20.0 * 10.0
    am_area = 20.0 * 10.0
    am_hole_area = 10.0 * 6.0
    polar_ann_area = 360.0 * 10.0
    for rings, expected_parts, expected_area in (
        ([wide_outer, am_outer], 2, wide_area + am_area),
        (
            [wide_outer, wide_hole, am_outer, am_hole],
            2,
            (wide_area - wide_hole_area) + (am_area - am_hole_area),
        ),
        (
            [wide_outer, wide_hole, polar_outer, polar_hole],
            2,
            (wide_area - wide_hole_area) + polar_ann_area,
        ),
        (
            [wide_outer, wide_hole, am_outer, am_hole, polar_outer, polar_hole],
            3,
            (wide_area - wide_hole_area) + (am_area - am_hole_area) + polar_ann_area,
        ),
    ):
        raw = {"rings": rings}
        geom, _ = read_geometry(raw, crs="EPSG:4326")
        assert geom.geom_type == "MultiPolygon" and geom.is_valid
        assert len(geom.geoms) == expected_parts
        assert geom.area == pytest.approx(expected_area)

        batch = read_esri_batch([raw], crs="EPSG:4326")
        b_geom = batch.to_shapely()[0]
        assert b_geom.geom_type == "MultiPolygon" and b_geom.is_valid
        assert len(b_geom.geoms) == expected_parts
        assert b_geom.area == pytest.approx(expected_area)

        written = write_geometry(geom, "esrijson", crs="EPSG:4326")
        reread, _ = read_geometry(written)
        assert reread.is_valid and bool(shapely.equals(reread, geom))


def test_esri_batch_geographic_circular_and_polar_bounds() -> None:
    """EsriBatch.bounds and merge_bounds compute circular spans and polar caps."""
    from geodetic_engine.geodesy import available_operations

    # Antimeridian-crossing geographic points yield tight (west > east) span.
    pts = read_esri_batch(
        [{"x": 179.0, "y": -18.0}, {"x": -179.5, "y": -16.0}], crs="EPSG:4326"
    )
    assert pts.bounds == pytest.approx((179.0, -18.0, -179.5, -16.0))
    # Fiji EPSG:4720 -> EPSG:4326 selects regional operation using batch.bounds.
    fiji_pts = read_esri_batch(
        [{"x": 178.0, "y": -18.0}, {"x": -179.5, "y": -16.5}], crs="EPSG:4720"
    )
    assert fiji_pts.bounds == pytest.approx((178.0, -18.0, -179.5, -16.5))
    ops = available_operations(
        "EPSG:4720", "EPSG:4326", allow_ballpark=False, extent=fiji_pts.bounds
    )
    assert any(op.authority_code == "EPSG:15876" for op in ops)

    # Straight paths keep the long edge; explicit unwrapped paths cross the seam.
    line = read_esri_batch(
        [{"paths": [[[175.0, 10.0], [-175.0, 12.0]]]}], crs="EPSG:4326"
    )
    assert line.bounds == pytest.approx((-175.0, 10.0, 175.0, 12.0))
    narrow = read_esri_batch([{"paths": [[[175, 10], [185, 12]]]}], crs=4326)
    assert narrow.bounds == (175, 10, -175, 12)

    am_poly = read_esri_batch(
        [
            {
                "rings": [
                    [
                        [170.0, 10.0],
                        [170.0, 20.0],
                        [-170.0, 20.0],
                        [-170.0, 10.0],
                        [170.0, 10.0],
                    ]
                ]
            }
        ],
        crs="EPSG:4326",
    )
    assert am_poly.bounds == pytest.approx((170.0, 10.0, -170.0, 20.0))

    wide_planar = read_esri_batch(
        [
            {
                "rings": [
                    [
                        [-100.0, -20.0],
                        [-100.0, 20.0],
                        [100.0, 20.0],
                        [100.0, -20.0],
                        [-100.0, -20.0],
                    ],
                    [
                        [-10.0, -5.0],
                        [10.0, -5.0],
                        [10.0, 5.0],
                        [-10.0, 5.0],
                        [-10.0, -5.0],
                    ],
                ]
            }
        ],
        crs="EPSG:4326",
    )
    assert wide_planar.bounds == pytest.approx((-100.0, -20.0, 100.0, 20.0))

    # North and south polar caps expand to ±90°; a polar annulus does not.
    north_cap = [
        [-135.0, 70.0],
        [135.0, 70.0],
        [45.0, 70.0],
        [-45.0, 70.0],
        [-135.0, 70.0],
    ]
    north_hole = [
        [-180.0, 80.0],
        [-90.0, 80.0],
        [0.0, 80.0],
        [90.0, 80.0],
        [180.0, 80.0],
        [-180.0, 80.0],
    ]
    south_cap = [
        [-135.0, -70.0],
        [-45.0, -70.0],
        [45.0, -70.0],
        [135.0, -70.0],
        [-135.0, -70.0],
    ]
    assert read_esri_batch([{"rings": [north_cap]}], crs="EPSG:4326").bounds == (
        pytest.approx((-180.0, 70.0, 180.0, 90.0))
    )
    assert read_esri_batch([{"rings": [south_cap]}], crs="EPSG:4326").bounds == (
        pytest.approx((-180.0, -90.0, 180.0, -70.0))
    )
    assert read_esri_batch(
        [{"rings": [north_cap, north_hole]}], crs="EPSG:4326"
    ).bounds == pytest.approx((-180.0, 70.0, 180.0, 80.0))

    # Paged merge_bounds across antimeridian pages (degrees, grads, projected, empty).
    p1 = read_esri_batch(
        [{"x": 178.0, "y": 60.0}, {"x": 179.5, "y": 61.0}], crs="EPSG:4326"
    )
    p2 = read_esri_batch(
        [{"x": -179.5, "y": 60.5}, {"x": -178.0, "y": 62.0}], crs="EPSG:4326"
    )
    assert EsriBatch.merge_bounds([p1.bounds, None, p2.bounds], crs="EPSG:4326") == (
        pytest.approx((178.0, 60.0, -178.0, 62.0))
    )
    assert EsriBatch.merge_bounds(
        [(198.0, 50.0, 199.0, 51.0), (-199.0, 50.5, -198.0, 52.0)], crs="EPSG:4807"
    ) == pytest.approx((198.0, 50.0, -198.0, 52.0))
    assert EsriBatch.merge_bounds(
        [
            (450000.0, 6500000.0, 460000.0, 6510000.0),
            (455000.0, 6490000.0, 470000.0, 6520000.0),
        ],
        crs="EPSG:23031",
    ) == pytest.approx((450000.0, 6490000.0, 470000.0, 6520000.0))
    assert EsriBatch.merge_bounds([None], crs="EPSG:4326") is None
    with pytest.raises(ValueError, match="4-tuple"):
        EsriBatch.merge_bounds([(0.0, 1.0, 2.0)], crs="EPSG:4326")  # type: ignore[list-item]
    with pytest.raises(ValueError, match="booleans"):
        EsriBatch.merge_bounds([(True, 0.0, 1.0, 1.0)], crs="EPSG:4326")

    # Full-world polyline reports a full [-180, 180] span rather than collapsing.
    world_line = read_esri_batch(
        [{"paths": [[[-180.0, -18.0], [180.0, -18.0]]]}], crs="EPSG:4326"
    )
    assert world_line.bounds == pytest.approx((-180.0, -18.0, 180.0, -18.0))


def test_esri_empty_path_members_and_empty_batch_width_validation() -> None:
    """Empty path members are skipped strictly; empty batch transform checks width."""
    geom, _ = read_geometry({"paths": [[], [[0.0, 0.0], [1.0, 1.0]]]})
    assert geom.geom_type == "LineString" and not geom.is_empty
    all_empty, _ = read_geometry({"paths": [[], []]})
    assert all_empty.is_empty and all_empty.geom_type == "LineString"

    batch = read_esri_batch(
        [{"paths": [[], [[0.0, 0.0], [1.0, 1.0]]]}, {"paths": [[]]}]
    )
    parts = batch.to_shapely()
    assert parts[0].geom_type == "LineString" and parts[1] is None

    # Empty XYZ multipoint transformed to a 1-axis vertical CRS raises
    # GeometryError just like a non-empty batch.
    empty_xyz = read_esri_batch([{"points": [], "hasZ": True}], crs="EPSG:4979")
    to_vertical = Transformation("EPSG:4979", "EPSG:3855", operation="EPSG:3858")
    with pytest.raises(GeometryError, match="not a geometry"):
        empty_xyz.transform(to_vertical)


def test_esri_wide_box_export_winding_and_many_dateline_pairs() -> None:
    """Wide planar boxes preserve planar CW export; many dateline pairs scale cleanly."""
    from geodetic_engine.geodesy._esri import _signed_areas2

    wide = shapely.box(-100.0, -20.0, 100.0, 20.0)
    # Without a geographic CRS, planar export always orients CCW boxes CW.
    written_plain = write_geometry(wide, "esrijson")
    ring_plain = np.asarray(written_plain["rings"][0], dtype=np.float64)
    assert (
        float(
            _signed_areas2(ring_plain, np.array([0, len(ring_plain)], dtype=np.int64))[
                0
            ]
        )
        < 0.0
    )
    # With EPSG:4326, both CCW and CW wide planar boxes emit clockwise exteriors
    # and preserve their exact 8000 deg^2 (-100..100) footprint independently of
    # input winding.
    for variant in (wide, shapely.orient_polygons(wide, exterior_cw=True)):
        written_w = write_geometry(variant, "esrijson", crs="EPSG:4326")
        ring_w = np.asarray(written_w["rings"][0], dtype=np.float64)
        assert (
            float(_signed_areas2(ring_w, np.array([0, len(ring_w)], dtype=np.int64))[0])
            < 0.0
        )
        reread_w, _ = read_geometry(written_w)
        assert reread_w.is_valid and reread_w.area == pytest.approx(8000.0)
        assert read_esri_batch([written_w]).bounds == pytest.approx(
            (-100.0, -20.0, 100.0, 20.0)
        )
    wide_holed = wide.difference(shapely.box(-10.0, -5.0, 10.0, 5.0))
    written_holed = write_geometry(wide_holed, "esrijson", crs="EPSG:4326")
    ring_h = np.asarray(written_holed["rings"][0], dtype=np.float64)
    assert (
        float(_signed_areas2(ring_h, np.array([0, len(ring_h)], dtype=np.int64))[0])
        < 0.0
    )
    assert read_esri_batch([written_holed]).bounds == pytest.approx(
        (-100.0, -20.0, 100.0, 20.0)
    )

    # 300 disjoint dateline outer+hole pairs classify and pair via STRtree.
    rings: list[list[list[float]]] = []
    for i in range(300):
        lat0 = -60.0 + i * 0.4
        lat1 = lat0 + 0.3
        h0 = lat0 + 0.05
        h1 = lat1 - 0.05
        rings.append(
            [
                [170.0, lat0],
                [170.0, lat1],
                [-170.0, lat1],
                [-170.0, lat0],
                [170.0, lat0],
            ]
        )
        rings.append(
            [
                [175.0, h0],
                [-175.0, h0],
                [-175.0, h1],
                [175.0, h1],
                [175.0, h0],
            ]
        )
    mp, _ = read_geometry({"rings": rings}, crs="EPSG:4326")
    assert mp.geom_type == "MultiPolygon" and len(mp.geoms) == 300
    assert all(len(p.interiors) == 1 for p in mp.geoms)


def test_esri_axis_order_crs_normalizes_before_polar_ring_classification() -> None:
    """Latitude-first EPSG:4326 preserves file-plane CW/CCW for planar & polar rings."""
    from geodetic_engine.geodesy._esri import _signed_areas2

    # Previously exported latitude-first CW square remains readable & round-trips CW.
    legacy_sq = {
        "rings": [
            [[60.0, 10.0], [60.0, 11.0], [61.0, 11.0], [61.0, 10.0], [60.0, 10.0]]
        ],
        "spatialReference": {"wkid": 4326},
    }
    sq_geom, _ = read_geometry(legacy_sq, axis_order="crs")
    assert sq_geom.geom_type == "Polygon" and sq_geom.is_valid
    assert sq_geom.bounds == pytest.approx((10.0, 60.0, 11.0, 61.0))
    sq_written = write_geometry(sq_geom, "esrijson", crs="EPSG:4326", axis_order="crs")
    sq_ring = np.asarray(sq_written["rings"][0], dtype=np.float64)
    # File-plane winding stays CW (negative signed area).
    assert (
        float(_signed_areas2(sq_ring, np.array([0, len(sq_ring)], dtype=np.int64))[0])
        < 0.0
    )
    sq_reread, _ = read_geometry(sq_written, axis_order="crs")
    assert bool(shapely.equals(sq_reread, sq_geom))

    # File-plane CW polar outer + file-plane CCW polar hole in (lat, lon) order.
    outer_lat_lon = [
        [70.0, -135.0],
        [70.0, -45.0],
        [70.0, 45.0],
        [70.0, 135.0],
        [70.0, -135.0],
    ]
    hole_lat_lon = [
        [80.0, 180.0],
        [80.0, 90.0],
        [80.0, 0.0],
        [80.0, -90.0],
        [80.0, -180.0],
        [80.0, 180.0],
    ]
    raw = {"rings": [outer_lat_lon, hole_lat_lon], "spatialReference": {"wkid": 4326}}
    geom, crs = read_geometry(raw, axis_order="crs")
    assert crs.authority_code == "EPSG:4326"
    assert geom.geom_type == "Polygon" and geom.is_valid
    assert geom.area == pytest.approx(360.0 * 10.0)
    assert geom.contains(shapely.Point(0.0, 75.0))
    assert not geom.contains(shapely.Point(0.0, 85.0))

    # Round-trip write_geometry(..., axis_order="crs") -> read_geometry(..., axis_order="crs").
    written = write_geometry(geom, "esrijson", crs="EPSG:4326", axis_order="crs")
    reread, _ = read_geometry(written, axis_order="crs")
    assert reread.is_valid and bool(shapely.equals(reread, geom))

    # Transformation readers normalize Esri coordinates before ring classification too.
    tfm = Transformation("EPSG:4326", "EPSG:4326")
    one = tfm.transform_geometry(raw, axis_order="crs")
    assert one.geometry.geom_type == "Polygon" and one.geometry.is_valid
    assert one.geometry.area == pytest.approx(360.0 * 10.0)
    many = tfm.transform_geometries([raw], axis_order="crs")
    assert many.geometries[0].geom_type == "Polygon" and many.geometries[0].is_valid
    assert many.geometries[0].area == pytest.approx(360.0 * 10.0)


def test_esri_polar_cap_seam_hole_alongside_wide_planar_and_huge_ring_bound() -> None:
    """Polar cap + seam hole pairs cleanly beside a wide planar box; huge rings stay bounded."""
    cap_5_cw = [
        [-180.0, 5.0],
        [90.0, 5.0],
        [0.0, 5.0],
        [-90.0, 5.0],
        [-180.0, 5.0],
    ]
    seam_hole = [
        [170.0, 50.0],
        [-170.0, 50.0],
        [-170.0, 60.0],
        [170.0, 60.0],
        [170.0, 50.0],
    ]
    wide_outer = [
        [-100.0, -20.0],
        [-100.0, 20.0],
        [100.0, 20.0],
        [100.0, -20.0],
        [-100.0, -20.0],
    ]
    wide_hole = [
        [-10.0, -5.0],
        [10.0, -5.0],
        [10.0, 5.0],
        [-10.0, 5.0],
        [-10.0, -5.0],
    ]
    raw = {"rings": [cap_5_cw, seam_hole, wide_outer, wide_hole]}
    expected_area = (360.0 * 85.0 - 20.0 * 10.0) + (200.0 * 40.0 - 20.0 * 10.0)
    geom, _ = read_geometry(raw, crs="EPSG:4326")
    assert geom.geom_type == "MultiPolygon" and len(geom.geoms) == 2
    assert all(p.is_valid for p in geom.geoms)
    assert sum(p.area for p in geom.geoms) == pytest.approx(expected_area)
    batch = read_esri_batch([raw], crs="EPSG:4326").to_shapely()[0]
    assert batch.geom_type == "MultiPolygon" and len(batch.geoms) == 2
    assert all(p.is_valid for p in batch.geoms)
    assert sum(p.area for p in batch.geoms) == pytest.approx(expected_area)

    # A malformed +/-1e10° ring beside a polar cap must never spin in _wrap_polygon_to_world.
    huge_cw = [
        [-1e10, -20.0],
        [-1e10, 20.0],
        [1e10, 20.0],
        [1e10, -20.0],
        [-1e10, -20.0],
    ]
    mp, _ = read_geometry({"rings": [cap_5_cw, huge_cw]}, crs="EPSG:4326")
    assert mp.geom_type == "MultiPolygon" and len(mp.geoms) == 2


def test_esri_world_shell_hole_island_and_batch_edge_cases() -> None:
    """World shell + hole + wide CW island stays 2 parts; batch mutation/empty Z/M & CRS84."""
    world_cw = [
        [-180.0, -80.0],
        [-180.0, 80.0],
        [180.0, 80.0],
        [180.0, -80.0],
        [-180.0, -80.0],
    ]
    hole_ccw = [
        [-150.0, -60.0],
        [150.0, -60.0],
        [150.0, 60.0],
        [-150.0, 60.0],
        [-150.0, -60.0],
    ]
    island_cw = [
        [-100.0, -20.0],
        [-100.0, 20.0],
        [100.0, 20.0],
        [100.0, -20.0],
        [-100.0, -20.0],
    ]
    raw = {"rings": [world_cw, hole_ccw, island_cw]}
    geom, _ = read_geometry(raw, crs="EPSG:4326")
    assert geom.geom_type == "MultiPolygon" and len(geom.geoms) == 2
    assert sorted(len(p.interiors) for p in geom.geoms) == [0, 1]
    batch_geom = read_esri_batch([raw], crs="EPSG:4326").to_shapely()[0]
    assert batch_geom.geom_type == "MultiPolygon" and len(batch_geom.geoms) == 2
    assert sorted(len(p.interiors) for p in batch_geom.geoms) == [0, 1]

    # Write/read round-trip preserves the 300° planar hole and the separate island.
    written_world = write_geometry(geom, "esrijson", crs="EPSG:4326")
    reread_world, _ = read_geometry(written_world)
    assert reread_world.geom_type == "MultiPolygon" and len(reread_world.geoms) == 2
    assert sorted(len(p.interiors) for p in reread_world.geoms) == [0, 1]
    assert _same(reread_world, geom)
    batch_reread = read_esri_batch([written_world]).to_shapely()[0]
    assert batch_reread.geom_type == "MultiPolygon" and len(batch_reread.geoms) == 2
    assert sorted(len(p.interiors) for p in batch_reread.geoms) == [0, 1]

    # OGC-oriented (CCW) Shapely world box minus wide 300° planar hole also exports
    # with CW shell and CCW planar hole so rereading keeps the exact footprint.
    ogc_world = shapely.box(-180.0, -80.0, 180.0, 80.0).difference(
        shapely.box(-150.0, -60.0, 150.0, 60.0)
    )
    ogc_written = write_geometry(ogc_world, "esrijson", crs="EPSG:4326")
    ogc_reread, _ = read_geometry(ogc_written)
    assert ogc_reread.geom_type == "Polygon" and len(ogc_reread.interiors) == 1
    assert bool(shapely.equals(ogc_reread, ogc_world))

    # Editing EsriBatch.coordinates updates within_area_of_use live (excluding M).
    pts_m = read_esri_batch(
        [{"x": 450000.0, "y": 6500000.0, "m": 999.0}], crs="EPSG:23031"
    )
    tfm = Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1613")
    moved = pts_m.transform(tfm)
    assert moved.within_area_of_use is True
    moved.coordinates[0, 0] = 80.0
    assert moved.within_area_of_use is False
    moved.coordinates[0, 0] = 2.5
    assert moved.within_area_of_use is True

    # All-empty point batches infer Z/M dimensions from empty points.
    empty_z = read_esri_batch([{"x": None, "z": 1.0}], crs="EPSG:4979")
    assert empty_z.has_z is True and empty_z.has_m is False
    assert empty_z.coordinates.shape == (0, 3)
    moved_empty_z = empty_z.transform(Transformation("EPSG:4979", "EPSG:4979"))
    assert moved_empty_z.coordinates.shape == (0, 3)
    empty_zm = read_esri_batch([{"x": None, "z": 1.0, "m": 2.0}], crs="EPSG:4979")
    assert empty_zm.has_z is True and empty_zm.has_m is True
    assert empty_zm.coordinates.shape == (0, 4)

    # Transformation with OGC:CRS84 source and embedded wkid=4326 uses OGC:CRS84 order.
    pt_4326 = {"x": 10.0, "y": 60.0, "spatialReference": {"wkid": 4326}}
    crs84_to_utm = Transformation("OGC:CRS84", "EPSG:32632")
    res_crs = crs84_to_utm.transform_geometry(pt_4326, axis_order="crs")
    res_xy = crs84_to_utm.transform_geometry(pt_4326, axis_order="xy")
    assert res_crs.geometry.coords[0] == pytest.approx(res_xy.geometry.coords[0])
    # Standalone read_geometry still uses the embedded EPSG:4326 declared order.
    standalone, _ = read_geometry(pt_4326, axis_order="crs")
    assert standalone.coords[0] == (60.0, 10.0)


def test_esri_exact_180_rect_explicit_pole_outer_and_multiturn_polar() -> None:
    """Exact 180° rectangle stays non-polar; explicit pole outer & 500-turn polar work."""
    rect_180 = [
        [-90.0, -20.0],
        [-90.0, 20.0],
        [90.0, 20.0],
        [90.0, -20.0],
        [-90.0, -20.0],
    ]
    rect_hole = [
        [-10.0, -5.0],
        [10.0, -5.0],
        [10.0, 5.0],
        [-10.0, 5.0],
        [-10.0, -5.0],
    ]
    am_outer = [
        [170.0, 10.0],
        [170.0, 20.0],
        [-170.0, 20.0],
        [-170.0, 10.0],
        [170.0, 10.0],
    ]
    g_180, _ = read_geometry(
        {"rings": [rect_180, rect_hole, am_outer]}, crs="EPSG:4326"
    )
    assert g_180.geom_type == "MultiPolygon"
    assert sorted(len(p.interiors) for p in g_180.geoms) == [0, 1]
    assert read_esri_batch([{"rings": [rect_180]}], crs="EPSG:4326").bounds == (
        pytest.approx((-90.0, -20.0, 90.0, 20.0))
    )

    # Explicitly pole-closed outer [-180..180, 60..90] holds CCW 80°N polar hole.
    explicit_pole_outer = [
        [-180.0, 60.0],
        [-180.0, 90.0],
        [180.0, 90.0],
        [180.0, 60.0],
        [-180.0, 60.0],
    ]
    polar_hole_80 = [
        [-180.0, 80.0],
        [-90.0, 80.0],
        [0.0, 80.0],
        [90.0, 80.0],
        [-180.0, 80.0],
    ]
    g_mix, _ = read_geometry(
        {"rings": [explicit_pole_outer, polar_hole_80]}, crs="EPSG:4326"
    )
    assert g_mix.geom_type == "Polygon" and g_mix.is_valid
    assert g_mix.area == pytest.approx(360.0 * 20.0)
    b_mix = read_esri_batch(
        [{"rings": [explicit_pole_outer, polar_hole_80]}], crs="EPSG:4326"
    ).to_shapely()[0]
    assert b_mix.geom_type == "Polygon" and b_mix.is_valid
    assert b_mix.area == pytest.approx(360.0 * 20.0)

    # 500-turn backtracking polar ring parses via sparse polar clipping (CW exterior).
    ring: list[list[float]] = []
    lon = 0.0
    for step in range(1500):
        ring.append([((lon + 180.0) % 360.0) - 180.0, 70.0 + 1e-3 * step])
        lon += 120.0
    for step in range(1497):
        ring.append([((lon + 180.0) % 360.0) - 180.0, 75.0 + 1e-3 * step])
        lon -= 120.0
    ring.append(ring[0])
    ring_cw = list(reversed(ring))
    g_500, _ = read_geometry({"rings": [ring_cw]}, crs="EPSG:4326")
    assert g_500.geom_type == "Polygon" and g_500.is_valid
    b_500 = read_esri_batch([{"rings": [ring_cw]}], crs="EPSG:4326").to_shapely()[0]
    assert b_500.geom_type == "Polygon" and b_500.is_valid


def test_esri_unwrapped_triangle_rotation_invariant_bounds_and_grad_polar() -> None:
    """Already-unwrapped CW triangle reads strictly; bounds ignore closing vertex; grads work."""
    # Already-unwrapped CW triangle must NOT be rejected as an unenclosed polar hole.
    tri_cw = [[0.0, 0.0], [135.0, 10.0], [270.0, 0.0], [0.0, 0.0]]
    g_tri, _ = read_geometry({"rings": [tri_cw]}, crs="EPSG:4326")
    assert g_tri.geom_type == "Polygon" and g_tri.is_valid
    assert g_tri.area == pytest.approx(1350.0)
    b_tri = read_esri_batch([{"rings": [tri_cw]}], crs="EPSG:4326").to_shapely()[0]
    assert b_tri.geom_type == "Polygon" and b_tri.area == pytest.approx(1350.0)

    # Rotation-invariant south-polar bounds (closing vertex must not bias pole choice).
    south_biased = [[-135.0, 50.0], [-45.0, -20.0], [45.0, -20.0], [135.0, -20.0]]
    for start in range(len(south_biased)):
        rot = [*south_biased[start:], *south_biased[:start], south_biased[start]]
        b_rot = read_esri_batch([{"rings": [rot]}], crs="EPSG:4326")
        assert b_rot.bounds == pytest.approx((-180.0, -90.0, 180.0, 50.0))

    # Shifted off-centre holes inside a wide antimeridian outer materialize validly.
    outer = [
        [150.0, 10.0],
        [150.0, 30.0],
        [-150.0, 30.0],
        [-150.0, 10.0],
        [150.0, 10.0],
    ]
    hole_e = [
        [-170.0, 15.0],
        [-160.0, 15.0],
        [-160.0, 25.0],
        [-170.0, 25.0],
        [-170.0, 15.0],
    ]
    hole_w = [
        [160.0, 15.0],
        [170.0, 15.0],
        [170.0, 25.0],
        [160.0, 25.0],
        [160.0, 15.0],
    ]
    g_off, _ = read_geometry({"rings": [outer, hole_e, hole_w]}, crs="EPSG:4326")
    assert g_off.is_valid and g_off.area == pytest.approx(1000.0)
    b_off = read_esri_batch(
        [{"rings": [outer, hole_e, hole_w]}], crs="EPSG:4326"
    ).to_shapely()[0]
    assert b_off.is_valid and b_off.area == pytest.approx(1000.0)

    # Grad-unit geographic CRS (EPSG:4807, half=200, pole=100) unwraps polar annuli natively.
    grad_outer = [
        [-150.0, 80.0],
        [150.0, 80.0],
        [50.0, 80.0],
        [-50.0, 80.0],
        [-150.0, 80.0],
    ]
    grad_hole = [
        [-200.0, 90.0],
        [-100.0, 90.0],
        [0.0, 90.0],
        [100.0, 90.0],
        [200.0, 90.0],
        [-200.0, 90.0],
    ]
    g_grad, _ = read_geometry({"rings": [grad_outer, grad_hole]}, crs="EPSG:4807")
    assert g_grad.geom_type == "Polygon" and g_grad.is_valid
    assert g_grad.area == pytest.approx(400.0 * 10.0)
    b_grad = read_esri_batch(
        [{"rings": [grad_outer, grad_hole]}], crs="EPSG:4807"
    ).to_shapely()[0]
    assert b_grad.geom_type == "Polygon" and b_grad.is_valid
    assert b_grad.area == pytest.approx(400.0 * 10.0)


def test_esri_measured_polar_rejected_strict_protrusion_xyz_shift_and_nw_bounds() -> (
    None
):
    """Measured polar overlay raises; strict rejects protruding holes; Z/shifts/bounds hold."""
    # 1. Measured polar annulus requires overlay and must raise in single & batch.
    outer_70_m = [
        [-135.0, 70.0, 1.0],
        [135.0, 70.0, 1.0],
        [45.0, 70.0, 1.0],
        [-45.0, 70.0, 1.0],
        [-135.0, 70.0, 1.0],
    ]
    hole_80_m = [
        [-180.0, 80.0, 2.0],
        [-90.0, 80.0, 2.0],
        [0.0, 80.0, 2.0],
        [90.0, 80.0, 2.0],
        [180.0, 80.0, 2.0],
        [-180.0, 80.0, 2.0],
    ]
    polar_m_raw = {"rings": [outer_70_m, hole_80_m], "hasM": True}
    for mode in ("strict", "lenient"):
        with pytest.raises(GeometryError, match="M values"):
            read_geometry(polar_m_raw, crs="EPSG:4326", esri_rings=mode)
        with pytest.raises(GeometryError, match="M values"):
            read_esri_batch([polar_m_raw], crs="EPSG:4326", rings=mode)

    # 2. Partially protruding CCW ring fails in strict mode (no interior-point pass).
    sq_0_10 = [[0.0, 0.0], [0.0, 10.0], [10.0, 10.0], [10.0, 0.0], [0.0, 0.0]]
    protruding = [[4.0, 3.0], [12.0, 3.0], [12.0, 7.0], [4.0, 7.0], [4.0, 3.0]]
    with pytest.raises(GeometryError, match="inside no clockwise ring"):
        read_geometry({"rings": [sq_0_10, protruding]})
    with pytest.raises(GeometryError, match="inside no clockwise ring"):
        read_esri_batch([{"rings": [sq_0_10, protruding]}])

    # 3. Shifted 3D XYZ hole inside a polar/world-spanning polygon preserves Z.
    outer_70_z = [
        [-135.0, 70.0, 10.0],
        [135.0, 70.0, 10.0],
        [45.0, 70.0, 10.0],
        [-45.0, 70.0, 10.0],
        [-135.0, 70.0, 10.0],
    ]
    shifted_hole_z = [
        [350.0, 75.0, 25.0],
        [370.0, 75.0, 25.0],
        [370.0, 80.0, 25.0],
        [350.0, 80.0, 25.0],
        [350.0, 75.0, 25.0],
    ]
    z_geom, _ = read_geometry(
        {"rings": [outer_70_z, shifted_hole_z], "hasZ": True}, crs="EPSG:4326"
    )
    assert z_geom.is_valid and shapely.has_z(z_geom)
    assert z_geom.area == pytest.approx(360.0 * 20.0 - 20.0 * 5.0)
    z_coords = shapely.get_coordinates(z_geom, include_z=True)
    assert bool(np.isfinite(z_coords[:, 2]).all())

    # 4. Already-unwrapped CW shell [170..190] + CCW hole [-185..-175] (no >180° jump)
    # shifts the hole cleanly in EsriBatch.to_shapely (both 2D and M).
    shell_unw = [
        [170.0, 10.0],
        [170.0, 20.0],
        [190.0, 20.0],
        [190.0, 10.0],
        [170.0, 10.0],
    ]
    hole_shifted = [
        [-185.0, 12.0],
        [-175.0, 12.0],
        [-175.0, 18.0],
        [-185.0, 18.0],
        [-185.0, 12.0],
    ]
    b_unw = read_esri_batch(
        [{"rings": [shell_unw, hole_shifted]}], crs="EPSG:4326"
    ).to_shapely()[0]
    assert b_unw.is_valid and len(b_unw.interiors) == 1
    assert b_unw.area == pytest.approx(20.0 * 10.0 - 10.0 * 6.0)

    b_unw_m = read_esri_batch(
        [
            {
                "rings": [
                    [[*p, 1.0] for p in shell_unw],
                    [[*p, 2.0] for p in hole_shifted],
                ],
                "hasM": True,
            }
        ],
        crs="EPSG:4326",
    ).to_shapely()[0]
    assert b_unw_m.is_valid and shapely.has_m(b_unw_m) and len(b_unw_m.interiors) == 1
    assert b_unw_m.area == pytest.approx(20.0 * 10.0 - 10.0 * 6.0)

    # 5. Explicitly pole-closed shell + polar hole bounds end at 80°N (not 90°N),
    # and explicit pole outer + antimeridian seam hole pairs cleanly.
    explicit_pole_outer = [
        [-180.0, 60.0],
        [-180.0, 90.0],
        [180.0, 90.0],
        [180.0, 60.0],
        [-180.0, 60.0],
    ]
    polar_hole_80 = [
        [-180.0, 80.0],
        [-90.0, 80.0],
        [0.0, 80.0],
        [90.0, 80.0],
        [-180.0, 80.0],
    ]
    b_ann = read_esri_batch(
        [{"rings": [explicit_pole_outer, polar_hole_80]}], crs="EPSG:4326"
    )
    assert b_ann.bounds == pytest.approx((-180.0, 60.0, 180.0, 80.0))

    seam_hole_70 = [
        [170.0, 70.0],
        [-170.0, 70.0],
        [-170.0, 80.0],
        [170.0, 80.0],
        [170.0, 70.0],
    ]
    g_es, _ = read_geometry(
        {"rings": [explicit_pole_outer, seam_hole_70]}, crs="EPSG:4326"
    )
    assert g_es.is_valid and g_es.area == pytest.approx(360.0 * 30.0 - 20.0 * 10.0)
    assert not g_es.contains(shapely.Point(175.0, 75.0))
    assert not g_es.contains(shapely.Point(-175.0, 75.0))

    # 6. Latitude-north / longitude-west geographic CRS computes circular bounds
    # in value order (lat, lon_west) across both bounds and merge_bounds.
    nw_projjson = json.dumps(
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
    nw_crs = CoordinateReferenceSystem.from_user_input(nw_projjson)
    nw_batch = read_esri_batch(
        [{"x": 50.0, "y": 179.0}, {"x": 52.0, "y": -179.0}], crs=nw_crs
    )
    assert nw_batch.bounds == pytest.approx((50.0, 179.0, 52.0, -179.0))
    merged_nw = EsriBatch.merge_bounds(
        [(50.0, 178.0, 51.0, 179.5), (50.5, -179.5, 52.0, -178.0)], crs=nw_crs
    )
    assert merged_nw == pytest.approx((50.0, 178.0, 52.0, -178.0))


@pytest.mark.parametrize("mode", ["strict", "lenient"])
@pytest.mark.parametrize(("base", "holed"), [(0, False), (0, True), (-40, True)])
def test_wide_triangle_is_not_an_unenclosed_polar_hole(
    mode: str, base: int, holed: bool
) -> None:
    shell = [[-100, base], [0, base + 30], [100, base], [-100, base]]
    hole = [
        [x, base + y] for x, y in [(-10, 5), (10, 5), (10, 15), (-10, 15), (-10, 5)]
    ]
    raw = {"rings": [hole, shell] if holed else [shell]}
    single, _ = read_geometry(raw, crs=4326, esri_rings=mode)
    batch = read_esri_batch([None, raw, None], crs=4326, rings=mode)
    assert batch.bounds == (-100, base, 100, base + 30)
    for geom in (single, batch.to_shapely()[1]):
        assert geom.is_valid and geom.area == (2800 if holed else 3000)
        for cut_mode in ("split", "unwrap"):
            assert cut_antimeridian(geom, mode=cut_mode).equals(geom)
        for oriented in (geom, shapely.reverse(geom)):
            result, _ = read_geometry(write_geometry(oriented, "esrijson", crs=4326))
            assert result.equals(geom)


@pytest.mark.parametrize("longitudes", [(-110, 110), (-100, 0, 100)])
def test_cut_preserves_wide_planar_holes(longitudes: tuple[int, ...]) -> None:
    shell = [[-120, -30], [-120, 30], [120, 30], [120, -30], [-120, -30]]
    hole = [[x, -10] for x in longitudes] + [[x, 10] for x in reversed(longitudes)]
    raw = {"rings": [shell, [*hole, hole[0]]]}
    expected = shapely.Polygon(shell, [hole])
    single, _ = read_geometry(raw, crs=4326)
    batch = read_esri_batch([raw], crs=4326)
    for geom in (single, batch.to_shapely()[0]):
        for mode in ("split", "unwrap"):
            assert cut_antimeridian(geom, mode=mode).equals(expected)


def test_wide_grad_edges_preserve_measures_and_count_toward_budget() -> None:
    ring = [[-110, -20, 0], [-110, 20, 2], [110, 20, 4], [110, -20, 6], [-110, -20, 0]]
    raw = {"rings": [ring], "hasM": True}
    batch = read_esri_batch([raw], crs=4807)
    assert batch.vertex_count == 7
    assert batch.coordinates[:, 2].tolist() == [0, 2, 3, 4, 6, 3, 0]
    geom, _ = read_geometry(raw, crs=4807)
    assert _same(geom, batch.to_shapely()[0])
    assert cut_antimeridian(geom, crs=4807).area == pytest.approx(8800)
    with pytest.raises(GeometryError, match="max_vertices"):
        batch.transform(Transformation(4807, 4807), max_vertices=6)


def test_nonzero_planar_area_does_not_prove_a_cap_is_planar() -> None:
    ring = [[-135, 70], [135, 72], [45, 70], [-45, 70]]
    for i in range(len(ring)):
        raw = {"rings": [ring[i:] + ring[:i] + [ring[i]]]}
        geom, _ = read_geometry(raw, crs=4326)
        assert geom.area == pytest.approx(7020)
        assert geom.contains(shapely.Point(0, 85))


def test_wide_triangle_inside_polar_cap_remains_a_polar_hole() -> None:
    cap = [[-135, 60], [135, 60], [45, 60], [-45, 60], [-135, 60]]
    hole = [[-100, 70], [0, 75], [100, 70], [-100, 70]]
    raw = {"rings": [hole, cap]}
    result, _ = read_geometry(raw, crs=4326)
    assert result.is_valid and result.area == pytest.approx(4100)
    assert read_esri_batch([raw], crs=4326).bounds == (-180, 60, 180, 75)


@pytest.mark.parametrize("bad", [[[0, 0], [1, 0], [2, 0], [0, 0]], _SQUARE])
def test_degenerate_hole_strict_and_lenient(bad: list[Any]) -> None:
    raw = {"rings": [_SQUARE[::-1], bad]}
    with pytest.raises(GeometryError, match="ring 1"):
        read_geometry(raw)
    with pytest.raises(GeometryError, match="geometry 1: ring 1"):
        read_esri_batch([None, raw])
    single, _ = read_geometry(raw, esri_rings="lenient")
    batch = read_esri_batch([None, raw], rings="lenient")
    assert single.equals(shapely.box(0, 0, 10, 10))
    assert batch.to_shapely()[1].equals(single)


@pytest.mark.parametrize("lon", [1.37, 10.81, -170.1])
def test_merge_bounds_preserves_inclusive_endpoints(lon: float) -> None:
    point = (lon, 0.0, lon, 0.0)
    assert EsriBatch.merge_bounds([point, None, point], crs=4326) == point


@pytest.mark.parametrize("west,east", [(270, 271), (170, 190)])
def test_projection_probe_singularity_does_not_reject_valid_vertices(
    west: int, east: int
) -> None:
    transform = Transformation(
        4326, "+proj=tmerc +lon_0=-90 +datum=WGS84 +units=m +type=crs"
    )
    raw = {"rings": [[[west, 0], [west, 1], [east, 1], [east, 0], [west, 0]]]}
    batch = read_esri_batch([raw], crs=4326)
    expected = transform.transform_arrays(batch.coordinates).to_numpy()
    single = transform.transform_geometry(raw).geometry
    np.testing.assert_allclose(shapely.get_coordinates(single), expected, atol=1e-7)
    np.testing.assert_allclose(
        batch.transform(transform).coordinates, expected, atol=1e-7
    )


def test_sheet_fold_does_not_hide_invalid_input_longitudes() -> None:
    transform = Transformation(4326, 3857)
    raw = {"rings": [[[400, 0], [400, 1], [401, 1], [401, 0], [400, 0]]]}
    with pytest.raises(CoordinateOutOfRangeError, match="geometry 0, ring 0, vertex 0"):
        transform.transform_geometry(raw)
    with pytest.raises(CoordinateOutOfRangeError, match="point 0"):
        read_esri_batch([raw], crs=4326).transform(transform)


def test_single_sheet_fold_preserves_measures_at_the_seam() -> None:
    transform = Transformation(4326, 3857)
    raw = {
        "rings": [[[180, 0, 1], [180, 1, 2], [181, 1, 3], [181, 0, 4], [180, 0, 1]]],
        "hasM": True,
    }
    batch = read_esri_batch([None, raw], crs=4326)
    result = batch.transform(transform)
    assert result.feature_offsets.tolist() == [0, 0, 1]
    assert result.coordinates[:, 2].tolist() == [1, 2, 3, 4, 1]
    assert np.all(result.coordinates[:, 0] < 0)
    assert _same(result.to_shapely()[1], transform.transform_geometry(raw).geometry)
    assert batch.coordinates[0, 0] == 180


@pytest.mark.parametrize("holed", [False, True])
def test_fiji_datum_change_keeps_polygon_longitudes_continuous(holed: bool) -> None:
    transform = Transformation(4720, 4326, operation="EPSG:15876")
    shell = [[179, -18], [179, -17], [-179, -17], [-179, -18], [179, -18]]
    hole = [
        [-179.8, -17.8],
        [-179.2, -17.8],
        [-179.2, -17.2],
        [-179.8, -17.2],
        [-179.8, -17.8],
    ]
    raw = {"rings": [shell, hole] if holed else [shell]}
    local = {"rings": [[[177, -18], [177, -17], [178, -17], [178, -18], [177, -18]]]}
    batch = read_esri_batch([raw, None, local, raw], crs=4720)
    moved = batch.transform(transform)
    expected = transform.transform_geometry(raw, antimeridian="unwrap").geometry
    geoms = moved.to_shapely()
    assert geoms[1] is None
    assert geoms[2].equals(transform.transform_geometry(local).geometry)
    for i in (0, 3):
        assert geoms[i].is_valid and geoms[i].equals(expected)
        assert geoms[i].area == pytest.approx(1.64 if holed else 2, abs=1e-5)
    assert moved.bounds[0] > moved.bounds[2]


@pytest.mark.parametrize("east", [200, 210])
def test_projection_seam_on_shared_paris_meridian(east: int) -> None:
    target = ProjectedCRS(conversion=MercatorAConversion(), geodetic_crs=CRS(4807))
    transform = Transformation(4807, target)
    path = [[190, 50], [east, 50]]
    ring = [[190, 50], [190, 51], [east, 51], [east, 50], [190, 50]]
    width = np.deg2rad(9) * target.ellipsoid.semi_major_metre
    for raw in ({"paths": [path]}, {"rings": [ring]}):
        batch = read_esri_batch([raw], crs=4807)
        for result in (
            transform.transform_geometry(raw).geometry,
            batch.transform(transform).to_shapely()[0],
        ):
            parts = shapely.get_parts(result)
            assert len(parts) == (1 if east == 200 else 2)
            for part in parts:
                assert part.bounds[2] - part.bounds[0] == pytest.approx(
                    width, abs=0.001
                )


@pytest.mark.parametrize("east", [171, 181])
def test_projection_seam_in_source_prime_meridian(east: int) -> None:
    source = "+proj=longlat +datum=WGS84 +pm=10 +type=crs"
    rotation = TransformerGroup(source, 3857).transformers[0].operations[0]
    transform = Transformation(source, 3857, operation=rotation)
    raw = {"rings": [[[169, 10], [169, 20], [east, 20], [east, 10], [169, 10]]]}
    expected = (
        Transformation(4326, 3857)
        .transform_geometry(shapely.box(179, 10, east + 10, 20))
        .geometry
    )
    batch = read_esri_batch([raw], crs=source)
    for result in (
        transform.transform_geometry(raw).geometry,
        batch.transform(transform).to_shapely()[0],
    ):
        assert result.geom_type == "MultiPolygon"
        assert result.area == pytest.approx(expected.area)
        assert result.bounds == pytest.approx(expected.bounds)


@pytest.mark.parametrize(
    "west,east,south", [(179, 181, 0), (180.005, 180.011, 0), (179, 181, 60)]
)
@pytest.mark.parametrize("error", [None, 1000])
def test_projection_seam_follows_selected_helmert_shift(
    west: float, east: float, south: float, error: float | None
) -> None:
    source = "+proj=longlat +ellps=WGS84 +towgs84=0,1000,0 +type=crs"
    transform = Transformation(source, 3857)
    raw = {
        "rings": [
            [
                [west, south],
                [west, south + 1],
                [east, south + 1],
                [east, south],
                [west, south],
            ]
        ]
    }
    batch = read_esri_batch([raw], crs=source)
    single = transform.transform_geometry(raw, max_error=error).geometry
    moved = batch.transform(transform, max_error=error).to_shapely()[0]
    assert single.equals(moved)
    assert single.is_valid and len(single.geoms) == 2
    world = 20037508.342789244
    assert single.bounds[0] == pytest.approx(-world, abs=0.001)
    assert single.bounds[2] == pytest.approx(world, abs=0.001)
    left, right = sorted(single.geoms, key=lambda g: g.bounds[0])
    x = transform.transform_arrays([[west, south], [east, south]]).columns[0]
    assert left.bounds[2] == pytest.approx(x[1], abs=0.001)
    assert right.bounds[0] == pytest.approx(x[0], abs=100)


def test_datum_seam_intersects_original_sloped_edge() -> None:
    source = "+proj=longlat +ellps=WGS84 +towgs84=0,1000,0 +type=crs"
    transform = Transformation(source, 3857)
    raw = {"rings": [[[179, 0], [179, 65], [181, 65], [181, 60], [179, 0]]]}
    # Independently bisect the original edge at the sign change in easting.
    low, high = 179.0, 181.0
    for _ in range(48):
        x = (low + high) / 2
        easting, northing = transform.transform_arrays(
            [[x, (x - 179) * 30]]
        ).to_numpy()[0]
        if easting < 0:
            high = x
        else:
            low = x
    batch = read_esri_batch([raw], crs=source)
    for geom in (
        transform.transform_geometry(raw).geometry,
        batch.transform(transform).to_shapely()[0],
    ):
        rows = shapely.get_coordinates(geom)
        seam = rows[np.abs(rows[:, 0]) > 20037508]
        assert seam[:, 1].min() == pytest.approx(northing, abs=0.001)


@pytest.mark.parametrize(
    "target,seam",
    [
        (3832, -30),
        ("+proj=merc +lon_0=90 +datum=WGS84 +type=crs", -90),
        ("+proj=merc +lon_0=-90 +datum=WGS84 +type=crs", 90),
    ],
)
@pytest.mark.parametrize("side", [-1, 1])
def test_exact_seam_endpoints_stay_on_their_side(
    target: int | str, seam: int, side: int
) -> None:
    transform = Transformation(4326, target)
    other = seam + side * 5
    west, east = sorted((seam, other))
    path = [[other, 10], [seam, 10]]
    ring = [[west, 10], [west, 11], [east, 11], [east, 10], [west, 10]]
    width = np.deg2rad(5) * 6378137
    height = np.diff(transform.transform_arrays([[other, 10], [other, 11]]).columns[1])[
        0
    ]
    for raw in ({"paths": [path]}, {"paths": [path[::-1]]}, {"rings": [ring]}):
        batch = read_esri_batch([raw], crs=4326)
        for result in (
            transform.transform_geometry(raw).geometry,
            batch.transform(transform).to_shapely()[0],
        ):
            assert result.geom_type == ("Polygon" if "rings" in raw else "LineString")
            assert result.bounds[2] - result.bounds[0] == pytest.approx(
                width, abs=0.001
            )
            assert result.bounds[0] * side < 0
            if "rings" in raw:
                assert result.area == pytest.approx(width * height, rel=1e-9)


def test_shifted_seam_endpoints_keep_measures_in_mixed_batch() -> None:
    transform = Transformation(4326, 3832)
    paths = [
        [[-35, 10, 1], [-30, 10, 2]],
        [[-35, 10, 3], [-25, 10, 5]],
        [[-30, 10, 6], [-25, 10, 7]],
    ]
    raw = {"hasM": True, "paths": paths}
    result = read_esri_batch([raw], crs=4326).transform(transform)
    assert result.offsets[0].tolist() == [0, 2, 4, 6, 8]
    np.testing.assert_array_equal(result.coordinates[:, 2], [1, 2, 3, 4, 4, 5, 6, 7])
    assert shapely.equals_identical(
        result.to_shapely()[0], transform.transform_geometry(raw).geometry
    )
    assert result.to_shapely()[0].length == pytest.approx(
        np.deg2rad(20) * 6378137, abs=0.001
    )


def test_nonzero_projection_meridian_keeps_both_sides_of_seam() -> None:
    transform = Transformation(4326, "+proj=merc +lon_0=10 +datum=WGS84 +type=crs")
    raw = {"rings": [[[185, 10], [185, 20], [195, 20], [195, 10], [185, 10]]]}
    batch = read_esri_batch([raw], crs=4326)
    for result in (
        transform.transform_geometry(raw).geometry,
        batch.transform(transform).to_shapely()[0],
    ):
        assert len(result.geoms) == 2
        for part in result.geoms:
            assert part.bounds[2] - part.bounds[0] == pytest.approx(556597.454)


def test_polar_first_vertex_does_not_hide_projection_seam() -> None:
    transform = Transformation(4326, "+proj=sinu +datum=WGS84 +type=crs")
    ring = [[170, 90], [190, 90], [190, 80], [170, 80]]
    inputs = [{"rings": [ring[i:] + ring[: i + 1]]} for i in (0, 2)]
    expected = transform.transform_geometry(inputs[1]).geometry
    assert expected.geom_type == "MultiPolygon"
    assert transform.transform_geometry(inputs[0]).geometry.equals(expected)
    for raw in inputs:
        assert (
            read_esri_batch([raw], crs=4326)
            .transform(transform)
            .to_shapely()[0]
            .equals(expected)
        )


def test_invalid_latitude_cannot_be_clipped_away() -> None:
    transform = Transformation(4326, 3857)
    raw = {"rings": [[[170, 200], [170, 210], [190, 210], [190, 200], [170, 200]]]}
    with pytest.raises(CoordinateOutOfRangeError, match="geometry 1, ring 0, vertex 0"):
        transform.transform_geometries([None, raw])
    with pytest.raises(
        CoordinateOutOfRangeError, match="feature 1, part 0, ring 0, vertex 0"
    ):
        read_esri_batch([None, raw], crs=4326).transform(transform)


def test_project_dateline_polygon_only_across_a_projection_seam() -> None:
    crossing = {"rings": [[[170, 10], [170, 20], [-170, 20], [-170, 10], [170, 10]]]}
    local = {"rings": [_SQUARE[::-1]]}
    batch = read_esri_batch([None, local, crossing, None, crossing, local], crs=4326)
    mercator = Transformation(4326, 3857)
    moved = batch.transform(mercator)
    assert moved.feature_offsets.tolist() == [0, 0, 1, 3, 3, 5, 6]
    geoms = moved.to_shapely()
    assert geoms[0] is None and geoms[3] is None
    assert geoms[1].equals(geoms[5]) and geoms[2].equals(geoms[4])
    for geom in (mercator.transform_geometry(crossing).geometry, geoms[2]):
        assert geom.is_valid and geom.geom_type == "MultiPolygon"
        assert geom.area == pytest.approx(2569567661894.91)
    utm = Transformation(4326, 32660)
    assert utm.transform_geometry(crossing).geometry.geom_type == "Polygon"
    projected = batch.transform(utm)
    assert projected.to_shapely()[2].geom_type == "Polygon"
    restored = projected.transform(Transformation(32660, 4326))
    assert restored.to_shapely()[2].area == pytest.approx(200)


def test_projection_seam_inside_nested_collections() -> None:
    polygon = shapely.box(170, 10, 190, 20)
    point = shapely.Point(2, 60)
    collection = shapely.GeometryCollection(
        [point, shapely.GeometryCollection([polygon])]
    )
    for target in (3857, 32660):
        transform = Transformation(4326, target)
        expected = transform.transform_geometry(polygon).geometry
        result = transform.transform_geometries([None, collection]).geometries[1]
        assert result.geoms[0].equals(transform.transform_geometry(point).geometry)
        assert result.geoms[1].geoms[0].equals(expected)


def test_esri_full_turn_triangle() -> None:
    tri_360 = [[0.0, 0.0], [180.0, 10.0], [360.0, 0.0], [0.0, 0.0]]
    g_360, _ = read_geometry({"rings": [tri_360]}, crs="EPSG:4326")
    assert g_360.is_valid and g_360.area == pytest.approx(1800.0)
    b_360 = read_esri_batch([{"rings": [tri_360]}], crs="EPSG:4326")
    assert b_360.bounds == pytest.approx((-180.0, 0.0, 180.0, 10.0))
    assert b_360.to_shapely()[0].area == pytest.approx(1800.0)


def test_projected_pole_closes_in_geographic_batch() -> None:
    square = [[-1e6, -1e6], [-1e6, 1e6], [1e6, 1e6], [1e6, -1e6], [-1e6, -1e6]]
    raw = {"rings": [square]}
    tfm = Transformation(3413, 4326)
    result = read_esri_batch([raw], crs=3413).transform(tfm)
    geom = result.to_shapely()[0]
    assert geom.is_valid and geom.contains(shapely.Point(0, 89))
    assert result.bounds == pytest.approx(tfm.transform_geometry(raw).geometry.bounds)


def test_projection_seam_rejects_measures_and_preserves_heights() -> None:
    ring = [[170, 10, 2], [170, 20, 2], [-170, 20, 2], [-170, 10, 2], [170, 10, 2]]
    tfm = Transformation(4326, 3857)
    measured = {"rings": [ring], "hasM": True}
    with pytest.raises(GeometryError, match="M values"):
        read_esri_batch([measured], crs=4326).transform(tfm)
    with pytest.raises(GeometryError, match="M values"):
        tfm.transform_geometry(measured)
    xyz = {"rings": [ring], "hasZ": True}
    batch = read_esri_batch([xyz], crs=4326).transform(tfm)
    assert batch.has_z and np.all(batch.coordinates[:, 2] == 2)
    assert batch.to_shapely()[0].equals(tfm.transform_geometry(xyz).geometry)


def test_densified_world_band_with_overhanging_hole() -> None:
    densified_world = [
        [-180.0, -80.0],
        [-180.0, 80.0],
        [-120.0, 80.0],
        [-60.0, 80.0],
        [0.0, 80.0],
        [60.0, 80.0],
        [120.0, 80.0],
        [180.0, 80.0],
        [180.0, -80.0],
        [120.0, -80.0],
        [60.0, -80.0],
        [0.0, -80.0],
        [-60.0, -80.0],
        [-120.0, -80.0],
        [-180.0, -80.0],
    ]
    hole_175_185 = [
        [175.0, 12.0],
        [185.0, 12.0],
        [185.0, 18.0],
        [175.0, 18.0],
        [175.0, 12.0],
    ]
    expected_dw = 360.0 * 160.0 - 10.0 * 6.0
    g_dw, _ = read_geometry({"rings": [densified_world, hole_175_185]}, crs="EPSG:4326")
    assert g_dw.is_valid and g_dw.area == pytest.approx(expected_dw)
    b_dw = read_esri_batch(
        [{"rings": [densified_world, hole_175_185]}], crs="EPSG:4326"
    ).to_shapely()[0]
    assert b_dw.is_valid and b_dw.area == pytest.approx(expected_dw)


def test_clockwise_world_shell_and_clockwise_planar_hole() -> None:
    world_cw = [
        [-180.0, -80.0],
        [-180.0, 80.0],
        [180.0, 80.0],
        [180.0, -80.0],
        [-180.0, -80.0],
    ]
    hole_cw = [
        [-150.0, -60.0],
        [-150.0, 60.0],
        [150.0, 60.0],
        [150.0, -60.0],
        [-150.0, -60.0],
    ]
    cw_cw_poly = shapely.Polygon(world_cw, [hole_cw])
    written_cw_cw = write_geometry(cw_cw_poly, "esrijson", crs="EPSG:4326")
    reread_cw_cw, _ = read_geometry(written_cw_cw)
    assert reread_cw_cw.is_valid and reread_cw_cw.area == pytest.approx(21600.0)


def test_latitude_west_longitude_polygon_round_trip() -> None:
    nw_crs = CoordinateReferenceSystem.from_user_input(
        json.dumps(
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
    )
    # File-plane CW dateline polygon in (lat, lon_west) order: 170°W -> -170°W (20°).
    # In (x=lat, y=lon_west), unwrapped [10..20] x [170..190] CW is up, right, down, left.
    nw_am = [
        [10.0, 170.0],
        [10.0, -170.0],
        [20.0, -170.0],
        [20.0, 170.0],
        [10.0, 170.0],
    ]
    g_nw, _ = read_geometry({"rings": [nw_am]}, crs=nw_crs)
    assert g_nw.is_valid and g_nw.area == pytest.approx(200.0)
    identity = Transformation(nw_crs, nw_crs)
    split = identity.transform_geometry(g_nw).geometry
    assert split.is_valid and split.geom_type == "MultiPolygon"
    assert split.bounds == pytest.approx((10, -180, 20, 180))
    assert split.area == pytest.approx(200)
    assert identity.transform_geometry(g_nw, antimeridian="unwrap").geometry.equals(
        g_nw
    )
    w_nw = write_geometry(g_nw, "esrijson", crs=nw_crs)
    r_nw, _ = read_geometry(w_nw, crs=nw_crs)
    assert r_nw.is_valid and r_nw.area == pytest.approx(200.0)
    b_nw = read_esri_batch([{"rings": [nw_am]}], crs=nw_crs)
    assert b_nw.bounds == pytest.approx((10.0, 170.0, 20.0, -170.0))
    assert b_nw.to_shapely()[0].area == pytest.approx(200.0)
    # File-plane CW wide planar box [10..20] x [-170..170] stays 340° planar.
    nw_planar = [
        [10.0, 170.0],
        [20.0, 170.0],
        [20.0, -170.0],
        [10.0, -170.0],
        [10.0, 170.0],
    ]
    g_nw_p, _ = read_geometry({"rings": [nw_planar]}, crs=nw_crs)
    assert g_nw_p.is_valid and g_nw_p.area == pytest.approx(3400.0)
    w_nw_p = write_geometry(g_nw_p, "esrijson", crs=nw_crs)
    r_nw_p, _ = read_geometry(w_nw_p, crs=nw_crs)
    assert r_nw_p.is_valid and r_nw_p.area == pytest.approx(3400.0)


def test_projected_polar_annulus_batch() -> None:
    outer_70_cw = [
        [-135.0, 70.0],
        [135.0, 70.0],
        [45.0, 70.0],
        [-45.0, 70.0],
        [-135.0, 70.0],
    ]
    hole_80_ccw = [
        [-180.0, 80.0],
        [-90.0, 80.0],
        [0.0, 80.0],
        [90.0, 80.0],
        [180.0, 80.0],
        [-180.0, 80.0],
    ]
    ann_batch = read_esri_batch(
        [{"rings": [outer_70_cw, hole_80_ccw]}], crs="EPSG:4326"
    )
    merc_batch = ann_batch.transform(Transformation("EPSG:4326", "EPSG:3857"))
    merc_poly = merc_batch.to_shapely()[0]
    assert merc_poly.geom_type == "Polygon" and merc_poly.is_valid
    assert merc_poly.area > 0.0


def test_dateline_batch_to_west_positive_longitude() -> None:
    wgs84_dict = CoordinateReferenceSystem.from_user_input(
        "EPSG:4326"
    ).crs.to_json_dict()
    wgs84_dict.pop("id", None)
    west_lon_dict = {
        **wgs84_dict,
        "name": "WGS 84 (Lon W, Lat N)",
        "coordinate_system": {
            "subtype": "ellipsoidal",
            "axis": [
                {
                    "name": "Geodetic longitude",
                    "abbreviation": "Lon",
                    "direction": "west",
                    "unit": "degree",
                },
                {
                    "name": "Geodetic latitude",
                    "abbreviation": "Lat",
                    "direction": "north",
                    "unit": "degree",
                },
            ],
        },
    }
    west_lon_crs = CoordinateReferenceSystem.from_user_input(json.dumps(west_lon_dict))
    outer_am = [
        [170.0, 10.0],
        [170.0, 20.0],
        [-170.0, 20.0],
        [-170.0, 10.0],
        [170.0, 10.0],
    ]
    to_west = Transformation("EPSG:4326", west_lon_crs)
    moved_2d = read_esri_batch([{"rings": [outer_am]}], crs="EPSG:4326").transform(
        to_west
    )
    assert moved_2d.to_shapely()[0].area == pytest.approx(200.0)
    assert moved_2d.bounds == pytest.approx((170.0, 10.0, -170.0, 20.0))

    moved_m = read_esri_batch(
        [{"rings": [[[*p, 1.0] for p in outer_am]], "hasM": True}], crs="EPSG:4326"
    ).transform(to_west)
    m_poly = moved_m.to_shapely()[0]
    assert shapely.has_m(m_poly) and m_poly.area == pytest.approx(200.0)
    assert moved_m.bounds == pytest.approx((170.0, 10.0, -170.0, 20.0))


def test_projected_crossing_to_latitude_first_west_longitude() -> None:
    definition = CoordinateReferenceSystem.from_user_input(4326).crs.to_json_dict()
    definition.pop("id")
    definition["coordinate_system"]["axis"][1]["direction"] = "west"
    target = CoordinateReferenceSystem.from_user_input(json.dumps(definition))
    transform = Transformation(32660, target)
    line = "LINESTRING (600000 7000000, 800000 7000000)"
    split = transform.transform_geometry(line).geometry
    assert split.geom_type == "MultiLineString"
    assert split.geoms[0].coords[-1][1] == -180
    assert split.geoms[1].coords[0][1] == 180
    unwrapped = transform.transform_geometry(line, antimeridian="unwrap").geometry
    assert unwrapped.coords[-1][1] == pytest.approx(-182.92995415)
