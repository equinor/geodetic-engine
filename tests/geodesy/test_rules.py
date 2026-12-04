"""The non-negotiable rules are enforced, not merely documented.

The published dataset cannot cover these: it contains no ballpark records and
no missing grids, because it only holds transformations that produce a
trustworthy answer. These are the cases where the right outcome is a refusal,
so they are constructed deliberately.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import warnings
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pyproj
import pytest
from pyproj import CRS, Transformer
from pyproj.crs import CompoundCRS, CoordinateOperation
from pyproj.crs.crs import BoundCRS
from pyproj.enums import TransformDirection
from pyproj.transformer import TransformerGroup

from geodetic_engine.geodesy import (
    AmbiguousOperationError,
    BallparkTransformationError,
    CoordinateOutOfRangeError,
    CoordinateReferenceSystem,
    GridUsage,
    MissingCoordinateEpochError,
    MissingGridError,
    OperationNotAvailableError,
    OperationRoute,
    Transformation,
    TransformationFailedError,
    UnresolvableCRSError,
    available_operations,
    transformation,
)
from geodetic_engine.geodesy.operation import is_ballpark
from geodetic_engine.geodesy.transformation import (
    _datum_names,
    _files_read,
    _grids_read,
    _Pipeline,
    _require_in_range,
)
from tests.support import installed_proj_db

_PAYLOADS = Path(__file__).parents[1] / "persistablereference" / "payloads.jsonl"

# How pyproj's warning begins where a candidate ranked first is withheld. It
# says nothing of the candidates that are not.
_NOT_THE_BEST = "Best transformation is not available"
# The same, raised as an error, for a script run in an interpreter of its own.
_NOT_THE_BEST_IS_AN_ERROR = (
    f"warnings.filterwarnings('error', message={_NOT_THE_BEST!r})\n"
)

# Jamaica 1875 has no published datum shift at all, so PROJ can only offer a
# ballpark geographic offset between it and GDA94.
BALLPARK_SOURCE = "EPSG:4241"
BALLPARK_TARGET = "EPSG:4283"


def test_ballpark_only_pair_never_returns_coordinates() -> None:
    """A pair PROJ can only bridge with a ballpark yields no coordinates at all.

    Naming the operation is impossible here, since PROJ's ballpark offset has
    no EPSG code, so the ambiguity rule fires before the ballpark rule ever
    could: the refusal is the datum-change one. It is asserted by type so
    that an unrelated failure -- an unresolvable CRS, say -- cannot pass for
    it. ``BallparkTransformationError`` itself is a second line of defence
    that no stock input reaches, see ``test_ballpark_rule_is_a_second_line``.
    """
    with pytest.raises(AmbiguousOperationError, match="datum change"):
        Transformation(BALLPARK_SOURCE, BALLPARK_TARGET)


def test_ballpark_detector_recognises_projs_own_ballpark() -> None:
    """The detector fires on the operation PROJ actually builds for that pair."""
    group = TransformerGroup(
        CRS(BALLPARK_SOURCE), CRS(BALLPARK_TARGET), allow_ballpark=True, always_xy=True
    )
    definition = group.transformers[0].to_json_dict()
    assert "ballpark" in group.transformers[0].description.lower()
    assert is_ballpark(definition)


def test_real_operation_is_not_mistaken_for_a_ballpark() -> None:
    """A genuine datum shift is not caught by the ballpark rule."""
    transformation = Transformation("EPSG:4230", "EPSG:4326", operation="EPSG:1133")
    assert transformation.operation.authority_code == "EPSG:1133"
    assert transformation.transform([(4.0, 52.0)]).count == 1


def test_unknown_operation_is_refused_rather_than_substituted() -> None:
    """An operation PROJ cannot apply here raises instead of falling back."""
    with pytest.raises(OperationNotAvailableError):
        Transformation("EPSG:4326", "EPSG:3395", operation="EPSG:1133")


def test_nonexistent_operation_is_refused() -> None:
    """A code that is not in the database raises rather than being ignored."""
    with pytest.raises(OperationNotAvailableError):
        Transformation("EPSG:4326", "EPSG:3395", operation="EPSG:99999999")


def test_datum_change_without_a_named_operation_is_ambiguous() -> None:
    """PROJ is not allowed to pick the datum shift silently."""
    with pytest.raises(AmbiguousOperationError, match="datum change"):
        Transformation("EPSG:4230", "EPSG:4326")


@pytest.mark.parametrize(
    "source,target",
    [
        ("EPSG:4230", "EPSG:4326"),
        (BALLPARK_SOURCE, BALLPARK_TARGET),
    ],
)
def test_allow_any_operation_cannot_bypass_strict_policy(
    source: str, target: str
) -> None:
    with pytest.raises(AmbiguousOperationError):
        Transformation(source, target, allow_any_operation=True)


def test_allow_any_operation_has_no_effect_when_an_operation_is_named() -> None:
    """Naming an operation is already an explicit choice; the flag adds nothing."""
    transformation = Transformation(
        "EPSG:4230", "EPSG:4326", operation="EPSG:1133", allow_any_operation=True
    )
    assert transformation.operation.authority_code == "EPSG:1133"
    assert transformation.operation.route != OperationRoute.ANY_OPERATION


def test_same_datum_conversion_needs_no_operation() -> None:
    """A projection change on one datum has a single answer, so it is allowed."""
    transformation = Transformation("EPSG:4326", "EPSG:3395")
    assert transformation.operation.route == OperationRoute.PROJ_DEFAULT
    assert transformation.operation.authority_code is not None


def test_custom_datums_are_not_equated_by_an_ensemble_suffix() -> None:
    source = CRS.from_wkt(
        'GEOGCS["Custom source",DATUM["Example",'
        'SPHEROID["Custom",6378137,298.257223563]],'
        'PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433]]'
    )
    target = CRS.from_wkt(
        'GEOGCS["Custom target",DATUM["Example ensemble",'
        'SPHEROID["Custom",6378136,298.257223563]],'
        'PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433]]'
    )
    assert _datum_names(source) != _datum_names(target)
    with pytest.raises(AmbiguousOperationError, match="datum change"):
        Transformation(source, target)


@pytest.mark.parametrize("code", [4326, 4258, 4979, 4937, 32632, 25832])
def test_verified_wkt1_ensembles_remain_same_datum_conversions(code: int) -> None:
    registered = CRS.from_epsg(code)
    legacy = CRS.from_wkt(registered.to_wkt("WKT1_ESRI"))
    assert _datum_names(legacy) == _datum_names(registered)
    point = (500000.0, 6600000.0) if registered.is_projected else (10.0, 60.0)
    if len(registered.axis_info) == 3:
        point = (*point, 100.0)
    for source, target in ((legacy, registered), (registered, legacy)):
        result = Transformation(source, target).transform(point)
        assert result.coordinates[0] == pytest.approx(point, abs=1e-8)


def test_a_registry_identifier_does_not_override_a_different_datum_definition() -> None:
    registered = CRS.from_epsg(4326)
    definition = CRS.from_wkt(registered.to_wkt("WKT1_ESRI")).to_json_dict()
    definition["id"] = {"authority": "EPSG", "code": 4326}
    definition["datum"]["ellipsoid"]["semi_major_axis"] = 6378000.0
    altered = CRS.from_json_dict(definition)
    assert altered.to_authority(auth_name="EPSG", min_confidence=0) == ("EPSG", "4326")
    assert not altered.equals(registered, ignore_axis_order=True)
    assert _datum_names(altered) != _datum_names(registered)


def test_requested_operation_is_the_one_reported() -> None:
    """The operation reported is the one asked for, verified against PROJ."""
    transformation = Transformation("EPSG:4979", "EPSG:3855", operation="EPSG:3858")
    assert transformation.operation.requested == "EPSG:3858"
    assert transformation.operation.authority_code == "EPSG:3858"
    assert transformation.operation.method_name == (
        "Geographic3D to GravityRelatedHeight (EGM2008)"
    )


def test_operation_folded_into_a_compound_crs_is_still_recognised() -> None:
    """A step touching only part of a compound target still satisfies its code.

    Applying EPSG:11559 into EPSG:6172 (a projected + NN54 height compound)
    makes PROJ rebuild it as an unidentified "PROJ-based operation method"
    pipeline, dropping its EPSG id, since it can no longer be looked up as
    the registered operation as-is. Its name survives that rebuild, so the
    request must still be honoured rather than refused as unavailable.
    """
    transformation = Transformation("EPSG:4937", "EPSG:6172", operation="EPSG:11559")
    assert transformation.operation.requested == "EPSG:11559"
    assert transformation.operation.authority_code is None  # PROJ dropped the id
    assert transformation.operation.name == "ETRS89-NOR [EUREF89] to NN54 height (1)"

    easting, northing, height = transformation.transform(
        (11.12789451, 63.58496782, 100)
    ).coordinates[0]
    assert easting == pytest.approx(605606.253, abs=1e-3)
    assert northing == pytest.approx(7052523.904, abs=1e-3)
    assert height == pytest.approx(61.742, abs=1e-3)


def test_operation_folded_into_a_compound_crs_is_recognised_in_reverse() -> None:
    """PROJ renames the same rebuilt step "Inverse of ..." in the other direction."""
    transformation = Transformation("EPSG:6172", "EPSG:4937", operation="EPSG:11559")
    assert transformation.operation.requested == "EPSG:11559"
    assert transformation.operation.name == (
        "Inverse of ETRS89-NOR [EUREF89] to NN54 height (1)"
    )

    lon, lat, height = transformation.transform(
        (605606.253, 7052523.904, 61.742)
    ).coordinates[0]
    assert lon == pytest.approx(11.12789451, abs=1e-6)
    assert lat == pytest.approx(63.58496782, abs=1e-6)
    assert height == pytest.approx(100, abs=1e-3)


def test_two_operations_fused_into_one_step_can_both_be_named() -> None:
    """A horizontal and a vertical operation fused into one step, named together.

    EPSG:4979 (WGS 84) to EPSG:6172 needs both a horizontal datum equivalence
    (EPSG:11028) and the vertical shift (EPSG:11559) already exercised above.
    PROJ fuses the two into one unidentified step, joining their names with
    " + ", since the compound target only needs each to touch part of it.
    Naming only one would leave the other chosen without being asked for, so
    ``operation=`` names both, joined with ``+``.
    """
    transformation = Transformation(
        "EPSG:4979", "EPSG:6172", operation="EPSG:11028+EPSG:11559"
    )
    assert transformation.operation.requested == "EPSG:11028 + EPSG:11559"

    easting, northing, height = transformation.transform(
        (11.12789451, 63.58496782, 100)
    ).coordinates[0]
    assert easting == pytest.approx(605606.253, abs=1e-3)
    assert northing == pytest.approx(7052523.904, abs=1e-3)
    assert height == pytest.approx(61.742, abs=1e-3)


def test_two_operations_fused_into_one_step_round_trip_in_reverse() -> None:
    transformation = Transformation(
        "EPSG:6172", "EPSG:4979", operation="EPSG:11028+EPSG:11559"
    )
    lon, lat, height = transformation.transform(
        (605606.253, 7052523.904, 61.742)
    ).coordinates[0]
    assert lon == pytest.approx(11.12789451, abs=1e-6)
    assert lat == pytest.approx(63.58496782, abs=1e-6)
    assert height == pytest.approx(100, abs=1e-3)


def test_a_candidate_from_available_operations_can_be_passed_directly() -> None:
    """An identified candidate is equivalent to naming its authority code."""
    candidates = available_operations("EPSG:4230", "EPSG:4326")
    named = Transformation(
        "EPSG:4230", "EPSG:4326", operation=candidates[0].authority_code
    )
    by_candidate = Transformation("EPSG:4230", "EPSG:4326", operation=candidates[0])

    point = (4.0, 52.0)
    assert by_candidate.operation.authority_code == named.operation.authority_code
    assert (
        by_candidate.transform(point).coordinates == named.transform(point).coordinates
    )


def test_an_unidentified_candidate_can_be_pinned_down_by_object() -> None:
    """The one case naming an authority code cannot cover: no id to name.

    PROJ fuses EPSG:11028 and EPSG:11559 into one step with no EPSG id of its
    own (see the fused-step tests above), so its
    :attr:`~geodetic_engine.geodesy.operation.OperationCandidate.authority_code`
    is None -- there is no string that names it. Passing the candidate object
    itself, found via its name instead, is the only way to pin it down
    precisely rather than falling back to ``allow_any_operation=True``.
    """
    candidates = available_operations("EPSG:4979", "EPSG:6172")
    unidentified = next(c for c in candidates if c.authority_code is None)
    assert unidentified.name.startswith("Inverse of")

    transformation = Transformation("EPSG:4979", "EPSG:6172", operation=unidentified)

    easting, northing, height = transformation.transform(
        (11.12789451, 63.58496782, 100)
    ).coordinates[0]
    assert easting == pytest.approx(605606.253, abs=1e-3)
    assert northing == pytest.approx(7052523.904, abs=1e-3)
    assert height == pytest.approx(61.742, abs=1e-3)


def test_a_ballpark_candidate_is_still_refused_when_passed_by_object() -> None:
    """Picking a candidate by object does not bypass the rules.

    A ballpark candidate has no code and no registered name, so passing it
    by object is refused as an operation PROJ cannot apply here rather than
    as a ballpark: it never gets far enough to be built.
    """
    candidates = available_operations(BALLPARK_SOURCE, BALLPARK_TARGET)
    ballpark = next(c for c in candidates if c.ballpark)

    with pytest.raises(OperationNotAvailableError):
        Transformation(BALLPARK_SOURCE, BALLPARK_TARGET, operation=ballpark)


def test_ballpark_rule_is_a_second_line() -> None:
    """The ballpark rule fires when a ballpark gets past the others.

    No stock input reaches it, because a ballpark has no code to name and
    the ambiguity rule refuses the pair first. It exists for the day PROJ
    offers a ballpark under some name a caller could pass, so it is exercised
    here by handing the constructor a ballpark pipeline directly.
    """
    group = TransformerGroup(
        CRS(BALLPARK_SOURCE), CRS(BALLPARK_TARGET), allow_ballpark=True, always_xy=True
    )
    ballpark = group.transformers[0]
    pipeline = _Pipeline(
        steps=((ballpark, TransformDirection.FORWARD),),
        core=ballpark,
        route=OperationRoute.PROJ_DEFAULT,
    )

    with (
        patch.object(transformation, "_resolve", return_value=pipeline),
        pytest.raises(BallparkTransformationError, match="ballpark"),
    ):
        Transformation(BALLPARK_SOURCE, BALLPARK_TARGET)


def test_unresolvable_crs_raises_our_own_error() -> None:
    """A bad CRS surfaces as this package's error, not a raw pyproj one."""
    with pytest.raises(UnresolvableCRSError):
        Transformation("EPSG:not-a-crs", "EPSG:4326")


def test_projected_coordinates_given_to_a_geographic_crs_are_named_as_such() -> None:
    """PROJ's bare "Invalid latitude" is replaced by an actionable message.

    Handing eastings and northings in metres to a geographic CRS is the most
    common way to get this wrong, and PROJ's own message names neither the
    CRS, nor its units, nor which value it read as latitude. All three have to
    appear or the caller cannot tell what to change.
    """
    transformation = Transformation("EPSG:4230", "EPSG:4326", operation="EPSG:1612")

    with pytest.raises(CoordinateOutOfRangeError) as raised:
        transformation.transform(590000, 6700000)

    message = str(raised.value)
    assert "6700000" in message
    assert "degree" in message
    assert "EPSG:4230" in message
    assert "'Lon', 'Lat'" in message


def test_an_out_of_range_coordinate_stays_catchable_as_a_failed_transformation() -> (
    None
):
    """The new error is a subclass, so existing handlers keep working."""
    transformation = Transformation("EPSG:4230", "EPSG:4326", operation="EPSG:1612")

    with pytest.raises(TransformationFailedError):
        transformation.transform(590000, 6700000)


def test_the_latitude_limit_comes_from_the_axis_unit_not_a_hard_coded_90() -> None:
    """EPSG:4807 declares grads, where the pole is at 100, not 90.

    Assuming degrees here would refuse a perfectly valid grad latitude, so the
    limit is derived from the axis's own conversion factor.
    """
    ntf_paris = CoordinateReferenceSystem.from_user_input("EPSG:4807")
    assert ntf_paris.axis_units == ("grad", "grad")

    _require_in_range(ntf_paris, [[0.0], [95.0]])

    with pytest.raises(CoordinateOutOfRangeError, match=r"\[-100, 100\]"):
        _require_in_range(ntf_paris, [[0.0], [105.0]])


def test_a_projected_crs_is_not_subject_to_the_latitude_check() -> None:
    """A northing of millions of metres is ordinary, not out of range."""
    transformation = Transformation("EPSG:25831", "EPSG:4258")

    lon, lat = transformation.transform(590000, 6700000).coordinates[0]
    assert lon == pytest.approx(4.634735474, abs=1e-9)
    assert lat == pytest.approx(60.426250138, abs=1e-9)


def test_an_out_of_range_longitude_is_refused() -> None:
    """PROJ wraps a longitude of 400 degrees to 40 and says nothing.

    A longitude beyond a full turn is a unit or order mistake as surely as a
    latitude beyond the pole, so it is refused with the same message. A
    dataset counted from 0 to 360 is a convention and stays accepted.
    """
    transformation = Transformation("EPSG:4326", "EPSG:32632")

    with pytest.raises(CoordinateOutOfRangeError, match=r"longitude 400\.0 degree"):
        transformation.transform(400.0, 60.0)

    accepted = transformation.transform(351.0, 60.0).coordinates[0]
    assert accepted == pytest.approx(
        transformation.transform(-9.0, 60.0).coordinates[0]
    )


def test_the_longitude_limit_comes_from_the_axis_unit_too() -> None:
    """In grads a full turn is 400, so 380 is a valid longitude there."""
    ntf_paris = CoordinateReferenceSystem.from_user_input("EPSG:4807")

    _require_in_range(ntf_paris, ((380.0,), (50.0,)))

    with pytest.raises(CoordinateOutOfRangeError, match=r"\[-400, 400\]"):
        _require_in_range(ntf_paris, ((405.0,), (50.0,)))


_IN_RADIANS = " in radians"


def _radian_axes(crs: str) -> str:
    """WKT for ``"<code> in radians"``: that CRS with its axes in radians.

    A CRS named without the suffix is returned as it is.
    """
    if not crs.endswith(_IN_RADIANS):
        return crs
    return (
        CRS(crs.removesuffix(_IN_RADIANS))
        .to_wkt()
        .replace('ANGLEUNIT["degree",0.0174532925199433]', 'ANGLEUNIT["radian",1]')
    )


def _as_given_in(crs: str, values: tuple[float, ...]) -> tuple[float, ...]:
    """Values in degrees, or ``crs``'s values if :func:`_radian_axes` makes radians."""
    if not crs.endswith(_IN_RADIANS):
        return values
    return tuple(float(value) for value in np.radians(values))


@pytest.mark.parametrize(
    ("source", "target", "operation", "point"),
    [
        ("EPSG:4326", "EPSG:4326 in radians", None, (2.0, 60.0)),
        ("EPSG:4326 in radians", "EPSG:4326", None, (2.0, 60.0)),
        ("EPSG:4326 in radians", "EPSG:32631", None, (2.0, 60.0)),
        ("EPSG:32631", "EPSG:4326 in radians", None, (444223.7332, 6651832.7354)),
        ("EPSG:4230 in radians", "EPSG:4326 in radians", "EPSG:1133", (2.0, 60.0)),
    ],
)
def test_a_geographic_crs_in_radians_reads_and_writes_radians(
    source: str, target: str, operation: str | None, point: tuple[float, float]
) -> None:
    """Values are in each CRS's own unit, the radian included.

    pyproj converts between degrees and radians wherever PROJ reads or writes
    radians. A CRS in degrees or grads meets PROJ through a ``unitconvert``
    step, so nothing is converted. A CRS in radians needs no such step, so
    its values were read as degrees and returned in degrees.
    """
    in_degrees = Transformation(
        source.removesuffix(_IN_RADIANS),
        target.removesuffix(_IN_RADIANS),
        operation=operation,
    )
    expected = _as_given_in(target, in_degrees.transform(point).coordinates[0])
    given = _as_given_in(source, point)

    tfm = Transformation(
        _radian_axes(source), _radian_axes(target), operation=operation
    )

    assert tfm.transform(given).coordinates[0] == pytest.approx(expected, rel=1e-12)
    columns = tfm.transform_arrays([given]).columns
    assert tuple(float(column[0]) for column in columns) == pytest.approx(
        expected, rel=1e-12
    )


@pytest.mark.parametrize("compiled", [True, False], ids=["compiled", "leg by leg"])
def test_a_chain_into_a_crs_in_radians_writes_radians(
    compiled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EPSG:11509 is defined between geographic CRSs, so it is chained into a
    projected one. The chain runs as one compiled pipeline, or leg by leg where
    it cannot be compiled, and only its ends are in radians either way."""
    if not compiled:
        monkeypatch.setattr(
            "geodetic_engine.geodesy.transformation._compile_pipeline",
            lambda pipeline: pipeline,
        )
    grid = (530000.0, 180000.0)
    etrs89 = "EPSG:4258 in radians"
    in_degrees = Transformation("EPSG:27700", "EPSG:4258", operation="EPSG:11509")
    expected = _as_given_in(etrs89, in_degrees.transform(grid).coordinates[0])

    there = Transformation("EPSG:27700", _radian_axes(etrs89), operation="EPSG:11509")
    back = Transformation(_radian_axes(etrs89), "EPSG:27700", operation="EPSG:11509")

    assert (there._pipeline.compiled is not None) is compiled
    lonlat = there.transform(grid).coordinates[0]
    assert lonlat == pytest.approx(expected, rel=1e-12)
    assert back.transform(lonlat).coordinates[0] == pytest.approx(grid, abs=1e-6)


def test_time_dependent_operation_requires_an_epoch() -> None:
    """An operation that reads the epoch refuses to run without one."""
    transformation = Transformation("EPSG:4896", "EPSG:4938", operation="EPSG:6277")
    assert transformation.requires_epoch
    with pytest.raises(MissingCoordinateEpochError, match="coordinate epoch"):
        transformation.transform([(-2593197.524, 5656917.6189, -1394397.8828)])


def test_epoch_changes_the_result() -> None:
    """The epoch is passed through to PROJ rather than silently dropped."""
    transformation = Transformation("EPSG:4896", "EPSG:4938", operation="EPSG:6277")
    point = [(-2593197.524, 5656917.6189, -1394397.8828)]
    early = transformation.transform(point, coordinate_epoch=1994.0).coordinates[0]
    late = transformation.transform(point, coordinate_epoch=2024.0).coordinates[0]
    assert early != late


def test_static_operation_does_not_demand_an_epoch() -> None:
    """A Helmert without rates gives the same answer at every epoch."""
    transformation = Transformation("EPSG:4230", "EPSG:4326", operation="EPSG:1133")
    assert not transformation.requires_epoch
    assert transformation.transform([(4.0, 52.0)]).count == 1


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_missing_grid_is_named_and_refused(tmp_path: Path) -> None:
    """A grid-based operation refuses to run when its grid is not installed."""
    with (
        _without_grids(tmp_path),
        pytest.raises(MissingGridError, match="not installed"),
    ):
        Transformation("EPSG:4979", "EPSG:3855", operation="EPSG:3858")


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_a_missing_grid_is_named_even_when_no_candidate_offers_the_operation(
    tmp_path: Path,
) -> None:
    """An operation built on its own still blames the grid, not the operation.

    EPSG:3859 is not among the candidates PROJ offers for this pair, so it is
    built as a pipeline of its own, and PROJ reports its absent grid as a
    malformed pipeline step. Reporting that as "not available" would send the
    caller looking for a different operation instead of for the grid.
    """
    with (
        _without_grids(tmp_path),
        pytest.raises(MissingGridError, match="not installed"),
    ):
        Transformation("EPSG:4979", "EPSG:3855", operation="EPSG:3859")


def test_grids_are_reported_when_present() -> None:
    """A successful grid transformation records the grid it consumed."""
    transformation = Transformation("EPSG:4979", "EPSG:3855", operation="EPSG:3858")
    assert [grid.name for grid in transformation.grids] == ["us_nga_egm08_25.tif"]
    assert all(grid.available for grid in transformation.grids)


# ED50 / UTM zone 31N + Alicante height to ETRS89 / UTM zone 31N + EVRF2000
# height, by ED50 to ETRS89 (14), an NTv2 grid, and an offset with slopes.
FUSED = ("EPSG:23031+5782", "EPSG:25831+5730", "EPSG:5661+EPSG:5429")


def test_the_grid_of_a_candidate_of_one_fused_step_is_reported() -> None:
    """PROJ offers the whole transformation as one step, with none inside it.

    pyproj lists no steps for it, and the step read back from its PROJJSON
    names no grid, so the grid was read and not reported.
    """
    source, target, operations = FUSED
    transformation = Transformation(source, target, operation=operations)
    result = transformation.transform([(430600.0, 4582300.0, 12.0)])

    assert [grid.name for grid in transformation.grids] == ["es_cat_icgc_100800401.tif"]
    assert all(grid.available for grid in transformation.grids)
    assert result.grids == transformation.grids
    assert "es_cat_icgc_100800401.tif" in (result.pipeline or "")


def test_the_grid_of_a_candidate_of_one_fused_step_is_listed_with_it() -> None:
    source, target, _ = FUSED
    (candidate,) = (
        candidate
        for candidate in available_operations(source, target)
        if "ED50 to ETRS89 (14) + Alicante height" in candidate.name
    )

    assert [grid.name for grid in candidate.grids] == ["es_cat_icgc_100800401.tif"]
    assert all(grid.available for grid in candidate.grids)
    assert candidate.usable


def test_a_candidate_of_one_fused_step_is_accepted_as_the_operation() -> None:
    """It has no code, so its name is all there is to ask for it by.

    That name is the whole step's: the two operations it applies, and the
    map projection on either side of them, which nobody asked for by itself.
    """
    source, target, operations = FUSED
    (candidate,) = (
        candidate
        for candidate in available_operations(source, target)
        if "ED50 to ETRS89 (14) + Alicante height" in candidate.name
    )
    point = [(430600.0, 4582300.0, 12.0)]

    named = Transformation(source, target, operation=candidate)

    assert candidate.authority_code is None
    assert named.operation.route == OperationRoute.TRANSFORMER_GROUP
    assert named.grids == Transformation(source, target, operation=operations).grids
    assert (
        named.transform(point).coordinates
        == Transformation(source, target, operation=operations)
        .transform(point)
        .coordinates
    )


def test_a_fused_step_with_a_ballpark_in_it_is_a_ballpark() -> None:
    """PROJ fuses the ballpark's name into the step's, where it was not seen.

    Such a candidate was listed as usable, and is not: nothing it could be
    asked for by applies it.
    """
    source, target, _ = FUSED
    candidates = available_operations(source, target)
    made_up = [
        candidate for candidate in candidates if "ballpark" in candidate.name.lower()
    ]

    assert any(
        "(ballpark vertical transformation)" in candidate.name for candidate in made_up
    )
    assert any("Ballpark geographic offset" in candidate.name for candidate in made_up)
    assert all(candidate.ballpark and not candidate.usable for candidate in made_up)
    assert any(candidate.usable for candidate in candidates)


@pytest.mark.parametrize(
    "fused",
    [
        pytest.param(
            "ED_1950_To_ETRF_1989_1 + Alicante height to EVRF2000 height (1)",
            id="an-operation-of-an-authority-proj-does-not-prefer",
        ),
        pytest.param(
            "ETRS89 to NGF-IGN69 height (1) + NGF-IGN69 height to EVRF2000 height (1)",
            id="an-offset-proj-writes-backwards-with-its-sign-changed",
        ),
    ],
)
def test_a_usable_candidate_is_accepted_whatever_proj_fused_into_it(
    fused: str,
) -> None:
    """A candidate listed as usable is one that can be asked for.

    ESRI's operation is offered between two EPSG CRSs only when every
    authority is searched, as the listing does. The offset is EPSG:5419, of
    -0.486 m, which PROJ writes here as 0.486 m run backwards: the registered
    operation all the same.
    """
    source, target, _ = FUSED
    candidate = next(
        candidate
        for candidate in available_operations(source, target)
        if fused in candidate.name and candidate.usable
    )

    applied = Transformation(source, target, operation=candidate)

    assert applied.operation.route == OperationRoute.TRANSFORMER_GROUP
    assert [grid.name for grid in applied.grids] == [
        grid.name for grid in candidate.grids
    ]


def _network(enabled: bool) -> Any:
    """Have the package take PROJ's network access as enabled, or not."""
    return patch(
        "geodetic_engine.geodesy.transformation.is_network_enabled",
        return_value=enabled,
    )


def _stated(name: str, *, available: bool = False, url: str = "") -> GridUsage:
    """A grid as an operation states it."""
    return GridUsage(
        name=name,
        full_name="",
        package_name="",
        url=url,
        available=available,
        open_license=bool(url),
        direct_download=bool(url),
    )


def _forwards(
    *pipelines: str | None,
) -> tuple[tuple[str | None, TransformDirection], ...]:
    """Pipelines as they run when run forwards."""
    return tuple((pipeline, TransformDirection.FORWARD) for pipeline in pipelines)


def test_a_pipeline_proj_cannot_open_still_names_its_grids() -> None:
    """PROJ refuses a pipeline whose grid is missing; its names remain."""
    pipeline = (
        "proj=pipeline step proj=hgridshift grids=no_such_grid.tif "
        "step proj=vgridshift grids=@optional_grid.tif multiplier=1"
    )

    with _network(False):
        grids = _grids_read(_forwards(pipeline), (), built=False)

    assert [(grid.name, grid.available) for grid in grids] == [
        ("no_such_grid.tif", False)
    ]


_FORWARDS = TransformDirection.FORWARD
_BACKWARDS = TransformDirection.INVERSE


@pytest.mark.parametrize(
    ("pipeline", "direction", "files"),
    [
        pytest.param(
            "proj=pipeline step proj=hgridshift grids=a.tif,@b.tif "
            "step proj=vgridshift grids=c.tif multiplier=1",
            _FORWARDS,
            (("a.tif", True), ("b.tif", False), ("c.tif", True)),
            id="as-proj-describes-a-transformer",
        ),
        pytest.param(
            "+proj=pipeline +step +proj=hgridshift +grids=a.tif "
            "+step +inv +proj=vgridshift +grids=c.tif +multiplier=1",
            _FORWARDS,
            (("a.tif", True), ("c.tif", True)),
            id="as-proj-exports-an-operation",
        ),
        pytest.param(
            "proj=pipeline step proj=hgridshift grids=a.tif "
            "step proj=vgridshift grids=c.tif multiplier=1",
            _BACKWARDS,
            (("c.tif", True), ("a.tif", True)),
            id="in-the-order-read-run-backwards",
        ),
        pytest.param(
            "proj=pipeline step proj=vgridshift grids=c.tif multiplier=1 "
            "step proj=hgridshift grids=a.tif "
            "step inv proj=vgridshift grids=c.tif multiplier=1",
            _FORWARDS,
            (("c.tif", True), ("a.tif", True)),
            id="in-the-order-read-and-each-once",
        ),
        pytest.param(
            "proj=pipeline step proj=hgridshift grids=@a.tif "
            "step proj=vgridshift grids=a.tif multiplier=1",
            _FORWARDS,
            (("a.tif", True),),
            id="needed-where-any-step-needs-it",
        ),
        pytest.param(
            "proj=pipeline step omit_fwd proj=hgridshift grids=a.tif "
            "step omit_inv proj=vgridshift grids=c.tif multiplier=1",
            _FORWARDS,
            (("c.tif", True),),
            id="a-step-left-out-forwards-reads-nothing",
        ),
        pytest.param(
            "proj=pipeline step omit_fwd proj=hgridshift grids=a.tif "
            "step omit_inv proj=vgridshift grids=c.tif multiplier=1",
            _BACKWARDS,
            (("a.tif", True),),
            id="a-step-left-out-backwards-reads-nothing",
        ),
        pytest.param(
            "proj=pipeline grids=unused.tif step proj=hgridshift grids=real.tif "
            "step proj=unitconvert xy_in=rad xy_out=deg",
            _FORWARDS,
            (("real.tif", True),),
            id="a-step-reads-its-own-grids-over-the-pipelines",
        ),
        pytest.param(
            "proj=pipeline grids=shared.tif step proj=hgridshift "
            "step proj=unitconvert xy_in=rad xy_out=deg",
            _FORWARDS,
            (("shared.tif", True),),
            id="a-step-reads-the-pipelines-grids-where-it-has-none",
        ),
        pytest.param(
            "proj=pipeline step proj=helmert x=1 grids=ignored.tif",
            _FORWARDS,
            (),
            id="a-method-reading-no-grid-reads-none",
        ),
        pytest.param(
            "proj=pipeline step proj=deformation grids=v.tif xy_grids=h.gsb "
            "z_grids=z.gtx t_epoch=2000",
            _FORWARDS,
            (("v.tif", True),),
            id="deformation-reads-grids-over-xy-and-z-grids",
        ),
        pytest.param(
            "proj=pipeline step proj=deformation xy_grids=h.gsb z_grids=z.gtx "
            "t_epoch=2000",
            _FORWARDS,
            (("h.gsb", True), ("z.gtx", True)),
            id="deformation-reads-xy-and-z-grids-without-grids",
        ),
        pytest.param(
            'proj=pipeline step proj=hgridshift grids="A66 National (13.09.01).gsb"',
            _FORWARDS,
            (("A66 National (13.09.01).gsb", True),),
            id="a-name-with-spaces-is-quoted",
        ),
        pytest.param(
            'proj=pipeline step proj=hgridshift grids="@not needed.gsb,is needed.gsb"',
            _FORWARDS,
            (("not needed.gsb", False), ("is needed.gsb", True)),
            id="a-quoted-optional-grid-stays-optional",
        ),
        pytest.param(
            "proj=pipeline step proj=tinshift file=fi_nls_ykj_etrs35fin.json",
            _FORWARDS,
            (("fi_nls_ykj_etrs35fin.json", True),),
            id="tinshift-takes-its-file-from-file",
        ),
        pytest.param(
            "proj=pipeline step proj=tinshift file=regional,2026.json",
            _FORWARDS,
            (("regional,2026.json", True),),
            id="tinshift-file-is-one-literal-path-not-a-comma-list",
        ),
        pytest.param(
            "proj=pipeline step proj=tinshift file=@leading.json",
            _FORWARDS,
            (("@leading.json", True),),
            id="tinshift-file-with-leading-at-is-still-required",
        ),
        pytest.param(
            "proj=pipeline step proj=tinshift file=null",
            _FORWARDS,
            (("null", True),),
            id="tinshift-file-named-null-is-still-a-path",
        ),
        pytest.param(
            'proj=pipeline step proj=tinshift file="my region, 2026.json"',
            _FORWARDS,
            (("my region, 2026.json", True),),
            id="tinshift-quoted-file-keeps-spaces-and-commas",
        ),
        pytest.param(
            "proj=pipeline step proj=hgridshift grids=a.tif "
            "step proj=defmodel model=no_such_model.json",
            _FORWARDS,
            (("a.tif", True), ("no_such_model.json", True)),
            id="defmodel-takes-its-file-from-model",
        ),
        pytest.param(
            "proj=pipeline step proj=hgridshift grids=a.tif,null",
            _FORWARDS,
            (("a.tif", True),),
            id="the-null-grid-is-no-file",
        ),
        pytest.param(
            "proj=utm zone=32 geoidgrids=g.tif",
            _FORWARDS,
            (("g.tif", True),),
            id="a-projection-reads-its-geoid-model",
        ),
        pytest.param(
            "proj=pipeline step proj=utm zone=32 nadgrids=@a.tif,null "
            "geoidgrids=b.tif step proj=hgridshift grids=c.tif",
            _FORWARDS,
            (("a.tif", False), ("b.tif", True), ("c.tif", True)),
            id="any-step-reads-its-datum-shift-and-geoid-model-as-a-grid-list",
        ),
        pytest.param(
            "proj=pipeline step proj=hgridshift grids=c.tif geoidgrids=b.tif "
            "nadgrids=a.tif",
            _FORWARDS,
            (("a.tif", True), ("b.tif", True), ("c.tif", True)),
            id="before-a-step-run-forwards",
        ),
        pytest.param(
            "proj=pipeline step inv proj=hgridshift grids=c.tif geoidgrids=b.tif "
            "nadgrids=a.tif",
            _FORWARDS,
            (("c.tif", True), ("b.tif", True), ("a.tif", True)),
            id="after-a-step-run-backwards",
        ),
        pytest.param(
            "proj=pipeline geoidgrids=shared.tif step proj=utm zone=32 "
            "step proj=helmert x=1 geoidgrids=own.tif",
            _FORWARDS,
            (("shared.tif", True), ("own.tif", True)),
            id="a-step-reads-the-pipelines-geoid-model-where-it-has-none",
        ),
        pytest.param(
            "proj=utm zone=32 geoidgrids=g.tif nadgrids=n.tif "
            "disable_grid_presence_check",
            _FORWARDS,
            (),
            id="unless-told-not-to-look-for-them",
        ),
        pytest.param(
            "proj=pipeline step proj=helmert x=1 step proj=utm zone=31",
            _FORWARDS,
            (),
            id="no-grid",
        ),
        pytest.param(
            'proj=pipeline step proj=hgridshift grids="a.tif',
            _FORWARDS,
            (),
            id="a-quote-left-open-is-no-pipeline-to-read",
        ),
        pytest.param(None, _FORWARDS, (), id="no-pipeline"),
    ],
)
def test_the_files_of_a_pipeline_are_read_as_proj_reads_it(
    pipeline: str | None,
    direction: TransformDirection,
    files: tuple[tuple[str, bool], ...],
) -> None:
    """Each step as PROJ builds it, in the order the steps run.

    PROJ gives every step the parameters stated before the first one, after
    its own, and reads the first value of each: a step's own grids win.
    """
    found = _files_read(((pipeline, direction),))

    assert tuple((read.name, read.required) for read in found) == files


def test_a_missing_triangulation_is_missing_like_a_grid() -> None:
    """A tinshift step names its file with ``file=``, and is held to it too."""
    pipeline = "proj=pipeline step proj=tinshift file=no_such_triangulation.json"

    with _network(False):
        grids = _grids_read(_forwards(pipeline), (), built=True)

    assert [(grid.name, grid.available) for grid in grids] == [
        ("no_such_triangulation.json", False)
    ]


def test_the_grids_reported_are_the_files_the_pipeline_reads() -> None:
    """Not the names an authority published, which PROJ does not read.

    Each file is reported once, in the order read, with whether it is on
    disk. What an operation says of a file the pipeline reads describes it;
    what it says of whether the file is installed is not taken on trust.
    """
    stated = (
        _stated("conus.las"),
        _stated("conus.los"),
        _stated(
            "missing_vertical.tif",
            available=True,
            url="https://example.org/missing_vertical.tif",
        ),
    )
    pipeline = (
        "+proj=pipeline +step +proj=hgridshift +grids=us_noaa_conus.tif "
        "+step +proj=vgridshift +grids=missing_vertical.tif"
    )

    with _network(False):
        grids = _grids_read(_forwards(pipeline), stated, built=True)

    assert [(grid.name, grid.available) for grid in grids] == [
        ("us_noaa_conus.tif", True),
        ("missing_vertical.tif", False),
    ]
    assert Path(grids[0].full_name).name == "us_noaa_conus.tif"
    assert grids[1].full_name == ""
    assert grids[1].url == "https://example.org/missing_vertical.tif"


@pytest.mark.parametrize("network", [False, True])
def test_a_file_no_operation_states_is_reported_beside_a_renamed_one(
    network: bool,
) -> None:
    """Every file the pipeline reads is reported, whoever stated what.

    The operations state ``conus.las`` and ``conus.los``, for which PROJ
    reads ``us_noaa_conus.tif``, and nothing for the geoid model the same
    pipeline reads. PROJ says where each file is distributed.
    """
    stated = (_stated("conus.las"), _stated("conus.los"))
    pipeline = (
        "+proj=pipeline +step +proj=hgridshift +grids=us_noaa_conus.tif "
        "+step +proj=vgridshift +grids=us_nga_egm08_25.tif +multiplier=1"
    )

    with _network(network):
        grids = _grids_read(_forwards(pipeline), stated, built=True)

    assert [(grid.name, grid.available) for grid in grids] == [
        ("us_noaa_conus.tif", True),
        ("us_nga_egm08_25.tif", True),
    ]
    for grid in grids:
        assert Path(grid.full_name).name == grid.name
        assert grid.url.endswith(grid.name)


def test_the_grids_of_a_transformer_run_backwards_are_in_the_order_read() -> None:
    """A transformer run backwards reads its last step's grid first."""
    transformer = Transformer.from_pipeline(
        "+proj=pipeline +step +proj=hgridshift +grids=us_noaa_conus.tif "
        "+step +proj=vgridshift +grids=us_nga_egm08_25.tif +multiplier=1"
    )
    pipeline = _Pipeline(
        steps=((transformer, TransformDirection.INVERSE),),
        core=transformer,
        route=OperationRoute.CHAINED,
    )

    with _network(False):
        grids = _grids_read(pipeline.runs, (), built=True)

    assert [grid.name for grid in grids] == ["us_nga_egm08_25.tif", "us_noaa_conus.tif"]


@pytest.mark.parametrize("network", [False, True])
def test_a_grid_proj_does_without_is_reported_where_it_is_installed(
    network: bool,
) -> None:
    """It supplies the shift where it covers a point, so it was read.

    One that is not installed is not reported, nor held against the
    transformation: PROJ runs without it.
    """
    pipeline = (
        "+proj=pipeline +step +proj=hgridshift "
        "+grids=@no_such_regional_grid.tif,@us_noaa_conus.tif "
        "+step +proj=vgridshift +grids=us_nga_egm08_25.tif +multiplier=1"
    )

    with _network(network):
        grids = _grids_read(_forwards(pipeline), (), built=True)

    assert [(grid.name, grid.available) for grid in grids] == [
        ("us_noaa_conus.tif", True),
        ("us_nga_egm08_25.tif", True),
    ]


@pytest.mark.parametrize(
    ("stated", "built", "available"),
    [
        pytest.param((), True, True, id="proj-built-the-pipeline"),
        pytest.param((), False, False, id="proj-has-not-built-it"),
        pytest.param(
            (_stated("no_such_grid.tif", available=True),),
            False,
            True,
            id="proj-says-it-can-have-the-file",
        ),
        pytest.param(
            (_stated("no_such_grid.tif"),),
            False,
            False,
            id="proj-says-it-cannot",
        ),
    ],
)
def test_with_the_network_a_file_not_on_disk_may_be_fetched(
    stated: tuple[GridUsage, ...], built: bool, available: bool
) -> None:
    """Its absence then proves nothing of a pipeline PROJ has built.

    Of one PROJ has not built, PROJ's word on the file is all there is.
    """
    pipeline = "proj=pipeline step proj=hgridshift grids=no_such_grid.tif"

    with _network(True):
        grids = _grids_read(_forwards(pipeline), stated, built=built)

    assert [(grid.name, grid.available) for grid in grids] == [
        ("no_such_grid.tif", available)
    ]


@pytest.mark.parametrize("network", [False, True])
def test_a_path_proj_opens_as_given_is_looked_for_there_and_never_fetched(
    network: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PROJ opens a path, absolute or from ``./`` or ``../``, as it is.

    It looks for it nowhere else, so a file there is found, wherever PROJ's
    data directories are; and it does not fetch it, so one that is not there
    is missing whether or not PROJ has built the pipeline.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / "here.json").write_text("{}", encoding="utf-8")
    pipeline = (
        "proj=pipeline step proj=tinshift file=./here.json "
        f"step proj=tinshift file={tmp_path / 'gone.json'} "
        "step proj=tinshift file=../nowhere.json"
    )

    with _network(network):
        grids = _grids_read(_forwards(pipeline), (), built=True)

    assert [(grid.name, grid.available) for grid in grids] == [
        ("./here.json", True),
        (str(tmp_path / "gone.json"), False),
        ("../nowhere.json", False),
    ]
    assert grids[0].full_name == str(tmp_path / "here.json")


def test_every_part_of_a_deformation_model_is_read(tmp_path: Path) -> None:
    """PROJ opens a part's grid only once a point falls in it, too late.

    So every grid the master file names is reported with it, and one that
    is not installed is missing before any coordinate is given. But for a
    part that displaces nothing, whose grid PROJ never opens.
    """
    master = tmp_path / "model.json"
    master.write_text(
        json.dumps(
            {
                "components": [
                    {"spatial_model": {"filename": "us_noaa_conus.tif"}},
                    {
                        "displacement_type": "none",
                        "spatial_model": {"filename": "never_opened.tif"},
                    },
                    {
                        "displacement_type": "horizontal",
                        "spatial_model": {"filename": "no_such_part.tif"},
                    },
                    {"spatial_model": {"filename": "us_noaa_conus.tif"}},
                    {"time_function": {"type": "constant"}},
                ]
            }
        ),
        encoding="utf-8",
    )
    pipeline = f"proj=pipeline step proj=defmodel model={master}"

    with _network(False):
        grids = _grids_read(_forwards(pipeline), (), built=True)

    assert [(grid.name, grid.available) for grid in grids] == [
        (str(master), True),
        ("us_noaa_conus.tif", True),
        ("no_such_part.tif", False),
    ]


def test_with_the_network_a_part_of_a_deformation_model_is_fetched_as_proj_db_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PROJ builds the model without its parts' grids, so that proves nothing.

    Here no grid is on disk but the master file. A part is available where
    proj.db names a download for it, and missing otherwise.
    """
    monkeypatch.setattr(
        "geodetic_engine.geodesy.transformation._grid_directories", lambda: ()
    )
    master = tmp_path / "model.json"
    master.write_text(
        json.dumps(
            {
                "components": [
                    {"spatial_model": {"filename": "us_noaa_conus.tif"}},
                    {"spatial_model": {"filename": "no_such_part.tif"}},
                ]
            }
        ),
        encoding="utf-8",
    )
    pipeline = f"proj=pipeline step proj=defmodel model={master}"

    with _network(True):
        grids = _grids_read(_forwards(pipeline), (), built=True)

    assert [(grid.name, grid.available) for grid in grids] == [
        (str(master), True),
        ("us_noaa_conus.tif", True),
        ("no_such_part.tif", False),
    ]
    assert grids[1].url == "https://cdn.proj.org/us_noaa_conus.tif"


def test_a_deformation_model_lists_its_parts_with_it() -> None:
    """New Zealand's, between NZGD2000 and ITRF2014."""
    candidates = available_operations("EPSG:4959", "EPSG:7789", allow_ballpark=False)
    model = next(
        candidate
        for candidate in candidates
        if any(grid.name.endswith(".json") for grid in candidate.grids)
    )
    master = Path(model.grids[0].full_name)
    parts = json.loads(master.read_text(encoding="utf-8"))["components"]

    assert [grid.name for grid in model.grids] == [
        master.name,
        *dict.fromkeys(
            part["spatial_model"]["filename"]
            for part in parts
            if part.get("displacement_type") != "none"
        ),
    ]
    assert model.usable == all(grid.available for grid in model.grids)


def test_where_the_pipeline_names_no_file_what_the_operations_state_stands() -> None:
    stated = (_stated("published.gsb"),)

    with _network(False):
        assert _grids_read(_forwards(None), stated, built=False) == stated


@pytest.mark.parametrize("network", [False, True])
@pytest.mark.parametrize("built", [False, True])
def test_a_pipeline_that_reads_only_grids_proj_does_without_needs_none(
    network: bool, built: bool
) -> None:
    """None is installed, nor known to proj.db: PROJ runs on without them.

    What the operations state is no more to the point than with any other
    pipeline: it is not held against the transformation either.
    """
    stated = (_stated("published.gsb"),)
    pipeline = (
        "proj=pipeline step proj=hgridshift grids=@no_such_grid.tif "
        "step proj=vgridshift grids=@no_such_geoid.tif,null multiplier=1"
    )

    with _network(network):
        assert _grids_read(_forwards(pipeline), stated, built=built) == ()


@pytest.mark.parametrize("network", [False, True])
def test_a_grid_proj_does_without_is_reported_where_proj_can_fetch_it(
    network: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With network access PROJ fetches a grid proj.db names a download for.

    Here no grid is on disk. PROJ describes a grid it does without by name
    alone, so where it comes from is proj.db's word. That PROJ built the
    pipeline says nothing of such a grid: it builds it without one.
    """
    monkeypatch.setattr(
        "geodetic_engine.geodesy.transformation._grid_directories", lambda: ()
    )
    pipeline = "proj=hgridshift grids=@no_such_grid.tif,@us_noaa_conus.tif"

    with _network(network):
        grids = _grids_read(_forwards(pipeline), (), built=True)

    if not network:
        assert grids == ()
        return
    [grid] = grids
    assert (grid.name, grid.available, grid.full_name) == (
        "us_noaa_conus.tif",
        True,
        "",
    )
    assert grid.url == "https://cdn.proj.org/us_noaa_conus.tif"
    assert grid.direct_download
    assert grid.open_license


@pytest.mark.parametrize("network", [False, True])
def test_a_grid_is_found_under_the_other_name_proj_db_gives_it(
    network: bool,
) -> None:
    """PROJ reads ``us_noaa_conus.tif`` for ``conus``, as proj.db says to."""
    pipeline = "proj=hgridshift grids=conus"
    assert Transformer.from_pipeline(pipeline).transform(-100, 40) != (-100, 40)

    with _network(network):
        [grid] = _grids_read(_forwards(pipeline), (), built=False)

    assert (grid.name, grid.available) == ("conus", True)
    assert Path(grid.full_name).name == "us_noaa_conus.tif"


def _run_without_grids(
    tmp_path: Path,
    script: str,
    *arguments: str,
    keeping: dict[str, str] | None = None,
) -> Any:
    """Run a script where PROJ has its database, no grid, and none to fetch.

    In a fresh interpreter: PROJ settles its user grid directory, where
    ``projsync`` and its network cache write, once per context.

    Args:
        tmp_path: Where to put what PROJ is pointed at.
        script: The Python source to run.
        *arguments: Its command line.
        keeping: Grids PROJ is to have all the same: the name to give each,
            and the installed grid to copy it from.

    Returns:
        What the script printed, read as JSON.
    """
    empty = tmp_path / "proj-no-grids"
    empty.mkdir()
    shutil.copy(installed_proj_db(), empty / "proj.db")
    for name, installed in (keeping or {}).items():
        shutil.copy(
            next(
                path
                for directory in pyproj.datadir.get_data_dir().split(os.pathsep)
                if (path := Path(directory) / installed).is_file()
            ),
            empty / name,
        )
    user = tmp_path / "proj-user"
    user.mkdir()
    environment = {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("PROJ_")
        },
        "PROJ_DATA": str(empty),
        "PROJ_NETWORK": "OFF",
        "PROJ_USER_WRITABLE_DIRECTORY": str(user),
    }

    result = subprocess.run(
        [sys.executable, "-c", script, *arguments],
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


# What a script prints of each candidate it lists.
_LISTED = (
    "{'usable': c.usable,\n"
    " 'grids': [(g.name, g.available) for g in c.grids],\n"
    " 'exports': [c.projjson, c.to_json_dict(), c.to_wkt()]}\n"
)


def test_the_missing_grid_of_a_candidate_of_one_fused_step_is_refused(
    tmp_path: Path,
) -> None:
    """No grid anywhere PROJ looks, and none to fetch.

    The candidate is listed, not usable, and with nothing to export: PROJ
    states a candidate it does not build in the axis order the CRSs declare.
    Asked for, by its codes or as the candidate listed, it is refused for
    the grid, which is named.
    """
    script = (
        "import json, sys, warnings\n"
        "from geodetic_engine.geodesy import (\n"
        "    MissingGridError, Transformation, available_operations)\n"
        f"{_NOT_THE_BEST_IS_AN_ERROR}"
        "source, target, operations = json.loads(sys.argv[1])\n"
        "listed = [c for c in available_operations(source, target)\n"
        "          if 'ED50 to ETRS89 (14) + Alicante height' in c.name]\n"
        "refused = []\n"
        "for operation in (operations, *listed):\n"
        "    try:\n"
        "        Transformation(source, target, operation=operation)\n"
        "    except MissingGridError as error:\n"
        "        refused.append(str(error))\n"
        "    else:\n"
        "        refused.append(None)\n"
        f"candidates = [{_LISTED}"
        "    for c in listed]\n"
        "print(json.dumps({'candidates': candidates, 'refused': refused}))\n"
    )

    found = _run_without_grids(tmp_path, script, json.dumps(FUSED))

    assert found["candidates"] == [
        {
            "usable": False,
            "grids": [["es_cat_icgc_100800401.tif", False]],
            "exports": ["", None, None],
        }
    ]
    assert len(found["refused"]) == 2
    for refusal in found["refused"]:
        assert "1 grid file(s) that are not installed" in (refusal or "")
        assert "es_cat_icgc_100800401.tif" in refusal


def test_a_grid_file_with_a_space_in_its_name_is_found(tmp_path: Path) -> None:
    """PROJ describes what it built with the quotes of a file name gone.

    Read from that description, ``my conus copy.tif`` is a grid named ``my``,
    which is not installed, and a transformation that runs was refused for
    it. PROJ's export of the pipeline keeps the quotes, both for grid
    validation and for replaying the reported pipeline (standalone or in a
    composed horizontal+vertical chain).
    """
    script = (
        "import json, warnings\n"
        "from pyproj import CRS, Transformer\n"
        "from pyproj.crs import CoordinateOperation\n"
        "from geodetic_engine.geodesy import (\n"
        "    CoordinateReferenceSystem, Transformation, combined)\n"
        "from geodetic_engine.geodesy._crs_tools import compound\n"
        "warnings.simplefilter('ignore')\n"
        "stated = CoordinateOperation.from_json_dict({\n"
        "    'type': 'Transformation',\n"
        "    'name': 'NAD27 to WGS 84 by a grid with a space in its name',\n"
        "    'source_crs': CRS.from_epsg(4267).to_json_dict(),\n"
        "    'target_crs': CRS.from_epsg(4326).to_json_dict(),\n"
        "    'method': {'name': 'NTv2',\n"
        "               'id': {'authority': 'EPSG', 'code': 9615}},\n"
        "    'parameters': [{\n"
        "        'name': 'Latitude and longitude difference file',\n"
        "        'value': 'my conus copy.tif',\n"
        "        'id': {'authority': 'EPSG', 'code': 8656}}]})\n"
        "found = Transformation('EPSG:4267', 'EPSG:4326', operation=stated)\n"
        "result = found.transform([(-95.0, 30.0)])\n"
        "replayed = Transformer.from_pipeline(result.pipeline).transform(-95.0, 30.0)\n"
        "wgs_egm = compound(\n"
        "    CoordinateReferenceSystem.from_user_input('EPSG:4326'),\n"
        "    CoordinateReferenceSystem.from_user_input('EPSG:3855'))\n"
        "nad27_3d = CRS.from_epsg(4267).to_3d()\n"
        "chained = Transformation(\n"
        "    nad27_3d, wgs_egm, operation=combined(stated, 'EPSG:3858'))\n"
        "chained_res = chained.transform([(-95.0, 30.0, 100.0)])\n"
        "chained_replayed = Transformer.from_pipeline(chained_res.pipeline).transform(\n"
        "    -95.0, 30.0, 100.0)\n"
        "print(json.dumps({\n"
        "    'grids': [(g.name, g.available) for g in found.grids],\n"
        "    'moved': result.coordinates[0],\n"
        "    'replayed': replayed,\n"
        "    'pipeline': result.pipeline,\n"
        "    'chained_moved': chained_res.coordinates[0],\n"
        "    'chained_replayed': chained_replayed,\n"
        "    'chained_pipeline': chained_res.pipeline}))\n"
    )

    found = _run_without_grids(
        tmp_path,
        script,
        keeping={
            "my conus copy.tif": "us_noaa_conus.tif",
            "us_nga_egm08_25.tif": "us_nga_egm08_25.tif",
        },
    )

    assert found["grids"] == [["my conus copy.tif", True]]
    assert 'grids="my conus copy.tif"' in found["pipeline"]
    assert found["moved"] == pytest.approx((-95.00020486, 30.00021830), abs=1e-8)
    assert found["replayed"] == pytest.approx(found["moved"], abs=1e-12)
    assert 'grids="my conus copy.tif"' in found["chained_pipeline"]
    assert found["chained_replayed"] == pytest.approx(found["chained_moved"], abs=1e-12)


@pytest.fixture(scope="module")
def grid_payloads() -> dict[str, str]:
    """The committed OSDU payloads that state grid-based operations."""
    with _PAYLOADS.open(encoding="utf-8") as stream:
        return {
            entry["case"]: entry["payload"]
            for entry in (json.loads(line) for line in stream if line.strip())
        }


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_a_stated_ntv2_operation_names_its_missing_grid(tmp_path: Path) -> None:
    """A stated operation is held to the missing-grid rule like a named one.

    PROJ cannot even build the pipeline without the grid, and reports that as
    a malformed step. Reporting *that* as "operation not available" would
    send the caller looking for another operation instead of for the grid.
    The grid is named as the file PROJ reads, which is the one to install,
    not as ``A66 National (13.09.01).gsb``, the name the payload states.

    Run in a fresh interpreter: PROJ keeps a grid it has opened in memory, so
    after any earlier test read this one the step would compile, and the
    refusal would come from looking for the file on disk instead.
    """
    script = (
        "import json, os, sys\n"
        "from geodetic_engine.geodesy import MissingGridError, Transformation\n"
        "payloads = {json.loads(line)['case']: json.loads(line)['payload']\n"
        "            for line in open(sys.argv[1])}\n"
        "try:\n"
        "    Transformation('EPSG:4202', 'EPSG:4283',\n"
        "                   operation=payloads['st_ntv2_grid'])\n"
        "except MissingGridError as error:\n"
        "    print(error)\n"
        "    sys.exit(0)\n"
        "sys.exit('not refused')\n"
    )
    empty = tmp_path / "proj-no-grids"
    empty.mkdir()
    shutil.copy(installed_proj_db(), empty / "proj.db")

    result = subprocess.run(
        [sys.executable, "-c", script, str(_PAYLOADS)],
        env={**os.environ, "PROJ_DATA": str(empty), "PROJ_NETWORK": "OFF"},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "needs 1 grid file(s)" in result.stdout
    assert "au_icsm_A66_National_13_09_01.tif" in result.stdout
    assert "A66 National (13.09.01).gsb" not in result.stdout


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_a_stated_ntv2_operation_compiled_from_cache_names_its_missing_grid(
    tmp_path: Path, grid_payloads: dict[str, str]
) -> None:
    """With the grid already in PROJ's memory, the disk check names the file.

    The step compiles because PROJ opened the grid earlier, so the refusal
    comes from checking the pipeline's own file on disk, under PROJ's name.
    """
    payload = grid_payloads["st_ntv2_grid"]
    Transformation("EPSG:4202", "EPSG:4283", operation=payload).transform(
        [(147.0, -35.0)]
    )

    with (
        _without_grids(tmp_path),
        pytest.raises(
            MissingGridError, match=r"au_icsm_A66_National_13_09_01\.tif"
        ) as raised,
    ):
        Transformation("EPSG:4202", "EPSG:4283", operation=payload)
    assert "needs 1 grid file(s)" in str(raised.value)


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_a_stated_nadcon_operation_names_its_missing_grid(
    tmp_path: Path, grid_payloads: dict[str, str]
) -> None:
    """A grid PROJ has already opened once still has to be on disk.

    PROJ keeps opened grids in memory, so after another test has read
    ``us_noaa_conus.tif`` the pipeline compiles without the file and would
    fail at the first coordinate. The rule is that the refusal comes at
    construction and names the grid.
    """
    Transformation("EPSG:4267", "EPSG:4269", operation=grid_payloads["st_nadcon_grid"])

    with (
        _without_grids(tmp_path),
        pytest.raises(MissingGridError, match="not installed") as raised,
    ):
        Transformation(
            "EPSG:4267", "EPSG:4269", operation=grid_payloads["st_nadcon_grid"]
        )
    message = str(raised.value)
    assert "conus.las" in message or "us_noaa_conus.tif" in message


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_a_bound_crs_grid_operation_names_its_missing_grid(tmp_path: Path) -> None:
    """The renamed-grid case, without the grid: refused, not run into the ground.

    The registry calls ``conus.las`` missing whether or not PROJ's
    ``us_noaa_conus.tif`` is installed, so the pipeline's own file is what
    has to be checked -- on disk, not merely compiled. And only that file is
    reported: the legacy names the pipeline does not read are not needed, so
    listing them would send the caller after files that would not help.
    """
    wgs84 = CRS.from_epsg(4326)
    nad83 = BoundCRS(
        CRS.from_epsg(4269), wgs84, CoordinateOperation.from_authority("EPSG", 1188)
    )
    nad27 = BoundCRS(
        CRS.from_epsg(4267), wgs84, CoordinateOperation.from_authority("EPSG", 15851)
    )
    Transformation(nad83, nad27).transform([(-95.0, 30.0)])

    with (
        _without_grids(tmp_path),
        pytest.raises(MissingGridError, match=r"us_noaa_conus\.tif") as raised,
    ):
        Transformation(nad83, nad27)
    message = str(raised.value)
    assert "needs 1 grid file(s)" in message
    assert "conus.las" not in message
    assert "conus.los" not in message


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_a_superseded_grid_filename_is_not_reported_missing() -> None:
    """A grid PROJ ships under a different name than the authority published.

    EPSG:15851 cites the NADCON pair ``conus.las``/``conus.los``, which PROJ
    no longer distributes; it reads the installed ``us_noaa_conus.tif``
    instead, resolved through proj.db's ``grid_alternatives``. Asked about
    the published names PROJ reports them missing, so believing it refuses a
    transformation PROJ performs perfectly well -- the missing-grid rule
    failing in the opposite direction to the one it exists to prevent. The
    grid reported is the file that is read.

    Built from stock EPSG codes rather than from a registry CRS, so the case
    stands on the official database alone.
    """
    wgs84 = CRS.from_epsg(4326)
    nad83 = BoundCRS(
        CRS.from_epsg(4269), wgs84, CoordinateOperation.from_authority("EPSG", 1188)
    )
    nad27 = BoundCRS(
        CRS.from_epsg(4267), wgs84, CoordinateOperation.from_authority("EPSG", 15851)
    )

    transformation = Transformation(nad83, nad27, allow_any_operation=True)

    (grid,) = transformation.grids
    assert grid.name == "us_noaa_conus.tif"
    assert grid.available
    assert Path(grid.full_name).name == "us_noaa_conus.tif"
    assert f"grids={grid.name}" in (
        transformation.transform([(-95.0, 30.0)]).pipeline or ""
    )


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_two_bound_crss_chain_without_being_told_which_operation() -> None:
    """Early binding applies when the withheld candidate is the declared one.

    Both CRSs name their own transformation to WGS 84, so the datum change is
    not ambiguous and must not be reported as such. PROJ chains them readily,
    but ``TransformerGroup`` withholds that one candidate as not instantiable
    over the ``conus.las`` the authority published, rather than the installed
    ``us_noaa_conus.tif`` it would read. Falling back to the candidate search
    there leaves early binding with nothing to apply.
    """
    wgs84 = CRS.from_epsg(4326)
    nad83 = BoundCRS(
        CRS.from_epsg(4269), wgs84, CoordinateOperation.from_authority("EPSG", 1188)
    )
    nad27 = BoundCRS(
        CRS.from_epsg(4267), wgs84, CoordinateOperation.from_authority("EPSG", 15851)
    )

    transformation = Transformation(nad83, nad27)

    assert transformation.operation.route == OperationRoute.BOUND
    assert transformation.operation.ballpark is False
    result = transformation.transform([(-95.0, 30.0)])
    assert "us_noaa_conus.tif" in (result.pipeline or "")
    assert result.coordinates[0] == pytest.approx((-94.99979514, 29.99978169), abs=1e-8)


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_a_candidate_withheld_over_a_published_grid_name_is_usable() -> None:
    """The candidate of the test above is listed as the operation that runs.

    Judged on the ``conus.las`` it states, it was listed as unusable for a
    missing grid. Its grid is ``us_noaa_conus.tif``, the file its pipeline
    reads, and it is described from what PROJ builds for the pair, so it can
    be given as ``operation=`` like any other candidate.
    """
    wgs84 = CRS.from_epsg(4326)
    nad83 = BoundCRS(
        CRS.from_epsg(4269), wgs84, CoordinateOperation.from_authority("EPSG", 1188)
    )
    nad27 = BoundCRS(
        CRS.from_epsg(4267), wgs84, CoordinateOperation.from_authority("EPSG", 15851)
    )

    (candidate,) = available_operations(nad83, nad27)

    assert candidate.usable
    assert [(grid.name, grid.available) for grid in candidate.grids] == [
        ("us_noaa_conus.tif", True)
    ]
    assert candidate.references == ("EPSG:1188", "EPSG:15851")
    assert [step.method_name for step in candidate.steps] == [
        "Geocentric translations (geog2D domain)",
        "Inverse of NADCON",
    ]
    named = Transformation(nad83, nad27, operation=candidate)
    assert named.operation.route == OperationRoute.TRANSFORMER_GROUP
    assert (
        named.transform([(-95.0, 30.0)]).coordinates
        == Transformation(nad83, nad27).transform([(-95.0, 30.0)]).coordinates
    )


@pytest.mark.parametrize(
    "base",
    [
        pytest.param(4267, id="geographic"),
        pytest.param(26715, id="projected"),
    ],
)
def test_multi_candidate_bound_crs_with_renamed_grid_recovers_all_usable(
    base: int,
) -> None:
    """Every working candidate of a bound CRS with a renamed grid is usable.

    PROJ withholds every candidate from NAD27, bound by EPSG:15851, to
    NAD83(HARN) over the grid names the CRS states, and asked for the pair
    outright it builds none, having several. With the operation of the CRS
    restated by the file PROJ reads for it, every working candidate is built,
    reported with its grids, and accepted as ``operation=``. So it is where
    the CRS bound is projected, whose operation is between its base
    geographic CRS and WGS 84.

    pyproj warns that the best candidate is not available wherever one is
    withheld, which says nothing of the others. That warning is an error
    here, as it is where a caller has warnings raised.
    """
    nad27 = BoundCRS(
        CRS.from_epsg(base),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", 15851),
    )
    point = (-95.0, 30.0) if base == 4267 else (307000.0, 3320000.0)

    with warnings.catch_warnings():
        warnings.filterwarnings("error", message=_NOT_THE_BEST)
        candidates = available_operations(nad27, "EPSG:4152", authority="EPSG")
        usable = [candidate for candidate in candidates if candidate.usable]
        applied = [
            Transformation(nad27, "EPSG:4152", operation=candidate).transform([point])
            for candidate in usable
        ]

    assert {candidate.references[-1] for candidate in usable} >= {
        "EPSG:1580",
        "EPSG:1900",
        "EPSG:1901",
    }
    for candidate, result in zip(usable, applied, strict=True):
        assert "EPSG:15851" in candidate.references
        assert "NADCON" in [step.method_name for step in candidate.steps]
        assert [(grid.name, grid.available) for grid in candidate.grids] == [
            ("us_noaa_conus.tif", True)
        ]
        assert [grid.name for grid in result.grids] == ["us_noaa_conus.tif"]
        assert result.pipeline is not None
        assert Transformer.from_pipeline(result.pipeline).transform(
            *point
        ) == pytest.approx(result.coordinates[0], abs=1e-9)


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_a_bound_part_of_a_compound_crs_is_restated_too() -> None:
    """NAD27 bound by EPSG:15851 with a height, to NAD83(HARN) with the same."""
    nad27 = BoundCRS(
        CRS.from_epsg(4267),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", 15851),
    )
    source = CompoundCRS("NAD27 + NAVD88 height", [nad27, CRS.from_epsg(5703)])
    target = "EPSG:4152+5703"

    candidates = available_operations(
        source, target, authority="EPSG", allow_ballpark=False
    )

    assert len(candidates) >= 3
    for candidate in candidates:
        assert candidate.usable, candidate.name
        assert [(grid.name, grid.available) for grid in candidate.grids] == [
            ("us_noaa_conus.tif", True)
        ]
    by_helmert = next(c for c in candidates if "EPSG:1580" in c.references)
    applied = Transformation(source, target, operation=by_helmert)
    assert applied.transform([(-95.0, 30.0, 10.0)]).coordinates[0] == pytest.approx(
        (-95.00020486, 30.00021830, 10.0), abs=1e-8
    )


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_a_candidate_reading_two_renamed_grids_is_listed_with_both() -> None:
    """One the bound CRS states by its published name, one PROJ substituted."""
    agd66 = BoundCRS(
        CRS.from_epsg(4202),
        CRS.from_epsg(4283),
        CoordinateOperation.from_authority("EPSG", 1803),
    )

    candidates = available_operations(agd66, "EPSG:4326", authority="EPSG")

    with_both_grids = next(c for c in candidates if "GDA94 to WGS 84 (3)" in c.name)
    assert with_both_grids.usable
    assert [(grid.name, grid.available) for grid in with_both_grids.grids] == [
        ("au_icsm_A66_National_13_09_01.tif", True),
        ("au_icsm_GDA94_GDA2020_conformal_and_distortion.tif", True),
    ]


def test_a_candidate_of_an_authority_proj_does_not_prefer_is_accepted() -> None:
    """Listed by default, so it is found when asked for.

    Between two EPSG CRSs PROJ prefers EPSG's operations, and offers ESRI's
    only when every authority is searched, as ``available_operations`` does.
    """
    candidates = available_operations("EPSG:4230", "EPSG:32631")
    esri = next(
        candidate
        for candidate in candidates
        if candidate.usable
        and any(step.auth_name == "ESRI" for step in candidate.steps)
        and not candidate.grids
    )

    applied = Transformation("EPSG:4230", "EPSG:32631", operation=esri)

    assert applied.operation.route == OperationRoute.TRANSFORMER_GROUP
    assert applied.operation.requested == " + ".join(esri.references)
    assert applied.transform([(3.0, 52.0)]).count == 1


@pytest.mark.filterwarnings("ignore:Best transformation is not available.*:UserWarning")
def test_the_export_of_a_withheld_candidate_takes_longitude_first() -> None:
    """What is exported is what PROJ built, in the xy order of the values.

    PROJ states a candidate it withholds in the axis order its CRSs declare,
    latitude first for NAD27 and WGS 84. Read back, that would take the
    longitude of a point for its latitude.
    """
    nad27 = BoundCRS(
        CRS.from_epsg(4267),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", 15851),
    )

    (candidate,) = available_operations(nad27, "EPSG:4326")

    assert candidate.usable
    assert candidate.authority_code == "EPSG:15851"
    exported = candidate.to_json_dict()
    assert exported is not None
    replayed = Transformer.from_pipeline(json.dumps(exported)).transform(-95.0, 30.0)
    applied = Transformation(nad27, "EPSG:4326", operation=candidate).transform(
        [(-95.0, 30.0)]
    )
    assert replayed == pytest.approx(applied.coordinates[0], abs=1e-12)
    assert replayed == pytest.approx((-95.00020486, 30.00021830), abs=1e-8)


def test_a_withheld_candidate_whose_file_is_missing_is_not_usable(
    tmp_path: Path,
) -> None:
    """Its grid is the file its pipeline reads, which is not there either.

    What is missing is named as PROJ reads it, not as the authority published
    it, and nothing is exported for a candidate PROJ does not build. Both CRSs
    declare their operation, so the transformation is refused for the grid
    whether the candidate is asked for or not, not as an ambiguous datum
    change.
    """
    script = (
        "import json, warnings\n"
        "from pyproj import CRS\n"
        "from pyproj.crs import CoordinateOperation\n"
        "from pyproj.crs.crs import BoundCRS\n"
        "from geodetic_engine.geodesy import (\n"
        "    MissingGridError, Transformation, available_operations)\n"
        f"{_NOT_THE_BEST_IS_AN_ERROR}"
        "wgs84 = CRS.from_epsg(4326)\n"
        "nad83 = BoundCRS(CRS.from_epsg(4269), wgs84,\n"
        "                 CoordinateOperation.from_authority('EPSG', 1188))\n"
        "nad27 = BoundCRS(CRS.from_epsg(4267), wgs84,\n"
        "                 CoordinateOperation.from_authority('EPSG', 15851))\n"
        "listed = available_operations(nad83, nad27)\n"
        "refused = []\n"
        "for operation in (None, *listed):\n"
        "    try:\n"
        "        Transformation(nad83, nad27, operation=operation)\n"
        "    except MissingGridError as error:\n"
        "        refused.append(str(error))\n"
        f"print(json.dumps({{'listed': [{_LISTED}"
        "    for c in listed], 'refused': refused}))\n"
    )

    found = _run_without_grids(tmp_path, script)

    assert found["listed"] == [
        {
            "usable": False,
            "grids": [["us_noaa_conus.tif", False]],
            "exports": ["", None, None],
        }
    ]
    assert len(found["refused"]) == 2
    for refusal in found["refused"]:
        assert "needs 1 grid file(s) that are not installed" in refusal
        assert "us_noaa_conus.tif" in refusal
        assert "conus.las" not in refusal


def test_a_candidate_whose_grid_is_missing_does_not_stop_the_others(
    tmp_path: Path,
) -> None:
    """Those PROJ builds by the names of their files are listed beside it.

    AGD66 bound by EPSG:1803 states its grid as the authority published it,
    so PROJ withholds every candidate to WGS 84. Its file is installed; that
    of the grid one candidate reads from GDA94 on is not. pyproj warns that
    the best candidate is not available wherever one is withheld, and with
    warnings raised as errors that stopped the listing of the ones that are.
    """
    script = (
        "import json, warnings\n"
        "from pyproj import CRS\n"
        "from pyproj.crs import CoordinateOperation\n"
        "from pyproj.crs.crs import BoundCRS\n"
        "from geodetic_engine.geodesy import (\n"
        "    MissingGridError, Transformation, available_operations)\n"
        f"{_NOT_THE_BEST_IS_AN_ERROR}"
        "agd66 = BoundCRS(CRS.from_epsg(4202), CRS.from_epsg(4283),\n"
        "                 CoordinateOperation.from_authority('EPSG', 1803))\n"
        "listed = available_operations(\n"
        "    agd66, 'EPSG:4326', authority='EPSG', allow_ballpark=False)\n"
        "found = {}\n"
        "for candidate in listed:\n"
        "    try:\n"
        "        Transformation(agd66, 'EPSG:4326', operation=candidate)\n"
        "    except MissingGridError as error:\n"
        "        outcome = str(error)\n"
        "    else:\n"
        "        outcome = 'applied'\n"
        "    found[candidate.references[-1]] = {\n"
        "        'usable': candidate.usable,\n"
        "        'grids': [(g.name, g.available) for g in candidate.grids],\n"
        "        'outcome': outcome}\n"
        "print(json.dumps(found))\n"
    )
    installed = "au_icsm_A66_National_13_09_01.tif"
    missing = "au_icsm_GDA94_GDA2020_conformal_and_distortion.tif"

    found = _run_without_grids(tmp_path, script, keeping={installed: installed})

    refused = found.pop("EPSG:9689")
    assert refused["usable"] is False
    assert refused["grids"] == [[installed, True], [missing, False]]
    assert "needs 1 grid file(s) that are not installed" in refused["outcome"]
    assert missing in refused["outcome"]
    assert {"EPSG:1150", "EPSG:9688"} <= set(found)
    for code in ("EPSG:1150", "EPSG:9688"):
        assert found[code] == {
            "usable": True,
            "grids": [[installed, True]],
            "outcome": "applied",
        }


def test_a_bound_crs_to_a_datum_proj_has_several_candidates_for_is_ambiguous() -> None:
    """PROJ then chooses by coordinate and describes none, so none is confirmed.

    The CRS declares its operation to WGS 84 only; the one from there to
    OSGB36 is still the caller's to name.
    """
    ed50 = BoundCRS(
        CRS.from_epsg(4230),
        CRS.from_epsg(4326),
        CoordinateOperation.from_authority("EPSG", 1133),
    )

    with pytest.raises(AmbiguousOperationError):
        Transformation(ed50, "EPSG:4277")


@contextmanager
def _without_grids(tmp_path: Path) -> Generator[None]:
    """Point PROJ at a directory holding proj.db but no grid files.

    The database has to come along or no CRS could be resolved at all, which
    would test something else entirely.
    """
    empty = tmp_path / "proj-no-grids"
    empty.mkdir()
    shutil.copy(installed_proj_db(), empty / "proj.db")

    previous_env = os.environ.get("PROJ_DATA")
    previous_dir = pyproj.datadir.get_data_dir()
    os.environ["PROJ_DATA"] = str(empty)
    pyproj.datadir.set_data_dir(str(empty))
    try:
        yield
    finally:
        pyproj.datadir.set_data_dir(previous_dir)
        if previous_env is None:
            os.environ.pop("PROJ_DATA", None)
        else:
            os.environ["PROJ_DATA"] = previous_env
