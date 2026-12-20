"""The database module: what answers, its versions, and its JSON."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pickle
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pyproj
import pytest
from pyproj.database import get_authorities, get_database_metadata
from pyproj.exceptions import DataDirError

import geodetic_engine
from geodetic_engine import _pins, catalog, database
from geodetic_engine._referencing.database import DatabaseIdentity
from geodetic_engine._sqlite import read_only
from geodetic_engine.catalog import CatalogError, _registry
from geodetic_engine.database import Authority, DatabaseError
from geodetic_engine.errors import GeodeticEngineError
from tests.support import installed_proj_db, reading_proj_data

REPO_ROOT = Path(__file__).resolve().parents[1]


def _first_proj_db() -> Path:
    for directory in pyproj.datadir.get_data_dir().split(os.pathsep):
        candidate = Path(directory) / "proj.db"
        if candidate.is_file():
            return candidate.resolve()
    raise AssertionError("no proj.db on PROJ's search path")


def _strings(document: Any) -> list[str]:
    """Every key and string value in a JSON document, at any depth."""
    if isinstance(document, dict):
        return [s for k, v in document.items() for s in [k, *_strings(v)]]
    if isinstance(document, list):
        return [s for item in document for s in _strings(item)]
    return [document] if isinstance(document, str) else []


def test_info_states_what_answers() -> None:
    info = database.info()
    path = _first_proj_db()
    assert info.path == str(path)
    assert info.proj_version == pyproj.proj_version_str
    assert info.proj_data_version == _pins.read().proj_data_version
    with closing(read_only(path)) as connection:
        assert info.metadata == dict(connection.execute("SELECT * FROM metadata"))
    assert info.epsg_version == get_database_metadata("EPSG.VERSION")
    assert [authority.name for authority in info.authorities] == get_authorities()
    for authority in info.authorities:
        assert authority.version == get_database_metadata(f"{authority.name}.VERSION")
        assert authority.date == get_database_metadata(f"{authority.name}.DATE")
    assert info.fingerprints[0][0] == str(path)
    assert info.fingerprints[0][1] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert database.authorities() == info.authorities


def test_versions_name_every_component_and_versioned_authority() -> None:
    info = database.info()
    versions = info.versions()
    assert dict(list(versions.items())[:4]) == {
        "geodetic-engine": geodetic_engine.__version__,
        "pyproj": pyproj.__version__,
        "PROJ": pyproj.proj_version_str,
        "PROJ-data": info.proj_data_version,
    }
    stated = {
        authority.name: authority.version
        for authority in info.authorities
        if authority.version is not None and authority.name != "PROJ"
    }
    assert dict(list(versions.items())[4:]) == stated
    assert versions["EPSG"] == get_database_metadata("EPSG.VERSION")


def test_an_authority_never_replaces_a_component() -> None:
    info = dataclasses.replace(
        database.info(),
        authorities=(
            Authority("PROJ", "8.0.0", None),
            Authority("Unversioned", None, None),
            Authority("EPSG", "v1.0", "2020-01-01"),
        ),
    )
    versions = info.versions()
    assert versions["PROJ"] == info.proj_version != "8.0.0"
    assert "Unversioned" not in versions
    assert versions["EPSG"] == "v1.0"


def test_the_json_names_no_path_unless_asked() -> None:
    info = database.info()
    paths = {info.path, *(path for path, _ in info.fingerprints)}
    folders = {str(Path(path).parent) for path in paths}
    document = info.to_json_dict()
    json.dumps(document)
    assert not [
        text
        for text in _strings(document)
        for leaked in paths | folders
        if leaked in text
    ]
    assert document["fingerprints"] == [
        {"file": "proj.db", "sha256": digest} for _, digest in info.fingerprints
    ]
    assert document["authorities"][0] == info.authorities[0].to_json_dict()

    with_paths = info.to_json_dict(paths=True)
    json.dumps(with_paths)
    assert with_paths["path"] == info.path
    assert [entry.pop("path") for entry in with_paths["fingerprints"]] == [
        path for path, _ in info.fingerprints
    ]
    del with_paths["path"]
    assert with_paths == document


def test_a_listing_and_a_transformation_share_fingerprints() -> None:
    from geodetic_engine.geodesy import transform

    result = transform("EPSG:4230", "EPSG:4326", (2.5, 63.5), operation="EPSG:1612")
    assert database.info().fingerprints == result.database_fingerprints
    assert catalog.crs(code="EPSG:4326").database.fingerprints == (
        result.database_fingerprints
    )


def test_the_catalog_names_are_the_same_objects() -> None:
    assert catalog.database is database.info
    assert catalog.authorities is database.authorities
    assert catalog.DatabaseInfo is database.DatabaseInfo
    assert catalog.Authority is database.Authority
    assert catalog.database() == database.info()


def test_every_call_gets_metadata_of_its_own() -> None:
    info = database.info()
    assert isinstance(info.metadata, dict)
    info.metadata["EPSG.VERSION"] = "changed"
    assert database.info().epsg_version == get_database_metadata("EPSG.VERSION")
    again = database.info()
    assert pickle.loads(pickle.dumps(again)) == again
    assert hash(again) == hash(database.info())


def test_info_follows_the_database_proj_reads(tmp_path: Path) -> None:
    copy = tmp_path / "proj.db"
    shutil.copyfile(installed_proj_db(), copy)
    with closing(sqlite3.connect(copy)) as connection:
        connection.execute(
            "UPDATE metadata SET value = 'v0.000' WHERE key = 'EPSG.VERSION'"
        )
        connection.commit()

    def read() -> tuple[database.DatabaseInfo, database.DatabaseInfo]:
        return database.info(), catalog.crs(code="EPSG:4326").database

    info, listed = reading_proj_data(tmp_path, read)
    assert info == listed
    assert info.path == str(copy.resolve())
    assert info.epsg_version == "v0.000" == info.versions()["EPSG"]
    assert {a.name: a.version for a in info.authorities}["EPSG"] == "v0.000"
    assert info.fingerprints == (
        (str(copy.resolve()), hashlib.sha256(copy.read_bytes()).hexdigest()),
    )
    assert database.info().epsg_version == get_database_metadata("EPSG.VERSION")


def test_a_fingerprint_follows_a_change_held_in_the_write_ahead_log(
    tmp_path: Path,
) -> None:
    """Committed in WAL mode, a change leaves the file as it was until a checkpoint."""
    copy = tmp_path / "proj.db"
    shutil.copyfile(installed_proj_db(), copy)

    def fingerprints() -> tuple[tuple[str, str], ...]:
        return database.info().fingerprints

    with closing(sqlite3.connect(copy)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        before = reading_proj_data(tmp_path, fingerprints)
        with writer:
            writer.execute(
                "UPDATE helmert_transformation_table SET tx = 999 "
                "WHERE auth_name = 'EPSG' AND code = '1612'"
            )
        changed = reading_proj_data(tmp_path, fingerprints)
    assert changed != before
    # Checkpointed as the writer closed: the file holds what was fingerprinted.
    assert changed == (
        (str(copy.resolve()), hashlib.sha256(copy.read_bytes()).hexdigest()),
    )


def test_no_proj_db_on_the_search_path_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = ((str(tmp_path / "proj.db"), 0, 0, 0, 0, 0, 0, 0),)
    monkeypatch.setattr(database, "database_identity", lambda: missing)
    with pytest.raises(DatabaseError, match=r"no proj\.db") as raised:
        database.info()
    assert isinstance(raised.value, GeodeticEngineError)
    with pytest.raises(DatabaseError, match=r"no proj\.db"):
        catalog.authorities()


def test_no_proj_data_directory_is_a_database_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = catalog.crs(code="EPSG:4326")

    def no_directory() -> DatabaseIdentity:
        raise DataDirError("Valid PROJ data directory not found.")

    # What pyproj raises when no directory it knows of holds a proj.db.
    monkeypatch.setattr(database, "database_identity", no_directory)
    monkeypatch.setattr(_registry, "database_identity", no_directory)
    for call in (database.info, database.authorities, catalog.database):
        with pytest.raises(DatabaseError, match="no data directory"):
            call()
    with pytest.raises(CatalogError, match="data directory"):
        _ = listing.database


@pytest.mark.filterwarnings("ignore:pyproj unable to set PROJ database path")
def test_a_proj_db_without_metadata_is_an_error(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "proj.db")) as connection:
        connection.execute("CREATE TABLE other (value TEXT)")
        connection.commit()

    def read() -> dict[str, str]:
        found = {}
        listing = catalog.ellipsoids()
        for name, call in (
            ("info", database.info),
            ("authorities", database.authorities),
            ("listing", lambda: listing.database),
        ):
            try:
                call()
            except (DatabaseError, CatalogError) as error:
                found[name] = type(error).__name__
        return found

    # A listing raises its own errors, whatever the cause.
    assert reading_proj_data(tmp_path, read) == {
        "info": "DatabaseError",
        "authorities": "DatabaseError",
        "listing": "CatalogError",
    }


def _fresh_interpreter(script: str) -> str:
    """Run a script in a fresh interpreter, and return what it printed.

    A ResourceWarning given as an object is freed, or as the interpreter exits,
    does not fail the script, so its stderr is read for one. Nor does an
    exception in an exit handler: a script checks that by what it prints.
    """
    result = subprocess.run(
        [sys.executable, "-W", "always::ResourceWarning", "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "ResourceWarning" not in result.stderr, result.stderr
    return result.stdout


def test_stored_code_from_worker_threads_emits_no_resource_warning() -> None:
    """A thread that looked a code up leaves nothing open when it ends.

    Thread pools end their idle workers: FastAPI, for one, runs a sync endpoint
    on such a worker.
    """
    _fresh_interpreter(
        """
import gc
import threading

from geodetic_engine._referencing.database import stored_code
from geodetic_engine.geodesy import CoordinateReferenceSystem

found = {}
together = threading.Barrier(4)


def look_up(index):
    together.wait()
    CoordinateReferenceSystem.from_user_input("EPSG:23031")
    codes = ("001", "1e3", "LAMB93", f"00{index + 10}")
    found[index] = [stored_code(code) for code in codes]


threads = [threading.Thread(target=look_up, args=(index,)) for index in range(4)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
gc.collect()
assert found == {i: ["1", "1000", "LAMB93", str(i + 10)] for i in range(4)}, found
"""
    )


def test_stored_code_closes_connection_on_interpreter_exit() -> None:
    """No connection is left open at exit, even by a code looked up after it began.

    An exit handler registered before the module was imported runs after the
    module's own has closed its table, and counts the connections still open:
    one the module kept would be freed too late in the interpreter's exit for
    its ResourceWarning to show. What the handler prints is also what shows it
    ran, as an exception in an exit handler does not fail the script.
    """
    printed = _fresh_interpreter(
        """
import atexit
import gc
import sqlite3


def still_open():
    found = 0
    for thing in gc.get_objects():
        if isinstance(thing, sqlite3.Connection):
            try:
                thing.total_changes
            except sqlite3.ProgrammingError:
                continue
            found += 1
    return found


def look_up_late():
    from geodetic_engine._referencing.database import stored_code

    print(stored_code("0042"), stored_code("1e3"), still_open())


atexit.register(look_up_late)

from geodetic_engine._referencing.database import stored_code
from geodetic_engine.geodesy import CoordinateReferenceSystem

CoordinateReferenceSystem.from_user_input("EPSG:23031")
print(stored_code("001"), stored_code("LAMB93"))
"""
    )
    assert printed.split() == ["1", "LAMB93", "42", "1000", "0"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_fork_callbacks_can_look_up_codes_without_reopening_the_table() -> None:
    """Earlier registrations run inside our before and after hooks."""
    _fresh_interpreter(
        """
import os
import signal
import sqlite3

found = []


def prepare():
    signal.alarm(10)
    try:
        original.total_changes
    except sqlite3.ProgrammingError:
        found.append("closed")
    found.append(database.stored_code("002"))


def resume():
    signal.alarm(10)
    assert database._affinity_connection is None
    found.append(database.stored_code("003"))


os.register_at_fork(before=prepare, after_in_parent=resume, after_in_child=resume)

from geodetic_engine._referencing import database

assert database.stored_code("001") == "1"
original = database._affinity_connection
assert original is not None
pid = os.fork()
if pid:
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0

# Exceptions in fork callbacks do not propagate, so check their results here.
assert found == ["closed", "2", "3"], found
assert database._affinity_connection is None
assert database.stored_code("004") == "4"
assert database._affinity_connection is not None
signal.alarm(0)
if not pid:
    os._exit(0)
"""
    )


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_stored_code_across_fork_emits_no_resource_warning() -> None:
    """Fork while another thread is looking up codes."""
    _fresh_interpreter(
        """
import gc
import multiprocessing
import threading

from geodetic_engine._referencing.database import stored_code


def look_up_afresh():
    stored_code.cache_clear()
    found = [stored_code(code) for code in ("002", "1e3", "LAMB93")]
    assert found == ["2", "1000", "LAMB93"], found
    gc.collect()


assert stored_code("001") == "1"
stop, looking, stopped = threading.Event(), threading.Event(), threading.Event()


def keep_looking_up():
    number = 100
    while not stop.is_set():
        assert stored_code(f"00{number}") == str(number)
        looking.set()
        number += 1
    stopped.set()


thread = threading.Thread(target=keep_looking_up, daemon=True)
thread.start()
try:
    assert looking.wait(timeout=10)
    fork = multiprocessing.get_context("fork")
    child = fork.Process(target=look_up_afresh, daemon=True)
    child.start()
    child.join(timeout=30)
    assert child.exitcode == 0, child.exitcode
finally:
    stop.set()
    thread.join(timeout=10)
assert stopped.is_set()
# The parent's table, closed for the fork, is opened again.
assert stored_code("1e3") == "1000"
"""
    )
