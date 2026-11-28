"""Legacy (v1) payloads read as the current-format payloads they restate.

The OSDU CRS conversion service reads two spellings of a persistableReference,
and its own tests state the same CRSs, transformations and units in both. Those
pairs are ``legacy_vectors.json``, and the claim checked against every one of
them is that the legacy payload reads as its twin: the same object once
restated, the same reference once parsed, and the same PROJ object, or the same
refusal, once built.

The rest is what the vectors cannot show, being well formed: the ways a legacy
payload may be encoded, which payloads are taken for legacy ones, and how a
broken one is refused.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from dataclasses import replace
from typing import Any
from urllib.parse import quote, quote_plus, unquote

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from geodetic_engine.errors import GeodeticEngineError
from geodetic_engine.persistablereference import (
    AnyReference,
    AuthorityCode,
    CrsReference,
    Kind,
    MalformedReferenceError,
    OperationReference,
    PersistableReferenceError,
    UnitReference,
    UnsupportedReferenceError,
    looks_like_reference,
    parse_persistable_reference,
    pretty_persistable_reference,
)
from geodetic_engine.persistablereference.envelope import decode, json_object
from tests.persistablereference.utils.legacy_vectors import (
    Twin,
    current_of,
    decoded,
    encoded,
    record,
    reference,
    references,
    units,
)

REFERENCES = references()
UNITS = units()

# One of each kind, and the deepest the format nests: a bound CRS whose
# compound transformation states its steps encoded three times over.
ONE_OF_EACH = [
    "LB_DGN95",
    "EB_PSAD56_1209",
    "STRF_DGN95_WGS84",
    "CTRF_NAD27_FALLBACK",
    "EB_NAD27_UTM11_Fallback",
]
DEEPEST = reference("EB_NAD27_UTM11_Fallback")
BOUND = reference("EB_PSAD56_1209")


def stated(parsed: AnyReference) -> AnyReference:
    """A reference without the payload it, and each reference in it, was read from."""
    if isinstance(parsed, CrsReference):
        return replace(
            parsed,
            raw="",
            late_bound=parsed.late_bound and stated(parsed.late_bound),
            operation=parsed.operation and stated(parsed.operation),
        )
    return replace(parsed, raw="")


def built(payload: str) -> tuple[str, str]:
    """What a payload builds, as PROJJSON, or the refusal and its reason."""
    parsed = parse_persistable_reference(payload)
    assert isinstance(parsed, CrsReference | OperationReference)
    try:
        if isinstance(parsed, CrsReference):
            return "built", parsed.to_crs().to_json()
        return "built", parsed.to_operation().to_json()
    except GeodeticEngineError as error:
        return type(error).__name__, str(error)


def named(twin: Twin) -> str:
    return twin.name


@pytest.mark.parametrize("twin", REFERENCES, ids=named)
def test_a_legacy_payload_is_restated_as_its_twin(twin: Twin) -> None:
    """Member for member, the object read is the one the service states."""
    assert decode(twin.legacy).data == json.loads(twin.current)


@pytest.mark.parametrize("twin", REFERENCES, ids=named)
def test_a_legacy_payload_parses_to_the_reference_its_twin_states(twin: Twin) -> None:
    legacy = parse_persistable_reference(twin.legacy)
    assert stated(legacy) == stated(parse_persistable_reference(twin.current))
    assert legacy.raw == twin.legacy
    assert looks_like_reference(twin.legacy)


@pytest.mark.parametrize("twin", REFERENCES, ids=named)
def test_a_legacy_payload_builds_what_its_twin_builds(twin: Twin) -> None:
    """The same PROJ object, or the same refusal for the same reason."""
    assert built(twin.legacy) == built(twin.current)


@pytest.mark.parametrize("twin", UNITS, ids=named)
def test_a_legacy_unit_parses_to_the_unit_its_twin_states(twin: Twin) -> None:
    legacy = parse_persistable_reference(twin.legacy)
    assert isinstance(legacy, UnitReference)
    assert stated(legacy) == stated(parse_persistable_reference(twin.current))
    assert legacy.raw == twin.legacy
    assert looks_like_reference(twin.legacy)


def test_the_reference_of_a_storage_record_is_read() -> None:
    """A record carries the payload as a string, and that string is the input."""
    payload = record()["data"]["PersistableReference"]
    parsed = parse_persistable_reference(payload)
    assert parsed.kind is Kind.LATE_BOUND_CRS
    assert stated(parsed) == stated(parse_persistable_reference(current_of(payload)))


def test_a_legacy_crs_states_its_name_version_and_authority_code() -> None:
    twin = reference("LB_DGN95_UTM48N")
    parsed = parse_persistable_reference(twin.legacy)
    assert isinstance(parsed, CrsReference)
    assert parsed.raw == twin.legacy
    assert parsed.kind is Kind.LATE_BOUND_CRS
    assert parsed.name == "DGN_1995_UTM_Zone_48N"
    assert parsed.version == "PE_10_3_1"
    assert parsed.authority_code == AuthorityCode("EPSG", "23868")
    assert parsed.wkt.startswith('PROJCS["DGN_1995_UTM_Zone_48N",')
    assert not parsed.is_bound
    assert parsed.to_crs().to_epsg() == 23868


def test_a_legacy_bound_crs_carries_its_crs_and_its_transformation() -> None:
    parsed = parse_persistable_reference(BOUND.legacy)
    assert isinstance(parsed, CrsReference)
    assert parsed.kind is Kind.EARLY_BOUND_CRS
    assert parsed.name == "PSAD56 * DMA-Ven [4248,1209]"
    assert parsed.authority_code == AuthorityCode("SLB", "4248009")
    assert parsed.late_bound is not None and parsed.operation is not None
    assert parsed.late_bound.kind is Kind.LATE_BOUND_CRS
    assert parsed.late_bound.authority_code == AuthorityCode("EPSG", "4248")
    assert parsed.wkt == parsed.late_bound.wkt
    assert parsed.operation.kind is Kind.TRANSFORMATION
    assert parsed.operation.authority_code == AuthorityCode("EPSG", "1209")
    assert parsed.operation.version == "PE_10_3_1"
    assert parsed.operation.method_names == ("Geocentric_Translation",)
    crs = parsed.to_crs()
    assert crs.is_bound
    assert crs.coordinate_operation.name == "PSAD_1956_To_WGS_1984_9"


def test_a_legacy_transformation_builds_its_operation() -> None:
    parsed = parse_persistable_reference(reference("STRF_Egy_WGS84").legacy)
    assert isinstance(parsed, OperationReference)
    assert parsed.kind is Kind.TRANSFORMATION
    assert parsed.authority_code == AuthorityCode("EPSG", "15846")
    assert not parsed.is_concatenated
    operation = parsed.to_operation()
    assert operation.method_name == "Geocentric translations (geog2D domain)"
    assert [parameter.value for parameter in operation.params] == [
        -146.21,
        112.63,
        4.05,
    ]


def test_a_legacy_compound_transformation_states_its_steps() -> None:
    parsed = parse_persistable_reference(reference("CTRF_NAD27_FALLBACK").legacy)
    assert isinstance(parsed, OperationReference)
    assert parsed.kind is Kind.CONCATENATED_TRANSFORMATION
    assert parsed.authority_code == AuthorityCode("SLB", "158511693")
    assert parsed.is_concatenated
    assert [step.name for step in parsed.steps] == [
        "NAD_1927_To_WGS_1984_79_CONUS",
        "NAD_1927_To_WGS_1984_33",
    ]


def test_a_bound_crs_may_carry_a_compound_transformation() -> None:
    """Its steps are the deepest the format nests, encoded three times over."""
    assert "%25257B" in DEEPEST.legacy
    parsed = parse_persistable_reference(DEEPEST.legacy)
    assert isinstance(parsed, CrsReference)
    assert parsed.operation is not None
    assert parsed.operation.kind is Kind.CONCATENATED_TRANSFORMATION
    assert parsed.operation.authority_code == AuthorityCode("SLB", "158511693")
    assert len(parsed.operation.steps) == 2


def test_a_legacy_unit_states_its_symbol_measurement_and_conversion() -> None:
    by_name = {twin.name: twin for twin in UNITS}
    foot = parse_persistable_reference(by_name["UNIT_FT_US"].legacy)
    assert isinstance(foot, UnitReference)
    assert foot.kind is Kind.UNIT_SCALE_OFFSET
    assert (foot.symbol, foot.measurement) == ("ftUS", "length")
    assert (foot.scale, foot.offset) == (0.3048006096012192, 0.0)
    degree = parse_persistable_reference(by_name["UNIT_DEGA"].legacy)
    assert isinstance(degree, UnitReference)
    assert degree.kind is Kind.UNIT_ABCD
    assert (degree.symbol, degree.measurement) == ("dega", "a")
    assert degree.coefficients == (0.0, 3.14159265358979, 180.0, 0.0)


WRITERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "as-the-service-writes-it": encoded,
    "form-encoded": lambda data: encoded(data, quote_plus),
    "encoded-once-more": lambda data: quote(encoded(data)),
    "outer-object-not-encoded": lambda data: unquote(encoded(data)),
    "json-text-in-json-text": lambda data: encoded(data, str),
    "nested-members-as-objects": json.dumps,
    "nested-members-as-objects-encoded": lambda data: quote(json.dumps(data)),
}


@pytest.mark.parametrize("name", ONE_OF_EACH)
@pytest.mark.parametrize("write", WRITERS.values(), ids=WRITERS)
def test_however_a_legacy_payload_is_encoded_it_reads_the_same(
    name: str, write: Callable[[dict[str, Any]], str]
) -> None:
    """Each nested member is decoded where it is found, encoded or not."""
    twin = reference(name)
    payload = write(decoded(twin.legacy))
    parsed = parse_persistable_reference(payload)
    assert stated(parsed) == stated(parse_persistable_reference(twin.current))
    assert parsed.raw == payload
    assert looks_like_reference(payload)


@pytest.mark.parametrize("encode", [quote, quote_plus])
def test_a_plus_and_a_percent_survive_every_level_of_encoding(
    encode: Callable[[str], str],
) -> None:
    """Each level is decoded once: a name is not decoded into something else."""
    data = decoded(DEEPEST.legacy)
    name = "A+B at 100% / 50%25 (1)"
    data["TRF"]["CartographicTransforms"][0]["Name"] = data["Name"] = name
    parsed = parse_persistable_reference(encoded(data, encode))
    assert parsed.name == name
    assert decode(encoded(data, encode)).data["compoundCT"]["cts"][0]["name"] == name


@pytest.mark.parametrize(
    "payload",
    [
        '{"Type":"EBCRS"}',
        '{"type":"ctrf"}',
        '{"Type":"NOPE"}',
        '{"LB_CRS":"%7B%7D"}',
        '{"trf":"%7B%7D"}',
        '{"CartographicTransforms":[]}',
        '{"EngineVersion":"PE_10_3_1"}',
        '{"AuthorityCode":{"Authority":"EPSG","Code":"4326"}}',
        "%7B%22Type%22%3A%22STRF%22%7D",
        "%257B%2522LB_CRS%2522%253A%2522%25257B%25257D%2522%257D",
    ],
)
def test_a_legacy_type_or_member_marks_a_payload(payload: str) -> None:
    """Shaped like one is enough to be claimed; whether it reads is another matter."""
    assert looks_like_reference(payload)


def recased(value: Any, case: Callable[[str], str]) -> Any:
    """An object with every member name, at every depth, in another case."""
    if isinstance(value, dict):
        return {case(key): recased(member, case) for key, member in value.items()}
    if isinstance(value, list):
        return [recased(member, case) for member in value]
    return value


@pytest.mark.parametrize("case", [str.lower, str.upper, str.swapcase])
def test_member_names_are_matched_without_case(case: Callable[[str], str]) -> None:
    payload = encoded(recased(decoded(DEEPEST.legacy), case))
    assert stated(parse_persistable_reference(payload)) == stated(
        parse_persistable_reference(DEEPEST.current)
    )


def test_a_type_is_matched_without_case() -> None:
    data = decoded(BOUND.legacy)
    data["Type"], data["LB_CRS"]["Type"], data["TRF"]["Type"] = "ebcrs", "LbCrs", "strf"
    assert stated(parse_persistable_reference(encoded(data))) == stated(
        parse_persistable_reference(BOUND.current)
    )


def without_types(value: Any) -> Any:
    """An object stating no ``Type``, at any depth."""
    if isinstance(value, dict):
        return {
            key: without_types(member) for key, member in value.items() if key != "Type"
        }
    if isinstance(value, list):
        return [without_types(member) for member in value]
    return value


@pytest.mark.parametrize("name", ONE_OF_EACH)
def test_a_legacy_payload_stating_no_type_is_settled_by_its_members(name: str) -> None:
    """As a current payload is: its other members still say it is a legacy one."""
    twin = reference(name)
    payload = encoded(without_types(decoded(twin.legacy)))
    assert stated(parse_persistable_reference(payload)) == stated(
        parse_persistable_reference(twin.current)
    )


def test_a_payload_stating_a_current_type_is_not_read_as_legacy() -> None:
    """Whatever else it carries: it read before, and reads as it did."""
    twin = reference("LB_DGN95")
    stray = {
        "EngineVersion": "PE_0_0_0",
        "AuthorityCode": {"Authority": "NONE", "Code": "0"},
        "LB_CRS": 7,
    }
    payload = json.dumps(json.loads(twin.current) | stray)
    assert stated(parse_persistable_reference(payload)) == stated(
        parse_persistable_reference(twin.current)
    )


def test_a_legacy_payload_is_read_by_its_own_members_alone() -> None:
    """The members of the current format are not part of the legacy one."""
    data = decoded(reference("LB_DGN95").legacy)
    current = {"ver": "PE_0_0_0", "authCode": {"auth": "NONE", "code": "0"}}
    both = parse_persistable_reference(encoded(data | current))
    assert both.version == "PE_10_3_1"
    assert both.authority_code == AuthorityCode("EPSG", "4755")

    del data["EngineVersion"], data["AuthorityCode"]
    neither = parse_persistable_reference(encoded(data | current))
    assert neither.kind is Kind.LATE_BOUND_CRS
    assert neither.version == ""
    assert neither.authority_code is None


def test_an_authority_code_missing_a_half_is_not_one() -> None:
    data = decoded(reference("LB_DGN95").legacy)
    data["AuthorityCode"] = {"Authority": "EPSG"}
    assert parse_persistable_reference(encoded(data)).authority_code is None
    data["AuthorityCode"] = "EPSG:4755"
    assert parse_persistable_reference(encoded(data)).authority_code is None
    data["AuthorityCode"] = {"Authority": "EPSG", "Code": 4755}
    assert parse_persistable_reference(encoded(data)).authority_code == AuthorityCode(
        "EPSG", "4755"
    )


@pytest.mark.parametrize("twin", UNITS, ids=named)
def test_a_unit_is_read_as_it_is_whatever_else_it_carries(twin: Twin) -> None:
    """Its legacy spelling needs no restating, so a unit is never restated."""
    stray = {"EngineVersion": "PE_0_0_0", "AuthorityCode": {}, "TRF": "%7B%7D"}
    payload = quote(json.dumps(json.loads(unquote(twin.legacy)) | stray))
    assert stated(parse_persistable_reference(payload)) == stated(
        parse_persistable_reference(twin.current)
    )
    unknown = quote(json.dumps(json.loads(unquote(twin.legacy)) | {"Type": "NOPE"}))
    with pytest.raises(UnsupportedReferenceError, match="NOPE"):
        parse_persistable_reference(unknown)


def member_at(data: dict[str, Any], path: tuple[Any, ...]) -> dict[str, Any]:
    found: Any = data
    for step in path:
        found = found[step]
    assert isinstance(found, dict)
    return found


@pytest.mark.parametrize(
    "path",
    [(), ("LB_CRS",), ("TRF",), ("TRF", "CartographicTransforms", 1)],
    ids=["the-payload", "LB_CRS", "TRF", "a-step"],
)
@pytest.mark.parametrize("unknown", ["NOPE", "LBCRS ", "CRS"])
def test_an_unknown_type_is_malformed_wherever_it_is_stated(
    path: tuple[Any, ...], unknown: str
) -> None:
    data = decoded(DEEPEST.legacy)
    member_at(data, path)["Type"] = unknown
    with pytest.raises(
        MalformedReferenceError,
        match=f"states Type {unknown!r}.* LBCRS, EBCRS, STRF, CTRF",
    ):
        parse_persistable_reference(encoded(data))


@pytest.mark.parametrize(
    "path",
    [("LB_CRS",), ("TRF",), ("TRF", "CartographicTransforms", 0)],
    ids=["LB_CRS", "TRF", "a-step"],
)
def test_a_nested_member_states_its_type_the_legacy_way(path: tuple[Any, ...]) -> None:
    """A current type inside a legacy payload is not one of the legacy four."""
    data = decoded(DEEPEST.legacy)
    nested = member_at(data, path)
    nested["Type"] = {"LBCRS": "LBC", "CTRF": "CT", "STRF": "ST"}[nested["Type"]]
    with pytest.raises(MalformedReferenceError, match="states Type"):
        parse_persistable_reference(encoded(data))


@pytest.mark.parametrize(
    "payload",
    [
        '{"Type":"NOPE","Name":"x","WKT":"GEOGCS[]"}',
        '{"Type":"NOPE"}',
        "%7B%22Type%22%3A%22CC%22%7D",
    ],
)
def test_an_unknown_type_spelled_the_legacy_way_is_a_malformed_legacy_payload(
    payload: str,
) -> None:
    """With nothing else to go on, ``Type`` rather than ``type`` says which format."""
    assert looks_like_reference(payload)
    with pytest.raises(
        MalformedReferenceError, match=r"states Type .* LBCRS, EBCRS, STRF, CTRF"
    ):
        parse_persistable_reference(payload)


@pytest.mark.parametrize("key", ["type", "TYPE"])
def test_an_unknown_type_spelled_any_other_way_is_unsupported_as_before(
    key: str,
) -> None:
    """It may be a current kind this package does not model, so it says both."""
    with pytest.raises(
        UnsupportedReferenceError, match=r"LBC, EBC.*legacy LBCRS, EBCRS, STRF, CTRF"
    ):
        parse_persistable_reference(json.dumps({key: "NOPE", "WKT": "GEOGCS[]"}))


UNDECODABLE = {
    "encoded-text-that-is-not-json": "%7Bnot%20json",
    "text-that-is-not-json": "not json",
    "empty-text": "",
    "an-encoded-list": "%5B1%2C2%5D",
    "a-list-as-text": "[1, 2]",
    "a-number-as-text": "7",
    "a-number": 7,
    "a-boolean": True,
    "a-list": [{"Type": "LBCRS"}],
}


@pytest.mark.parametrize("member", ["LB_CRS", "TRF"])
@pytest.mark.parametrize("value", UNDECODABLE.values(), ids=UNDECODABLE)
def test_a_nested_member_that_does_not_decode_is_malformed(
    member: str, value: Any
) -> None:
    data = decoded(BOUND.legacy)
    data[member] = value
    with pytest.raises(MalformedReferenceError, match=f"states {member} as"):
        parse_persistable_reference(encoded(data))


@pytest.mark.parametrize("value", UNDECODABLE.values(), ids=UNDECODABLE)
@pytest.mark.parametrize(
    "path", [(), ("TRF",)], ids=["of-a-transformation", "of-a-bound-crs"]
)
def test_a_step_that_does_not_decode_is_malformed(
    path: tuple[Any, ...], value: Any
) -> None:
    twin = DEEPEST if path else reference("CTRF_NAD27_FALLBACK")
    data = decoded(twin.legacy)
    member_at(data, path)["CartographicTransforms"][1] = value
    with pytest.raises(
        MalformedReferenceError, match="states CartographicTransforms as"
    ):
        parse_persistable_reference(encoded(data))


@pytest.mark.parametrize(
    "steps", ["%5B%5D", "text", 7, {"Type": "STRF"}], ids=["encoded", "text", "7", "{}"]
)
def test_steps_that_are_not_a_list_are_malformed(steps: Any) -> None:
    data = decoded(reference("CTRF_NAD27_FALLBACK").legacy)
    data["CartographicTransforms"] = steps
    with pytest.raises(
        MalformedReferenceError, match=r"CartographicTransforms as a JSON .*not a list"
    ):
        parse_persistable_reference(encoded(data))


def test_a_bound_crs_whose_transformation_is_a_crs_is_malformed() -> None:
    data = decoded(BOUND.legacy)
    data["TRF"] = data["LB_CRS"]
    with pytest.raises(MalformedReferenceError, match="TRF as a CRS"):
        parse_persistable_reference(encoded(data))


@pytest.mark.parametrize(
    ("levels", "write"),
    [(1, encoded), (2, encoded), (1, json.dumps), (25, json.dumps)],
    ids=["one-as-text", "two-as-text", "one-as-an-object", "many-as-objects"],
)
def test_members_nested_deeper_than_the_format_goes_are_refused(
    levels: int, write: Callable[[dict[str, Any]], str]
) -> None:
    """Refused where the format ends, rather than followed however far they go."""
    data = decoded(DEEPEST.legacy)
    step = data["TRF"]["CartographicTransforms"][0]
    for _ in range(levels):
        step["TRF"] = deepcopy(step)
        step = step["TRF"]
    with pytest.raises(MalformedReferenceError, match="nests TRF deeper"):
        parse_persistable_reference(write(data))


def test_a_nested_member_is_held_to_the_payload_limits() -> None:
    deep: dict[str, Any] = {}
    for _ in range(64):
        deep = {"x": deep}
    data = decoded(BOUND.legacy)
    data["LB_CRS"] = json.dumps(deep)
    with pytest.raises(MalformedReferenceError, match=r"LB_CRS as text.*nests 65"):
        parse_persistable_reference(encoded(data))


INCOMPLETE: dict[str, tuple[str, Callable[[dict[str, Any]], Any], str]] = {
    "a-crs-without-wkt": (
        "LB_DGN95",
        lambda data: data.pop("WKT"),
        "states no WKT",
    ),
    "a-bound-crs-without-a-transformation": (
        "EB_PSAD56_1209",
        lambda data: data.pop("TRF"),
        "states no transformation to bind",
    ),
    "a-bound-crs-with-a-null-transformation": (
        "EB_PSAD56_1209",
        lambda data: data.update(TRF=None),
        "states no transformation to bind",
    ),
    "a-bound-crs-without-a-crs": (
        "EB_PSAD56_1209",
        lambda data: data.pop("LB_CRS"),
        "states no WKT",
    ),
    "a-bound-crs-whose-crs-is-a-transformation": (
        "EB_PSAD56_1209",
        lambda data: data.update(LB_CRS=data["TRF"]),
        "nested type 'ST'",
    ),
    "a-late-bound-crs-with-a-transformation": (
        "EB_PSAD56_1209",
        lambda data: data.update(Type="LBCRS"),
        "early-bound members",
    ),
    "a-transformation-without-wkt": (
        "STRF_DGN95_WGS84",
        lambda data: data.pop("WKT"),
        "no WKT",
    ),
    "a-transformation-stating-a-crs": (
        "STRF_DGN95_WGS84",
        lambda data: data.update(WKT='GEOGCS["a"]'),
        "not GEOGTRAN",
    ),
    "a-compound-transformation-without-steps": (
        "CTRF_NAD27_FALLBACK",
        lambda data: data.update(CartographicTransforms=[]),
        "states no steps",
    ),
    "a-compound-transformation-with-null-steps": (
        "CTRF_NAD27_FALLBACK",
        lambda data: data.update(CartographicTransforms=None),
        "states no steps",
    ),
}


@pytest.mark.parametrize(
    ("name", "spoil", "reason"), INCOMPLETE.values(), ids=INCOMPLETE
)
def test_an_incomplete_legacy_payload_is_malformed_as_a_current_one_is(
    name: str, spoil: Callable[[dict[str, Any]], Any], reason: str
) -> None:
    data = decoded(reference(name).legacy)
    spoil(data)
    with pytest.raises(MalformedReferenceError, match=reason):
        parse_persistable_reference(encoded(data))


_NAMES = st.sampled_from(
    [
        *("Type", "type", "Name", "WKT", "EngineVersion", "AuthorityCode"),
        *("LB_CRS", "lb_crs", "TRF", "CartographicTransforms", "Policy"),
        *("ver", "authCode", "lateBoundCRS", "singleCT", "cts"),
        *("ScaleOffset", "ABCD", "BaseMeasurement", "other"),
    ]
)
_SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-2, 2),
    st.sampled_from(
        [
            *("LBCRS", "EBCRS", "STRF", "CTRF", "LBC", "ST", "USO", "NOPE", ""),
            *(decoded(BOUND.legacy)[member]["WKT"] for member in ("LB_CRS", "TRF")),
            *("%7B%7D", "{}", "%7Bbroken", "[1]", "%", "+"),
        ]
    ),
)


def _as_text(values: st.SearchStrategy[Any]) -> st.SearchStrategy[str]:
    """A value as the JSON text of it, plain or URL-encoded once or twice."""
    text = values.map(json.dumps)
    twice = text.map(lambda value: quote(quote(value)))
    return st.one_of(text, text.map(quote), text.map(quote_plus), twice)


_VALUES = st.recursive(
    _SCALARS,
    lambda values: st.one_of(
        st.lists(values, max_size=3),
        st.dictionaries(_NAMES, values, max_size=5),
        _as_text(values),
    ),
    max_leaves=20,
)


@settings(max_examples=300)
@given(_as_text(st.dictionaries(_NAMES, _VALUES, min_size=1, max_size=6)))
def test_whatever_a_payload_of_legacy_members_holds_it_is_read_or_refused(
    payload: str,
) -> None:
    """The payload comes from another system, so no shape of it is trusted.

    Members of both formats, nested as objects, as lists and as text encoded
    any number of times: each either reads or is refused as a
    persistableReference, and is never an error of some other kind.
    """
    assert looks_like_reference(payload) in (True, False)
    for read in (parse_persistable_reference, pretty_persistable_reference):
        with suppress(PersistableReferenceError):
            read(payload)


@pytest.mark.parametrize("twin", [*REFERENCES, *UNITS], ids=named)
def test_a_current_payload_is_laid_out_as_it_always_was(twin: Twin) -> None:
    assert json_object(twin.current) == json.loads(twin.current)


@pytest.mark.parametrize("twin", REFERENCES, ids=named)
def test_a_legacy_payload_is_laid_out_with_its_nested_members_decoded(
    twin: Twin,
) -> None:
    """Under the names and in the order the payload states them."""
    laid_out = json.loads(pretty_persistable_reference(twin.legacy))
    assert laid_out == decoded(twin.legacy)
    assert list(laid_out) == list(json.loads(unquote(twin.legacy)))


def test_the_measurement_of_a_legacy_unit_is_laid_out() -> None:
    (foot,) = (twin for twin in UNITS if twin.name == "UNIT_FT")
    assert json_object(foot.legacy) == {
        "ScaleOffset": {"Scale": 0.3048, "Offset": 0.0},
        "Symbol": "ft",
        "BaseMeasurement": {"Ancestry": "Length"},
    }


def test_the_wkt_of_a_nested_member_is_laid_out_too() -> None:
    laid_out = pretty_persistable_reference(BOUND.legacy, wkt=True)
    assert laid_out.startswith(
        "{\n"
        '  "LB_CRS": {\n'
        '    "WKT":\n'
        '      GEOGCS["GCS_Provisional_S_American_1956",\n'
        '        DATUM["D_Provisional_S_American_1956",\n'
    )
    assert (
        '  "TRF": {\n'
        '    "WKT":\n'
        '      GEOGTRAN["PSAD_1956_To_WGS_1984_9",\n'
        '        GEOGCS["GCS_Provisional_S_American_1956",\n'
    ) in laid_out
    assert laid_out.endswith('    "Code": "4248009"\n  }\n}')


def test_a_member_that_does_not_decode_is_laid_out_as_the_text_it_is() -> None:
    """Laying a payload out is for reading it, broken or not."""
    broken = {
        "Type": "EBCRS",
        "LB_CRS": "%7Bnot%20json",
        "TRF": 7,
        "CartographicTransforms": ["%5B1%5D", {"Type": "STRF"}, None],
    }
    assert json_object(json.dumps(broken)) == broken
    assert json.loads(pretty_persistable_reference(quote(json.dumps(broken)))) == broken


def test_members_nested_deeper_than_the_format_goes_are_laid_out_as_text() -> None:
    data = decoded(DEEPEST.legacy)
    step = data["TRF"]["CartographicTransforms"][0]
    step["TRF"] = deepcopy(step)
    laid_out = json_object(encoded(data))
    kept = laid_out["TRF"]["CartographicTransforms"][0]["TRF"]
    assert isinstance(kept, str) and kept.startswith("%7B")
