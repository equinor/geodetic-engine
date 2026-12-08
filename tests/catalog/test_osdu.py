"""What a database built from an OSDU catalogue adds to a listing."""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pyproj
import pytest

from geodetic_engine import catalog
from geodetic_engine.osdudb.build import build
from geodetic_engine.osdudb.config import OsduBuildConfig
from tests.support import installed_proj_db, reading_proj_data

CATALOG = (
    Path(__file__).parents[2]
    / "catalogs"
    / "osdu"
    / "CRS_CT_osdu_official_crs_catalog.json"
)
RECORD = re.compile(
    r"reference-data--(?:CoordinateReferenceSystem:\w+|CoordinateTransformation)"
    r":\w+::[\w.]+(?:::[\w.]+)?"
)
WANTED = (
    "reference-data--CoordinateReferenceSystem:BoundGeographic2D:EPSG::4230_EPSG::1612",
    "reference-data--CoordinateReferenceSystem:BoundProjected:EPSG::23031_EPSG::1612",
    "reference-data--CoordinateReferenceSystem:Geographic2D:EPSG::4258",
    "reference-data--CoordinateReferenceSystem:Projected:EPSG::23031",
    "reference-data--CoordinateTransformation:EPSG::1612",
    "reference-data--CoordinateTransformation:EPSG::1613",
)


@pytest.fixture(scope="module")
def osdu_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A proj.db built from a few official catalogue records."""
    document = json.loads(CATALOG.read_text(encoding="utf-8"))
    records = {
        record["id"].split(":", 1)[1]: record for record in document["ReferenceData"]
    }
    wanted = list(WANTED)
    chosen: dict[str, Any] = {}
    while wanted:
        key = wanted.pop()
        if key not in chosen and key in records:
            chosen[key] = records[key]
            wanted += RECORD.findall(json.dumps(records[key]))
    subset = tmp_path_factory.mktemp("catalog") / "CRS_CT.json"
    subset.write_text(
        json.dumps({**document, "ReferenceData": list(chosen.values())}),
        encoding="utf-8",
    )
    directory = tmp_path_factory.mktemp("osdu-proj-data")
    build(
        OsduBuildConfig(
            catalog=subset,
            base_proj_db=installed_proj_db(),
            output_db=directory / "proj.db",
        )
    )
    return directory


@pytest.fixture
def reading_osdu(osdu_database: Path) -> Iterator[None]:
    previous = pyproj.datadir.get_data_dir()
    pyproj.datadir.set_data_dir(f"{osdu_database}{os.pathsep}{previous}")
    try:
        yield
    finally:
        pyproj.datadir.set_data_dir(previous)


@pytest.mark.usefixtures("reading_osdu")
def test_a_bound_crs_is_listed_as_one() -> None:
    bound = catalog.crs(bound=True, authority="OSDU")
    assert bound
    entry = next(e for e in bound if "1612" in " ".join(e.osdu_ids))
    assert entry.projjson_type == "BoundCRS"
    assert entry.to_json_dict()["type"] == "BoundCRS"
    assert entry.has_persistable_reference
    assert entry.to_summary_dict()["osdu_ids"] == list(entry.osdu_ids)


@pytest.mark.usefixtures("reading_osdu")
def test_epsg_objects_carry_their_osdu_ids() -> None:
    ed50_utm = catalog.crs(code="EPSG:23031").one()
    assert ed50_utm.osdu_ids == (
        "reference-data--CoordinateReferenceSystem:Projected:EPSG::23031",
    )
    operation = catalog.operations(code="EPSG:1612").one()
    assert operation.osdu_ids == (
        "reference-data--CoordinateTransformation:EPSG::1612",
    )
    assert operation.has_persistable_reference


@pytest.mark.usefixtures("reading_osdu")
def test_osdu_record_ids_round_trip_through_code() -> None:
    crs = catalog.crs(code="EPSG:23031").one()
    coordinate_transform = catalog.operations(code="EPSG:1613").one()
    for find, entry in (
        (catalog.crs, crs),
        (catalog.operations, coordinate_transform),
    ):
        (identifier,) = entry.osdu_ids
        assert find(code=identifier).one() == entry
        assert find(code=f"osdu:{identifier}:").one() == entry
        assert (
            find(authority="EPSG", code=f"other-partition:{identifier}:17").one()
            == entry
        )


@pytest.mark.usefixtures("reading_osdu")
def test_osdu_code_matches_the_full_id_and_pages_a_mixed_query() -> None:
    identifier = "reference-data--CoordinateReferenceSystem:Projected:EPSG::23031"
    unknown = identifier.replace(":Projected:", ":Geographic2D:")
    assert not catalog.crs(code=f"osdu:{unknown}:")
    page = catalog.crs(
        code=(unknown, identifier, f"osdu:{identifier}:", "EPSG:23031", "EPSG:4326"),
        limit=1,
        offset=1,
    )
    assert page.one().authority_code == "EPSG:23031"
    with pytest.raises(catalog.InvalidFilterError, match="outside authority"):
        catalog.crs(code=identifier, authority="OSDU")


@pytest.mark.parametrize(
    ("find", "identifier"),
    [
        (catalog.crs, "reference-data--CoordinateTransformation:EPSG::1613"),
        (
            catalog.operations,
            "reference-data--CoordinateReferenceSystem:Projected:EPSG::23031",
        ),
        (catalog.crs, "bad partition:reference-data--CoordinateReferenceSystem:Record"),
    ],
)
def test_wrong_type_and_malformed_osdu_record_ids_are_refused(
    find: Any, identifier: str
) -> None:
    with pytest.raises(catalog.InvalidFilterError, match="record ID"):
        find(code=identifier)


@pytest.mark.usefixtures("reading_osdu")
def test_an_osdu_id_can_name_a_base_crs() -> None:
    identifier = "reference-data--CoordinateReferenceSystem:Geographic2D:EPSG::4258"
    found = catalog.crs(code=(25832, 32632), base_crs=f"osdu:{identifier}:")
    assert found.one().authority_code == "EPSG:25832"
    with pytest.raises(catalog.InvalidFilterError, match="base CRS"):
        catalog.crs(base_crs=identifier.replace("4258", "32632"))


@pytest.mark.usefixtures("reading_osdu")
def test_bound_crs_filters_use_the_wrapped_source_not_the_hub() -> None:
    identifier = "reference-data--CoordinateReferenceSystem:BoundProjected:EPSG::23031_EPSG::1612"
    projected = catalog.crs(code=identifier, base_crs="EPSG:23031").one()
    assert projected.bound
    assert not catalog.crs(code=identifier, base_crs=["EPSG:4230", "EPSG:4326"])
    assert catalog.crs(code=identifier, horizontal_unit="metre").one() == projected
    assert catalog.crs(code=identifier, hub_crs="EPSG:4326").one() == projected
    assert not catalog.crs(code=identifier, hub_crs="EPSG:23031")


@pytest.mark.usefixtures("reading_osdu")
def test_bound_and_wgs84_true_returns_either_condition_before_paging() -> None:
    projected_id = next(item for item in WANTED if ":BoundProjected:" in item)
    geographic_id = next(item for item in WANTED if ":BoundGeographic2D:" in item)
    projected = catalog.crs(code=projected_id).one()
    geographic = catalog.crs(code=geographic_id).one()
    codes = (25832, 32632, 4326, 4979, projected, projected_id, geographic_id)
    projected_page = catalog.crs(
        code=codes, kind="projected", bound=True, based_on_wgs84=True, limit=2
    )
    assert [entry.authority_code for entry in projected_page] == [
        "EPSG:32632",
        projected.authority_code,
    ]
    assert (
        catalog.crs(
            code=codes,
            kind="projected",
            bound=True,
            based_on_wgs84=True,
            limit=1,
            offset=1,
        ).one()
        == projected
    )
    assert [
        entry.authority_code
        for entry in catalog.crs(
            code=codes, kind="geographic_2d", bound=True, based_on_wgs84=True
        )
    ] == ["EPSG:4326", geographic.authority_code]
    assert (
        catalog.crs(
            code=codes, kind="geographic_2d", bound=True, based_on_wgs84=False
        ).one()
        == geographic
    )
    assert (
        catalog.crs(code=codes, kind="geographic_2d", bound=False, based_on_wgs84=True)
        .one()
        .authority_code
        == "EPSG:4326"
    )


@pytest.mark.usefixtures("reading_osdu")
def test_an_osdu_record_id_names_a_crs_to_filter_by() -> None:
    found = catalog.operations(
        source_crs="osdu:reference-data--CoordinateReferenceSystem:Geographic2D:EPSG::4230:",
        target_crs="EPSG:4326",
    )
    assert "EPSG:1612" in {e.authority_code for e in found}


@pytest.mark.usefixtures("reading_osdu")
def test_a_bound_crs_names_the_crs_it_wraps_however_it_is_given() -> None:
    bound = next(
        e
        for e in catalog.crs(bound=True, authority="OSDU")
        if e.kind is catalog.CrsKind.GEOGRAPHIC_2D
    )
    expected = {
        e.authority_code
        for e in catalog.operations(source_crs="EPSG:4230", target_crs="EPSG:4326")
    }
    assert "EPSG:1612" in expected
    for source in (bound, bound.authority_code, bound.name, bound.resolve()):
        found = catalog.operations(source_crs=source, target_crs="EPSG:4326")
        assert {e.authority_code for e in found} == expected


@pytest.mark.usefixtures("reading_osdu")
def test_the_export_of_an_osdu_listing_validates(listing_validator: Any) -> None:
    document = catalog.crs(authority="OSDU").to_json_dict(include_definitions=True)
    listing_validator.validate(document)


def test_every_axis_unit_the_catalogue_states_finds_its_crss() -> None:
    document = json.loads(CATALOG.read_text(encoding="utf-8"))
    stated: dict[str, set[str]] = defaultdict(set)
    for record in document["ReferenceData"]:
        data = record["data"]
        if "--CoordinateReferenceSystem:" not in record["id"]:
            continue
        if data.get("CodeSpace") != "EPSG":
            continue
        for role, unit_id in (data.get("CoordinateSystem") or {}).items():
            if role in ("HorizontalAxisUnitID", "VerticalAxisUnitID"):
                stated[unit_id].add(f"EPSG:{data['Code']}")
    assert any(":ft%5BUS%5D:" in unit_id for unit_id in stated)
    for unit_id, codes in stated.items():
        known = {e.authority_code for e in catalog.crs(code=codes, deprecated=None)}
        assert known, unit_id
        found = catalog.crs(code=codes, deprecated=None, unit=unit_id)
        assert {e.authority_code for e in found} == known, unit_id


def test_a_stock_database_records_no_osdu_ids() -> None:
    def check() -> None:
        entry = catalog.crs(code="EPSG:23031").one()
        assert not entry.has_persistable_reference
        assert "osdu_ids" not in entry.to_summary_dict()
        assert not catalog.crs(
            code="reference-data--CoordinateReferenceSystem:Projected:EPSG::23031"
        )
        assert not catalog.operations(
            code="reference-data--CoordinateTransformation:EPSG::1613"
        )

    reading_proj_data(installed_proj_db().parent, check)
