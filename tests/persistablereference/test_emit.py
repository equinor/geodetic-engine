"""Writing definitions back out, which PROJ will not do for a transformation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pyproj import CRS, Transformer
from pyproj.crs import BoundCRS, CoordinateOperation

from geodetic_engine.persistablereference import (
    AuthorityCode,
    BindingError,
    CrsReference,
    Kind,
    MalformedReferenceError,
    UnsupportedMethodError,
    UnsupportedReferenceError,
    esriwkt,
    operation_from_geogtran,
    parse_persistable_reference,
    to_persistable_reference,
)
from geodetic_engine.persistablereference.emit import geogtran
from tests.persistablereference.conftest import MOLODENSKY_BADEKAS, cases

READABLE = [case for case in cases() if not case.startswith("refused_")]
# Read into a PROJ-based step, which has no EPSG method and so no ESRI name.
WRITABLE = [case for case in READABLE if case != "st_reversible_polynomial"]

CATALOGUE = (
    Path(__file__).resolve().parents[2]
    / "catalogs/osdu/CRS_CT_osdu_official_crs_catalog.json"
)

# Somewhere inside the domain of every fixture CRS is not a thing that exists,
# so round trips are compared where the projections are well behaved rather
# than at an origin a thousand kilometres outside the area of use.
PROBES = ((500000.0, 6600000.0), (400000.0, 5000000.0))


@pytest.mark.parametrize("case", WRITABLE)
def test_everything_that_reads_writes_again(case: str, payload: Any) -> None:
    """A definition this package accepts is one it can state."""
    original = parse_persistable_reference(payload(case))
    built = (
        original.to_crs()
        if isinstance(original, CrsReference)
        else original.to_operation()
    )
    again = parse_persistable_reference(to_persistable_reference(built))
    assert again.kind is original.kind


def test_a_polynomial_is_refused_on_writing(payload: Any) -> None:
    operation = parse_persistable_reference(
        payload("st_reversible_polynomial")
    ).to_operation()
    with pytest.raises(UnsupportedMethodError, match="no EPSG code"):
        to_persistable_reference(operation)


def test_a_chain_with_an_inverted_step_is_refused() -> None:
    """EPSG:4837 applies ED50 to WGS 84 (18) inverted; written out, it reads forwards."""
    with pytest.raises(UnsupportedReferenceError, match="inverted"):
        to_persistable_reference(CoordinateOperation.from_epsg(4837))


@pytest.mark.parametrize(
    "case",
    [
        case
        for case in READABLE
        if case.startswith(("lbc_", "ebc_")) and case != "lbc_vertical"
    ],
)
def test_a_crs_round_trips_to_the_same_coordinates(case: str, payload: Any) -> None:
    """What comes back transforms points the way what went in did.

    A vertical CRS is left out: there is no horizontal transformation to compare
    it through, and its round trip is covered above.
    """
    original = parse_persistable_reference(payload(case)).to_crs()
    rebuilt = parse_persistable_reference(to_persistable_reference(original)).to_crs()
    before = Transformer.from_crs(original, "EPSG:4326", always_xy=True)
    after = Transformer.from_crs(rebuilt, "EPSG:4326", always_xy=True)
    for x, y in PROBES:
        assert before.transform(x, y) == pytest.approx(after.transform(x, y), abs=1e-9)


def test_a_bound_crs_keeps_its_transformation(payload: Any) -> None:
    """PROJ's own ESRI export drops it silently, so this is the thing to check."""
    original = parse_persistable_reference(
        payload("ebc_projected_position_vector")
    ).to_crs()
    written = to_persistable_reference(original)
    again = parse_persistable_reference(written)
    assert again.kind is Kind.EARLY_BOUND_CRS
    assert again.is_bound
    assert again.to_crs().is_bound


def test_the_transformation_written_is_the_one_read(payload: Any) -> None:
    """Parameters survive the trip through ESRI's unitless dialect."""
    original = parse_persistable_reference(payload("st_position_vector")).to_operation()
    rebuilt = parse_persistable_reference(
        to_persistable_reference(original)
    ).to_operation()
    assert rebuilt.method_name == original.method_name
    assert [parameter.value for parameter in rebuilt.params] == [
        parameter.value for parameter in original.params
    ]


@pytest.mark.parametrize("index", [0, 3, 6])
@pytest.mark.parametrize("authority", ["OSDU", "CUSTOM"])
def test_numeric_parameter_codes_require_the_epsg_authority(
    index: int, authority: str, payload: Any
) -> None:
    definition = (
        parse_persistable_reference(payload("st_position_vector"))
        .to_operation()
        .to_json_dict()
    )
    definition["parameters"][index]["id"]["authority"] = authority
    operation = CoordinateOperation.from_json_dict(definition)
    assert operation.to_json_dict()["parameters"][index]["id"]["authority"] == authority
    with pytest.raises(UnsupportedMethodError, match=r"parameter .* with no EPSG code"):
        to_persistable_reference(operation)


def test_parameters_are_restated_in_the_unit_esri_implies() -> None:
    """EPSG states these rotations in microradians; ESRI reads arc-seconds."""
    epsg = CoordinateOperation.from_authority("EPSG", "1066")
    rotations = {
        parameter.name: (parameter.value, parameter.unit_name)
        for parameter in epsg.params
        if parameter.name.endswith("axis rotation")
    }
    assert {unit for _, unit in rotations.values()} == {"microradian"}

    written = esriwkt.read(esriwkt.write(geogtran(epsg)))
    stated = {
        node.name: node.values[0]
        for node in written.nodes("PARAMETER")
        if node.name.endswith("_Axis_Rotation")
    }
    # One microradian is 0.2062648... arc-seconds.
    assert stated["X_Axis_Rotation"] == pytest.approx(
        rotations["X-axis rotation"][0] * 1e-06 / 4.84813681109536e-06
    )
    assert parse_persistable_reference(
        to_persistable_reference(epsg)
    ).to_operation().params[3].value == (pytest.approx(stated["X_Axis_Rotation"]))


def test_a_ten_parameter_transformation_round_trips() -> None:
    """The pivot ordinates are written back under the names ESRI reads."""
    original = parse_persistable_reference(MOLODENSKY_BADEKAS).to_operation()
    rebuilt = parse_persistable_reference(
        to_persistable_reference(original)
    ).to_operation()
    assert rebuilt.method_name == original.method_name
    assert [parameter.value for parameter in rebuilt.params] == [
        parameter.value for parameter in original.params
    ]


def test_a_grid_transformation_is_written_as_one_dataset(payload: Any) -> None:
    """EPSG's two NADCON files are the one dataset ESRI names."""
    original = parse_persistable_reference(payload("st_nadcon_grid")).to_operation()
    parameters = geogtran(original).nodes("PARAMETER")
    assert len(parameters) == 1
    assert parameters[0].name == "Dataset_conus"

    rebuilt = parse_persistable_reference(
        to_persistable_reference(original)
    ).to_operation()
    assert [parameter.value for parameter in rebuilt.params] == [
        "conus.las",
        "conus.los",
    ]


def test_no_authority_is_claimed_unless_one_is_given() -> None:
    """A code is a claim about a register, and this package will not invent one."""
    written = parse_persistable_reference(
        to_persistable_reference(CRS.from_epsg(23032))
    )
    assert written.authority_code is None

    stamped = parse_persistable_reference(
        to_persistable_reference(
            CRS.from_epsg(23032), authority=AuthorityCode("OSDU", "1")
        )
    )
    assert str(stamped.authority_code) == "OSDU:1"


@pytest.fixture(scope="module")
def published() -> dict[str, dict[str, Any]]:
    """The official catalogue's persistable references, by record ``data.ID``."""
    document = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    return {
        record["data"]["ID"]: json.loads(record["data"]["PersistableReference"])
        for record in document["ReferenceData"]
        if record["data"].get("PersistableReference")
    }


def test_a_crs_states_its_code_in_its_esri_wkt_as_the_catalogue_does(
    published: dict[str, dict[str, Any]],
) -> None:
    """The WKT states what the definition is; it needs no authority= for that."""
    written = json.loads(to_persistable_reference(CRS.from_epsg(23031)))
    assert written["wkt"] == published["Projected:EPSG::23031"]["wkt"]
    assert written["wkt"].endswith(',AUTHORITY["EPSG",23031]]')
    assert "authCode" not in written


def test_each_step_of_a_chain_states_its_own_code_as_the_catalogue_does(
    published: dict[str, dict[str, Any]],
) -> None:
    written = json.loads(
        to_persistable_reference(CoordinateOperation.from_authority("EPSG", 8517))
    )
    steps = [step["authCode"] for step in written["cts"]]
    assert steps == [step["authCode"] for step in published["EPSG::8517"]["cts"]]
    assert steps == [
        {"auth": "EPSG", "code": "1528"},
        {"auth": "EPSG", "code": "1527"},
    ]
    for step in written["cts"]:
        assert esriwkt.read(step["wkt"]).node("AUTHORITY").children == (
            "EPSG",
            int(step["authCode"]["code"]),
        )
    assert "authCode" not in written


def test_a_crs_with_no_id_states_no_code_and_reads_back_as_before() -> None:
    registered = CRS.from_epsg(27398)
    unidentified = CRS.from_wkt(registered.to_wkt("WKT1_ESRI"))
    written = to_persistable_reference(unidentified)
    assert json.loads(written)["wkt"] == registered.to_wkt("WKT1_ESRI")
    assert parse_persistable_reference(written).to_crs().equals(unidentified)


@pytest.mark.parametrize("code", [9895, 5972], ids=["projected-3d", "compound"])
def test_esri_wkt_of_two_elements_states_no_authority(code: int) -> None:
    """PROJ writes these as PROJCS[...],VERTCS[...]; one AUTHORITY cannot end both."""
    crs = CRS.from_epsg(code)
    written = to_persistable_reference(crs)
    assert json.loads(written)["wkt"] == crs.to_wkt("WKT1_ESRI")
    parse_persistable_reference(written).to_crs()


def test_an_authority_that_would_change_the_crs_read_back_is_not_written() -> None:
    """With it, PROJ reads S-JTSK [JTSK03] / Krovak with its axes swapped."""
    crs = CRS.from_epsg(8352)
    written = json.loads(to_persistable_reference(crs))["wkt"]
    assert "AUTHORITY" not in written
    read = parse_persistable_reference(json.dumps({"type": "LBC", "wkt": written}))
    point = (15.0, 49.8)
    expected = Transformer.from_crs(crs.geodetic_crs, crs, always_xy=True)
    actual = Transformer.from_crs(
        read.to_crs().geodetic_crs, read.to_crs(), always_xy=True
    )
    assert actual.transform(*point) == pytest.approx(
        expected.transform(*point), abs=1e-6
    )


def test_members_are_written_in_the_catalogues_alphabetical_order() -> None:
    def sorted_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in pairs]
        assert keys == sorted(keys)
        return dict(pairs)

    bound = BoundCRS(
        CRS.from_epsg(23032),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", "1612"),
    )
    for value in (CRS.from_epsg(27398), CoordinateOperation.from_epsg(8517), bound):
        written = to_persistable_reference(
            value, authority=AuthorityCode("EPSG", "27398"), version="PE_10_9_1"
        )
        json.loads(written, object_pairs_hook=sorted_members)
    assert to_persistable_reference(
        CRS.from_epsg(27398), authority=AuthorityCode("EPSG", "27398")
    ).startswith('{"authCode":')


def test_a_bound_projected_crs_is_written_through_its_geographic_parts() -> None:
    """A GEOGTRAN goes between geographic CRSs even when the CRS bound is projected."""
    bound = BoundCRS(
        CRS.from_epsg(23032),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", "1612"),
    )
    payload = to_persistable_reference(bound)
    written = parse_persistable_reference(payload)
    assert written.kind is Kind.EARLY_BOUND_CRS
    assert written.to_crs().is_bound
    # Each part states its own code; the bound CRS, which has none, states none.
    stated = json.loads(payload)
    assert "authCode" not in stated
    assert stated["lateBoundCRS"]["authCode"] == {"auth": "EPSG", "code": "23032"}
    assert stated["singleCT"]["authCode"] == {"auth": "EPSG", "code": "1612"}


def test_a_bound_crs_on_another_datum_than_its_transformation_is_refused() -> None:
    """ED50 / UTM zone 31N bound by ETRS89 to WGS 84 (1) would not read back."""
    operation = CoordinateOperation.from_authority("EPSG", 1149)
    hub = CRS.from_json_dict(operation.to_json_dict()["target_crs"])
    bound = CRS(BoundCRS(CRS.from_epsg(23031), hub, operation).to_json_dict())
    with pytest.raises(
        BindingError, match=r"EPSG:1149 transforms from ETRS89, and .* is on ED50"
    ):
        to_persistable_reference(bound)


@pytest.mark.parametrize("code", ["4441", "15596", "1035"])
def test_a_method_esri_has_no_name_for_is_refused(code: str) -> None:
    """Writing it as the nearest method that fits would change the transformation."""
    with pytest.raises(UnsupportedMethodError, match="no ESRI equivalent"):
        geogtran(CoordinateOperation.from_authority("EPSG", code))


def test_a_prime_meridian_change_is_written_as_esri_does() -> None:
    """ESRI states EPSG:1763 with no parameter, the two PRIMEMs carrying it."""
    operation = CoordinateOperation.from_epsg(1763)
    written = geogtran(operation)
    assert not written.nodes("PARAMETER")
    again = operation_from_geogtran(esriwkt.write(written))
    mine, epsg = (
        Transformer.from_pipeline(o.to_json(), always_xy=True)
        for o in (again, operation)
    )
    assert mine.transform(0.0, 50.0) == pytest.approx(
        epsg.transform(0.0, 50.0), abs=1e-9
    )


def test_an_offset_across_a_prime_meridian_change_is_refused() -> None:
    """EPSG:1764 is not the Paris meridian, and ESRI would read it back as one."""
    with pytest.raises(UnsupportedReferenceError, match="prime meridians"):
        geogtran(CoordinateOperation.from_epsg(1764))


@pytest.mark.parametrize("accuracy", ["unknown", "", "5 m", "nan", "inf", "-1"])
def test_an_accuracy_that_cannot_be_read_back_is_refused(accuracy: str) -> None:
    """PROJJSON takes any string; the reader takes one non-negative number."""
    definition = CoordinateOperation.from_epsg(1149).to_json_dict()
    definition["accuracy"] = accuracy
    with pytest.raises(UnsupportedReferenceError, match="accuracy"):
        geogtran(CoordinateOperation.from_json_dict(definition))


@pytest.mark.parametrize("code", [7912, 7789])
def test_dynamic_datums_are_not_exported_as_static_datums(code: int) -> None:
    with pytest.raises(UnsupportedReferenceError, match="dynamic datum"):
        to_persistable_reference(CRS.from_epsg(code))


def test_dynamic_datum_in_a_compound_crs_is_refused() -> None:
    from pyproj.crs import CompoundCRS

    compound = CompoundCRS(
        "dynamic compound", [CRS.from_epsg(9000), CRS.from_epsg(5703)]
    )
    with pytest.raises(UnsupportedReferenceError, match="dynamic datum"):
        to_persistable_reference(compound)


def test_proj_export_errors_use_the_package_exception() -> None:
    with pytest.raises(MalformedReferenceError, match="ESRI WKT"):
        to_persistable_reference(CRS.from_epsg(4978))


@pytest.mark.parametrize("code", ["survey_1", "custom:shift-2"])
def test_operation_identifiers_can_be_alphanumeric(code: str, payload: Any) -> None:
    original = parse_persistable_reference(payload("st_position_vector")).to_operation()
    definition = original.to_json_dict()
    definition["id"] = {"authority": "OSDU", "code": code}
    operation = CoordinateOperation.from_json_dict(definition)
    written = parse_persistable_reference(to_persistable_reference(operation))
    assert written.steps[0].node("AUTHORITY").children == ("OSDU", code)
    assert [parameter.value for parameter in written.to_operation().params] == [
        parameter.value for parameter in original.params
    ]


@pytest.fixture(scope="module")
def esri_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A built proj.db recording a few of Esri's transformations."""
    from geodetic_engine.osdudb.build import build
    from tests.osdudb.conftest import make_config, write_catalog
    from tests.osdudb.test_cli import geographic
    from tests.support import (
        committed_esri_entries,
        installed_proj_db,
        write_esri_release,
    )

    root = tmp_path_factory.mktemp("esri")
    release = write_esri_release(
        root / "esri" / "3.6.0",
        {"geogtran": committed_esri_entries("geogtran", 1612, 1640, 1528, 1527)},
    )
    catalog = write_catalog(root / "CRS_CT.json", geographic())
    output = root / "db" / "proj.db"
    build(make_config(installed_proj_db(), output, catalog, esri_release=release))
    return output


def _with_esri(database: Path, write: Any) -> Any:
    from tests.support import reading_proj_data

    return reading_proj_data(database.parent, write)


def test_a_transformation_esri_defines_is_written_as_the_catalogue_publishes_it(
    esri_database: Path, published: dict[str, dict[str, Any]]
) -> None:
    written = _with_esri(
        esri_database,
        lambda: to_persistable_reference(
            CoordinateOperation.from_authority("EPSG", "1612"),
            authority=AuthorityCode("EPSG", "1612"),
            version="PE_10_9_1",
        ),
    )

    assert written == json.dumps(
        published["EPSG::1612"], separators=(",", ":"), sort_keys=True
    )


def test_esri_s_definition_is_not_taken_where_it_is_not_this_transformation(
    esri_database: Path,
) -> None:
    operation = CoordinateOperation.from_authority("EPSG", "1640")

    written = json.loads(
        _with_esri(esri_database, lambda: to_persistable_reference(operation))
    )

    assert written["wkt"] == esriwkt.write(geogtran(operation))
    assert written["name"] == operation.name


def test_a_name_given_replaces_esri_s_name_and_nothing_else(
    esri_database: Path,
) -> None:
    operation = CoordinateOperation.from_authority("EPSG", "1612")
    esri = json.loads(
        _with_esri(esri_database, lambda: to_persistable_reference(operation))
    )

    named = json.loads(
        _with_esri(
            esri_database, lambda: to_persistable_reference(operation, name="Mine")
        )
    )

    assert named["name"] == "Mine"
    assert named["wkt"] == esri["wkt"].replace(
        'GEOGTRAN["ED_1950_To_WGS_1984_23",', 'GEOGTRAN["Mine",', 1
    )


def test_the_steps_of_a_chain_and_the_shift_of_a_bound_crs_are_esri_s_too(
    esri_database: Path, published: dict[str, dict[str, Any]]
) -> None:
    chain = json.loads(
        _with_esri(
            esri_database,
            lambda: to_persistable_reference(
                CoordinateOperation.from_authority("EPSG", 8517), version="PE_10_9_1"
            ),
        )
    )
    assert chain["cts"] == published["EPSG::8517"]["cts"]

    bound = BoundCRS(
        CRS.from_epsg(23031),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", "1612"),
    )
    early = json.loads(
        _with_esri(esri_database, lambda: to_persistable_reference(bound))
    )
    expected = {
        key: value for key, value in published["EPSG::1612"].items() if key != "ver"
    }
    assert early["singleCT"] == expected


def test_a_version_given_is_stated_on_every_part_as_the_catalogue_states_it() -> None:
    written = json.loads(
        to_persistable_reference(
            CoordinateOperation.from_authority("EPSG", 8517), version="PE_10_9_1"
        )
    )

    assert written["ver"] == "PE_10_9_1"
    assert [step["ver"] for step in written["cts"]] == ["PE_10_9_1", "PE_10_9_1"]


def test_a_proj_wrapped_authority_is_not_written_as_a_code() -> None:
    """DERIVED_FROM(EPSG) is PROJ's wrapper, not a registered authority."""
    definition = CoordinateOperation.from_authority("EPSG", "1612").to_json_dict()
    derived = CoordinateOperation.from_json_dict(
        definition | {"id": {"authority": "DERIVED_FROM(EPSG)", "code": 1612}}
    )
    written = json.loads(to_persistable_reference(derived))
    assert "DERIVED_FROM" not in written["wkt"]
    bound = BoundCRS(CRS.from_epsg(23031), CRS.from_epsg(4326), derived)
    early = json.loads(to_persistable_reference(bound))
    assert "authCode" not in early["singleCT"]
    assert "DERIVED_FROM" not in early["singleCT"]["wkt"]
