"""The parts of a CRS, the part an operation changes, and the order they run in.

``geodetic_engine.geodesy._parts`` builds no transformer, so what it decides can
be held to here without one: which CRSs have a horizontal part and a height,
which datums are one datum, what a vertical operation reads and writes, and on
which side of the change of horizontal CRS each vertical operation goes. The
values a chain built from these decisions gives are held to in
``test_horizontal_and_vertical.py``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from typing import Any

import pytest
from pyproj import CRS, Transformer
from pyproj.crs import CompoundCRS, CoordinateOperation
from pyproj.crs.crs import BoundCRS

from geodetic_engine.geodesy import CoordinateReferenceSystem
from geodetic_engine.geodesy import _parts as parts
from geodetic_engine.geodesy._crs_tools import compound
from geodetic_engine.geodesy._parts import (
    AmbiguousOrder,
    Datum,
    Height,
    Parts,
    Plan,
    VerticalOperation,
    VerticalStep,
)

ED50_UTM31 = "EPSG:23031"
ETRS89 = "EPSG:4258"
ETRS89_3D = "EPSG:4937"
ETRS89_NOR = "EPSG:10875"  # A realisation of ETRS89: its datum is EUREF89.
ETRS89_GBR = "EPSG:11009"  # Another: its datum is OSNet v2009.
WGS84 = "EPSG:4326"
WGS84_3D = "EPSG:4979"
MSL_HEIGHT = "EPSG:5714"
MSL_DEPTH = "EPSG:5715"
MSL_DEPTH_FEET = "EPSG:8051"
EGM2008_HEIGHT = "EPSG:3855"
NN2000_HEIGHT = "EPSG:5941"
BALTIC_HEIGHT = "EPSG:5705"
CASPIAN_HEIGHT = "EPSG:5611"
BLACK_SEA_HEIGHT = "EPSG:5735"

INTERNATIONAL_1924 = {
    "name": "International 1924",
    "semi_major_axis": 6378388,
    "inverse_flattening": 297,
}
PARIS = {"name": "Paris", "longitude": 2.33722917}


def crs(definition: str) -> CoordinateReferenceSystem:
    return CoordinateReferenceSystem.from_user_input(definition)


def joined(horizontal: str, vertical: str) -> CoordinateReferenceSystem:
    return compound(crs(horizontal), crs(vertical))


def split(value: CoordinateReferenceSystem | str) -> Parts:
    found = parts.split(crs(value) if isinstance(value, str) else value)
    assert found is not None
    return found


def datum(definition: str) -> Datum:
    (found,) = parts.datums(CRS.from_user_input(definition))
    return found


def namesake(code: int, **stated: Any) -> CRS:
    """A registered CRS with its datum's ellipsoid or prime meridian replaced."""
    node = CRS.from_epsg(code).to_json_dict()
    node.pop("id", None)
    node["datum"].pop("id", None)
    node["datum"].update(stated)
    return CRS.from_json_dict(node)


def vertical(code: int, key: int = 0) -> VerticalOperation:
    """A registered operation read as a vertical one, as the package reads it."""
    own = Transformer.from_pipeline(
        f"urn:ogc:def:coordinateOperation:EPSG::{code}", always_xy=True
    )
    assert own.source_crs is not None and own.target_crs is not None
    definition = own.definition.split()
    steps = (
        " ".join(definition).removeprefix("proj=pipeline step ").split(" step ")
        if definition[0] == "proj=pipeline"
        else [" ".join(definition)]
    )
    found = parts.vertical_operation(
        key,
        f"EPSG:{code}",
        CRS.from_wkt(own.source_crs.to_wkt()),
        CRS.from_wkt(own.target_crs.to_wkt()),
        own.to_json_dict(),
        steps,
    )
    assert found is not None
    return found


def offset(reads: str, writes: str, key: int = 0) -> VerticalOperation:
    """An operation between two vertical CRSs that reads no position."""
    return VerticalOperation(
        key,
        f"{reads} to {writes}",
        split(joined(WGS84, reads)).height,
        split(joined(WGS84, writes)).height,
        None,
        ("proj=geogoffset dh=1",),
    )


def mirrored(plan: Plan) -> tuple[tuple[VerticalStep, ...], tuple[VerticalStep, ...]]:
    """The steps before and after the change of CRS of the same plan run backwards."""

    def turned(steps: tuple[VerticalStep, ...]) -> tuple[VerticalStep, ...]:
        return tuple(
            VerticalStep(step.operation, not step.inverse) for step in reversed(steps)
        )

    return turned(plan.after), turned(plan.before)


# --- which CRSs have a horizontal part and a height ---------------------------


def test_a_compound_crs_splits_into_its_horizontal_crs_and_its_height() -> None:
    found = split(joined(ED50_UTM31, MSL_DEPTH_FEET))

    assert found.horizontal.authority_code == ED50_UTM31
    assert found.datum.name == "European Datum 1950"
    assert found.height == Height(
        Datum("Mean Sea Level"),
        ellipsoidal=False,
        metres=0.3048,
        up=False,
        name="MSL depth (ft)",
    )
    # Where a vertical operation reads its position: ED50, in degrees, east first.
    assert found.geographic.datum.name == "European Datum 1950"
    assert [axis.abbrev for axis in found.geographic.axis_info] == ["Lon", "Lat"]


def test_a_geographic_3d_crs_splits_into_its_2d_crs_and_an_ellipsoidal_height() -> None:
    found = split(WGS84_3D)

    assert found.horizontal.authority_code == WGS84
    assert found.height.ellipsoidal
    assert found.height.datum == found.datum
    assert (found.height.metres, found.height.up) == (1.0, True)


def test_a_projected_crs_given_a_height_splits_like_a_geographic_3d_one() -> None:
    promoted = CoordinateReferenceSystem(CRS.from_epsg(25832).to_3d(), "promoted")

    found = split(promoted)

    assert found.horizontal.authority_code == "EPSG:25832"
    assert found.height.ellipsoidal
    assert found.height.datum.name.startswith("European Terrestrial Reference")


@pytest.mark.parametrize(
    "definition",
    [ETRS89, ED50_UTM31, MSL_HEIGHT, "EPSG:4978"],
    ids=["geographic 2D", "projected", "vertical", "geocentric"],
)
def test_a_crs_without_both_parts_does_not_split(definition: str) -> None:
    assert parts.split(crs(definition)) is None


def test_a_bound_crs_does_not_split_alone_or_inside_a_compound_crs() -> None:
    """A bound CRS names its own transformation, which is not this chain's to place."""
    bound = BoundCRS(
        CRS.from_epsg(23031), CRS.from_epsg(4326), CoordinateOperation.from_epsg(1133)
    )
    inside = CompoundCRS("bound + height", [bound, CRS.from_epsg(5714)])

    assert parts.split(CoordinateReferenceSystem(bound, "bound")) is None
    assert parts.split(CoordinateReferenceSystem(inside, "inside")) is None


def test_a_height_on_a_vertical_datum_ensemble_is_on_the_ensemble() -> None:
    """ETRS89 / UTM zone 32N + DVR90 height: pyproj has no datum for DVR90 height.

    The CRS is on an ensemble of four realisations of DVR90, which its own
    definition lists. Without them the CRS would have no height here, and no
    operation could be applied to it part by part.
    """
    assert CRS.from_epsg(5799).datum is None

    height = split("EPSG:7416").height

    assert height.datum.name == "Dansk Vertikal Reference 1990 ensemble"
    assert "Dansk Vertikal Reference 1990 (2023)" in height.datum.members
    assert len(height.datum.members) == 4
    assert not height.ellipsoidal and (height.metres, height.up) == (1.0, True)


def test_a_vertical_datum_ensemble_is_read_where_it_is_asked_for() -> None:
    """Not by default: the comparisons of whole CRSs were written without it."""
    alone, in_a_compound = CRS.from_epsg(5799), CRS.from_epsg(7416)

    assert parts.datums(alone) == ()
    (ensemble,) = parts.datums(alone, vertical_ensembles=True)
    assert ensemble.name == "Dansk Vertikal Reference 1990 ensemble"
    assert len(parts.datums(in_a_compound)) == 1
    assert parts.datums(in_a_compound, vertical_ensembles=True)[1] == ensemble


@pytest.mark.parametrize(
    ("definition", "datum_name", "vertical"),
    [
        (ED50_UTM31, "European Datum 1950", False),
        (WGS84_3D, "World Geodetic System 1984 ensemble", False),
        ("EPSG:7405", "Ordnance Survey of Great Britain 1936", True),
        (MSL_HEIGHT, None, True),
    ],
    ids=["projected", "geographic 3D", "compound", "vertical"],
)
def test_a_position_is_on_the_datum_of_the_horizontal_crs(
    definition: str, datum_name: str | None, vertical: bool
) -> None:
    """A vertical CRS gives no position, so none on any datum."""
    given = CRS.from_user_input(definition)

    found = parts.position_datum(given)

    assert (None if found is None else found.name) == datum_name
    assert parts.has_vertical(given) is vertical


# --- which datums are one datum -----------------------------------------------


def test_a_realisation_is_within_its_ensemble_and_not_the_reverse() -> None:
    """What is published on EUREF89 applies to a CRS on ETRS89, not the other way."""
    ensemble, realisation = datum(ETRS89), datum(ETRS89_NOR)

    assert realisation.name == "EUREF89"
    assert realisation.name in ensemble.members
    assert realisation.within(ensemble)
    assert not ensemble.within(realisation)
    assert ensemble.within(ensemble) and realisation.within(realisation)


def test_two_operations_meet_on_an_ensemble_and_its_realisation_either_way() -> None:
    """No CRS states anything between two operations, so neither end is the claim."""
    ensemble, realisation = datum(ETRS89), datum(ETRS89_NOR)

    assert ensemble.same_as(realisation)
    assert realisation.same_as(ensemble)


def test_two_realisations_of_one_ensemble_are_not_the_same_datum() -> None:
    assert not datum(ETRS89_NOR).same_as(datum(ETRS89_GBR))
    assert not datum(ETRS89_NOR).within(datum(ETRS89_GBR))


def test_datums_with_different_names_are_not_the_same() -> None:
    assert not datum(ETRS89).same_as(datum(WGS84))
    assert not datum("EPSG:4230").same_as(datum(ETRS89))


def test_a_namesake_of_a_realisation_on_another_ellipsoid_is_not_the_same() -> None:
    """Membership is by name, so the ellipsoid has to agree as well."""
    ensemble = datum(ETRS89)
    impostor = Datum("EUREF89", figure=(6378388.0, 297.0))

    assert not impostor.within(ensemble)
    assert not ensemble.same_as(impostor)


def test_a_namesake_of_a_datum_on_another_ellipsoid_is_another_datum() -> None:
    """A CRS can state a registered datum's name on an ellipsoid of its own."""
    registered = datum(ETRS89_NOR)
    (stated,) = parts.datums(namesake(10874, ellipsoid=INTERNATIONAL_1924))

    assert stated.name == registered.name == "EUREF89"
    assert not stated.equals(registered)
    assert not stated.within(registered)
    assert not registered.same_as(stated)
    assert registered.equals(registered)


def test_an_ellipsoid_as_wkt_rounds_it_is_the_same_ellipsoid() -> None:
    """ESRI states Clarke 1866 by an inverse flattening of ten digits.

    The registry states its semi-minor axis, which gives five digits more.
    GRS 1980 and WGS 84 are two ellipsoids, and differ in the ninth digit.
    """
    (rounded,) = parts.datums(
        CRS.from_wkt(
            'GEOGCS["GCS_North_American_1927",DATUM["D_North_American_1927",'
            'SPHEROID["Clarke_1866",6378206.4,294.9786982]],'
            'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]'
        )
    )
    registered = datum("EPSG:4267")

    assert rounded.figure != registered.figure
    assert rounded.equals(registered)
    on_grs80 = Datum("one name", figure=datum(ETRS89).figure)
    on_wgs84 = Datum("one name", figure=datum(WGS84).figure)
    assert not on_grs80.equals(on_wgs84)


def test_a_namesake_with_another_prime_meridian_is_another_datum() -> None:
    """Its longitudes are not those a grid of the registered datum is read at."""
    registered = datum("EPSG:7843")
    (stated,) = parts.datums(namesake(7843, prime_meridian=PARIS))

    assert stated.name == registered.name
    assert (registered.meridian, stated.meridian) == (0.0, 2.33722917)
    assert not stated.equals(registered)
    assert not stated.within(registered)
    # NTF (Paris) states the same meridian in grads.
    assert datum("EPSG:4807").meridian == pytest.approx(2.33722917, rel=0, abs=1e-12)


def test_two_crss_that_give_one_name_to_two_datums_are_told() -> None:
    registered = parts.datums(CRS.from_epsg(7843))
    from_paris = parts.datums(namesake(7843, prime_meridian=PARIS))

    assert parts.namesakes(from_paris, registered) == (
        "Geocentric Datum of Australia 2020",
    )
    assert parts.namesakes(registered, parts.datums(CRS.from_epsg(7844))) == ()
    assert (
        parts.namesakes(registered, parts.datums(CRS.from_user_input(WGS84_3D))) == ()
    )


def test_a_height_and_a_depth_of_one_datum_count_from_one_surface() -> None:
    height = split(joined(WGS84, MSL_HEIGHT)).height
    depth = split(joined(WGS84, MSL_DEPTH_FEET)).height

    assert height.same_surface(depth)
    assert not height.same_surface(split(joined(WGS84, EGM2008_HEIGHT)).height)
    assert not height.same_surface(split(WGS84_3D).height)


def test_a_height_on_a_realisation_is_within_one_on_its_ensemble() -> None:
    """DVR90(2023) height and DVR90 height, as two realisations are with ETRS89."""
    ensemble = split(joined(ETRS89, "EPSG:5799")).height
    realisation = split(joined(ETRS89, "EPSG:10485")).height
    another = split(joined(ETRS89, "EPSG:10484")).height

    assert realisation.within(ensemble)
    assert not ensemble.within(realisation)
    assert not realisation.within(another)
    assert realisation.same_surface(ensemble) and ensemble.same_surface(realisation)


def test_an_operations_crs_on_a_realisation_is_restated_on_the_ensemble() -> None:
    """Same coordinates, the caller's datum: what a conversion can then be built on."""
    restated = parts.on_datum_of(CRS.from_user_input(ETRS89_NOR), CRS.from_epsg(25832))

    assert restated is not None
    assert parts.datums(restated) == parts.datums(CRS.from_user_input(ETRS89))
    assert [axis.abbrev for axis in restated.axis_info] == ["Lat", "Lon"]


def test_an_operations_crs_on_the_ensemble_is_not_restated_on_a_realisation() -> None:
    """The caller's CRS says which realisation; the operation's says only ETRS89."""
    assert (
        parts.on_datum_of(CRS.from_user_input(ETRS89), CRS.from_user_input(ETRS89_NOR))
        is None
    )


def test_a_crs_is_not_restated_on_a_datum_that_is_not_its_own() -> None:
    assert (
        parts.on_datum_of(CRS.from_user_input(ETRS89_NOR), CRS.from_epsg(4326)) is None
    )
    assert (
        parts.on_datum_of(CRS.from_user_input(ETRS89_NOR), CRS.from_epsg(11009)) is None
    )
    # Only a geodetic CRS is restated: its datum is the whole of its definition.
    assert (
        parts.on_datum_of(CRS.from_epsg(25832), CRS.from_user_input(ETRS89_NOR)) is None
    )
    # And one already on the caller's datum needs no restating.
    assert parts.on_datum_of(CRS.from_user_input(ETRS89), CRS.from_epsg(25832)) is None


def test_an_operations_vertical_crs_is_restated_on_a_vertical_ensemble() -> None:
    """DVR90(2023) height, for a caller on DVR90 height, and not the reverse."""
    realisation, ensemble = CRS.from_epsg(10485), CRS.from_epsg(5799)

    restated = parts.on_datum_of(realisation, ensemble)

    assert restated is not None
    assert restated.name == "DVR90(2023) height"
    assert restated.to_json_dict()["datum_ensemble"]["name"] == (
        "Dansk Vertikal Reference 1990 ensemble"
    )
    assert parts.on_datum_of(ensemble, realisation) is None
    assert parts.on_datum_of(realisation, CRS.from_epsg(10484)) is None
    # A vertical CRS is restated for a vertical one, not for a part of another.
    assert parts.on_datum_of(realisation, CRS.from_epsg(7416)) is None


# --- a datum PROJ has built in an ensemble's place ----------------------------

# ETRS89 as a client states it in PROJJSON. PROJ reads the ensemble out of the
# text, without building EPSG:6258 from the registry.
ETRS89_STATED = {
    "type": "GeographicCRS",
    "name": "ETRS89",
    "datum_ensemble": {
        "name": "European Terrestrial Reference System 1989 ensemble",
        "members": [
            {"name": "European Terrestrial Reference Frame 1989"},
            {"name": "European Terrestrial Reference Frame 1990"},
        ],
        "ellipsoid": {
            "name": "GRS 1980",
            "semi_major_axis": 6378137,
            "inverse_flattening": 298.257222101,
        },
        "accuracy": "0.1",
        "id": {"authority": "EPSG", "code": 6258},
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
                "direction": "east",
                "unit": "degree",
            },
        ],
    },
    "id": {"authority": "EPSG", "code": 4258},
}

# What an interpreter of its own finds once PROJ has identified that CRS. This
# package re-points PROJ on a thread's first call, which empties what PROJ
# holds, so that call comes first. The end of the stated operation has been
# through WKT, as every operation's ends have when they are read.
ONCE_PROJ_HAS_IDENTIFIED_IT = """
import json, sys, warnings
warnings.simplefilter("ignore")
from pyproj import CRS, Transformer
from pyproj.crs import CoordinateOperation
from geodetic_engine._referencing.database import database_identity
from geodetic_engine.geodesy import Transformation
from geodetic_engine.geodesy import _parts as parts
from geodetic_engine.geodesy.errors import OperationNotAvailableError

database_identity()
CRS.from_json_dict(json.loads(sys.argv[1])).to_authority(min_confidence=100)
built = CRS.from_epsg(4937)
stated = Transformer.from_pipeline(
    CoordinateOperation.from_epsg(1149).to_json(), always_xy=True
)
end = CRS.from_wkt(stated.source_crs.to_wkt())
(read,) = parts.datums(built)
(of_end,) = parts.datums(end)
chain = Transformation(
    "EPSG:7405", "EPSG:4937", operation=["EPSG:11509", "EPSG:11879"]
)
try:
    Transformation("EPSG:4273", "EPSG:10875", operation="EPSG:1653")
    refused = None
except OperationNotAvailableError as error:
    refused = str(error)
print(json.dumps({
    "built": [built.datum.type_name, built.datum.name],
    "read": [read.name, len(read.members)],
    "end": [end.datum.type_name, end.datum.to_json_dict().get("id")],
    "of_end": [of_end.name, len(of_end.members)],
    "point": chain.transform([(530000.0, 180000.0, 20.0)]).coordinates[0],
    "refused": refused,
}))
"""


@pytest.fixture(scope="module")
def once_identified() -> dict[str, Any]:
    result = subprocess.run(
        [sys.executable, "-c", ONCE_PROJ_HAS_IDENTIFIED_IT, json.dumps(ETRS89_STATED)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    found: dict[str, Any] = json.loads(result.stdout)
    return found


def test_proj_still_turns_a_datum_ensemble_into_a_datum(
    once_identified: dict[str, Any],
) -> None:
    """EPSG:4937, built after PROJ identified ETRS89 from PROJJSON, has no ensemble.

    The day PROJ builds it on the ensemble whatever it identified before, this
    fails, and reading a datum by its identifier can go. See "PROJ turns a
    datum ensemble into a datum" in ``docs/workarounds.md``.
    """
    assert once_identified["built"] == [
        "Geodetic Reference Frame",
        "European Terrestrial Reference System 1989",
    ]


def test_a_crs_proj_built_without_its_ensemble_is_read_as_on_it(
    once_identified: dict[str, Any],
) -> None:
    """By the identifier its datum states, and without one by an equivalent CRS."""
    ensemble = datum(ETRS89)

    assert once_identified["read"] == [ensemble.name, len(ensemble.members)]
    assert once_identified["end"] == ["Geodetic Reference Frame", None]
    assert once_identified["of_end"] == [ensemble.name, len(ensemble.members)]


def test_what_proj_was_asked_before_does_not_decide_what_an_operation_applies_to(
    once_identified: dict[str, Any],
) -> None:
    """OSTN15 and OSGM15, on a realisation of ETRS89, into EPSG:4937 all the same.

    And an operation that ends on the ensemble is no more applied to a CRS on
    a realisation in that state than in any other.
    """
    assert once_identified["point"] == pytest.approx(
        (-0.12832889, 51.50399216, 65.5444), rel=0, abs=5e-5
    )
    assert "additional, unrequested datum change" in once_identified["refused"]


def on_a_plain_datum(
    semi_major: float, *, identified: bool, east_first: bool = False
) -> CRS:
    """A geographic CRS on "World Geodetic System 1984" stated as a datum."""
    latitude = {
        "name": "Geodetic latitude",
        "abbreviation": "Lat",
        "direction": "north",
        "unit": "degree",
    }
    longitude = {
        "name": "Geodetic longitude",
        "abbreviation": "Lon",
        "direction": "east",
        "unit": "degree",
    }
    stated: dict[str, Any] = {
        "type": "GeodeticReferenceFrame",
        "name": "World Geodetic System 1984",
        "ellipsoid": {
            "name": "WGS 84",
            "semi_major_axis": semi_major,
            "inverse_flattening": 298.257223563,
        },
    }
    if identified:
        stated["id"] = {"authority": "EPSG", "code": 6326}
    return CRS.from_json_dict(
        {
            "type": "GeographicCRS",
            "name": "WGS 84 as stated",
            "datum": stated,
            "coordinate_system": {
                "subtype": "ellipsoidal",
                "axis": [longitude, latitude] if east_first else [latitude, longitude],
            },
        }
    )


@pytest.mark.parametrize(
    ("identified", "east_first"),
    [(True, False), (False, False), (False, True)],
    ids=["its identifier", "its name", "its name, the axes as an operation's"],
)
def test_a_plain_datum_the_registry_defines_as_an_ensemble_is_read_as_it(
    identified: bool, east_first: bool
) -> None:
    """As PROJ writes WGS 84 in that state, and as software older than ensembles did."""
    stated = on_a_plain_datum(6378137, identified=identified, east_first=east_first)

    assert stated.datum.type_name == "Geodetic Reference Frame"
    assert parts.datums(stated) == (datum(WGS84),)


@pytest.mark.parametrize("identified", [True, False], ids=["identifier", "name"])
def test_an_identifier_or_a_name_does_not_make_another_ellipsoid_the_ensemble(
    identified: bool,
) -> None:
    """The registry's word is taken for the datum it defines, not for this one."""
    (found,) = parts.datums(on_a_plain_datum(6378000, identified=identified))

    assert found.name == "World Geodetic System 1984"
    assert not found.members


# --- what an operation changes ------------------------------------------------


def test_a_geoid_model_reads_an_ellipsoidal_height_at_a_position_on_its_datum() -> None:
    geoid = vertical(3858)

    assert geoid.reads.ellipsoidal and not geoid.writes.ellipsoidal
    assert geoid.reads.name == "WGS 84"
    assert geoid.writes.name == "EGM2008 height"
    assert geoid.position == datum(WGS84)
    # The grid step alone: the axis order and degrees of EPSG:4979 are gone.
    assert geoid.steps == (
        "inv proj=vgridshift grids=us_nga_egm08_25.tif multiplier=1",
    )


def test_an_operation_between_vertical_crss_reads_its_interpolation_crs() -> None:
    """EPSG:5429 is an offset and a slope, in latitude and longitude of ETRS89."""
    slope = vertical(5429)

    assert (slope.reads.name, slope.writes.name) == (
        "Alicante height",
        "EVRF2000 height",
    )
    assert slope.position == datum(ETRS89)
    assert len(slope.steps) == 1 and slope.steps[0].startswith("proj=vertoffset ")


def test_a_vertical_offset_reads_no_position() -> None:
    """EPSG:5438, Baltic 1977 height to Caspian height (1), is 28 m everywhere."""
    assert vertical(5438).position is None


def test_an_operation_that_interpolates_in_a_projected_crs_reads_it_there() -> None:
    """EPSG:10705, N60 height to N2000 height (1), is a triangulation in a grid CRS.

    Its step reads easting and northing of KKJ / Finland Uniform Coordinate
    System, in metres, where every other operation reads radians.
    """
    model = vertical(10705)

    assert model.projected is not None
    assert model.projected.to_epsg() == 2393
    assert model.position == datum("EPSG:2393")
    assert model.steps == ("proj=tinshift file=fi_nls_n60_n2000.json ellps=GRS80",)
    assert vertical(5429).projected is None


def test_a_projection_is_restated_on_the_datum_a_position_is_on() -> None:
    """ETRS89-NOR [EUREF89] / UTM zone 32N, for a position on ETRS89."""
    published = CRS.from_epsg(11022)

    restated = parts.projected_on(published, split(ETRS89_3D).geographic)

    assert parts.datums(restated) == parts.datums(CRS.from_user_input(ETRS89))
    assert (
        restated.to_json_dict()["conversion"] == published.to_json_dict()["conversion"]
    )


def test_a_geoid_model_published_into_a_compound_crs_is_a_vertical_operation() -> None:
    """EPSG:9704 runs from WGS 84 to WGS 84 + EGM2008 height: the height's alone."""
    geoid = vertical(9704)

    assert geoid.reads.ellipsoidal
    assert geoid.writes.name == "EGM2008 height"
    assert geoid.position == datum(WGS84)


def test_a_horizontal_operation_is_not_a_vertical_one() -> None:
    ed50, wgs84 = CRS.from_epsg(4230), CRS.from_epsg(4326)

    assert parts.is_horizontal(ed50, wgs84)
    assert parts.vertical_operation(0, "EPSG:1133", ed50, wgs84, {}, []) is None
    assert not parts.is_horizontal(CRS.from_epsg(4979), CRS.from_epsg(3855))


@pytest.mark.parametrize(
    ("steps", "core"),
    [
        (
            [
                "proj=axisswap order=2,1",
                "proj=unitconvert xy_in=deg xy_out=rad",
                "inv proj=vgridshift grids=g.tif multiplier=1",
                "proj=unitconvert xy_in=rad xy_out=deg",
                "proj=axisswap order=2,1",
            ],
            ("inv proj=vgridshift grids=g.tif multiplier=1",),
        ),
        (
            [
                "proj=unitconvert xy_in=deg z_in=us-ft xy_out=rad z_out=m",
                "inv proj=vgridshift grids=g.tif multiplier=1",
                "proj=unitconvert xy_in=rad z_in=m xy_out=deg z_out=us-ft",
            ],
            (
                "proj=unitconvert z_in=us-ft z_out=m",
                "inv proj=vgridshift grids=g.tif multiplier=1",
                "proj=unitconvert z_in=m z_out=us-ft",
            ),
        ),
        (["proj=geogoffset dh=28 ellps=GRS80"], ("proj=geogoffset dh=28 ellps=GRS80",)),
        (["proj=noop ellps=GRS80"], ()),
        (["proj=axisswap order=1,2,-3"], ("proj=axisswap order=1,2,-3",)),
    ],
    ids=["geographic ends", "a height in feet", "no ends", "nothing", "a depth"],
)
def test_the_steps_for_the_horizontal_axes_are_stripped_from_both_ends(
    steps: list[str], core: tuple[str, ...]
) -> None:
    """What is left reads longitude and latitude in radians and keeps its own units."""
    found = parts.vertical_operation(
        0, "stated", CRS.from_epsg(4979), CRS.from_epsg(3855), {}, steps
    )

    assert found is not None
    assert found.steps == core


def test_a_step_for_the_horizontal_axes_between_others_is_not_recognised() -> None:
    """Stripping the ends would leave it reading something other than radians."""
    steps = [
        "inv proj=vgridshift grids=a.tif multiplier=1",
        "proj=unitconvert xy_in=rad xy_out=deg",
        "proj=axisswap order=2,1",
        "proj=vgridshift grids=b.tif multiplier=1",
    ]

    found = parts.vertical_operation(
        0, "stated", CRS.from_epsg(4979), CRS.from_epsg(3855), {}, steps
    )

    assert found is None


@pytest.mark.parametrize(
    ("step", "height_alone"),
    [
        ("proj=geogoffset dlat=3.6 dlon=7.2 dh=30", False),
        ("proj=geogoffset dlat=0 dlon=0 dh=30", True),
        ("proj=geogoffset dh=30", True),
        ("inv proj=vgridshift grids=g.tif multiplier=1", True),
        ("proj=helmert x=1 y=2 z=3", False),
    ],
    ids=["offsets of all three", "of zero", "of the height", "a grid", "a Helmert"],
)
def test_an_operation_into_a_compound_crs_is_vertical_if_it_keeps_the_position(
    step: str, height_alone: bool
) -> None:
    """WGS 84 to WGS 84 + EGM2008 height, by a step that may move the position.

    "Geographic2D with Height Offsets" offsets the latitude and the longitude
    with the height. The position it gives is the compound CRS's, so the
    operation is no vertical one: applied as one, the position would be put
    back as it was, and the offsets requested with it dropped.
    """
    steps = [
        "proj=unitconvert xy_in=deg z_in=m xy_out=rad z_out=m",
        step,
        "proj=unitconvert xy_in=rad xy_out=deg",
    ]

    found = parts.vertical_operation(
        0, "stated", CRS.from_epsg(4979), CRS.from_epsg(9518), {}, steps
    )

    assert (found is not None) is height_alone


def test_an_operation_to_a_vertical_crs_is_vertical_whatever_its_steps_do() -> None:
    """BES2020 Saba to Saba height (1), EPSG:10675, is a Helmert transformation.

    The height it leaves above the local ellipsoid is the Saba height. A
    vertical CRS has no position, so none is part of what the operation
    gives, and the one its steps leave behind is not kept.
    """
    model = vertical(10675)

    assert model.reads.ellipsoidal and model.writes.name == "Saba height"
    assert any("proj=helmert" in step.split() for step in model.steps)


def test_an_operation_says_whether_its_steps_keep_the_position() -> None:
    """A grid and an offset read it and leave it; a Helmert transformation moves it."""
    assert vertical(3858).keeps_position
    assert vertical(5438).keeps_position
    assert not vertical(10675).keeps_position


def test_an_operation_between_two_vertical_crss_reads_longitude_from_greenwich() -> (
    None
):
    """VERTCON has no geographic CRS of its own; a geoid model has.

    The step that counts a longitude from Greenwich adds the prime meridian
    the longitude was counted from.
    """
    assert vertical(7970).between_heights
    assert not vertical(3858).between_heights

    counted = Transformer.from_pipeline(
        "proj=pipeline step proj=unitconvert xy_in=deg xy_out=rad "
        f"step {parts.from_greenwich(PARIS['longitude'])} "
        "step proj=unitconvert xy_in=rad xy_out=deg"
    )

    assert counted.transform(0.0, 48.85) == pytest.approx(
        (PARIS["longitude"], 48.85), rel=0, abs=1e-12
    )


# --- the order the operations run in ------------------------------------------


def test_a_geoid_model_on_the_sources_datum_runs_before_the_position_changes() -> None:
    """WGS 84 3D to ED50 / UTM + EGM2008 height: the grid is read in WGS 84."""
    geoid = vertical(3858)

    plan = parts.plan(
        split(WGS84_3D), split(joined(ED50_UTM31, EGM2008_HEIGHT)), [geoid]
    )

    assert plan is not None
    assert plan.before == (VerticalStep(geoid, inverse=False),)
    assert plan.after == ()
    # The height is gravity-related by then, and carried in two dimensions.
    assert not plan.three_dimensional
    assert plan.crossing.name == "EGM2008 height"


def test_reversing_the_crss_reverses_the_order() -> None:
    geoid = vertical(3858)

    plan = parts.plan(
        split(joined(ED50_UTM31, EGM2008_HEIGHT)), split(WGS84_3D), [geoid]
    )

    assert plan is not None
    assert plan.before == ()
    assert plan.after == (VerticalStep(geoid, inverse=True),)
    assert not plan.three_dimensional


def test_an_ellipsoidal_height_changes_datum_with_the_position() -> None:
    """WGS 84 3D to ETRS89 / UTM + NN2000: the geoid model is on the target's datum.

    The height above the WGS 84 ellipsoid has to become one above the ETRS89
    ellipsoid before the model reads it, which only the horizontal operation
    can do, in three dimensions.
    """
    geoid = vertical(11556)
    target = split(joined("EPSG:25832", NN2000_HEIGHT))

    plan = parts.plan(split(WGS84_3D), target, [geoid])

    assert plan is not None
    assert plan.three_dimensional
    assert plan.before == ()
    assert plan.after == (VerticalStep(geoid, inverse=False),)
    assert plan.arrives.ellipsoidal and plan.arrives.datum == target.datum
    assert (plan.arrives.metres, plan.arrives.up) == (1.0, True)


def test_on_one_horizontal_datum_the_vertical_operations_run_first() -> None:
    """Either side would do, so the choice is made once: before."""
    geoid = vertical(11556)

    to_compound = parts.plan(
        split(ETRS89_3D), split(joined("EPSG:25832", NN2000_HEIGHT)), [geoid]
    )
    to_geographic = parts.plan(
        split(joined("EPSG:25832", NN2000_HEIGHT)), split(ETRS89_3D), [geoid]
    )

    assert to_compound is not None and to_geographic is not None
    assert (len(to_compound.before), len(to_compound.after)) == (1, 0)
    assert (len(to_geographic.before), len(to_geographic.after)) == (1, 0)
    assert not to_compound.three_dimensional and not to_geographic.three_dimensional


def test_an_operation_that_reads_no_position_keeps_its_side_when_reversed() -> None:
    """Forwards it runs before the position changes datum, in reverse after.

    The horizontal operation is then given the same height both ways, the one
    the offset writes as registered, and the two transformations undo each
    other.
    """
    shift = offset(MSL_HEIGHT, EGM2008_HEIGHT)
    there = parts.plan(
        split(joined("EPSG:4230", MSL_HEIGHT)),
        split(joined(WGS84, EGM2008_HEIGHT)),
        [shift],
    )
    back = parts.plan(
        split(joined(WGS84, EGM2008_HEIGHT)),
        split(joined("EPSG:4230", MSL_HEIGHT)),
        [shift],
    )

    assert there is not None and back is not None
    assert there.before == (VerticalStep(shift, inverse=False),) and not there.after
    assert back.after == (VerticalStep(shift, inverse=True),) and not back.before
    assert there.crossing == back.crossing == shift.writes


# Requests across a change of horizontal datum: a source, a target and the
# vertical operations named, by code, or as an offset between two heights.
ACROSS_A_DATUM_CHANGE: dict[str, tuple[Any, Any, list[Any]]] = {
    "a geoid model on the source's datum": (
        WGS84_3D,
        (ED50_UTM31, EGM2008_HEIGHT),
        [3858],
    ),
    "a height that changes datum with the position": (
        "EPSG:4939",
        ("EPSG:7855", "EPSG:5711"),
        [8451],
    ),
    "a geoid model of an ensemble, to a realisation": (
        (ETRS89, NN2000_HEIGHT),
        "EPSG:10874",
        [9485],
    ),
    "an offset": (
        ("EPSG:4230", MSL_HEIGHT),
        (WGS84, EGM2008_HEIGHT),
        [(MSL_HEIGHT, EGM2008_HEIGHT)],
    ),
    "a geoid model and a transformation from an ensemble": (
        ("EPSG:23032", "EPSG:5799"),
        ETRS89_3D,
        [10493, ("EPSG:5799", "EPSG:10485")],
    ),
    "two models on the target's datum": (
        ("EPSG:27200", "EPSG:5759"),
        "EPSG:4959",
        [9312, 7840],
    ),
}


@pytest.mark.parametrize(
    ("source", "target", "named"),
    ACROSS_A_DATUM_CHANGE.values(),
    ids=ACROSS_A_DATUM_CHANGE.keys(),
)
def test_reversing_the_crss_gives_the_same_plan_run_backwards(
    source: str | tuple[str, str], target: str | tuple[str, str], named: list[Any]
) -> None:
    """Every step the other way, the last first, on the other side."""
    operations = [
        vertical(one, key) if isinstance(one, int) else offset(*one, key=key)
        for key, one in enumerate(named)
    ]
    start = split(source if isinstance(source, str) else joined(*source))
    end = split(target if isinstance(target, str) else joined(*target))

    there = parts.plan(start, end, operations)
    back = parts.plan(end, start, operations)

    assert there is not None and back is not None
    assert (back.before, back.after) == mirrored(there)
    assert back.three_dimensional == there.three_dimensional


def test_two_offsets_from_a_height_between_them_have_no_side_to_run_on() -> None:
    """Caspian height to Black Sea height, by two offsets from Baltic 1977 height.

    Each belongs on the side of the Baltic height, which neither CRS states,
    so both before a change of horizontal datum is as good as both after it.
    The horizontal operation is given another height by each, and reversing
    the CRSs would pick the side that is not the reverse. Neither is planned.
    Between CRSs on one horizontal datum the side changes nothing.
    """
    to_caspian = offset(BALTIC_HEIGHT, CASPIAN_HEIGHT, key=0)
    to_black_sea = offset(BALTIC_HEIGHT, BLACK_SEA_HEIGHT, key=1)
    operations = [to_caspian, to_black_sea]
    caspian = split(joined("EPSG:4230", CASPIAN_HEIGHT))
    black_sea = split(joined(WGS84, BLACK_SEA_HEIGHT))

    for source, target in ((caspian, black_sea), (black_sea, caspian)):
        with pytest.raises(AmbiguousOrder, match="state no datum for their positions"):
            parts.plan(source, target, operations)

    on_one_datum = parts.plan(
        split(joined(WGS84, CASPIAN_HEIGHT)), black_sea, operations
    )
    assert on_one_datum is not None
    assert on_one_datum.before == (
        VerticalStep(to_caspian, inverse=True),
        VerticalStep(to_black_sea, inverse=False),
    )


def test_operations_between_the_same_two_heights_have_no_one_order() -> None:
    """Two offsets from Caspian height to Baltic 1977 height, between Caspian heights.

    There by one and back by the other, or the other way about: each uses
    both, and they give different heights. Which was given first decides
    nothing, since the operations named are a set.
    """
    first = replace(offset(CASPIAN_HEIGHT, BALTIC_HEIGHT, key=0), label="first")
    second = replace(offset(CASPIAN_HEIGHT, BALTIC_HEIGHT, key=1), label="second")
    caspian = split(joined(WGS84, CASPIAN_HEIGHT))

    with pytest.raises(AmbiguousOrder, match="in more than one way") as refused:
        parts.plan(caspian, caspian, [first, second])
    with pytest.raises(AmbiguousOrder, match="in more than one way"):
        parts.plan(caspian, caspian, [second, first])

    reason = str(refused.value)
    assert "first, then second in reverse" in reason
    assert "second, then first in reverse" in reason


def test_a_search_for_orders_is_given_up_before_it_takes_long() -> None:
    """Twelve offsets between the same two heights have 12! orders, and more."""
    offsets = [
        replace(offset(CASPIAN_HEIGHT, BALTIC_HEIGHT, key), label=f"offset {key}")
        for key in range(12)
    ]
    caspian = split(joined(WGS84, CASPIAN_HEIGHT))

    with pytest.raises(AmbiguousOrder, match="more orders than are tried"):
        parts.plan(caspian, caspian, offsets)


def test_a_height_on_an_ensemble_goes_to_a_realisation_with_the_position() -> None:
    """EPSG:9485, a geoid model of ETRS89, to and from ETRS89-NOR [EUREF89].

    In reverse the model writes a height above the ellipsoid of the ensemble,
    at a position on it. Going to the realisation is an operation, and the
    height goes through it with the position, in three dimensions: carried,
    it would arrive as a height on the ensemble, which a CRS on the
    realisation does not state. The other way it comes from the realisation
    the same way, and the model reads it on the ensemble.
    """
    geoid = vertical(9485)
    on_the_ensemble = split(joined(ETRS89, NN2000_HEIGHT))
    on_the_realisation = split("EPSG:10874")

    up = parts.plan(on_the_ensemble, on_the_realisation, [geoid])
    down = parts.plan(on_the_realisation, on_the_ensemble, [geoid])

    assert up is not None and down is not None
    assert up.before == (VerticalStep(geoid, inverse=True),) and not up.after
    assert up.three_dimensional and up.arrives.datum == on_the_realisation.datum
    assert down.after == (VerticalStep(geoid, inverse=False),) and not down.before
    assert down.three_dimensional and down.arrives.datum == on_the_ensemble.datum


def test_an_operation_does_not_apply_to_a_namesake_of_its_datum() -> None:
    """EPSG:11556 reads positions on EUREF89, the name a CRS here gives another datum.

    On International 1924, where EUREF89 is on GRS 1980. Neither CRS is then
    on the model's datum, and the reason says what the names do not.
    """
    geoid = vertical(11556)
    stated = namesake(10874, ellipsoid=INTERNATIONAL_1924)
    source = split(CoordinateReferenceSystem(stated, "stated"))
    target = split(
        compound(
            CoordinateReferenceSystem(stated.to_2d(), "stated 2D"), crs(NN2000_HEIGHT)
        )
    )

    assert parts.plan(source, target, [geoid]) is None
    assert "A CRS here states 'EUREF89' on another ellipsoid" in parts.gap(
        source, target, [geoid]
    )
    registered = split("EPSG:10874"), split(joined(ETRS89_NOR, NN2000_HEIGHT))
    assert parts.plan(*registered, [geoid]) is not None


def test_two_geoid_models_chain_through_the_ellipsoid() -> None:
    """NN54 height to NN2000 height: up to the ellipsoid by one model, down by the other."""
    nn54, nn2000 = vertical(11559, key=0), vertical(11556, key=1)
    source, target = split("EPSG:6172"), split("EPSG:5972")

    plan = parts.plan(source, target, [nn2000, nn54])

    assert plan is not None
    assert plan.before == (
        VerticalStep(nn54, inverse=True),
        VerticalStep(nn2000, inverse=False),
    )


def test_an_operation_on_the_ensemble_has_no_plan_between_crss_on_a_realisation() -> (
    None
):
    """EPSG:9485 is a geoid model of ETRS89; ETRS89-NOR [EUREF89] is one realisation.

    A CRS on the realisation says which one, and the model is not published
    on it. Between CRSs on the ensemble itself the model has its plan.
    """
    geoid = vertical(9485)
    on_the_realisation = (
        split("EPSG:10874"),
        split(joined(ETRS89_NOR, NN2000_HEIGHT)),
    )
    on_the_ensemble = split(ETRS89_3D), split(joined(ETRS89, NN2000_HEIGHT))

    assert parts.plan(*on_the_realisation, [geoid]) is None
    assert parts.plan(*on_the_ensemble, [geoid]) is not None


def test_a_geoid_model_is_planned_by_the_ensemble_its_vertical_crs_is_on() -> None:
    """A model to a realisation reaches a height on the ensemble, and not the reverse.

    EPSG:10493 is published to DVR90(2023) height, one realisation of what
    DVR90 height is on. EPSG:9914 is published to BI height, an ensemble that
    ODN height is one realisation of.
    """
    to_realisation, to_ensemble = vertical(10493), vertical(9914)
    source = split(ETRS89_3D)

    assert to_realisation.writes.name == "DVR90(2023) height"
    assert parts.plan(source, split("EPSG:7416"), [to_realisation]) is not None
    assert to_ensemble.writes.datum.name == "British Isles height ensemble"
    assert parts.plan(source, split("EPSG:9452"), [to_ensemble]) is not None
    assert parts.plan(source, split(joined(ETRS89, "EPSG:5701")), [to_ensemble]) is None


def test_a_transformation_from_an_ensemble_runs_from_the_end_the_height_is_on() -> None:
    """DVR90 height to DVR90(2023) height, beside the geoid model to the latter.

    A height at either of its ends is one at the other, so wherever it goes it
    could run either way. It runs from the end the height is on: in reverse
    once the model has written DVR90(2023) height, forwards from a CRS on
    DVR90 height.
    """
    model, between = vertical(10493, key=0), offset("EPSG:5799", "EPSG:10485", key=1)
    geographic, on_the_ensemble = split(ETRS89_3D), split("EPSG:7416")

    down = parts.plan(geographic, on_the_ensemble, [between, model])
    up = parts.plan(on_the_ensemble, geographic, [between, model])

    assert down is not None and up is not None
    assert down.before == (
        VerticalStep(model, inverse=False),
        VerticalStep(between, inverse=True),
    )
    assert up.before == (
        VerticalStep(between, inverse=False),
        VerticalStep(model, inverse=True),
    )


def test_it_does_so_across_a_change_of_horizontal_datum_and_back() -> None:
    """Where running it forwards ahead of the position would otherwise be preferred."""
    model, between = vertical(10493, key=0), offset("EPSG:5799", "EPSG:10485", key=1)
    ed50, etrs89 = split(joined("EPSG:23032", "EPSG:5799")), split(ETRS89_3D)

    there = parts.plan(ed50, etrs89, [model, between])
    back = parts.plan(etrs89, ed50, [model, between])

    assert there is not None and back is not None
    assert there.before == (VerticalStep(between, inverse=False),)
    assert there.after == (VerticalStep(model, inverse=True),)
    assert back.before == (VerticalStep(model, inverse=False),)
    assert back.after == (VerticalStep(between, inverse=True),)


def test_two_operations_hand_a_height_over_whichever_of_the_two_they_are_on() -> None:
    """Up by a model on the realisation, down by one on the ensemble.

    The height between them is above one ellipsoid, and no CRS states it, so
    there is nothing for either operation to overstate.
    """
    nn54, nn2000 = vertical(11559, key=0), vertical(9485, key=1)
    source, target = (
        split(joined(ETRS89, "EPSG:5776")),
        split(joined(ETRS89, NN2000_HEIGHT)),
    )

    plan = parts.plan(source, target, [nn54, nn2000])

    assert plan is not None
    assert plan.before == (
        VerticalStep(nn54, inverse=True),
        VerticalStep(nn2000, inverse=False),
    )


def test_without_an_operation_a_height_only_changes_unit_and_direction() -> None:
    plan = parts.plan(
        split(joined(ED50_UTM31, MSL_HEIGHT)), split(joined(WGS84, MSL_DEPTH_FEET)), []
    )

    assert plan is not None
    assert not plan.before and not plan.after and not plan.three_dimensional


@pytest.mark.parametrize(
    ("source", "target", "codes", "reason"),
    [
        (
            WGS84_3D,
            (ED50_UTM31, EGM2008_HEIGHT),
            [],
            "which takes a geoid model that was not named",
        ),
        (
            (ETRS89, "EPSG:5782"),
            (ETRS89, "EPSG:5730"),
            [],
            "a change of vertical datum that no operation named makes",
        ),
        (
            WGS84_3D,
            (ED50_UTM31, EGM2008_HEIGHT),
            [11556],
            "EPSG:11556 runs between the height above the ellipsoid of "
            "'ETRS89-NOR [EUREF89]' and 'NN2000:2018 height', at a position on "
            "'EUREF89'",
        ),
        (
            (ETRS89, "EPSG:5782"),
            (ETRS89, "EPSG:5730"),
            [5429, 5438],
            "no order of the vertical operations named takes the height from "
            "'Alicante height'",
        ),
    ],
    ids=["no geoid model", "no vertical operation", "another datum's", "one too many"],
)
def test_operations_that_do_not_take_the_height_across_have_no_plan(
    source: str | tuple[str, str],
    target: str | tuple[str, str],
    codes: list[int],
    reason: str,
) -> None:
    start = split(source if isinstance(source, str) else joined(*source))
    end = split(target if isinstance(target, str) else joined(*target))
    operations = [vertical(code, key) for key, code in enumerate(codes)]

    assert parts.plan(start, end, operations) is None
    assert reason in parts.gap(start, end, operations)


def test_an_operation_at_a_position_on_a_third_datum_is_said_to_be_so() -> None:
    """WGS 84 to KKJ + N60 height, with the geoid model of ETRS89-FIN [EUREF-FIN].

    The model reads its position on a datum the horizontal operations pass
    through. No vertical operation is applied there, and the reason says what
    to do instead. One that is on the source's datum or the target's, and
    reads the wrong height, is given no such advice.
    """
    model = vertical(10693)
    source, target = split(WGS84_3D), split("EPSG:3901")

    assert parts.plan(source, target, [model]) is None
    reason = parts.gap(source, target, [model])
    assert "Neither CRS is on the datum EPSG:10693 reads its position on" in reason
    assert reason.endswith(
        "transform to a CRS on that datum first, and on from it in a second "
        "transformation"
    )
    misfit = parts.gap(
        split(WGS84_3D), split(joined(WGS84, NN2000_HEIGHT)), [vertical(3858)]
    )
    assert "Neither CRS" not in misfit


# --- the steps written around an operation ------------------------------------


def test_a_height_is_restated_by_its_unit_and_then_its_direction() -> None:
    depth_feet = split(joined(WGS84, MSL_DEPTH_FEET)).height
    height = split(joined(WGS84, MSL_HEIGHT)).height

    assert parts.height_steps(depth_feet, height) == (
        "proj=unitconvert z_in=0.3048 z_out=1.0",
        "proj=axisswap order=1,2,-3",
    )
    assert parts.height_steps(height, parts.metres_up(height)) == ()
    assert parts.metres_up(depth_feet) == Height(
        depth_feet.datum, ellipsoidal=False, metres=1.0, up=True, name="MSL depth (ft)"
    )


@pytest.mark.parametrize(
    ("steps", "radians"),
    [
        (
            [
                "inv proj=utm zone=31 ellps=intl",
                "proj=unitconvert xy_in=rad xy_out=deg",
            ],
            ("inv proj=utm zone=31 ellps=intl",),
        ),
        (["proj=noop ellps=GRS80"], ("proj=unitconvert xy_in=deg xy_out=rad",)),
        (
            ["proj=unitconvert xy_in=grad xy_out=deg ellps=GRS80"],
            (
                "proj=unitconvert xy_in=grad xy_out=deg ellps=GRS80",
                "proj=unitconvert xy_in=deg xy_out=rad",
            ),
        ),
    ],
    ids=["projected", "degrees already", "grads"],
)
def test_a_conversion_to_degrees_is_ended_in_radians(
    steps: list[str], radians: tuple[str, ...]
) -> None:
    assert parts.to_radians(steps) == radians
