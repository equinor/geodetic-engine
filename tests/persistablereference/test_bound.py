"""A CRS bound to a transformation: the catalogue's record by the pair, or generated.

The catalogue here is built from records of the official OSDU catalogue, so
the strings looked up are the ones OSDU publishes, byte for byte. Generated
payloads are checked against a database that records no references, where
nothing is published to come first.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from pyproj.crs import CoordinateOperation

from geodetic_engine._referencing.helmert import collapse_concatenated
from geodetic_engine.geodesy import Transformation
from geodetic_engine.osdudb.build import build
from geodetic_engine.osdudb.catalog import OsduCatalog
from geodetic_engine.osdudb.config import OsduBuildConfig
from geodetic_engine.persistablereference import (
    BindingError,
    CatalogDatabaseError,
    Kind,
    bound_persistable_reference,
    bound_persistable_reference_from_catalog,
)
from geodetic_engine.persistablereference import bound as bound_module
from geodetic_engine.persistablereference import stored as stored_module
from geodetic_engine.projdb.schema import (
    BOUND_CRS_TABLE,
    IDENTIFIER_TABLE,
    LEGACY_IDENTIFIER_TABLE,
    PERSISTABLE_REFERENCE_TABLE,
)
from tests.support import installed_proj_db, reading_proj_data

CATALOGUE = (
    Path(__file__).resolve().parents[2]
    / "catalogs/osdu/CRS_CT_osdu_official_crs_catalog.json"
)
CRS_ENTITY = "reference-data--CoordinateReferenceSystem"
CT_ENTITY = "reference-data--CoordinateTransformation"
BOUND_ID = f"{CRS_ENTITY}:BoundProjected:EPSG::23031_EPSG::1612"
# The digest the issue gives for the catalogue's string of BOUND_ID.
BOUND_SHA256 = "e0e967a91b12a01c5dc8a60a20952129a24bab986e1a001c8f215fc6d028e662"
# Each bound record with the transformation record its hub is read from, and
# the CRS record whose id names the CRS bound.
RECORDS = frozenset(
    {
        "BoundProjected:EPSG::23031_EPSG::1612",
        "EPSG::1612",
        "Projected:EPSG::23031",
        # A chain, which the BOUNDCRS proj.db stores has collapsed codeless.
        "BoundProjected:EPSG::23032_EPSG::8047",
        "EPSG::8047",
        "BoundGeographic2D:EPSG::4160_EPSG::8517",
        "EPSG::8517",
    }
)


@pytest.fixture(scope="module")
def official(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A proj.db built from a few records of the official OSDU catalogue."""
    directory = tmp_path_factory.mktemp("official")
    document = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    records = [
        record
        for record in document["ReferenceData"]
        if record.get("data", {}).get("ID") in RECORDS
    ]
    assert len(records) == len(RECORDS)
    catalogue = directory / "CRS_CT.json"
    catalogue.write_text(
        json.dumps({"kind": document["kind"], "ReferenceData": records}),
        encoding="utf-8",
    )
    database = directory / "proj_data" / "proj.db"
    report = build(
        OsduBuildConfig(
            catalog=catalogue, output_db=database, base_proj_db=installed_proj_db()
        ),
        catalog=OsduCatalog.from_file(catalogue),
    )
    assert report.status == "passed"
    return database


@pytest.fixture
def stock() -> Path:
    """A database that records no persistable references."""
    return installed_proj_db()


@pytest.mark.parametrize(
    ("crs", "transformation"),
    [
        ("EPSG:23031", "EPSG:1612"),
        ("epsg:23031", "EPSG:1612"),
        # One code to PROJ, which would generate for it, so one code here.
        ("EPSG:023031", "EPSG:01612"),
        (
            f"opendes:{CRS_ENTITY}:Projected:EPSG::23031:",
            f"opendes:{CT_ENTITY}:EPSG::1612:",
        ),
        (f"{CRS_ENTITY}:Projected:EPSG::23031", f"{CT_ENTITY}:EPSG::1612"),
        ("Projected:EPSG::23031", "EPSG::1612"),
    ],
)
def test_the_catalogues_string_is_returned_byte_for_byte(
    official: Path, crs: str, transformation: str
) -> None:
    reference = bound_persistable_reference(crs, transformation, database=official)
    stated = reference.persistable_reference
    assert hashlib.sha256(stated.encode()).hexdigest() == BOUND_SHA256
    assert reference.record is not None
    assert reference.record.identifier == BOUND_ID
    assert not reference.is_generated
    assert repr(reference) == (
        f"BoundPersistableReference(record={BOUND_ID!r}, generated=False)"
    )
    found = bound_persistable_reference_from_catalog(
        crs, transformation, database=official
    )
    assert found == reference.record


def test_a_published_chain_is_found_by_the_pair_it_binds(official: Path) -> None:
    """Its stored BOUNDCRS no longer names the chain, the record does."""
    found = bound_persistable_reference_from_catalog(
        "EPSG:23032", "EPSG:8047", database=official
    )
    assert found is not None
    assert found.identifier == f"{CRS_ENTITY}:BoundProjected:EPSG::23032_EPSG::8047"
    published = bound_persistable_reference("EPSG:4160", "EPSG:8517", database=official)
    assert "compoundCT" in json.loads(published.persistable_reference)


def test_an_unpublished_pair_is_generated_and_transforms_as_the_pair_does(
    official: Path,
) -> None:
    reference = bound_persistable_reference(
        "EPSG:23029", "EPSG:1612", database=official
    )
    assert reference.record is None
    assert repr(reference) == "BoundPersistableReference(record=None, generated=True)"
    stated = json.loads(reference.persistable_reference)
    assert stated["type"] == Kind.EARLY_BOUND_CRS.value
    assert "authCode" not in stated
    assert "ver" not in stated
    points = ((800000.0, 7000000.0), (850000.0, 7100000.0))
    expected = Transformation("EPSG:23029", "EPSG:4326", operation="EPSG:1612")
    actual = Transformation(reference.persistable_reference, "EPSG:4326")
    assert actual.transform(points).coordinates == pytest.approx(
        expected.transform(points).coordinates, abs=1e-12
    )


def test_either_kind_is_laid_out_for_reading(official: Path) -> None:
    published = bound_persistable_reference(
        "EPSG:23031", "EPSG:1612", database=official
    )
    assert published.record is not None
    assert published.pretty(wkt=True) == published.record.pretty(wkt=True)
    generated = bound_persistable_reference(
        "EPSG:23029", "EPSG:1612", database=official
    )
    laid_out = generated.pretty(indent=4)
    assert json.loads(laid_out) == json.loads(generated.persistable_reference)
    assert laid_out.splitlines()[1].startswith('    "type": "EBC"')
    assert '      PROJCS["ED_1950_UTM_Zone_29N",' in (
        generated.pretty(wkt=True).splitlines()
    )


def test_a_transformation_from_another_datum_is_refused_naming_both(
    official: Path,
) -> None:
    with pytest.raises(BindingError) as refused:
        bound_persistable_reference("EPSG:23031", "EPSG:1149", database=official)
    assert "EPSG:1149 transforms from ETRS89" in str(refused.value)
    assert "ED50 / UTM zone 31N is on ED50" in str(refused.value)


def test_a_transformation_stated_from_the_hub_is_refused(stock: Path) -> None:
    with pytest.raises(BindingError, match="is stated from WGS 84 to GDA2020"):
        bound_persistable_reference("EPSG:7856", "EPSG:9690", database=stock)


def test_a_chain_is_collapsed_into_the_one_step_a_bound_crs_carries(
    stock: Path,
) -> None:
    reference = bound_persistable_reference("EPSG:4160", "EPSG:8517", database=stock)
    assert reference.is_generated
    stated = json.loads(reference.persistable_reference)
    assert "compoundCT" not in stated
    assert stated["singleCT"]["name"].endswith("(collapsed to a single step)")
    assert reference.parse().to_crs().is_bound


def test_a_chain_that_does_not_collapse_is_refused(stock: Path) -> None:
    """MGI (Ferro) to WGS 84 (2) starts with a longitude rotation."""
    with pytest.raises(BindingError, match=r"cannot bind EPSG:3896 .* Helmert"):
        bound_persistable_reference("EPSG:4805", "EPSG:3896", database=stock)


def test_a_conversion_is_not_a_transformation(stock: Path) -> None:
    with pytest.raises(BindingError, match="not a transformation"):
        bound_persistable_reference("EPSG:23031", "EPSG:16031", database=stock)


@pytest.mark.parametrize("crs", [BOUND_ID, "OSDU:023031023"], ids=["id", "code"])
def test_a_bound_crs_is_not_bound_again(official: Path, crs: str) -> None:
    """PROJ unwraps a bound CRS's code, so the database's definition is asked."""
    with pytest.raises(BindingError, match="bound CRS already, binding EPSG:1612"):
        reading_proj_data(
            official.parent,
            lambda: bound_persistable_reference(crs, "EPSG:1613", database=official),
        )


@pytest.mark.parametrize(
    ("crs", "transformation", "message"),
    [
        (f"{CT_ENTITY}:EPSG::1612", "EPSG:1612", "not of a CRS"),
        ("EPSG:23031", f"{CRS_ENTITY}:Projected:EPSG::23031", "not of a coordinate"),
        (f"{CRS_ENTITY}:Projected:EPSG::99999", "EPSG:1612", "nor an OSDU id"),
        ("EPSG:23031", "EPSG:99999", "names no coordinate operation"),
    ],
)
def test_what_names_nothing_to_bind_is_a_value_error(
    official: Path, crs: str, transformation: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        bound_persistable_reference(crs, transformation, database=official)


def test_a_database_with_no_references_publishes_nothing(stock: Path) -> None:
    assert (
        bound_persistable_reference_from_catalog(
            "EPSG:23031", "EPSG:1612", database=stock
        )
        is None
    )


def test_a_database_built_before_pairs_were_recorded_says_to_rebuild(
    official: Path, tmp_path: Path
) -> None:
    """Generating there instead would hand out a string the catalogue does not."""
    outdated = _altered(official, tmp_path, f"DROP TABLE {BOUND_CRS_TABLE}")
    with pytest.raises(CatalogDatabaseError, match="3 bound CRS record"):
        bound_persistable_reference("EPSG:23031", "EPSG:1612", database=outdated)


def test_a_database_built_before_ids_were_recorded_says_to_rebuild(
    official: Path, tmp_path: Path
) -> None:
    """Its bound CRSs are there, but nothing it records can tell what they bind."""
    outdated = _altered(
        official,
        tmp_path,
        f"DROP TABLE {BOUND_CRS_TABLE}",
        f"DROP VIEW {PERSISTABLE_REFERENCE_TABLE}_view",
        f"DROP TABLE {PERSISTABLE_REFERENCE_TABLE}",
        f"DROP TABLE {IDENTIFIER_TABLE}",
    )
    with pytest.raises(
        CatalogDatabaseError, match="built before OSDU ids were recorded"
    ):
        bound_persistable_reference("EPSG:23031", "EPSG:1612", database=outdated)


def test_an_authority_is_matched_in_any_case_unicode_has(
    official: Path, tmp_path: Path
) -> None:
    """SQLite's NOCASE folds ASCII alone, so it would miss this one."""
    altered = _altered(
        official,
        tmp_path,
        f"UPDATE {BOUND_CRS_TABLE} SET base_crs_auth_name = 'EPSGÉ' "
        f"WHERE identifier = '{BOUND_ID}'",
    )
    found = bound_persistable_reference_from_catalog(
        "epsgé:23031", "EPSG:1612", database=altered
    )
    assert found is not None
    assert found.identifier == BOUND_ID


def _altered(database: Path, directory: Path, *statements: str) -> Path:
    """A copy of a built database, changed by the statements given."""
    altered = directory / "proj.db"
    shutil.copyfile(database, altered)
    with closing(sqlite3.connect(altered)) as connection, connection:
        for statement in statements:
            connection.execute(statement)
    return altered


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        (
            f"DELETE FROM {PERSISTABLE_REFERENCE_TABLE} "
            f"WHERE identifier = '{BOUND_ID}'",
            "no persistable reference for it",
        ),
        (
            f"DROP TABLE {PERSISTABLE_REFERENCE_TABLE}",
            "records no persistable references",
        ),
    ],
    ids=["none-for-the-record", "none-recorded"],
)
def test_a_published_pair_without_its_reference_is_not_generated_for(
    official: Path, tmp_path: Path, statement: str, message: str
) -> None:
    """The catalogue binds the pair, so a generated string would not be its own."""
    altered = _altered(official, tmp_path, statement)
    with pytest.raises(CatalogDatabaseError, match=message):
        bound_persistable_reference("EPSG:23031", "EPSG:1612", database=altered)


def test_an_inactive_record_does_not_speak_for_an_active_one(
    official: Path, tmp_path: Path
) -> None:
    """An active record publishing no early bound reference is not passed over."""
    other = f"{CRS_ENTITY}:BoundProjected:EPSG::23032_EPSG::8047"
    altered = _altered(
        official,
        tmp_path,
        # Two records binding one pair: an inactive one publishing an EBC,
        # and the active one publishing an LBC.
        f"UPDATE {BOUND_CRS_TABLE} SET base_crs_code = '23031', "
        f"transformation_code = '1612' WHERE identifier = '{other}'",
        f"UPDATE {IDENTIFIER_TABLE} SET deprecated = 1 WHERE identifier = '{other}'",
        f"UPDATE {PERSISTABLE_REFERENCE_TABLE} SET kind = 'LBC' "
        f"WHERE identifier = '{BOUND_ID}'",
    )
    with pytest.raises(CatalogDatabaseError, match="not early bound"):
        bound_persistable_reference("EPSG:23031", "EPSG:1612", database=altered)


@pytest.mark.parametrize(
    "crs", ["EPSG:23029", f"{CRS_ENTITY}:Projected:EPSG::23029"], ids=["code", "id"]
)
def test_a_database_that_cannot_be_read_is_not_taken_for_an_empty_one(
    tmp_path: Path, crs: str
) -> None:
    corrupt = tmp_path / "proj.db"
    corrupt.write_bytes(b"not a database " * 64)
    with pytest.raises(CatalogDatabaseError, match="cannot be read"):
        bound_persistable_reference(crs, "EPSG:1612", database=corrupt)


def test_a_database_that_is_not_there_is_not_taken_for_an_empty_one(
    tmp_path: Path,
) -> None:
    """Generating would hand out a string where the catalogue may publish one."""
    with pytest.raises(FileNotFoundError, match=r"is not a proj\.db file"):
        bound_persistable_reference(
            "EPSG:23031", "EPSG:1612", database=tmp_path / "proj.db"
        )


def test_an_id_is_resolved_from_the_former_identifier_table_too(
    tmp_path: Path,
) -> None:
    """As geodesy resolves one, from a database built before the table's rename."""
    legacy = tmp_path / "proj.db"
    shutil.copyfile(installed_proj_db(), legacy)
    with closing(sqlite3.connect(legacy)) as connection, connection:
        connection.execute(
            f"CREATE TABLE {LEGACY_IDENTIFIER_TABLE} (scheme, identifier, "
            "table_name, auth_name, code, deprecated, source)"
        )
        connection.execute(
            f"INSERT INTO {LEGACY_IDENTIFIER_TABLE} VALUES "
            "('OSDU', ?, 'projected_crs', 'EPSG', 23029, 0, NULL)",
            (f"{CRS_ENTITY}:Projected:EPSG::23029",),
        )
    reference = bound_persistable_reference(
        f"{CRS_ENTITY}:Projected:EPSG::23029", "EPSG:1612", database=legacy
    )
    assert reference.is_generated
    assert json.loads(reference.persistable_reference)["name"] == "ED50 / UTM zone 29N"


def test_a_database_replaced_while_it_is_read_is_read_again(
    official: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else the pair is looked up where the bound records were never counted."""
    current = tmp_path / "current" / "proj.db"
    current.parent.mkdir()
    shutil.copyfile(official, current)
    outdated = _altered(official, tmp_path, f"DROP TABLE {BOUND_CRS_TABLE}")
    counted = stored_module.unpaired_bound_records

    def then_replaced(scheme: str, found: object) -> tuple[str, ...]:
        answer = counted(scheme, found)  # type: ignore[arg-type]
        if outdated.exists():
            os.replace(outdated, current)
        return answer

    monkeypatch.setattr(stored_module, "unpaired_bound_records", then_replaced)
    with pytest.raises(CatalogDatabaseError, match="3 bound CRS record"):
        bound_persistable_reference("EPSG:23031", "EPSG:1612", database=current)


def test_a_database_replaced_before_the_pair_is_bound_is_read_again(
    official: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else the lookup of one database is bound with the definitions of another."""
    directory = tmp_path / "proj_data"
    directory.mkdir()
    current = directory / "proj.db"
    shutil.copyfile(installed_proj_db(), current)
    publishing = tmp_path / "publishing.db"
    shutil.copyfile(official, publishing)
    looked_up = bound_module._bound_lookup

    def then_replaced(
        crs: str, transformation: str, database: Path | None
    ) -> stored_module._BoundLookup:
        answer = looked_up(crs, transformation, database)
        if publishing.exists():
            os.replace(publishing, current)
        return answer

    monkeypatch.setattr(bound_module, "_bound_lookup", then_replaced)
    reference = reading_proj_data(
        directory, lambda: bound_persistable_reference("EPSG:23031", "EPSG:1612")
    )
    assert reference.record is not None
    assert reference.record.identifier == BOUND_ID


def test_a_binding_that_fails_once_its_database_is_replaced_is_tried_again(
    official: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the first lookup resolved may name nothing in the replacement."""
    directory = tmp_path / "proj_data"
    directory.mkdir()
    current = directory / "proj.db"
    shutil.copyfile(installed_proj_db(), current)
    publishing = tmp_path / "publishing.db"
    shutil.copyfile(official, publishing)
    looked_up = bound_module._bound_lookup

    def then_replaced(
        crs: str, transformation: str, database: Path | None
    ) -> stored_module._BoundLookup:
        answer = looked_up(crs, transformation, database)
        if not publishing.exists():
            return answer
        os.replace(publishing, current)
        # As an OSDU id resolved to a CRS only the earlier database defines.
        return stored_module._BoundLookup(
            reference=None, base=("EPSG", "999999"), operation=answer.operation
        )

    monkeypatch.setattr(bound_module, "_bound_lookup", then_replaced)
    reference = reading_proj_data(
        directory, lambda: bound_persistable_reference("EPSG:23031", "EPSG:1612")
    )
    assert reference.record is not None
    assert reference.record.identifier == BOUND_ID


def test_a_database_replaced_on_every_read_is_not_answered_for(
    official: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = tmp_path / "proj.db"
    shutil.copyfile(official, current)
    counted = stored_module.unpaired_bound_records
    reads: list[int] = []

    def then_touched(scheme: str, found: object) -> tuple[str, ...]:
        answer = counted(scheme, found)  # type: ignore[arg-type]
        reads.append(len(reads))
        # A second apart: file systems keep times to different resolutions.
        stamp = (1_600_000_000 + len(reads)) * 1_000_000_000
        os.utime(current, ns=(stamp, stamp))
        return answer

    monkeypatch.setattr(stored_module, "unpaired_bound_records", then_touched)
    with pytest.raises(CatalogDatabaseError, match="replaced each of the 3 times"):
        bound_persistable_reference("EPSG:23031", "EPSG:1612", database=current)
    assert len(reads) == 3


def test_a_generated_reference_takes_an_authority_in_any_case(stock: Path) -> None:
    """PROJ looks an operation up under the authority exactly as it is given."""
    registered = bound_persistable_reference(
        "IGNF:MOP90G", "IGNF:TSG1003_MOP90G_TO_RGPFG", database=stock
    )
    respelled = bound_persistable_reference(
        "ignf:MOP90G", "Ignf:TSG1003_MOP90G_TO_RGPFG", database=stock
    )
    assert respelled.is_generated
    assert respelled.persistable_reference == registered.persistable_reference


def test_a_generated_chain_is_collapsed_and_verified_once(
    stock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def counted(operation: CoordinateOperation) -> CoordinateOperation:
        calls.append(operation.name)
        return collapse_concatenated(operation)

    bound_module._forget_generated()
    monkeypatch.setattr(bound_module, "collapse_concatenated", counted)
    first = bound_persistable_reference("EPSG:4160", "EPSG:8517", database=stock)
    again = bound_persistable_reference("EPSG:4160", "EPSG:8517", database=stock)
    # Kept as PROJ spells the pair, not as the caller did.
    respelled = bound_persistable_reference("epsg:4160", "Epsg:8517", database=stock)
    assert again.persistable_reference == first.persistable_reference
    assert respelled.persistable_reference == first.persistable_reference
    assert calls == ["Chos Malal 1914 to WGS 84 (1)"]


def test_a_reference_generated_while_the_database_changed_is_not_kept(
    stock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worked out from either database, it is not kept under the one read before."""
    bound_module._forget_generated()
    actual = bound_module._read
    seen = iter([("before",), ("after",)])

    def read(database: Path | None) -> tuple[Any, Any]:
        return next(seen, ("after",)), actual(database)[1]

    monkeypatch.setattr(bound_module, "_read", read)
    reference = bound_persistable_reference("EPSG:23029", "EPSG:1612", database=stock)
    assert reference.is_generated
    assert [key[-1] for key in bound_module._KEPT._kept] == [("after",)]


def test_a_step_with_no_target_crs_is_refused(
    stock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stateless:
        def to_json_dict(self) -> dict[str, Any]:
            return {"type": "Transformation"}

    bound_module._forget_generated()
    monkeypatch.setattr(bound_module, "_single_step", lambda *_: Stateless())
    with pytest.raises(BindingError, match="states no target CRS"):
        bound_persistable_reference("EPSG:23029", "EPSG:1612", database=stock)
