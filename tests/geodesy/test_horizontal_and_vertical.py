"""A horizontal and a vertical operation applied in one transformation.

Between compound CRSs, and between a compound CRS and a geographic 3D one, the
position and the height can each change datum, by an operation published
between CRSs of its own: ED50 to WGS 84 between two geographic CRSs, a geoid
model from a geographic 3D CRS to a vertical one. This package applies each to
its own part of the CRSs, and these tests hold that to four things.

The values are PROJ's. Wherever PROJ offers a candidate that applies exactly
the operations named, the chain composed here runs the same steps in the same
order, so it must land on that candidate's values, and that is asserted
against the candidate itself rather than against numbers copied from it. PROJ
offers no candidate for a stated operation, a deprecated one, or one it would
not have chosen, and those are held to the chain of their named twins, or to
the same operations applied one at a time.

The choices are this package's where PROJ's candidate is no guide: a
horizontal operation is given the height in metres and counted upwards, and
cannot change it; an operation that states no datum for its position is placed
so that reversing the CRSs reverses the chain.

What a chain reports names every operation with its direction, and its
pipeline reproduces it.

And what leaves a datum change unnamed is still refused.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pytest
from pyproj import CRS, Transformer
from pyproj.crs import CoordinateOperation
from pyproj.enums import TransformDirection
from pyproj.transformer import TransformerGroup

from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    AppliedOperation,
    CoordinateReferenceSystem,
    OperationNotAvailableError,
    OperationRoute,
    Transformation,
    transform,
)
from geodetic_engine.geodesy._crs_tools import compound
from geodetic_engine.geodesy.operation import parse_operations

Point = tuple[float, float, float]

# Half a unit in the last place the expected values are stated to.
METRES = 5e-5
DEGREES = 5e-9

# What a chain and PROJ's candidate for it may differ by: the last digits of
# a conversion to radians and back that one of them makes and the other not.
SAME_STEPS = 1e-9

ED50_UTM31 = "EPSG:23031"
ETRS89_UTM31 = "EPSG:25831"
WGS84 = "EPSG:4326"
WGS84_3D = "EPSG:4979"
ETRS89_3D = "EPSG:4937"
MSL_HEIGHT = "EPSG:5714"
MSL_DEPTH = "EPSG:5715"
MSL_DEPTH_FEET = "EPSG:8051"
EGM2008_HEIGHT = "EPSG:3855"

ED50_TO_WGS84 = "EPSG:1133"  # Geocentric translations of about 180 m.
EGM2008 = "EPSG:3858"  # WGS 84 to EGM2008 height (1), a geoid model.

PARIS = {"name": "Paris", "longitude": 2.33722917}


def crs(definition: str | tuple[str, str]) -> CoordinateReferenceSystem:
    """A CRS by its code, or the compound CRS of a horizontal and a vertical code."""
    if isinstance(definition, str):
        return CoordinateReferenceSystem.from_user_input(definition)
    horizontal, vertical = definition
    return compound(
        CoordinateReferenceSystem.from_user_input(horizontal),
        CoordinateReferenceSystem.from_user_input(vertical),
    )


def stated(code: int) -> CoordinateOperation:
    """A registered operation as an object, which is applied as stated."""
    return CoordinateOperation.from_epsg(code)


def read_back(code: int) -> CoordinateOperation:
    """A registered operation from its WKT, without the identifiers inside it."""
    return CoordinateOperation.from_string(stated(code).to_wkt())


def stated_offset(name: str, source: int, target: int, metres: float) -> Any:
    """A vertical offset between two registered vertical CRSs, stated outright."""
    node = CoordinateOperation.from_epsg(5438).to_json_dict()
    for key in ("id", "remarks", "area", "bbox", "scope"):
        node.pop(key, None)
    node["name"] = name
    node["source_crs"] = CRS.from_epsg(source).to_json_dict()
    node["target_crs"] = CRS.from_epsg(target).to_json_dict()
    node["parameters"][0]["value"] = metres
    return CoordinateOperation.from_json_dict(node)


def namesake(code: int, **datum: Any) -> CRS:
    """A registered CRS with its datum's ellipsoid or prime meridian replaced."""
    node = CRS.from_epsg(code).to_json_dict()
    node.pop("id", None)
    node["datum"].pop("id", None)
    node["datum"].update(datum)
    return CRS.from_json_dict(node)


def from_paris(code: int) -> CRS:
    """WGS 84 as a code registers it, on a datum of its name counted from Paris."""
    node = CRS.from_epsg(code).to_json_dict()
    node.pop("id", None)
    ensemble = node.pop("datum_ensemble")
    node["name"] = "WGS 84 (Paris)"
    node["datum"] = {
        "type": "GeodeticReferenceFrame",
        "name": "World Geodetic System 1984",
        "ellipsoid": ensemble["ellipsoid"],
        "prime_meridian": PARIS,
    }
    return CRS.from_json_dict(node)


def rotation_to_greenwich() -> CoordinateOperation:
    """The longitude rotation from WGS 84 counted from Paris to WGS 84, stated."""
    node = CoordinateOperation.from_epsg(1763).to_json_dict()  # NTF (Paris) to NTF (1)
    for key in ("id", "remarks", "area", "bbox", "scope"):
        node.pop(key, None)
    node["name"] = "WGS 84 (Paris) to WGS 84"
    node["source_crs"] = from_paris(4326).to_json_dict()
    node["target_crs"] = CRS.from_epsg(4326).to_json_dict()
    node["parameters"][0].update(value=PARIS["longitude"], unit="degree")
    return CoordinateOperation.from_json_dict(node)


@dataclass(frozen=True)
class Case:
    """Operations named for a pair of CRSs, and a point in the source CRS.

    Attributes:
        source: The source CRS: a code, or a horizontal and a vertical code.
        target: The target CRS, likewise.
        operations: The operations named, in no particular order.
        point: A point in the source CRS, in ``xy`` order.
        closes: How far a point may land from itself there and back, in the
            source CRS's units. An offset undoes itself to the last digits and
            a grid to what PROJ iterates its inverse to. A Helmert
            transformation between two-dimensional CRSs is given the same
            height both ways, on two different ellipsoids, and is half a
            millimetre out on its own.
        offered: Whether PROJ offers a candidate that applies exactly these
            operations, in the order they are applied in here.
    """

    source: str | tuple[str, str]
    target: str | tuple[str, str]
    operations: tuple[str, ...]
    point: Point
    closes: float = 1e-8
    offered: bool = True


CASES = {
    "vertical alone, geographic": Case(
        ("EPSG:4258", "EPSG:5782"),
        ("EPSG:4258", "EPSG:5730"),
        ("EPSG:5429",),
        (2.17, 41.39, 12.0),
    ),
    "both, geographic": Case(
        ("EPSG:4230", "EPSG:5782"),
        ("EPSG:4258", "EPSG:5730"),
        ("EPSG:5661", "EPSG:5429"),
        (2.17, 41.39, 12.0),
    ),
    "both, projected": Case(
        (ED50_UTM31, "EPSG:5782"),
        (ETRS89_UTM31, "EPSG:5730"),
        ("EPSG:5661", "EPSG:5429"),
        (430600.0, 4582300.0, 12.0),
    ),
    "geoid on the source's datum": Case(
        WGS84_3D,
        (ED50_UTM31, EGM2008_HEIGHT),
        (ED50_TO_WGS84, EGM2008),
        (2.0, 59.5, 70.0),
        closes=2e-8,
    ),
    "geoid on the target's datum": Case(
        WGS84_3D,
        "EPSG:6172",
        ("EPSG:11028", "EPSG:11559"),
        (11.12789451, 63.58496782, 100.0),
    ),
    "the same datum by its realisation": Case(
        ETRS89_3D,
        ("EPSG:32632", "EPSG:5941"),
        ("EPSG:11028", "EPSG:11556"),
        (10.65894583, 60.93562145, 62.458),
    ),
    "Great Britain": Case(
        "EPSG:7405",
        ETRS89_3D,
        ("EPSG:11509", "EPSG:11879"),
        (530000.0, 180000.0, 20.0),
    ),
    "Netherlands": Case(
        "EPSG:7415",
        ETRS89_3D,
        ("EPSG:11481", "EPSG:11482"),
        (155000.0, 463000.0, 10.0),
    ),
    # DVR90 height is on an ensemble of vertical datums, and the geoid model
    # is published to one of its realisations, DVR90(2023) height.
    "a height on a datum ensemble": Case(
        ("EPSG:23032", "EPSG:5799"),
        ETRS89_3D,
        ("EPSG:1626", "EPSG:10493"),
        (550000.0, 6200000.0, 40.0),
        closes=1e-3,
    ),
    # BI height is on an ensemble too, and its geoid model is published to it.
    "a geoid model to a datum ensemble": Case(
        "EPSG:9920",
        ETRS89_3D,
        ("EPSG:7709", "EPSG:9914"),
        (530000.0, 180000.0, 20.0),
    ),
    "height changes datum with the position": Case(
        "EPSG:4939",
        ("EPSG:7855", "EPSG:5711"),
        ("EPSG:8048", "EPSG:8451"),
        (147.0, -35.0, 500.0),
        closes=1e-6,
    ),
    "height changes datum after its geoid": Case(
        ("EPSG:28355", "EPSG:5711"),
        "EPSG:7843",
        ("EPSG:8048", "EPSG:5656"),
        (500000.0, 6127000.0, 480.0),
        closes=1e-6,
    ),
    "heights in US survey feet": Case(
        ("EPSG:4267", "EPSG:5702"),
        ("EPSG:4269", "EPSG:6360"),
        ("EPSG:1241", "EPSG:7970"),
        (-95.0, 30.0, 32.8),
    ),
    "three operations": Case(
        ("EPSG:27200", "EPSG:5759"),
        "EPSG:4959",
        ("EPSG:1568", "EPSG:9312", "EPSG:7840"),
        (2667600.0, 6482000.0, 20.0),
        closes=1e-4,
        offered=False,
    ),
    "an offset that states no position": Case(
        ("EPSG:4230", "EPSG:5611"),
        ("EPSG:4326", "EPSG:5705"),
        (ED50_TO_WGS84, "EPSG:5438"),
        (30.0, 45.0, 100.0),
        offered=False,
    ),
    # BES2020 Saba to Saba height (1) is a Helmert transformation to the
    # island's own ellipsoid, whose steps leave the position 110 m away.
    # PROJ cannot build its candidates for the pair.
    "a geoid model that moves the position": Case(
        WGS84_3D,
        "EPSG:10644",
        ("EPSG:10648", "EPSG:10675"),
        (-63.235, 17.635, 500.0),
        offered=False,
    ),
}


def case(name: str) -> pytest.ParameterSet:
    return pytest.param(CASES[name], id=name)


ALL_CASES = [case(name) for name in CASES]
OFFERED_BY_PROJ = [case(name) for name, given in CASES.items() if given.offered]


def chain(given: Case, *, reverse: bool = False) -> Transformation:
    source, target = crs(given.source), crs(given.target)
    if reverse:
        source, target = target, source
    return Transformation(source, target, operation=list(given.operations))


def candidate(given: Case) -> Transformer:
    """The candidate PROJ offers for the pair that every operation is found in."""
    group = TransformerGroup(
        crs(given.source).crs,
        crs(given.target).crs,
        always_xy=True,
        allow_ballpark=False,
        crs_extent_use="none",
        grid_check="none",
    )
    requests = parse_operations(list(given.operations))
    found = [
        transformer
        for transformer in group.transformers
        if all(
            request.is_satisfied_by(transformer.to_json_dict()) for request in requests
        )
    ]
    assert len(found) == 1, [transformer.description for transformer in found]
    return found[0]


def one(transformation: Transformation, point: Point) -> Point:
    (row,) = transformation.transform([point]).coordinates
    x, y, z = row
    return x, y, z


def codes(operation: AppliedOperation) -> list[str | None]:
    return [part.authority_code for part in operation.parts]


def directions(operation: AppliedOperation) -> list[TransformDirection]:
    return [part.execution_direction for part in operation.parts]


def reversed_chain(found: list[TransformDirection]) -> list[TransformDirection]:
    """The directions of the same operations run backwards, last first."""
    other = {
        TransformDirection.FORWARD: TransformDirection.INVERSE,
        TransformDirection.INVERSE: TransformDirection.FORWARD,
    }
    return [other[direction] for direction in reversed(found)]


def metres_between(first: Point, second: Point) -> float:
    """The distance on the ground between two positions in degrees."""
    radius = 6378137.0
    east = math.radians(second[0] - first[0]) * math.cos(math.radians(first[1]))
    north = math.radians(second[1] - first[1])
    return math.hypot(east, north) * radius


# --- the values ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected", "tolerance"),
    [
        (
            "both, projected",
            (430505.8869, 4582095.6520, 11.5272),
            (METRES, METRES, METRES),
        ),
        (
            "geoid on the source's datum",
            (443477.2022, 6596370.4707, 24.0745),
            (METRES, METRES, METRES),
        ),
        (
            "Great Britain",
            (-0.12832889, 51.50399216, 65.5444),
            (DEGREES, DEGREES, METRES),
        ),
        (
            "Netherlands",
            (5.38720365, 52.15517289, 53.2772),
            (DEGREES, DEGREES, METRES),
        ),
    ],
    ids=["Catalonia", "North Sea", "Great Britain", "Netherlands"],
)
def test_a_chain_gives_the_values_stated_for_its_operations(
    name: str, expected: Point, tolerance: Point
) -> None:
    """The four transformations the feature was asked for, to the digits stated."""
    produced = one(chain(CASES[name]), CASES[name].point)

    for value, wanted, allowed in zip(produced, expected, tolerance, strict=True):
        assert value == pytest.approx(wanted, rel=0, abs=allowed)


@pytest.mark.parametrize("given", OFFERED_BY_PROJ)
def test_a_chain_lands_on_the_candidate_proj_offers_for_its_operations(
    given: Case,
) -> None:
    """The same steps in the same order, so the same coordinates."""
    expected = candidate(given).transform(*given.point)

    assert one(chain(given), given.point) == pytest.approx(
        expected, rel=0, abs=SAME_STEPS
    )


@pytest.mark.parametrize("as_stated", [False, True], ids=["named", "stated"])
@pytest.mark.parametrize(
    ("source", "target", "code", "point", "expected", "tolerance"),
    [
        pytest.param(
            WGS84_3D,
            (WGS84, EGM2008_HEIGHT),
            3858,
            (-33.246545678, 56.41950283, 167.467),
            (-33.246545678, 56.41950283, 106.0259),
            (DEGREES, DEGREES, METRES),
            id="a geoid model into a compound CRS",
        ),
        pytest.param(
            ETRS89_3D,
            "EPSG:5942",
            11556,
            (10.65894583, 60.93562145, 62.458),
            (10.65894583, 60.93562145, 23.7946),
            (DEGREES, DEGREES, METRES),
            id="a geoid model on a realisation, the CRSs on its ensemble",
        ),
        pytest.param(
            (ED50_UTM31, MSL_HEIGHT),
            (WGS84, MSL_HEIGHT),
            1133,
            (500000.0, 6600000.0, 50.0),
            (2.9983507738, 59.5364156709, 50.0),
            (DEGREES, DEGREES, 0.0),
            id="a Helmert transformation, the height carried",
        ),
        pytest.param(
            (ED50_UTM31, MSL_HEIGHT),
            (WGS84, MSL_DEPTH),
            1133,
            (500000.0, 6600000.0, 50.0),
            (2.9983507738, 59.5364156709, -50.0),
            (DEGREES, DEGREES, 0.0),
            id="a Helmert transformation, the height to a depth",
        ),
        pytest.param(
            ("EPSG:4258", "EPSG:5782"),
            ("EPSG:4258", "EPSG:5730"),
            5429,
            (2.17, 41.39, 12.0),
            (2.17, 41.39, 11.5272),
            (0.0, 0.0, METRES),
            id="a vertical operation, the position kept",
        ),
    ],
)
def test_one_operation_between_compound_crss_is_applied_named_or_stated(
    source: str | tuple[str, str],
    target: str | tuple[str, str],
    code: int,
    point: Point,
    expected: Point,
    tolerance: Point,
    as_stated: bool,
) -> None:
    """One operation for one part, the other part converted or left as it is.

    Stated, each was refused before a horizontal part and a height were
    transformed apart: the operation ends in a CRS of its own part, and the
    target has the other part as well.
    """
    operation = stated(code) if as_stated else f"EPSG:{code}"

    transformation = Transformation(crs(source), crs(target), operation=operation)

    for value, wanted, allowed in zip(
        one(transformation, point), expected, tolerance, strict=True
    ):
        assert value == pytest.approx(wanted, rel=0, abs=allowed)
    assert transformation.operation.parts == ()
    assert transformation.operation.name.endswith(
        CoordinateOperation.from_epsg(code).name
    )


def test_one_vertical_operation_reads_its_height_at_the_position_given() -> None:
    """ETRS89 + Alicante height to ETRS89 + EVRF2000 height, by EPSG:5429 alone.

    An offset with a slope, so the height depends on where it is: what the
    operation gives on its own, between the two vertical CRSs, at that
    position.
    """
    given = CASES["vertical alone, geographic"]
    (alone,) = transform(
        "EPSG:5782", "EPSG:5730", [given.point], operation="EPSG:5429"
    ).coordinates

    longitude, latitude, height = one(chain(given), given.point)

    assert (longitude, latitude) == given.point[:2]
    assert height == pytest.approx(alone[0], rel=0, abs=1e-12)
    assert height != given.point[2]


@pytest.mark.parametrize(
    ("horizontal", "point"),
    [
        ("EPSG:2393", (3395385.0, 6878678.0, 100.0)),
        ("EPSG:4123", (25.0, 62.0, 100.0)),
        ("EPSG:2392", (2552000.0, 6878000.0, 100.0)),
    ],
    ids=["the projection it reads", "geographic", "another projection"],
)
def test_a_vertical_operation_that_interpolates_in_a_projected_crs(
    horizontal: str, point: Point
) -> None:
    """N60 height to N2000 height (1), a triangulation in a grid of KKJ.

    The operation states KKJ / Finland Uniform Coordinate System as its
    interpolation CRS, and its step reads easting and northing there rather
    than longitude and latitude. The position is taken to that projection
    for the step and put back as it was, from whichever CRS on KKJ it is in.
    """
    source, target = crs((horizontal, "EPSG:5717")), crs((horizontal, "EPSG:3900"))
    offered = TransformerGroup(
        source.crs, target.crs, always_xy=True, allow_ballpark=False
    ).transformers[0]
    assert offered.description.startswith("N60 height to N2000 height (1) using ")

    there = Transformation(source, target, operation="EPSG:10705")
    back = Transformation(target, source, operation="EPSG:10705")

    produced = one(there, point)
    assert produced == pytest.approx(offered.transform(*point), rel=0, abs=SAME_STEPS)
    assert produced[:2] == point[:2]
    assert 0.2 < produced[2] - point[2] < 0.4
    assert one(back, produced) == pytest.approx(point, rel=0, abs=1e-9)


@pytest.mark.parametrize(
    ("given", "others"),
    [
        pytest.param(
            CASES["the same datum by its realisation"],
            ("EPSG:1149", "EPSG:9485"),
            id="Norway",
        ),
        pytest.param(CASES["Great Britain"], ("EPSG:7709", "EPSG:7711"), id="Britain"),
        pytest.param(
            CASES["Netherlands"], ("EPSG:9282", "EPSG:9283"), id="Netherlands"
        ),
    ],
)
def test_operations_proj_would_not_have_chosen_are_applied_as_named(
    given: Case, others: tuple[str, str]
) -> None:
    """Earlier codes of the same operations, on the ensemble, some deprecated.

    PROJ offers no candidate with them: it never offers a deprecated
    operation, and it runs these pairs through the realisation. Each still
    connects the datums of its own part, and gives what its successor gives.
    """
    earlier = Transformation(
        crs(given.source), crs(given.target), operation=list(others)
    )

    assert set(codes(earlier.operation)) == set(others)
    assert one(earlier, given.point) == pytest.approx(
        one(chain(given), given.point), rel=0, abs=SAME_STEPS
    )


@pytest.mark.parametrize(
    "which", [(0,), (1,), (0, 1)], ids=["horizontal", "vertical", "both"]
)
@pytest.mark.parametrize(
    "given",
    [
        case("geoid on the source's datum"),
        case("geoid on the target's datum"),
        case("the same datum by its realisation"),
        case("height changes datum with the position"),
        case("height changes datum after its geoid"),
    ],
)
def test_a_stated_operation_gives_what_its_code_gives(
    given: Case, which: tuple[int, ...]
) -> None:
    """An operation stated outright is one of the two as readily as a named one.

    A geoid model always reaches this package stated where it comes from an
    OSDU record, whose catalogue holds none. Where a height above the
    ellipsoid changes datum with the position, the horizontal operation is
    applied in three dimensions stated as well; see the test below.
    """
    operations = [
        stated(int(code.removeprefix("EPSG:"))) if index in which else code
        for index, code in enumerate(given.operations)
    ]

    produced = Transformation(
        crs(given.source), crs(given.target), operation=operations
    )

    assert one(produced, given.point) == pytest.approx(
        one(chain(given), given.point), rel=0, abs=SAME_STEPS
    )
    assert produced.operation.route is OperationRoute.CHAINED
    assert codes(produced.operation) == codes(chain(given).operation)
    assert directions(produced.operation) == directions(chain(given).operation)


def test_a_stated_operation_moves_a_height_above_the_ellipsoid_as_its_code_does() -> (
    None
):
    """GDA94 to GDA2020 (1), between the two geographic 3D CRSs.

    It is published between geographic 2D CRSs. Between CRSs of three
    dimensions PROJ offers it with those promoted, and the Helmert
    transformation then moves the height by 9 cm with the position. Stated,
    it is built from its own definition, where PROJ sets the height aside
    and puts it back. It is restated between the 3D CRSs first, and gives
    what its code gives. A geoid model on the target's datum would read the
    height 9 cm out otherwise.
    """
    point = (147.0, -35.0, 500.0)

    named = Transformation("EPSG:4939", "EPSG:7843", operation="EPSG:8048")
    said = Transformation("EPSG:4939", "EPSG:7843", operation=stated(8048))
    back = Transformation("EPSG:7843", "EPSG:4939", operation=stated(8048))

    assert named.operation.route is OperationRoute.TRANSFORMER_GROUP
    assert said.operation.route is OperationRoute.CHAINED
    assert said.operation.authority_code == "EPSG:8048"
    produced = one(said, point)
    assert produced == pytest.approx(one(named, point), rel=0, abs=1e-12)
    assert point[2] - produced[2] == pytest.approx(0.0925, rel=0, abs=METRES)
    assert one(back, produced) == pytest.approx(point, rel=0, abs=1e-6)
    # Between its own CRSs the height is no part of what it does.
    flat = Transformation("EPSG:4283", "EPSG:7844", operation=stated(8048))
    assert one(flat, point)[2] == point[2]


def test_a_persistable_reference_is_the_horizontal_operation_of_two() -> None:
    """The operation as OSDU states it, beside a geoid model named by code."""
    payload = json.dumps(
        {
            "authCode": {"auth": "EPSG", "code": "1133"},
            "name": "ED_1950_To_WGS_1984_1",
            "type": "ST",
            "ver": "PE_10_9_1",
            "wkt": (
                'GEOGTRAN["ED_1950_To_WGS_1984_1",'
                'GEOGCS["GCS_European_1950",DATUM["D_European_1950",'
                'SPHEROID["International_1924",6378388.0,297.0]],'
                'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]],'
                'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",'
                'SPHEROID["WGS_1984",6378137.0,298.257223563]],'
                'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]],'
                'METHOD["Geocentric_Translation"],'
                'PARAMETER["X_Axis_Translation",-87.0],'
                'PARAMETER["Y_Axis_Translation",-98.0],'
                'PARAMETER["Z_Axis_Translation",-121.0],'
                'OPERATIONACCURACY[10.0],AUTHORITY["EPSG",1133]]'
            ),
        }
    )
    given = CASES["geoid on the source's datum"]

    result = transform(
        crs(given.source), crs(given.target), given.point, operation=[payload, EGM2008]
    )

    assert result.coordinates[0] == pytest.approx(
        one(chain(given), given.point), rel=0, abs=SAME_STEPS
    )
    assert [part.name for part in result.operation.parts] == [
        "WGS 84 to EGM2008 height (1)",
        "Inverse of ED_1950_To_WGS_1984_1",
    ]


def test_three_operations_give_what_they_give_one_at_a_time() -> None:
    """NZGD49 / New Zealand Map Grid + Auckland 1946 height to NZGD2000.

    A grid for the position and two for the height, which goes from the local
    datum to NZVD2016 and from there up to the ellipsoid. Both read their
    position on NZGD2000, so they follow the horizontal operation. PROJ offers
    no candidate with the three.
    """
    given = CASES["three operations"]
    easting, northing, local = given.point
    (position,) = transform(
        "EPSG:27200", "EPSG:4167", [(easting, northing)], operation="EPSG:1568"
    ).coordinates
    (national,) = transform(
        "EPSG:5759", "EPSG:7839", [(*position, local)], operation="EPSG:9312"
    ).coordinates
    (expected,) = transform(
        "EPSG:7839", "EPSG:4959", [(*position, *national)], operation="EPSG:7840"
    ).coordinates

    together = chain(given)

    assert one(together, given.point) == pytest.approx(expected, rel=0, abs=1e-12)
    assert codes(together.operation) == ["EPSG:1568", "EPSG:9312", "EPSG:7840"]
    assert [part.execution_direction for part in together.operation.parts] == [
        TransformDirection.FORWARD,
        TransformDirection.INVERSE,
        TransformDirection.INVERSE,
    ]
    assert together.operation.accuracy == pytest.approx(0.2 + 0.02 + 0.1)


def test_two_geoid_models_take_a_height_from_one_vertical_datum_to_another() -> None:
    """NN54 height to NN2000 height: up to the ellipsoid by one, down by the other."""
    point = (605606.253, 7052523.904, 61.742)

    both = Transformation(
        "EPSG:6172", "EPSG:5972", operation=["EPSG:11556", "EPSG:11559"]
    )
    easting, northing, height = one(both, point)

    up = Transformation("EPSG:6172", "EPSG:10874", operation="EPSG:11559")
    down = Transformation("EPSG:10874", "EPSG:5972", operation="EPSG:11556")
    expected = one(down, one(up, point))
    assert (easting, northing) == point[:2]
    assert height == pytest.approx(expected[2], rel=0, abs=1e-9)
    assert codes(both.operation) == ["EPSG:11559", "EPSG:11556"]
    assert [part.execution_direction for part in both.operation.parts] == [
        TransformDirection.INVERSE,
        TransformDirection.FORWARD,
    ]


@pytest.mark.parametrize("given", ALL_CASES)
def test_the_order_the_operations_are_given_in_does_not_matter(given: Case) -> None:
    """They are a set: where each applies follows from the CRSs it runs between."""
    reordered = Transformation(
        crs(given.source), crs(given.target), operation=list(reversed(given.operations))
    )

    assert one(reordered, given.point) == one(chain(given), given.point)
    assert codes(reordered.operation) == codes(chain(given).operation)


@pytest.mark.parametrize("given", ALL_CASES)
def test_reversing_the_crss_undoes_a_chain(given: Case) -> None:
    """The reverse runs the same operations the other way, in the other order."""
    there, back = chain(given), chain(given, reverse=True)

    returned = one(back, one(there, given.point))

    assert returned == pytest.approx(given.point, rel=0, abs=given.closes)
    assert codes(back.operation) == list(reversed(codes(there.operation)))
    assert directions(back.operation) == reversed_chain(directions(there.operation))


# --- the choices --------------------------------------------------------------


def test_a_geoid_model_is_read_at_the_position_on_its_own_datum() -> None:
    """Not at the position on the other datum, 150 m away.

    EGM2008 is a model of WGS 84, so between WGS 84 and ED50 / UTM its grid is
    read at the WGS 84 position both ways: before the datum change one way,
    after it the other.
    """
    given = CASES["geoid on the source's datum"]
    (alone,) = transform(
        WGS84_3D, EGM2008_HEIGHT, [given.point], operation=EGM2008
    ).coordinates

    easting, northing, height = one(chain(given), given.point)
    back = one(chain(given, reverse=True), (easting, northing, height))

    assert height == pytest.approx(alone[0], rel=0, abs=1e-12)
    # Read where it was read on the way out, to the half millimetre a Helmert
    # transformation comes back to, the height returns to a tenth of a micron.
    assert back[2] == pytest.approx(given.point[2], rel=0, abs=1e-7)


def test_a_geoid_model_that_moves_the_position_is_undone_where_the_position_is() -> (
    None
):
    """WGS 84 to BES2020 Saba + Saba height, and back.

    The geoid model's steps are a Helmert transformation, and leave the
    position on the island's own datum. A vertical CRS keeps no position, so
    the chain puts it back as it was. Reversed from there, the steps gave a
    height 7.7 mm from the one that went in: they undo the operation from
    the position it left. The height is found at the position as it stands
    instead, and the height goes out as the operations give it one by one.
    """
    given = CASES["a geoid model that moves the position"]
    position = Transformation(WGS84_3D, "EPSG:10638", operation="EPSG:10648")
    on_bes2020 = one(position, given.point)
    (alone,) = transform(
        "EPSG:10638", "EPSG:10642", [on_bes2020], operation="EPSG:10675"
    ).coordinates

    there = one(chain(given), given.point)
    back = one(chain(given, reverse=True), there)

    assert there == pytest.approx((*on_bes2020[:2], alone[0]), rel=0, abs=1e-9)
    assert back == pytest.approx(given.point, rel=0, abs=1e-8)


def test_a_helmert_transformation_is_given_the_height_at_that_point_of_the_chain() -> (
    None
):
    """The gravity-related height, once the geoid model has run: 24 m, not 70 m.

    A Helmert transformation between two-dimensional CRSs needs a height to
    work in three dimensions with, and the one a compound CRS has is its
    gravity-related height. Where the geoid model is read at the source
    position it has run by then, and its reverse has not run yet, so the
    height is the same both ways. With the ellipsoidal height of the input the
    position would be under a millimetre away.
    """
    given = CASES["geoid on the source's datum"]
    longitude, latitude, _ = given.point
    easting, northing, height = one(chain(given), given.point)
    horizontal = Transformation(WGS84, ED50_UTM31, operation=ED50_TO_WGS84)

    (with_gravity_related,) = horizontal.transform(
        [(longitude, latitude, height)]
    ).coordinates
    (with_ellipsoidal,) = horizontal.transform([given.point]).coordinates

    assert (easting, northing) == pytest.approx(
        with_gravity_related[:2], rel=0, abs=1e-9
    )
    away = math.hypot(with_ellipsoidal[0] - easting, with_ellipsoidal[1] - northing)
    assert 5e-4 < away < 1e-3


DEEP = 3000.0  # Metres below mean sea level.


@pytest.mark.parametrize(
    ("source_height", "target_height", "given", "produced"),
    [
        (MSL_HEIGHT, MSL_HEIGHT, -DEEP, -DEEP),
        (MSL_DEPTH, MSL_DEPTH, DEEP, DEEP),
        (MSL_HEIGHT, MSL_DEPTH, -DEEP, DEEP),
        (MSL_DEPTH, MSL_HEIGHT, DEEP, -DEEP),
        (MSL_DEPTH_FEET, MSL_DEPTH_FEET, DEEP / 0.3048, DEEP / 0.3048),
        (MSL_DEPTH_FEET, MSL_HEIGHT, DEEP / 0.3048, -DEEP),
    ],
    ids=[
        "height",
        "depth",
        "height to depth",
        "depth to height",
        "depth in feet",
        "depth in feet to height",
    ],
)
def test_the_position_does_not_depend_on_how_the_height_is_stated(
    source_height: str, target_height: str, given: float, produced: float
) -> None:
    """One point 3 km down, as a height, a depth and a depth in feet.

    The Helmert transformation is given the height in metres and counted
    upwards whatever the vertical CRS, so the position is the one it gives
    between the horizontal CRSs alone with -3000 m beside it.
    """
    (expected,) = transform(
        ED50_UTM31, WGS84, [(500000.0, 6600000.0, -DEEP)], operation=ED50_TO_WGS84
    ).coordinates

    transformation = Transformation(
        crs((ED50_UTM31, source_height)),
        crs((WGS84, target_height)),
        operation=ED50_TO_WGS84,
    )
    x, y, z = one(transformation, (500000.0, 6600000.0, given))

    assert (x, y) == pytest.approx(expected[:2], rel=0, abs=1e-12)
    assert z == pytest.approx(produced, rel=1e-15, abs=0)
    assert transformation.operation.authority_code == ED50_TO_WGS84


def test_proj_still_gives_a_helmert_transformation_a_depth_as_a_height() -> None:
    """What the candidate PROJ offers does instead, 10 cm away at 3 km depth.

    It hands the third value to the Helmert transformation as it stands: a
    depth of 3000 m as a height of 3000 m. This fails the day PROJ counts it
    downwards, when its candidates serve a depth as well as they serve a
    height; see docs/workarounds.md.
    """
    given = Case(
        (ED50_UTM31, MSL_DEPTH),
        (WGS84, MSL_DEPTH),
        (ED50_TO_WGS84,),
        (500000.0, 6600000.0, DEEP),
    )
    (above,) = transform(
        ED50_UTM31, WGS84, [(500000.0, 6600000.0, DEEP)], operation=ED50_TO_WGS84
    ).coordinates

    theirs = candidate(given).transform(*given.point)
    ours = one(chain(given), given.point)

    assert theirs[:2] == pytest.approx(above[:2], rel=0, abs=1e-12)
    assert 0.05 < metres_between(ours, theirs) < 0.15


@pytest.mark.parametrize(
    ("vertical", "height"),
    [(MSL_HEIGHT, 1234.5678), (MSL_DEPTH_FEET, 1000.0)],
    ids=["metres", "depth in feet"],
)
def test_a_horizontal_operation_cannot_change_the_height_it_is_given(
    vertical: str, height: float
) -> None:
    """It is put back as it was, to the last bit, having been to metres and back."""
    transformation = Transformation(
        crs((ED50_UTM31, vertical)), crs((WGS84, vertical)), operation=stated(1133)
    )

    assert one(transformation, (500000.0, 6600000.0, height))[2] == height


def test_a_height_above_the_ellipsoid_changes_datum_with_the_position() -> None:
    """GDA94 to GDA2020 moves the ellipsoidal height by 9 cm; AUSGeoid2020 reads it after.

    The geoid model is on the target's datum, so the height above the GDA94
    ellipsoid has to cross to GDA2020 first, with the position, in three
    dimensions. Carried across unchanged it would be read 9 cm out.
    """
    given = CASES["height changes datum with the position"]
    crossing = Transformation("EPSG:4939", "EPSG:7843", operation="EPSG:8048")
    longitude, latitude, crossed = one(crossing, given.point)
    assert abs(crossed - given.point[2]) > 0.05

    height = one(chain(given), given.point)[2]

    (expected,) = transform(
        "EPSG:7843",
        "EPSG:5711",
        [(longitude, latitude, crossed)],
        operation="EPSG:8451",
    ).coordinates
    assert height == pytest.approx(expected[0], rel=0, abs=1e-9)


def test_an_offset_is_placed_so_that_reversing_the_crss_reverses_the_chain() -> None:
    """Baltic 1977 height to Caspian height, 28 m, beside ED50 to WGS 84.

    An offset reads no position, so no datum says which side of the horizontal
    operation it belongs on, and the side decides which height the Helmert
    transformation is given. It runs first as published and last in reverse:
    from the Caspian height the Helmert transformation is given that one, and
    towards the Caspian height its reverse is given it too. PROJ's candidates
    run the offset first both ways, which are then not each other's reverse.
    """
    given = CASES["an offset that states no position"]
    caspian = given.point[2]
    (expected,) = transform(
        "EPSG:4230", WGS84, [given.point], operation=ED50_TO_WGS84
    ).coordinates

    there, back = chain(given), chain(given, reverse=True)
    produced = one(there, given.point)

    assert codes(there.operation) == [ED50_TO_WGS84, "EPSG:5438"]
    assert codes(back.operation) == ["EPSG:5438", ED50_TO_WGS84]
    assert produced[:2] == pytest.approx(expected[:2], rel=0, abs=1e-12)
    assert produced[2] == caspian - 28.0
    # The reverse is the candidate PROJ offers for it; the chain is its mirror.
    reverse = Case(given.target, given.source, given.operations, produced)
    assert one(back, produced) == pytest.approx(
        candidate(reverse).transform(*produced), rel=0, abs=SAME_STEPS
    )
    theirs = candidate(given).transform(*given.point)
    assert 1e-4 < metres_between(produced, theirs) < 1e-3


# --- an ensemble and its realisations -----------------------------------------


def test_an_operation_on_a_realisation_applies_to_a_crs_on_its_ensemble() -> None:
    """OSTN15 runs to ETRS89-GBR [OSNet v2009]; the target is ETRS89, its ensemble.

    The same coordinates as into the realisation's own CRS. A CRS on the
    ensemble says no more than that its coordinates are on one of the
    realisations, so what is published on one of them applies to it, and no
    operation is applied between the two.
    """
    point = (530000.0, 180000.0)

    to_ensemble = Transformation("EPSG:27700", "EPSG:4258", operation="EPSG:11509")
    to_realisation = Transformation("EPSG:27700", "EPSG:11009", operation="EPSG:11509")

    assert to_ensemble.operation.authority_code == "EPSG:11509"
    assert to_ensemble.operation.route is OperationRoute.CHAINED
    assert to_ensemble.transform([point]).coordinates[0] == pytest.approx(
        to_realisation.transform([point]).coordinates[0], rel=0, abs=1e-12
    )
    back = Transformation("EPSG:4258", "EPSG:27700", operation="EPSG:11509")
    assert back.operation.execution_direction is TransformDirection.INVERSE
    assert back.transform(to_ensemble.transform([point]).coordinates).coordinates[
        0
    ] == pytest.approx(point, rel=0, abs=1e-8)


def test_an_operation_on_an_ensemble_does_not_apply_to_a_crs_on_its_realisation() -> (
    None
):
    """NGO 1948 to ETRS89 (1) ends on the ensemble; ETRS89-NOR [EUREF89] is one of it.

    A CRS on a realisation says which one, and what the operation gives is on
    ETRS89 no more precisely than the ensemble is. PROJ registers the
    transformation from the ensemble to each realisation, with the ensemble's
    accuracy, and it stays an operation to name. The dataset sweep holds its
    records of this kind to the same refusal.
    """
    with pytest.raises(
        OperationNotAvailableError, match="additional, unrequested datum change"
    ):
        Transformation("EPSG:4273", "EPSG:10875", operation="EPSG:1653")
    with pytest.raises(
        OperationNotAvailableError, match="neither of which shares a datum"
    ):
        Transformation("EPSG:10875", WGS84, operation="EPSG:1149")


def test_an_operation_on_one_realisation_does_not_apply_to_another() -> None:
    """ETRS89-GBR and ETRS89-NOR are both ETRS89, and not each other."""
    with pytest.raises(OperationNotAvailableError, match="unrequested datum change"):
        Transformation("EPSG:27700", "EPSG:10875", operation="EPSG:11509")


def test_a_candidate_proj_offers_for_an_operation_on_an_ensemble_is_still_taken() -> (
    None
):
    """ETRS89 to BI height (1), between CRSs on ETRS89-GBR [OSNet v2009].

    PROJ offers the model for this pair as it stands. A candidate that applies
    the operation named and no other is taken, as it always was: what PROJ
    holds to be one datum is PROJ's to say. Stated, the model is no candidate,
    and it is not placed here at a position on a realisation.
    """
    target = crs(("EPSG:11009", "EPSG:9451"))

    offered = Transformation("EPSG:11008", target, operation="EPSG:9914")

    assert offered.operation.route is OperationRoute.TRANSFORMER_GROUP
    with pytest.raises(
        OperationNotAvailableError, match="no order of the vertical operations named"
    ):
        Transformation("EPSG:11008", target, operation=stated(9914))


def test_a_geoid_model_stated_on_a_realisation_reaches_a_vertical_target() -> None:
    """Without a compound CRS too: ETRS89 3D to NN2000 height, the model stated."""
    point = (10.65894583, 60.93562145, 62.458)

    by_statement = transform(ETRS89_3D, "EPSG:5941", [point], operation=stated(11556))
    by_code = transform(ETRS89_3D, "EPSG:5941", [point], operation="EPSG:11556")

    assert by_statement.coordinates[0] == pytest.approx(
        by_code.coordinates[0], rel=0, abs=1e-12
    )


ETRS89_TO_NOR = "PROJ:ETRS89_TO_ETRS89-NOR[EUREF89]"  # Changes no coordinate; 0.1 m.


def test_a_change_from_an_ensemble_to_its_realisation_is_an_operation_to_name() -> None:
    """ETRS89 / UTM zone 32N + NN54 height to ETRS89-NOR / UTM zone 32N + NN2000 height.

    Both geoid models are on the realisation and apply to the source, which is
    on the ensemble. The target, EPSG:5972, has its position on the
    realisation, though, and going there from the ensemble is the
    transformation PROJ registers for it, to be named like any other. It
    changes no coordinate, and adds the ensemble's 0.1 m to the accuracy.
    """
    source = crs(("EPSG:25832", "EPSG:5776"))
    point = (605606.253, 7052523.904, 61.742)
    geoids = ["EPSG:11559", "EPSG:11556"]

    with pytest.raises(
        OperationNotAvailableError,
        match="leaves the change of horizontal datum from EPSG:25832 to EPSG:11022",
    ):
        Transformation(source, "EPSG:5972", operation=geoids)

    named = Transformation(source, "EPSG:5972", operation=[*geoids, ETRS89_TO_NOR])
    on_the_realisation = Transformation("EPSG:6172", "EPSG:5972", operation=geoids)
    assert one(named, point) == one(on_the_realisation, point)
    assert one(named, point)[:2] == point[:2]
    assert codes(named.operation) == [*geoids, ETRS89_TO_NOR]
    assert named.operation.accuracy == pytest.approx(0.02 + 0.02 + 0.1)


@pytest.mark.parametrize("reverse", [False, True], ids=["to", "from"])
def test_a_stated_geoid_model_beside_the_change_to_a_realisation(
    reverse: bool,
) -> None:
    """ETRS89 3D to ETRS89-NOR [EUREF89] / UTM zone 32N + NN2000 height, and back.

    For the geoid model named alone, PROJ offers a candidate that passes over
    the change from the ensemble to the realisation. Stated, the model is
    applied here, where that change is an operation of its own: with it named
    beside the model, the coordinates are that candidate's.
    """
    given = Case(
        ETRS89_3D, "EPSG:5972", ("EPSG:11556",), (10.65894583, 60.93562145, 62.458)
    )
    if reverse:
        given = Case(
            "EPSG:5972", ETRS89_3D, ("EPSG:11556",), (589900.375, 6756754.326, 23.795)
        )
    source, target = crs(given.source), crs(given.target)

    with pytest.raises(
        OperationNotAvailableError, match="name the horizontal operation as well"
    ):
        Transformation(source, target, operation=stated(11556))

    both = Transformation(source, target, operation=[stated(11556), ETRS89_TO_NOR])
    assert one(both, given.point) == pytest.approx(
        candidate(given).transform(*given.point), rel=0, abs=SAME_STEPS
    )
    assert set(codes(both.operation)) == {"EPSG:11556", ETRS89_TO_NOR}


def test_two_realisations_of_an_ensemble_are_not_one_datum() -> None:
    """ETRS89-GBR to ETRS89-NOR is a change of datum, and it has to be named."""
    with pytest.raises(
        OperationNotAvailableError, match="leaves the change of horizontal datum"
    ):
        Transformation("EPSG:11008", "EPSG:5972", operation=stated(11556))


@pytest.mark.parametrize("as_stated", [False, True], ids=["named", "stated"])
def test_a_geoid_model_of_an_ensemble_beside_the_change_to_a_realisation(
    as_stated: bool,
) -> None:
    """ETRS89 + NN2000 height to ETRS89-NOR [EUREF89] 3D, by EPSG:9485, and back.

    The model is published on the ensemble. In reverse it writes a height
    above the ensemble's ellipsoid, where the target states one above the
    realisation's. The transformation named from the ensemble to the
    realisation takes the height there with the position, in three
    dimensions, and changes neither. Both datum changes are named, and the
    coordinates are those of EPSG:11556, the same model on the realisation.
    """
    source, target = crs(("EPSG:4258", "EPSG:5941")), crs("EPSG:10874")
    model = stated(9485) if as_stated else "EPSG:9485"
    point = (10.65894583, 60.93562145, 23.795)

    with pytest.raises(
        OperationNotAvailableError, match="name the horizontal operation as well"
    ):
        Transformation(source, target, operation=model)

    there = Transformation(source, target, operation=[model, ETRS89_TO_NOR])
    back = Transformation(target, source, operation=[model, ETRS89_TO_NOR])
    on_the_realisation = Transformation(
        source, target, operation=["EPSG:11556", ETRS89_TO_NOR]
    )

    produced = one(there, point)
    assert produced == pytest.approx(
        one(on_the_realisation, point), rel=0, abs=SAME_STEPS
    )
    assert produced[:2] == point[:2]
    assert codes(there.operation) == ["EPSG:9485", ETRS89_TO_NOR]
    assert codes(back.operation) == [ETRS89_TO_NOR, "EPSG:9485"]
    assert directions(back.operation) == reversed_chain(directions(there.operation))
    assert one(back, produced) == pytest.approx(point, rel=0, abs=1e-8)


def test_a_geoid_model_to_a_realisation_applies_to_a_height_on_its_ensemble() -> None:
    """ETRS89 to DVR90(2023) height (1), into ETRS89 / UTM zone 32N + DVR90 height.

    A vertical datum can be an ensemble as well. DVR90 height is on one of
    four realisations, and the model is published to the latest of them. The
    candidate PROJ offers adds the transformation it registers between the
    two, which changes no height, and which was the reason one model named
    was refused here.
    """
    point = (9.5, 56.0, 80.0)
    on_the_realisation = crs(("EPSG:25832", "EPSG:10485"))

    to_ensemble = Transformation(ETRS89_3D, "EPSG:7416", operation="EPSG:10493")
    to_realisation = Transformation(
        ETRS89_3D, on_the_realisation, operation="EPSG:10493"
    )

    assert to_ensemble.operation.authority_code == "EPSG:10493"
    assert to_ensemble.operation.accuracy == pytest.approx(0.01)
    assert one(to_ensemble, point) == pytest.approx(
        one(to_realisation, point), rel=0, abs=SAME_STEPS
    )
    stated_model = Transformation(ETRS89_3D, "EPSG:7416", operation=stated(10493))
    assert one(stated_model, point) == one(to_ensemble, point)


def test_a_vertical_crs_on_an_ensemble_takes_a_model_to_its_realisation() -> None:
    """The same model into DVR90 height by itself, where no chain is composed."""
    point = (9.5, 56.0, 80.0)

    to_ensemble = transform(ETRS89_3D, "EPSG:5799", [point], operation="EPSG:10493")
    to_realisation = transform(ETRS89_3D, "EPSG:10485", [point], operation="EPSG:10493")

    assert to_ensemble.coordinates == to_realisation.coordinates
    assert to_ensemble.operation.authority_code == "EPSG:10493"
    # Another realisation of DVR90 is not the one the model is published to.
    with pytest.raises(OperationNotAvailableError, match="unrequested datum change"):
        Transformation(ETRS89_3D, "EPSG:10484", operation="EPSG:10493")


@pytest.mark.parametrize("as_stated", [False, True], ids=["named", "stated"])
def test_a_vertical_crs_on_an_ensemble_gives_its_height_to_the_model_in_reverse(
    as_stated: bool,
) -> None:
    """DVR90 height to ETRS89 3D, by the model published to DVR90(2023) height.

    The direction is found from the datum of the source CRS, and pyproj
    reports none for a vertical CRS on a datum ensemble. Read from the CRS's
    own definition, it is the ensemble of the model's target, and the model
    runs in reverse, as from the realisation's own CRS. The position given
    with the height is read in ``xy`` order behind the step that hands the
    height over, which does nothing.
    """
    model = stated(10493) if as_stated else "EPSG:10493"
    point = (9.5, 56.0, 80.0)
    ((height,),) = transform(
        ETRS89_3D, "EPSG:5799", [point], operation=model
    ).coordinates
    given = (point[0], point[1], height)

    from_ensemble = Transformation("EPSG:5799", ETRS89_3D, operation=model)
    from_realisation = Transformation("EPSG:10485", ETRS89_3D, operation=model)

    assert one(from_ensemble, given) == pytest.approx(point, rel=0, abs=1e-9)
    assert one(from_ensemble, given) == pytest.approx(
        one(from_realisation, given), rel=0, abs=1e-12
    )
    assert from_ensemble.operation.authority_code == "EPSG:10493"
    assert from_ensemble.operation.execution_direction is TransformDirection.INVERSE


def test_a_geoid_model_to_an_ensemble_does_not_reach_a_realisations_height() -> None:
    """ETRS89 to BI height (1), into ETRS89 + ODN height.

    ODN height is one realisation of what BI height is on, and a height the
    model gives is on BI height no more precisely than the ensemble is. The
    transformation PROJ registers from the ensemble to the realisation is
    named beside the model, as a second vertical operation. It changes no
    height and adds the ensemble's 0.4 m to the accuracy.
    """
    target = crs(("EPSG:4258", "EPSG:5701"))
    point = (-2.0, 53.0, 100.0)
    between = "PROJ:BI_HEIGHT_TO_ODN_HEIGHT"

    with pytest.raises(
        OperationNotAvailableError, match="no order of the vertical operations named"
    ):
        Transformation(ETRS89_3D, target, operation="EPSG:9914")
    with pytest.raises(OperationNotAvailableError, match="unrequested datum change"):
        Transformation(ETRS89_3D, "EPSG:5701", operation="EPSG:9914")

    named = Transformation(ETRS89_3D, target, operation=["EPSG:9914", between])
    on_the_ensemble = Transformation(ETRS89_3D, "EPSG:9452", operation="EPSG:9914")
    assert codes(named.operation) == ["EPSG:9914", between]
    assert named.operation.accuracy == pytest.approx(0.02 + 0.4)
    assert one(named, point) == one(on_the_ensemble, point)


def test_a_height_goes_from_an_ensemble_to_its_realisation_by_a_named_operation() -> (
    None
):
    """ETRS89 / UTM zone 32N + DVR90 height to the same with DVR90(2023) height.

    As for the position: between two CRSs the change is a transformation in
    the database, which changes no height and has the ensemble's accuracy.
    """
    target = crs(("EPSG:25832", "EPSG:10485"))
    point = (550000.0, 6200000.0, 40.0)

    with pytest.raises(AmbiguousOperationError, match="involves a datum change"):
        Transformation("EPSG:7416", target)

    named = Transformation(
        "EPSG:7416", target, operation="PROJ:DVR90_HEIGHT_TO_DVR90_2023_HEIGHT"
    )
    assert one(named, point) == point
    assert named.operation.accuracy == pytest.approx(0.05)


def test_the_transformation_from_an_ensemble_can_be_named_beside_the_others() -> None:
    """ED50 / UTM zone 32N + DVR90 height to ETRS89, as PROJ's candidate applies it.

    PROJ takes DVR90 height to DVR90(2023) height by the transformation it
    registers between them, ahead of the geoid model. Named with the other
    two, it is applied there, forwards, and in reverse on the way back. No
    coordinate changes, and the accuracy is then the candidate's.
    """
    given = CASES["a height on a datum ensemble"]
    between = "PROJ:DVR90_HEIGHT_TO_DVR90_2023_HEIGHT"
    operations = [*given.operations, between]

    there = Transformation(crs(given.source), crs(given.target), operation=operations)
    back = Transformation(crs(given.target), crs(given.source), operation=operations)

    assert codes(there.operation) == [between, "EPSG:1626", "EPSG:10493"]
    assert directions(there.operation) == [
        TransformDirection.FORWARD,
        TransformDirection.FORWARD,
        TransformDirection.INVERSE,
    ]
    assert codes(back.operation) == ["EPSG:10493", "EPSG:1626", between]
    assert directions(back.operation) == reversed_chain(directions(there.operation))
    assert one(there, given.point) == one(chain(given), given.point)
    assert there.operation.accuracy == pytest.approx(candidate(given).accuracy)


# --- what a chain reports -----------------------------------------------------


def test_each_operation_of_a_chain_is_described_with_its_direction() -> None:
    applied = chain(CASES["Great Britain"]).operation
    horizontal, vertical = applied.parts

    assert applied.requested == "EPSG:11509 + EPSG:11879"
    assert applied.route is OperationRoute.CHAINED
    assert applied.name == (
        "OSGB36 to ETRS89-GBR [OSNet v2009] (2) + "
        "Inverse of ETRS89-GBR [OSNet v2009] to ODN height (2)"
    )
    # No code, method or definition names two operations.
    assert applied.authority_code is None
    assert applied.method_name is None
    assert applied.projjson == "" and applied.to_wkt() is None
    assert applied.accuracy == pytest.approx(0.038)

    assert horizontal.authority_code == "EPSG:11509"
    assert horizontal.requested == "EPSG:11509"
    assert horizontal.accuracy == 0.03
    assert horizontal.execution_direction is TransformDirection.FORWARD
    assert (horizontal.to_wkt() or "").startswith("COORDINATEOPERATION")

    assert vertical.authority_code == "EPSG:11879"
    assert vertical.requested == "EPSG:11879"
    assert vertical.name == "Inverse of ETRS89-GBR [OSNet v2009] to ODN height (2)"
    assert vertical.method_name == "Geographic3D to GravityRelatedHeight (OSGM-GB)"
    assert vertical.accuracy == 0.008
    # The definition is the operation's as registered, run the other way.
    assert vertical.execution_direction is TransformDirection.INVERSE
    assert json.loads(vertical.projjson)["name"] == (
        "ETRS89-GBR [OSNet v2009] to ODN height (2)"
    )
    assert vertical.to_wkt() is None


FORWARD, INVERSE = TransformDirection.FORWARD, TransformDirection.INVERSE


@pytest.mark.parametrize(
    ("name", "applied"),
    [
        ("both, projected", [("EPSG:5661", FORWARD), ("EPSG:5429", FORWARD)]),
        ("geoid on the source's datum", [(EGM2008, FORWARD), (ED50_TO_WGS84, INVERSE)]),
        ("Great Britain", [("EPSG:11509", FORWARD), ("EPSG:11879", INVERSE)]),
        ("Netherlands", [("EPSG:11481", FORWARD), ("EPSG:11482", INVERSE)]),
    ],
    ids=["Catalonia", "North Sea", "Great Britain", "Netherlands"],
)
def test_an_operation_applied_in_reverse_says_so_whichever_part_it_is(
    name: str, applied: list[tuple[str, TransformDirection]]
) -> None:
    """One reading of the direction for every part of a chain.

    PROJ describes an operation it runs in reverse as its inverse, run
    forwards, which is how a horizontal operation found among its candidates
    would otherwise be reported, beside a vertical one reported as run in
    reverse. A part is the operation requested and the direction it ran in.
    """
    parts = chain(CASES[name]).operation.parts

    assert [(part.authority_code, part.execution_direction) for part in parts] == (
        applied
    )
    for part in parts:
        reverse = part.execution_direction is INVERSE
        assert part.name.startswith("Inverse of ") == reverse
        # The definition is the operation's own, forwards, in either case.
        assert not json.loads(part.projjson)["name"].startswith("Inverse of ")
        assert (part.to_wkt() is None) == reverse


def test_the_steps_of_a_concatenated_operation_are_one_horizontal_part() -> None:
    """ED50 to ED87 and ED87 to WGS 84, which EPSG:8047 concatenates, beside EGM2008.

    PROJ offers the two steps as one transformation between the horizontal
    CRSs. That is what is applied for them, and what is reported, as one part.
    """
    target = crs(("EPSG:4230", EGM2008_HEIGHT))
    point = (4.12789451, 63.58496782, 100.0)

    by_steps = Transformation(
        WGS84_3D, target, operation=["EPSG:1147", "EPSG:1146", EGM2008]
    )
    by_code = Transformation(WGS84_3D, target, operation=["EPSG:8047", EGM2008])

    assert one(by_steps, point) == pytest.approx(
        one(by_code, point), rel=0, abs=SAME_STEPS
    )
    assert (
        codes(by_steps.operation)
        == codes(by_code.operation)
        == [
            EGM2008,
            "EPSG:8047",
        ]
    )
    assert by_steps.operation.parts[1].requested == "EPSG:1147 + EPSG:1146"
    assert by_code.operation.parts[1].execution_direction is INVERSE


def test_the_parts_are_in_the_order_applied_not_the_order_given() -> None:
    """The geoid model first where it is read at the source position."""
    given = CASES["geoid on the source's datum"]
    assert given.operations == (ED50_TO_WGS84, EGM2008)

    applied = chain(given).operation

    assert codes(applied) == [EGM2008, ED50_TO_WGS84]
    assert directions(applied) == [
        TransformDirection.FORWARD,
        TransformDirection.INVERSE,
    ]
    assert applied.requested == "EPSG:1133 + EPSG:3858"
    assert applied.name == (
        "WGS 84 to EGM2008 height (1) + Inverse of ED50 to WGS 84 (1)"
    )
    assert applied.accuracy == pytest.approx(10.113)
    assert applied.steps == (
        "WGS 84 to EGM2008 height (1)",
        "Inverse of ED50 to WGS 84 (1)",
    )


def test_one_operation_among_conversions_is_reported_as_itself() -> None:
    """ED50 to WGS 84 with a change from height to depth: one operation applied."""
    transformation = Transformation(
        crs((ED50_UTM31, MSL_HEIGHT)), crs((WGS84, MSL_DEPTH)), operation=ED50_TO_WGS84
    )

    applied = transformation.operation

    assert applied.authority_code == ED50_TO_WGS84
    assert applied.name == "ED50 to WGS 84 (1)"
    assert applied.route is OperationRoute.CHAINED
    assert applied.parts == ()
    assert (applied.to_wkt() or "").startswith("COORDINATEOPERATION")

    back = Transformation(
        crs((WGS84, MSL_DEPTH)), crs((ED50_UTM31, MSL_HEIGHT)), operation=ED50_TO_WGS84
    ).operation
    assert back.authority_code == ED50_TO_WGS84
    assert back.name == "Inverse of ED50 to WGS 84 (1)"
    assert back.execution_direction is TransformDirection.INVERSE


def test_a_chain_lists_the_grids_of_every_operation() -> None:
    transformation = chain(CASES["Great Britain"])

    assert [grid.name for grid in transformation.grids] == [
        "uk_os_OSTN15_NTv2_OSGBtoETRS.tif",
        "uk_os_OSGM15_GB.tif",
    ]
    assert all(grid.available for grid in transformation.grids)


@pytest.mark.parametrize("given", ALL_CASES)
def test_the_reported_pipeline_reproduces_a_chain(given: Case) -> None:
    """Both ways, rebuilt by pyproj alone from the text."""
    for reverse in (False, True):
        transformation = chain(given, reverse=reverse)
        point = one(chain(given), given.point) if reverse else given.point

        result = transformation.transform([point])

        assert result.pipeline is not None
        replayed = Transformer.from_pipeline(result.pipeline).transform(*point)
        assert replayed == pytest.approx(result.coordinates[0], rel=0, abs=1e-9)


def test_the_reported_pipeline_holds_the_height_across_the_horizontal_steps() -> None:
    """As PROJ's own steps for it: pushed before them, popped after.

    Between the two the height is in metres and counted upwards; after them it
    is the depth in feet again, and is converted to the target's height.
    """
    transformation = Transformation(
        crs((ED50_UTM31, MSL_DEPTH_FEET)),
        crs((WGS84, MSL_HEIGHT)),
        operation=ED50_TO_WGS84,
    )

    pipeline = transformation.transform([(500000.0, 6600000.0, 100.0)]).pipeline

    assert pipeline is not None
    steps = pipeline.removeprefix("proj=pipeline step ").split(" step ")
    to_metres_upwards = [
        "proj=unitconvert z_in=0.3048 z_out=1.0",
        "proj=axisswap order=1,2,-3",
    ]
    assert steps[:3] == ["proj=push v_3", *to_metres_upwards]
    assert steps[-3:] == ["proj=pop v_3", *to_metres_upwards]
    assert "proj=helmert x=-87 y=-98 z=-121" in steps[3:-3]


def test_a_chain_serialises_each_of_its_parts() -> None:
    given = CASES["Netherlands"]

    record = chain(given).transform([given.point]).to_json_dict()["operation"]

    assert record["applied"] is None and record["definition"] is None
    assert record["route"] == "chained"
    assert [part["applied"] for part in record["parts"]] == ["EPSG:11481", "EPSG:11482"]
    assert [part["execution_direction"] for part in record["parts"]] == [
        "FORWARD",
        "INVERSE",
    ]
    assert all(
        part["definition"]["type"] == "Transformation" for part in record["parts"]
    )
    assert all(part["parts"] == [] for part in record["parts"])
    json.dumps(record)


def test_a_single_operation_serialises_no_parts() -> None:
    record = transform(
        "EPSG:4230", WGS84, (2.5, 63.5), operation="EPSG:1612"
    ).to_json_dict()["operation"]

    assert record["parts"] == []


def test_arrays_and_batches_go_through_a_chain_as_points_do() -> None:
    given = CASES["both, projected"]
    transformation = chain(given)
    expected = one(transformation, given.point)
    rows = np.array([given.point, given.point, given.point])

    arrays = transformation.transform_arrays(rows).to_numpy()
    batches = [
        batch.to_numpy() for batch in transformation.transform_batches([rows, rows])
    ]

    assert arrays.shape == (3, 3)
    assert all(tuple(row) == expected for row in arrays)
    assert all(tuple(row) == expected for batch in batches for row in batch)
    # The caller's rows are left as they were.
    assert tuple(rows[0]) == given.point


# --- what is still refused ----------------------------------------------------


@pytest.mark.parametrize(
    ("operations", "reasons"),
    [
        (
            [EGM2008],
            (
                "EPSG:3858 was requested",
                "which leaves the change of horizontal datum from EPSG:4326 to "
                "EPSG:23031 unnamed; name the horizontal operation as well",
            ),
        ),
        (
            [ED50_TO_WGS84],
            (
                "EPSG:1133 was requested",
                "the height changes from the height above the ellipsoid of "
                "'WGS 84' to 'EGM2008 height', which takes a geoid model that "
                "was not named; name the vertical operation as well",
            ),
        ),
        (
            [ED50_TO_WGS84, "EPSG:11556"],
            (
                "EPSG:1133, EPSG:11556 were requested",
                "no order of the vertical operations named takes the height "
                "from the height above the ellipsoid of 'WGS 84'",
                "EPSG:11556 runs between the height above the ellipsoid of "
                "'ETRS89-NOR [EUREF89]' and 'NN2000:2018 height'",
            ),
        ),
        (
            ["EPSG:1149", EGM2008],
            ("applying EPSG:1149", "an additional, unrequested datum change"),
        ),
        (
            [ED50_TO_WGS84, EGM2008, "EPSG:5429"],
            (
                "EPSG:1133, EPSG:3858, EPSG:5429 were requested",
                "EPSG:5429 runs between 'Alicante height' and 'EVRF2000 height'",
            ),
        ),
    ],
    ids=[
        "the horizontal one missing",
        "the vertical one missing",
        "a geoid model of another datum",
        "a horizontal operation of other datums",
        "an operation too many",
    ],
)
def test_operations_that_leave_a_datum_change_unnamed_are_refused(
    operations: list[str], reasons: tuple[str, ...]
) -> None:
    """WGS 84 3D to ED50 / UTM + EGM2008 height needs exactly EPSG:1133 and EPSG:3858."""
    with pytest.raises(OperationNotAvailableError) as raised:
        Transformation(
            WGS84_3D, crs((ED50_UTM31, EGM2008_HEIGHT)), operation=operations
        )

    for reason in reasons:
        assert reason in str(raised.value)


def test_a_vertical_datum_change_is_not_made_by_a_horizontal_operation() -> None:
    with pytest.raises(OperationNotAvailableError, match="change of vertical datum"):
        Transformation(
            crs((ED50_UTM31, "EPSG:5782")),
            crs((ETRS89_UTM31, "EPSG:5730")),
            operation="EPSG:5661",
        )


def test_a_geoid_model_on_a_third_datum_takes_two_transformations() -> None:
    """WGS 84 to KKJ / Finland Uniform Coordinate System + N60 height.

    The geoid model is of ETRS89-FIN [EUREF-FIN], which is neither CRS's
    datum: a horizontal operation leads to it and another leads on. A
    vertical operation is applied at a position in the source CRS or in the
    target CRS, so the three are refused together, as they were, and the
    message says where to divide them. Divided at a CRS on the model's datum,
    they land where the candidate PROJ offers for the three does.
    """
    given = Case(
        WGS84_3D,
        "EPSG:3901",
        ("EPSG:10701", "EPSG:10693", "EPSG:10098"),
        (25.0, 62.0, 120.0),
    )
    between = crs(("EPSG:10690", "EPSG:5717"))

    with pytest.raises(
        OperationNotAvailableError, match="transform to a CRS on that datum first"
    ):
        chain(given)

    first = Transformation(WGS84_3D, between, operation=["EPSG:10701", "EPSG:10693"])
    second = Transformation(between, "EPSG:3901", operation="EPSG:10098")
    assert one(second, one(first, given.point)) == pytest.approx(
        candidate(given).transform(*given.point), rel=0, abs=SAME_STEPS
    )


def test_operations_that_are_no_pair_of_parts_are_still_refused_together() -> None:
    """Two horizontal operations PROJ offers no candidate for, between 2D CRSs."""
    with pytest.raises(OperationNotAvailableError, match="not a horizontal and a"):
        Transformation("EPSG:4230", WGS84, operation=[ED50_TO_WGS84, "EPSG:1612"])


def test_no_operation_at_all_is_still_an_ambiguous_datum_change() -> None:
    with pytest.raises(AmbiguousOperationError, match="datum change"):
        Transformation(WGS84_3D, crs((ED50_UTM31, EGM2008_HEIGHT)))


# --- operations with no one way to apply them ----------------------------------


def test_operations_for_one_change_of_height_are_refused_in_either_order() -> None:
    """Two offsets from Caspian height to Baltic 1977 height, of 1 m and of 2 m.

    Between CRSs that both state Caspian height the two take the height
    there by one and back by the other, which is 1 m down or 1 m up. The
    order they were given in used to decide, and reversing the CRSs repeated
    the shift where it should have undone it.
    """
    one_metre = stated_offset("up one", 5611, 5705, 1.0)
    two_metres = stated_offset("up two", 5611, 5705, 2.0)
    source, target = crs(("EPSG:4230", "EPSG:5611")), crs((WGS84, "EPSG:5611"))

    for offsets in ([one_metre, two_metres], [two_metres, one_metre]):
        for start, end in ((source, target), (target, source), (target, target)):
            with pytest.raises(
                OperationNotAvailableError,
                match="in more than one way, to different results",
            ):
                Transformation(start, end, operation=[ED50_TO_WGS84, *offsets])


def test_offsets_from_a_height_neither_crs_states_are_not_placed_by_a_guess() -> None:
    """ED50 + Caspian height to WGS 84 + Black Sea height, by two offsets.

    Both are stated from Baltic 1977 height, which neither CRS has, so no
    side of ED50 to WGS 84 is theirs more than the other. The side decides
    which height the Helmert transformation is given, and the two sides gave
    positions 0.7 mm apart there and back. The offsets are applied in a
    transformation of their own, where the horizontal CRS stays.
    """
    to_caspian = stated_offset("Baltic to Caspian", 5705, 5611, 10.0)
    to_black_sea = stated_offset("Baltic to Black Sea", 5705, 5735, 30.0)
    offsets = [to_caspian, to_black_sea]
    caspian = crs(("EPSG:4230", "EPSG:5611"))
    black_sea = crs((WGS84, "EPSG:5735"))

    for source, target in ((caspian, black_sea), (black_sea, caspian)):
        with pytest.raises(
            OperationNotAvailableError, match="state no datum for their positions"
        ) as refused:
            Transformation(source, target, operation=[ED50_TO_WGS84, *offsets])
        assert "in a transformation of their own" in str(refused.value)

    heights = Transformation(
        caspian, crs(("EPSG:4230", "EPSG:5735")), operation=offsets
    )
    assert one(heights, (30.0, 45.0, 100.0)) == pytest.approx(
        (30.0, 45.0, 120.0), rel=0, abs=1e-9
    )


def test_an_operation_named_more_than_once_is_named_once() -> None:
    """The operations named are a set, however often and however one is written.

    Twelve references to one offset were twelve operations to order, there
    and back six times over, and the search for an order did not end.
    """
    given = CASES["Great Britain"]
    source, target = crs(given.source), crs(given.target)
    expected = one(chain(given), given.point)

    repeated = Transformation(
        source,
        target,
        operation=[
            *given.operations,
            *given.operations,
            "urn:ogc:def:coordinateOperation:EPSG::11509",
        ],
    )
    stated_twice = Transformation(
        source, target, operation=[stated(11509), "EPSG:11879", stated(11509)]
    )

    assert one(repeated, given.point) == expected
    assert codes(repeated.operation) == codes(chain(given).operation)
    assert one(stated_twice, given.point) == pytest.approx(
        expected, rel=0, abs=SAME_STEPS
    )
    assert codes(stated_twice.operation) == codes(chain(given).operation)
    caspian = crs((WGS84, "EPSG:5611"))
    with pytest.raises(OperationNotAvailableError, match="EPSG:5438 was requested"):
        Transformation(caspian, caspian, operation=["EPSG:5438"] * 12)


def test_an_operation_named_by_its_code_and_by_its_name_is_named_once() -> None:
    """WGS 84 to ED50 / UTM zone 31N + EGM2008 height, the geoid model named twice.

    By its code and by the name it is registered under, which is how a
    candidate from ``available_operations`` names a step PROJ built without
    a code. The name was a second geoid model to apply, where the height
    takes one, and the chain was refused. A name without its code beside it
    is still the operation named. And an operation stated as the registry
    defines it is the one its code and its name refer to, also read back
    from its WKT, which keeps no identifiers for the objects inside it.
    """
    given = CASES["geoid on the source's datum"]
    source, target = crs(given.source), crs(given.target)
    expected = chain(given)
    model, horizontal = "WGS 84 to EGM2008 height (1)", "ED50 to WGS 84 (1)"

    for operations in (
        [stated(1133), EGM2008, model],
        [model, stated(1133), EGM2008],
        [ED50_TO_WGS84, horizontal, EGM2008, model],
        [stated(1133), model],
        [stated(3858), EGM2008, ED50_TO_WGS84, stated(1133)],
        [model, stated(3858), horizontal, stated(1133)],
        [read_back(3858), EGM2008, ED50_TO_WGS84],
        [horizontal, read_back(1133), model, read_back(3858)],
    ):
        named = Transformation(source, target, operation=operations)

        assert one(named, given.point) == pytest.approx(
            one(expected, given.point), rel=0, abs=SAME_STEPS
        )
        assert codes(named.operation) == codes(expected.operation)


def test_an_operation_stated_beside_its_code_is_the_one_named_in_either_order() -> None:
    """BES2020 Saba to Saba height (1), stated as registered and named as well.

    Stated, it has a step applied inverted, which PROJJSON cannot say, and it
    is refused. Named, it is applied. Of the two requests the first was the
    one kept, so the order they were given in decided which of those it was.
    """
    given = CASES["a geoid model that moves the position"]
    source, target = crs(given.source), crs(given.target)
    expected = chain(given)

    for operations in (
        [stated(10675), *given.operations],
        [*given.operations, stated(10675)],
    ):
        named = Transformation(source, target, operation=operations)

        assert one(named, given.point) == one(expected, given.point)
        assert named.operation.parts == expected.operation.parts
    with pytest.raises(OperationNotAvailableError, match="a step applied inverted"):
        Transformation(source, target, operation=[stated(10675), "EPSG:10648"])


def test_offsets_of_the_position_stated_with_a_height_are_applied() -> None:
    """ "Geographic2D with Height Offsets", from WGS 84 to WGS 84 + EGM2008 height.

    It offsets the latitude and the longitude with the height. Read as a
    vertical operation it had the position put back as it was, in a result
    that said the operation was applied. It is applied whole instead.
    """
    node = CoordinateOperation.from_epsg(1392).to_json_dict()
    for key in ("id", "remarks", "area", "bbox", "scope"):
        node.pop(key, None)
    target = crs((WGS84, EGM2008_HEIGHT))
    node["name"] = "stated offsets"
    node["source_crs"] = CRS.from_epsg(4979).to_json_dict()
    node["target_crs"] = target.crs.to_json_dict()
    seconds_north, seconds_east, up = 3.6, 7.2, 30.0
    for parameter, value in zip(
        node["parameters"], (seconds_north, seconds_east, up), strict=True
    ):
        parameter["value"] = value
    offsets = CoordinateOperation.from_json_dict(node)
    point = (10.0, 60.0, 100.0)

    applied = Transformation(WGS84_3D, target, operation=offsets)

    assert one(applied, point) == pytest.approx(
        (10.0 + seconds_east / 3600, 60.0 + seconds_north / 3600, 100.0 + up),
        rel=0,
        abs=1e-9,
    )
    assert applied.operation.name == "stated offsets"


@pytest.mark.parametrize(
    ("geographic_3d", "datum", "vertical", "model"),
    [
        (
            10874,
            {
                "ellipsoid": {
                    "name": "International 1924",
                    "semi_major_axis": 6378388,
                    "inverse_flattening": 297,
                }
            },
            "EPSG:5941",
            11556,
        ),
        (
            7843,
            {"prime_meridian": {"name": "Paris", "longitude": 2.33722917}},
            "EPSG:5711",
            8451,
        ),
    ],
    ids=["another ellipsoid", "another prime meridian"],
)
def test_a_geoid_model_is_not_applied_at_a_namesake_of_its_datum(
    geographic_3d: int, datum: dict[str, Any], vertical: str, model: int
) -> None:
    """A CRS can state a datum of its own under the name of a registered one.

    Where only the name agrees, a position in the CRS is not one on the
    model's datum. With a prime meridian of Paris, longitude 144.66 is 147
    east of Greenwich, and AUSGeoid2020 read at 144.66 gave a height 4.8 m
    out. The model is applied between the registered CRSs, as it was.
    """
    own = namesake(geographic_3d, **datum)
    source = crs(own.to_json())
    target = crs((own.to_2d().to_json(), vertical))

    with pytest.raises(
        OperationNotAvailableError,
        match="another ellipsoid, or with another prime meridian",
    ):
        Transformation(source, target, operation=stated(model))

    registered = CRS.from_epsg(geographic_3d)
    Transformation(
        crs(registered.to_json()),
        crs((registered.to_2d().to_json(), vertical)),
        operation=stated(model),
    )


def test_a_geoid_model_is_read_where_a_change_of_meridian_puts_the_position() -> None:
    """WGS 84 counted from Paris, to WGS 84 + EGM2008 height, by EGM2008.

    Longitude 0 there is 2.337 east of Greenwich, where the model is 2.47 m
    from what it is at 0. The model is on the target's datum and is read
    there, once the position has changed meridian. That is a change of datum,
    and takes an operation of its own: a longitude rotation, stated here.
    Without one the request is refused, the model stated or named.
    """
    source, target = crs(from_paris(4979).to_json()), crs((WGS84, EGM2008_HEIGHT))
    on_greenwich = Transformation(WGS84_3D, target, operation=EGM2008)
    expected = one(on_greenwich, (PARIS["longitude"], 48.85, 100.0))
    assert abs(expected[2] - one(on_greenwich, (0.0, 48.85, 100.0))[2]) > 2.0

    for model in (stated(3858), EGM2008):
        with pytest.raises(
            OperationNotAvailableError, match="name the horizontal operation as well"
        ):
            Transformation(source, target, operation=model)

        both = Transformation(
            source, target, operation=[rotation_to_greenwich(), model]
        )

        # PROJ counts Paris 0.4 mm from where EPSG does.
        assert one(both, (0.0, 48.85, 100.0)) == pytest.approx(
            expected, rel=0, abs=1e-8
        )


def test_a_change_between_namesake_datums_takes_a_named_operation() -> None:
    """GDA2020 counted from Paris, to GDA2020 + AHD height, by AUSGeoid2020 alone.

    The two CRSs state one datum name with two prime meridians. Their datum
    names were all that was compared before a change of CRS went ahead with
    no operation named, and it was PROJ, which calls its conversion of the
    longitude a ballpark, that turned this one down. It is a change of datum
    as any other, and the operation for it is asked for.
    """
    from_paris = namesake(7843, prime_meridian=PARIS)
    counted_from_paris = crs(from_paris.to_json())
    registered = crs(("EPSG:7844", "EPSG:5711"))

    for model in (stated(8451), "EPSG:8451"):
        for source, target in (
            (counted_from_paris, registered),
            (registered, counted_from_paris),
        ):
            with pytest.raises(
                OperationNotAvailableError,
                match="name the horizontal operation as well",
            ) as refused:
                Transformation(source, target, operation=model)
            assert "with two prime meridians" in str(refused.value)

    with pytest.raises(AmbiguousOperationError, match="with two prime meridians"):
        Transformation(crs(from_paris.to_2d().to_json()), "EPSG:7844")


def test_a_grid_between_two_heights_is_read_by_longitude_from_greenwich() -> None:
    """NAD27 + NGVD29 height (ftUS) to NAD27 + NAVD88 height, by VERTCON.

    EPSG:7974 runs between two vertical CRSs and states no CRS for the
    position its grid is read at. PROJ's step for it reads longitude from
    Greenwich, so from NAD27 counted from Paris the longitude is counted
    from Greenwich first. The grid was read 2.3 degrees west of the
    position, which was 5.6 cm out here.
    """
    point = (-95.0, 30.0, 32.8)
    same_place = (point[0] - PARIS["longitude"], *point[1:])
    counted_from_paris = namesake(4267, prime_meridian=PARIS).to_json()

    def by_vertcon(horizontal: str) -> Transformation:
        return Transformation(
            crs((horizontal, "EPSG:5702")),
            crs((horizontal, "EPSG:5703")),
            operation="EPSG:7974",
        )

    expected = one(by_vertcon("EPSG:4267"), point)[2]
    from_paris = by_vertcon(counted_from_paris)

    assert one(from_paris, same_place)[2] == pytest.approx(expected, rel=0, abs=1e-9)
    assert abs(one(from_paris, point)[2] - expected) > 0.005


def test_a_geoid_model_to_a_height_alone_is_read_on_its_own_datum() -> None:
    """ED50 with a height above its ellipsoid, to EGM2008 height, by EGM2008.

    PROJ offers the model between a geographic CRS on any datum and a
    vertical one, in a candidate that names the model and nothing else. It
    was taken, and read ED50 coordinates as those of WGS 84; from WGS 84
    counted from Paris it read the model 2.3 degrees west of the position.
    Such a request is refused, either way round, as it is with the model
    stated. From a CRS on the model's datum, or on the ensemble that datum is
    a realisation of, the candidate is applied as it was.
    """
    elsewhere = [
        (crs(CRS.from_epsg(4230).to_3d().to_json()), EGM2008_HEIGHT, 3858),
        (crs(from_paris(4979).to_json()), EGM2008_HEIGHT, 3858),
        (crs(namesake(7843, prime_meridian=PARIS).to_json()), "EPSG:5711", 8451),
    ]
    for geographic, height, code in elsewhere:
        for source, target in ((geographic, height), (height, geographic)):
            for model in (f"EPSG:{code}", stated(code)):
                with pytest.raises(
                    OperationNotAvailableError,
                    match=r"shares a datum with|unrequested datum change",
                ):
                    Transformation(source, target, operation=model)

    for geographic, height, model in (
        (WGS84_3D, EGM2008_HEIGHT, EGM2008),
        (ETRS89_3D, "EPSG:5941", "EPSG:11556"),
    ):
        applied = Transformation(geographic, height, operation=model).operation

        assert applied.route is OperationRoute.TRANSFORMER_GROUP
        assert applied.authority_code == model


def test_proj_still_reads_a_geoid_model_at_a_position_on_any_datum() -> None:
    """What PROJ offers from ED50 with a height to EGM2008 height.

    What it offers from WGS 84: the geoid models of WGS 84, each alone, which
    give ED50 coordinates the height they give the same numbers as WGS 84
    coordinates. This fails the day PROJ offers a model with a transformation
    to WGS 84, or not at all; see docs/workarounds.md.
    """
    point = (3.0, 59.5, 100.0)

    def offered(geographic: CRS) -> list[tuple[str, tuple[float, ...]]]:
        group = TransformerGroup(
            geographic,
            CRS.from_epsg(3855),
            always_xy=True,
            allow_ballpark=False,
            crs_extent_use="none",
            grid_check="none",
        )
        return [
            (found.description, found.transform(*point)) for found in group.transformers
        ]

    from_ed50 = offered(CRS.from_epsg(4230).to_3d())

    assert from_ed50
    assert from_ed50 == offered(CRS.from_epsg(4979))
