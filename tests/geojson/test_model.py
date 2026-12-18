"""Reading a GeoJSON document into its geometries, and writing positions back."""

from __future__ import annotations

import copy
import json
import pickle
import sys
from collections.abc import Callable, Iterator, Mapping
from decimal import Decimal
from typing import Any

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from geodetic_engine.errors import GeodeticEngineError
from geodetic_engine.geojson import (
    GeoJsonError,
    InvalidGeoJsonError,
    UnsupportedGeoJsonError,
    _model,
)
from geodetic_engine.geojson._model import JSONFG_CORE, Flavour, Kind, read_document

SQUARE = [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]
HOLE = [[0.2, 0.2], [0.2, 0.4], [0.4, 0.4], [0.2, 0.2]]
GEOMETRIES: dict[str, Any] = {
    "Point": [1.5, 2.5],
    "MultiPoint": [[1, 2], [3, 4]],
    "LineString": [[1, 2], [3, 4], [5, 6]],
    "MultiLineString": [[[1, 2], [3, 4]], [[5, 6], [7, 8], [9, 10]]],
    "Polygon": [SQUARE, HOLE],
    "MultiPolygon": [[SQUARE], [HOLE]],
}


def _collection(*features: dict[str, Any], **members: Any) -> dict[str, Any]:
    return {"type": "FeatureCollection", "features": list(features), **members}


def _feature(geometry: dict[str, Any] | None, **members: Any) -> dict[str, Any]:
    return {"type": "Feature", "properties": {}, "geometry": geometry, **members}


def _anycrs(value: Any) -> Any:
    """``value`` with every type renamed to its AnyCrs twin."""
    if isinstance(value, dict):
        renamed = {key: _anycrs(item) for key, item in value.items()}
        if isinstance(value.get("type"), str):
            renamed["type"] = "AnyCrs" + value["type"]
        return renamed
    if isinstance(value, list):
        return [_anycrs(item) for item in value]
    return value


def _rich_document() -> dict[str, Any]:
    return _collection(
        *(
            _feature({"type": kind, "coordinates": coordinates}, id=index)
            for index, (kind, coordinates) in enumerate(GEOMETRIES.items())
        ),
        _feature(
            {
                "type": "GeometryCollection",
                "geometries": [
                    {"type": "Point", "coordinates": [7, 8, 9]},
                    {
                        "type": "GeometryCollection",
                        "geometries": [{"type": "LineString", "coordinates": []}],
                    },
                ],
                "bbox": [7, 8, 9, 7, 8, 9],
            },
            bbox=[7, 8, 9, 7, 8, 9],
        ),
        _feature(None, id="unlocated"),
        bbox=[0, 0, 10, 10],
    )


def _key_orders(value: Any) -> Any:
    """Every mapping's keys, in order, nested as in ``value``."""
    if isinstance(value, dict):
        return [(key, _key_orders(item)) for key, item in value.items()]
    if isinstance(value, list):
        return [_key_orders(item) for item in value]
    return None


@pytest.mark.parametrize("flavour", list(Flavour))
def test_reading_keeps_the_document_and_its_order(flavour: Flavour) -> None:
    source = _rich_document()
    if flavour is Flavour.ANYCRS:
        source = _anycrs(source)
    if flavour is Flavour.JSONFG:
        source["conformsTo"] = [JSONFG_CORE]
    document = read_document(source)

    assert document.flavour is flavour
    assert document.kind is Kind.FEATURE_COLLECTION
    assert document.root == source
    assert _key_orders(document.root) == _key_orders(source)
    json.dumps(document.root, allow_nan=False)


def test_geometries_are_collected_in_document_order() -> None:
    document = read_document(_rich_document())
    kinds = [geometry.kind for geometry in document.geometries]
    assert kinds == [Kind(kind) for kind in GEOMETRIES] + [Kind.POINT, Kind.LINE_STRING]
    assert [geometry.count for geometry in document.geometries] == [
        1,
        2,
        3,
        5,
        9,
        9,
        1,
        0,
    ]
    assert [geometry.dimension for geometry in document.geometries] == [
        2, 2, 2, 2, 2, 2, 3, 0,
    ]  # fmt: skip
    assert document.count == 30
    assert document.dimensions == frozenset({2, 3})
    polygon = document.geometries[4]
    assert polygon.positions.dtype == np.float64
    assert polygon.positions.tolist() == [*map(list, SQUARE), *HOLE]


@pytest.mark.parametrize(
    ("index", "position", "path"),
    [
        (0, 0, "$.features[0].geometry.coordinates"),
        (3, 4, "$.features[3].geometry.coordinates[1][2]"),
        (4, 7, "$.features[4].geometry.coordinates[1][2]"),
        (5, 6, "$.features[5].geometry.coordinates[1][0][1]"),
        (6, 0, "$.features[6].geometry.geometries[0].coordinates"),
    ],
)
def test_each_position_has_its_json_path(index: int, position: int, path: str) -> None:
    document = read_document(_rich_document())
    assert document.geometries[index].position_path(position) == path


def test_bounding_boxes_cover_their_geometries_innermost_first() -> None:
    document = read_document(_rich_document())
    found = [(box.path, box.geometries) for box in document.bounding_boxes]
    assert found == [
        ("$.features[6].geometry", range(6, 8)),
        ("$.features[6]", range(6, 8)),
        ("$", range(0, 8)),
    ]
    assert document.bounding_boxes[-1].target is document.root


def test_writing_positions_rebuilds_the_nesting() -> None:
    document = read_document(_rich_document())
    for geometry in document.geometries:
        rows = (geometry.positions + 1000).tolist()
        geometry.write(rows)
    polygon = document.root["features"][4]["geometry"]["coordinates"]
    assert polygon[1][2] == [1000.4, 1000.4]
    multipolygon = document.root["features"][5]["geometry"]["coordinates"]
    assert multipolygon[1][0][3] == [1000.2, 1000.2]
    assert document.root["features"][0]["geometry"]["coordinates"] == [1001.5, 1002.5]


def test_positions_are_never_written_as_null() -> None:
    document = read_document(_rich_document())
    line = document.geometries[2]
    with pytest.raises(ValueError, match=r"features\[2\].geometry.coordinates\[1\]"):
        line.write([[0.0, 0.0], None, [2.0, 2.0]])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="3 positions"):
        line.write([[0.0, 0.0]])
    assert line.target["coordinates"] == GEOMETRIES["LineString"]


def test_each_geometry_knows_its_feature() -> None:
    document = read_document(_rich_document())
    assert [geometry.feature for geometry in document.geometries] == [
        0, 1, 2, 3, 4, 5, 6, 6,
    ]  # fmt: skip
    assert [(f.path, f.geometries) for f in document.features[5:]] == [
        ("$.features[5]", range(5, 6)),
        ("$.features[6]", range(6, 8)),
        ("$.features[7]", range(8, 8)),
    ]
    assert document.features[6].target is document.root["features"][6]
    root = read_document({"type": "Point", "coordinates": [1, 2]})
    assert (root.geometries[0].feature, root.features) == (None, ())


def test_a_feature_is_withdrawn_whole() -> None:
    """Its geometry becomes null, as RFC 7946 allows, and its bbox goes with it."""
    document = read_document(_rich_document())
    failed = document.geometries[7]
    assert failed.feature is not None
    document.withdraw(document.features[failed.feature])
    expected = _rich_document()
    expected["features"][6] = {"type": "Feature", "properties": {}, "geometry": None}
    assert document.root == expected
    assert document.withdrawn == frozenset({6, 7})
    json.dumps(document.root, allow_nan=False)


def test_retyping_renames_every_type() -> None:
    document = read_document(_rich_document())
    document.retype(Flavour.ANYCRS)
    assert document.root == _anycrs(_rich_document())
    document.retype(Flavour.GEOJSON)
    assert document.root == _rich_document()


def test_the_input_is_never_modified_and_not_shared() -> None:
    source = _collection(
        _feature(
            {"type": "Point", "coordinates": [1, 2]},
            properties={"nested": {"values": [1, 2]}},
        )
    )
    original = copy.deepcopy(source)
    document = read_document(source)
    document.geometries[0].write([[5.0, 6.0]])
    document.root["features"][0]["properties"]["nested"]["values"].append(3)
    document.retype(Flavour.ANYCRS)
    assert source == original


def test_point_feature_fast_path_preserves_key_order_and_fallbacks() -> None:
    reordered = _collection(
        {
            "type": "Feature",
            "geometry": {"coordinates": [1, 2, 3], "type": "Point"},
            "properties": {"name": "a"},
        }
    )
    doc = read_document(reordered)
    assert list(doc.root["features"][0]["geometry"].keys()) == ["coordinates", "type"]
    assert doc.geometries[0].positions.tolist() == [[1.0, 2.0, 3.0]]

    # Cyclic properties fall back to deepcopy without hitting RecursionError.
    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    cyclic_doc = read_document(
        _collection(
            _feature({"type": "Point", "coordinates": [1, 2]}, properties=cyclic)
        )
    )
    out_props = cyclic_doc.root["features"][0]["properties"]
    assert out_props is not cyclic and out_props["self"] is out_props

    # Long integers in properties still raise InvalidGeoJsonError via fallback.
    too_big = 10 ** (sys.get_int_max_str_digits() + 1)
    with pytest.raises(InvalidGeoJsonError, match="digits"):
        read_document(
            _collection(
                _feature(
                    {"type": "Point", "coordinates": [1, 2]},
                    properties={"n": too_big},
                )
            )
        )


@pytest.mark.parametrize(
    "given",
    [
        json.dumps(_rich_document()),
        json.dumps(_rich_document()).encode(),
        type("Shape", (), {"__geo_interface__": _rich_document()})(),
    ],
    ids=["text", "bytes", "geo-interface"],
)
def test_documents_are_read_from_text_and_geo_interfaces(given: object) -> None:
    assert read_document(given).root == _rich_document()


@pytest.mark.parametrize(
    ("root", "kind"),
    [
        (_feature({"type": "Point", "coordinates": [1, 2]}), Kind.FEATURE),
        (
            {"type": "AnyCrsLineString", "coordinates": [[1, 2], [3, 4]]},
            Kind.LINE_STRING,
        ),
        ({"type": "GeometryCollection", "geometries": []}, Kind.GEOMETRY_COLLECTION),
    ],
)
def test_a_feature_or_a_geometry_can_be_the_root(
    root: dict[str, Any], kind: Kind
) -> None:
    document = read_document(root)
    assert document.kind is kind
    assert document.root == root


def test_numbers_of_other_types_are_read_as_floats() -> None:
    document = read_document(
        {
            "type": "Point",
            "coordinates": (np.float32(1.5), np.int64(2), Decimal("3.25")),
        }
    )
    assert document.root["coordinates"] == [1.5, 2.0, 3.25]
    assert all(type(value) is float for value in document.root["coordinates"])


def test_empty_geometries_and_collections_are_kept() -> None:
    source = _collection(
        _feature({"type": "Polygon", "coordinates": []}),
        _feature({"type": "Point", "coordinates": []}),
    )
    document = read_document(source)
    assert document.root == source
    assert [geometry.count for geometry in document.geometries] == [0, 0]
    assert document.dimensions == frozenset()
    assert read_document(_collection()).geometries == ()


def _point(coordinates: Any) -> dict[str, Any]:
    return _collection(_feature({"type": "Point", "coordinates": coordinates}))


@pytest.mark.parametrize(
    ("document", "path", "reason"),
    [
        ("[]", "$", "must be a JSON object"),
        ("{", "$", "not JSON"),
        ({"features": []}, "$", "has no type"),
        ({"type": 4}, "$.type", "must be a string"),
        ({"type": "Pointy"}, "$.type", "not a GeoJSON type"),
        ({"type": "FeatureCollection"}, "$", "has no features"),
        ({"type": "FeatureCollection", "features": {}}, "$.features", "must be an array"),
        ({"type": "FeatureCollection", "features": [[]]}, "$.features[0]", "must be a JSON object"),
        (_collection({"type": "Point", "coordinates": [1, 2]}), "$.features[0].type", "a feature cannot"),
        (_collection(_feature(_feature(None))), "$.features[0].geometry.type", "a geometry cannot"),
        (_collection(_feature({"type": "Point"})), "$.features[0].geometry", "has no coordinates"),
        ({"type": "GeometryCollection"}, "$", "has no geometries"),
        (_point("1, 2"), "$.features[0].geometry.coordinates", "must be an array"),
        (_point([1]), "$.features[0].geometry.coordinates", "at least two numbers"),
        (_point([1, True]), "$.features[0].geometry.coordinates[1]", "is not a number"),
        (_point([1, "2"]), "$.features[0].geometry.coordinates[1]", "is not a number"),
        (_point([1, None]), "$.features[0].geometry.coordinates[1]", "is not a number"),
        (_point([1, float("nan")]), "$.features[0].geometry.coordinates[1]", "not a finite"),
        (_point([1, 10**400]), "$.features[0].geometry.coordinates[1]", "64-bit float"),
        ({"type": "LineString", "coordinates": [[1, 2]]}, "$.coordinates", "at least two positions"),
        ({"type": "MultiLineString", "coordinates": [[]]}, "$.coordinates[0]", "at least two positions"),
        ({"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [0, 0]]]}, "$.coordinates[0]", "at least four"),
        ({"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1]]]}, "$.coordinates[0]", "ends at the position"),
        ({"type": "Polygon", "coordinates": [[[0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 0, 2]]]}, "$.coordinates[0]", "ends at the position"),
        ({"type": "MultiPolygon", "coordinates": [[]]}, "$.coordinates[0]", "at least one linear ring"),
        ({"type": "MultiPoint", "coordinates": [[1, 2], [1, 2, 3]]}, "$.coordinates[1]", "has 3 values"),
        ({"type": "Polygon", "coordinates": [SQUARE, 7]}, "$.coordinates[1]", "must be an array"),
        ({"type": "Polygon", "coordinates": [SQUARE, [7]]}, "$.coordinates[1][0]", "array of numbers"),
        ({"type": "Point", "coordinates": [1, 2], "bbox": [1, 2, 3]}, "$.bbox", "2n numbers"),
        ({"type": "Point", "coordinates": [1, 2], "bbox": [1, 2]}, "$.bbox", "at least four"),
        ({"type": "Point", "coordinates": [1, 2], "bbox": [1, 2, "3", 4]}, "$.bbox[2]", "not a number"),
        (_collection(_anycrs(_feature(None))), "$.features[0].type", "would be 'Feature'"),
        ({"type": "AnyCrsFeatureCollection", "features": [_feature(None)]}, "$.features[0].type", "would be 'AnyCrsFeature'"),
        ({"type": "AnyCrsFeatureCollection", "features": [_anycrs(_feature(None)) | {"geometry": {"type": "Point", "coordinates": [1, 2]}}]}, "$.features[0].geometry.type", "would be 'AnyCrsPoint'"),
    ],
)  # fmt: skip
def test_invalid_documents_are_refused_where_they_are_wrong(
    document: Any, path: str, reason: str
) -> None:
    with pytest.raises(InvalidGeoJsonError, match=reason) as raised:
        read_document(document)
    assert raised.value.path == path
    assert str(raised.value).startswith(f"{path}: ")


@pytest.mark.parametrize(
    ("document", "path", "reason"),
    [
        (_point([1, 2, 3, 4]), "$.features[0].geometry.coordinates", "4 numbers"),
        (_collection(_feature({"type": "Point", "coordinates": [1, 2], "measures": {"enabled": True}})), "$.features[0].geometry.measures", "measures"),
        ({"type": "CircularString", "coordinates": []}, "$.type", "JSON-FG geometry type"),
        (_collection(_feature(None, persistableReferenceCrs="{}")), "$.features[0].persistableReferenceCrs", "only on the document's root"),
        (_collection(_feature({"type": "Point", "coordinates": [1, 2], "crs": {"type": "name"}})), "$.features[0].geometry.crs", "only on the document's root"),
    ],
)  # fmt: skip
def test_what_is_not_converted_yet_is_refused(
    document: Any, path: str, reason: str
) -> None:
    with pytest.raises(UnsupportedGeoJsonError, match=reason) as raised:
        read_document(document)
    assert raised.value.path == path


_DIGITS = sys.get_int_max_str_digits()
# Twice the limit, as Python's check when writing an integer out is approximate.
_TOO_LONG = 10 ** (2 * _DIGITS)
_TOO_LONG_TEXT = "1" + "0" * (2 * _DIGITS)


@pytest.mark.skipif(not _DIGITS, reason="Python writes out integers of any length")
@pytest.mark.parametrize(
    ("document", "path", "reason"),
    [
        (_point([1, _TOO_LONG]), "$.features[0].geometry.coordinates[1]", "a number too long to show cannot"),
        ({"type": "Point", "coordinates": _TOO_LONG}, "$.coordinates", "not a number too long to show"),
        ({"type": "Point", "coordinates": [[_TOO_LONG], 1]}, "$.coordinates[0]", "a value that cannot be shown is not"),
        ({"type": "Point", "coordinates": [1, 2], "bbox": [0, 0, _TOO_LONG, 1]}, "$.bbox[2]", "a number too long to show cannot"),
        ('{"type": "Point", "coordinates": [1, ' + _TOO_LONG_TEXT + "]}", "$", "cannot be read: Exceeds the limit"),
    ],
    ids=["position", "coordinates", "nested", "bbox", "text"],
)  # fmt: skip
def test_a_number_too_long_to_write_out_is_refused(
    document: Any, path: str, reason: str
) -> None:
    with pytest.raises(InvalidGeoJsonError, match=reason) as raised:
        read_document(document)
    assert raised.value.path == path


@pytest.mark.skipif(not _DIGITS, reason="Python writes out integers of any length")
@pytest.mark.parametrize(
    ("document", "path", "reason"),
    [
        (_collection(_feature(None, properties={"n": [1, _TOO_LONG]})), "$.features[0].properties.n[1]", "an integer of more than"),
        (_collection(_feature(None, properties={_TOO_LONG: 1})), "$.features[0].properties", "a key that is an integer of more than"),
        (_collection(_feature(None, id=-_TOO_LONG)), "$.features[0].id", "an integer of more than"),
        (_collection(_feature(None, properties={"a": [_TOO_LONG], "b": _TOO_LONG})), "$.features[0].properties.a[0]", "an integer of more than"),
        (_collection(_feature(None, properties={(_TOO_LONG,): 1, "b": _TOO_LONG})), "$.features[0].properties.b", "an integer of more than"),
        (_collection(_feature(None, properties={"n": 10**_DIGITS})), "$.features[0].properties.n", "an integer of more than"),
        ('{"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"n": [1, ' + _TOO_LONG_TEXT + ']}, "geometry": null}]}', "$", "cannot be read: Exceeds the limit"),
        ('{"type": "Feature", "properties": {"n": 1' + "0" * _DIGITS + '}, "geometry": null}', "$", "cannot be read: Exceeds the limit"),
    ],
    ids=["mapping", "mapping-key", "mapping-id", "mapping-first", "mapping-tuple-key", "mapping-limit", "text", "text-limit"],
)  # fmt: skip
def test_a_number_too_long_to_write_out_is_refused_where_nothing_reads_it(
    document: object, path: str, reason: str
) -> None:
    """In a mapping as in JSON text, which Python's json refuses to read."""
    with pytest.raises(InvalidGeoJsonError, match=reason) as raised:
        read_document(document)
    assert raised.value.path == path


@pytest.mark.skipif(not _DIGITS, reason="Python writes out integers of any length")
@pytest.mark.parametrize(
    "document",
    [
        _feature(None, properties={"n": 10**_DIGITS - 1, "m": -(10**_DIGITS - 1)}),
        '{"type": "Feature", "properties": {"n": ' + "9" * _DIGITS + '}, "geometry": null}',
    ],
    ids=["mapping", "text"],
)  # fmt: skip
def test_a_number_as_long_as_python_reads_is_read(document: object) -> None:
    assert read_document(document).root["properties"]["n"] == 10**_DIGITS - 1


def test_a_high_digit_limit_does_not_slow_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """10**limit, minutes to compute at this limit, is not for integers far shorter."""

    def slow(exponent: int) -> int:
        raise AssertionError(f"computed 10**{exponent}")

    monkeypatch.setattr(_model, "_power_of_ten", slow)
    limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(100_000_000)
    try:
        document = read_document(_feature(None, id=1, properties={"n": [1, 2]}))
    finally:
        sys.set_int_max_str_digits(limit)
    assert document.root["properties"] == {"n": [1, 2]}


def test_properties_holding_themselves_are_read_as_copied() -> None:
    properties: dict[str, Any] = {"n": [1, 2]}
    properties["self"] = properties
    root = read_document(_collection(_feature(None, properties=properties))).root
    read = root["features"][0]["properties"]
    assert read["self"] is read
    assert read is not properties


@pytest.mark.skipif(not _DIGITS, reason="Python writes out integers of any length")
def test_a_number_too_long_beside_properties_holding_themselves_is_refused() -> None:
    properties: dict[str, Any] = {"n": [1, _TOO_LONG]}
    properties["self"] = properties
    with pytest.raises(InvalidGeoJsonError, match="an integer of more than") as raised:
        read_document(_collection(_feature(None, properties=properties)))
    assert raised.value.path == "$.features[0].properties.n[1]"


class _Made(Mapping[str, Any]):
    """A mapping whose one value is made anew each time it is read."""

    def __init__(self, make: Callable[[], Any]) -> None:
        self._make = make

    def __getitem__(self, key: str) -> Any:
        if key != "v":
            raise KeyError(key)
        return self._make()

    def __iter__(self) -> Iterator[str]:
        return iter(["v"])

    def __len__(self) -> int:
        return 1


@pytest.mark.skipif(not _DIGITS, reason="Python writes out integers of any length")
@pytest.mark.parametrize(
    ("made", "other"),
    [(lambda: [_TOO_LONG], lambda: [[[0]]]), (lambda: {"x": _TOO_LONG}, lambda: {"y": 0})],
    ids=["lists", "dicts"],
)  # fmt: skip
def test_a_number_too_long_in_a_value_made_as_read_is_refused(
    made: Callable[[], Any], other: Callable[[], Any]
) -> None:
    """A value freed once walked does not hide the next, made with its id."""
    properties = {"p": [_Made(made), _Made(other)]}
    with pytest.raises(InvalidGeoJsonError, match="an integer of more than"):
        read_document(_feature(None, properties=properties))


def test_harmless_foreign_members_are_not_mistaken_for_json_fg() -> None:
    source = _collection(
        _feature(None, place=None, time={"date": "2020-01-01"}),
        conformsTo=["http://example.com/profile"],
        crs=None,
    )
    document = read_document(source)
    assert document.root == source
    assert document.flavour is Flavour.GEOJSON


@pytest.mark.parametrize(
    "members",
    [
        {"conformsTo": [JSONFG_CORE]},
        {"coordRefSys": "http://www.opengis.net/def/crs/EPSG/0/25832"},
    ],
)
def test_json_fg_is_told_by_its_members(members: dict[str, Any]) -> None:
    assert read_document(_collection(**members)).flavour is Flavour.JSONFG


def test_json_fg_places_are_read_with_the_nearest_coord_ref_sys() -> None:
    utm = "http://www.opengis.net/def/crs/EPSG/0/25832"
    etrs = "http://www.opengis.net/def/crs/EPSG/0/4258"
    source = _collection(
        _feature(
            {"type": "Point", "coordinates": [9, 60]},
            place={"type": "Point", "coordinates": [500000, 6650000]},
        ),
        _feature(
            None, place={"type": "Point", "coordinates": [60, 9]}, coordRefSys=etrs
        ),
        coordRefSys=utm,
    )
    document = read_document(source)
    assert document.flavour is Flavour.JSONFG
    geometry, place, nested = document.geometries
    assert (geometry.placed, place.placed, nested.placed) == (False, True, True)
    assert geometry.path == "$.features[0].geometry"
    assert place.path == "$.features[0].place"
    assert place.scope == ("$.coordRefSys", utm)
    assert nested.scope == ("$.features[1].coordRefSys", etrs)
    assert document.root == source


def test_a_coord_ref_sys_in_a_feature_geometry_is_refused() -> None:
    geometry = {"type": "Point", "coordinates": [1, 2], "coordRefSys": "x"}
    with pytest.raises(InvalidGeoJsonError, match="WGS 84") as raised:
        read_document(_collection(_feature(geometry)))
    assert raised.value.path == "$.features[0].geometry.coordRefSys"


@pytest.mark.parametrize(
    ("members", "path"),
    [
        ({"conformsTo": [JSONFG_CORE]}, "$.conformsTo"),
        (
            {"coordRefSys": "http://www.opengis.net/def/crs/EPSG/0/25832"},
            "$.coordRefSys",
        ),
    ],
)
def test_an_anycrs_document_has_no_json_fg_members(
    members: dict[str, Any], path: str
) -> None:
    with pytest.raises(InvalidGeoJsonError, match="JSON-FG") as raised:
        read_document(_anycrs(_collection()) | members)
    assert raised.value.path == path


def test_a_withdrawn_feature_loses_its_place_too() -> None:
    document = read_document(
        _collection(_feature(None, place={"type": "Point", "coordinates": [1, 2]}))
    )
    document.withdraw(document.features[0])
    assert document.root["features"][0]["place"] is None
    assert document.withdrawn == {0}


def test_a_null_bbox_is_kept_and_not_computed() -> None:
    document = read_document(_collection(bbox=None))
    assert document.root["bbox"] is None
    assert document.bounding_boxes == ()


def test_a_non_document_is_a_type_error() -> None:
    with pytest.raises(TypeError, match="__geo_interface__"):
        read_document(42)


def _nested_collections(depth: int) -> dict[str, Any]:
    geometry: dict[str, Any] = {"type": "Point", "coordinates": [1, 2]}
    for _ in range(depth):
        geometry = {"type": "GeometryCollection", "geometries": [geometry]}
    return geometry


def _nested_collections_text(depth: int) -> str:
    collection = '{"type": "GeometryCollection", "geometries": ['
    point = '{"type": "Point", "coordinates": [1, 2]}'
    return collection * depth + point + "]}" * depth


# json or the reader gives up first, depending on the Python release and stack size.
@pytest.mark.parametrize(
    "document",
    [_nested_collections_text(100_000), _nested_collections(5_000)],
    ids=["text", "mapping"],
)
def test_a_document_nested_too_deeply_is_refused(document: object) -> None:
    with pytest.raises(InvalidGeoJsonError, match="nests too deeply") as raised:
        read_document(document)
    assert raised.value.path == "$"


def test_errors_carry_their_path_and_survive_pickling() -> None:
    error = InvalidGeoJsonError("$.features[1]", "a feature cannot be a 'Point'")
    restored = pickle.loads(pickle.dumps(error))
    assert type(restored) is InvalidGeoJsonError
    assert (restored.path, restored.reason, str(restored)) == (
        error.path,
        error.reason,
        str(error),
    )
    assert isinstance(error, GeoJsonError)
    assert isinstance(error, GeodeticEngineError)


@pytest.mark.parametrize(("name", "coordinates"), list(GEOMETRIES.items()))
def test_plain_coordinates_are_read_without_a_call_per_value(
    name: str, coordinates: Any
) -> None:
    kind = Kind(name)
    plain = _model._read_plain(coordinates, kind)
    assert plain is not None
    positions, shape = _model._read_values(coordinates, "$", kind)
    assert plain[1] == shape
    assert np.array_equal(plain[0], positions)


_COMMON = st.one_of(st.floats(-1e7, 1e7), st.integers(-(10**6), 10**6))
_ODD = st.one_of(
    st.floats(allow_nan=True, allow_infinity=True),
    st.integers(-(2**1100), 2**1100),
    st.booleans(),
    st.decimals(allow_nan=False, allow_infinity=False),
    st.builds(np.float64, st.floats(-1e3, 1e3)),
    st.sampled_from(["1", None, [1.0, 2.0], {"x": 1}]),
)


@st.composite
def _coordinates(draw: st.DrawFn) -> tuple[Kind, Any]:
    """Coordinates of a kind, mostly as JSON text reads, and sometimes not."""
    kind = draw(st.sampled_from(sorted(_model._DEPTHS)))
    odd = draw(st.booleans())
    width = draw(st.sampled_from([2, 2, 3, 3, 1, 4]))

    def number() -> Any:
        return draw(_ODD) if odd and not draw(st.integers(0, 9)) else draw(_COMMON)

    def position() -> Any:
        size = width if draw(st.integers(0, 19)) else draw(st.integers(0, 5))
        values = [number() for _ in range(size)]
        return tuple(values) if not draw(st.integers(0, 9)) else values

    def array(depth: int) -> Any:
        if depth <= 0:
            return position()
        members = [array(depth - 1) for _ in range(draw(st.integers(0, 5)))]
        if depth == 1 and members and draw(st.booleans()):
            members.append(copy.deepcopy(members[0]))
        return members

    depth = _model._DEPTHS[kind] + draw(st.sampled_from([0, 0, 0, 0, 1, -1]))
    return kind, array(depth)


@settings(max_examples=500)
@given(_coordinates())
def test_plain_coordinates_are_read_as_they_are_value_by_value(
    coordinates: tuple[Kind, Any],
) -> None:
    kind, value = coordinates
    plain = _model._read_plain(value, kind)
    try:
        positions, shape = _model._read_values(value, "$", kind)
    except GeoJsonError:
        assert plain is None
        return
    if plain is not None:
        assert plain[1] == shape
        assert plain[0].shape == positions.shape
        assert np.array_equal(plain[0].view(np.uint64), positions.view(np.uint64))
