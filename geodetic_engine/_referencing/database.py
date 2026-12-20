"""Reading the one thing PROJ's database knows but will not hand back.

proj.db has no bound CRS table. A bound CRS is stored as an ordinary
``geodetic_crs`` or ``projected_crs`` row whose ``text_definition`` holds the
whole ``BOUNDCRS`` WKT. PROJ honours that when it selects an operation --
a bound ED50 CRS fixes the datum shift where plain ED50 leaves a choice --
but the object it hands back has been unwrapped: ``is_bound`` is False,
``source_crs`` is None, and the PROJJSON carries no ``transformation`` node.

So a caller naming such a CRS by its code gets a CRS that cannot say which
operation it carries, and this package would then refuse the datum change as
ambiguous even though the CRS itself settles it. Reading the stored WKT back
out restores the object the database actually describes.

Only the ``BOUNDCRS`` definitions are read. Every other row is left to PROJ,
which is the authority on its own database.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PurePosixPath

from pyproj.database import get_authorities

from geodetic_engine._search_path import DatabaseIdentity as DatabaseIdentity
from geodetic_engine._search_path import database_identity as database_identity
from geodetic_engine._search_path import write_ahead_log
from geodetic_engine._sqlite import read_only

logger = logging.getLogger(__name__)

# CRS tables that carry a text_definition column. Checked against the database
# rather than assumed, since the layout differs between PROJ releases.
_CRS_TABLES = (
    "geodetic_crs",
    "projected_crs",
    "vertical_crs",
    "compound_crs",
    "engineering_crs",
)

_BOUND_KEYWORD = "BOUNDCRS"
# The tables a bound CRS is stored in: that of the CRS it wraps.
_BOUND_TABLES = ("geodetic_crs", "projected_crs")

# Extensions a grid file is published under, by any of the authorities whose
# grids PROJ references. A name ending in anything else is a name, not a file.
_GRID_SUFFIXES = frozenset(
    {
        ".asc",
        ".bin",
        ".byn",
        ".dat",
        ".grd",
        ".gsa",
        ".gsb",
        ".gtx",
        ".las",
        ".los",
        ".tif",
        ".txt",
    }
)

# Where a build of this package records what it wrote and what it left out.
# Spelled here rather than imported from geodetic_engine.projdb, which depends
# on this package and must not be depended on in return.
_BUILD_HISTORY_TABLE = "geodetic_engine_build_history"

# Where a build records OSDU record identifiers for objects in this database.
# Spelled here for the same reason as the history table: this package depends
# on geodesy, so geodesy must not import projdb in return.
_IDENTIFIER_TABLE = "geodetic_engine_osdu_object_identifier"
_LEGACY_IDENTIFIER_TABLE = "geodetic_engine_object_identifier"

# Where a build records the OSDU persistableReference each record publishes,
# against the record's id. Spelled here for the same reason again.
_PERSISTABLE_REFERENCE_TABLE = "geodetic_engine_osdu_persistable_reference"

# Where a build records the CRS and transformation each bound CRS record binds,
# against the record's id. Spelled here for the same reason again.
_BOUND_CRS_TABLE = "geodetic_engine_osdu_bound_crs"

# Where a build records the ESRI WKT Esri's projection engine data states for
# an object. Spelled here for the same reason again.
_ESRI_DEFINITION_TABLE = "geodetic_engine_esri_definition"

# The object_view vocabulary an identifier can point into, split by what kind
# of object a caller asked for.
CRS_OBJECT_TABLES = frozenset(
    {
        "geodetic_crs",
        "projected_crs",
        "vertical_crs",
        "compound_crs",
        "engineering_crs",
        "derived_projected_crs",
    }
)
OPERATION_OBJECT_TABLES = frozenset(
    {
        "conversion",
        "helmert_transformation",
        "grid_transformation",
        "other_transformation",
        "concatenated_operation",
    }
)


@lru_cache(maxsize=32)
def registered_authority(authority: str, identity: DatabaseIdentity) -> str:
    """Spell an authority the way the PROJ database does.

    PROJ matches authority names case-sensitively, so a request written as
    ``"EXAMPLE:3000034"`` or ``"example:3000034"`` has to be resolved against
    the spelling ``proj.db`` actually stores (such as ``"Example"``) before it can be
    looked up or turned into a URN. Uppercasing instead would leave every
    authority whose registered name is not uppercase unreachable.

    Args:
        authority: Authority as the caller wrote it.
        identity: The databases PROJ reads, which the spelling is kept for.

    Returns:
        The registered spelling, or the authority unchanged when PROJ knows
        no authority by that name.
    """
    folded = authority.casefold()
    for registered in get_authorities():
        if registered.casefold() == folded:
            return registered
    return authority


@lru_cache(maxsize=4096)
def stored_code(code: str) -> str:
    """Spell a code the way proj.db stores it.

    PROJ declares every code column ``INTEGER_OR_TEXT``, which SQLite gives
    integer affinity: ``"001"`` is stored, and compared, as the integer 1, and
    that is what a record id resolves to. A code kept as text has to be spelled
    the same way to be found by it. SQLite is asked, rather than its rule
    restated here.

    Example:
        >>> stored_code("001"), stored_code("23031"), stored_code("LAMB93")
        ('1', '23031', 'LAMB93')
    """
    global _affinity_connection
    with _AFFINITY_LOCK:
        if not _affinity_forking and not _affinity_exiting:
            if _affinity_connection is None:
                _affinity_connection = _open_affinity()
            return _query_affinity(_affinity_connection, code)
    with closing(_open_affinity()) as connection:
        return _query_affinity(connection, code)


# A fork waits for the shared table, so avoid logging or importing under
# this lock: another thread may be forking while holding those locks.
_AFFINITY_LOCK = threading.RLock()
_affinity_connection: sqlite3.Connection | None = None
# Earlier-registered fork callbacks can re-enter stored_code() while the
# forking thread holds the lock. Like late exit handlers, they must use a
# short-lived connection rather than reopen the shared table.
_affinity_forking = False
_affinity_exiting = False


def _open_affinity() -> sqlite3.Connection:
    """Open an in-memory table with PROJ's code affinity."""
    connection = sqlite3.connect(
        ":memory:", isolation_level=None, check_same_thread=False
    )
    try:
        connection.execute("CREATE TABLE stored(code INTEGER_OR_TEXT)")
    except BaseException:
        connection.close()
        raise
    return connection


def _query_affinity(connection: sqlite3.Connection, code: str) -> str:
    with closing(
        connection.execute(
            "REPLACE INTO stored(rowid, code) VALUES (1, ?) RETURNING code", (code,)
        )
    ) as cursor:
        (stored,) = cursor.fetchone()
    return str(stored)


def _close_affinity_locked() -> None:
    global _affinity_connection
    connection = _affinity_connection
    _affinity_connection = None
    if connection is not None:
        connection.close()


def _close_affinity() -> None:
    global _affinity_exiting
    with _AFFINITY_LOCK:
        _affinity_exiting = True
        _close_affinity_locked()


def _before_fork() -> None:
    """Hold the lock through a fork, with the table closed."""
    global _affinity_forking
    _AFFINITY_LOCK.acquire()
    _affinity_forking = True
    _close_affinity_locked()


def _after_fork_in_parent() -> None:
    global _affinity_forking
    _affinity_forking = False
    _AFFINITY_LOCK.release()


def _after_fork_in_child() -> None:
    global _affinity_forking
    _AFFINITY_LOCK._at_fork_reinit()  # type: ignore[attr-defined]
    _affinity_forking = False


atexit.register(_close_affinity)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_fork,
        after_in_parent=_after_fork_in_parent,
        after_in_child=_after_fork_in_child,
    )


@lru_cache(maxsize=32)
def database_fingerprints(identity: DatabaseIdentity) -> tuple[tuple[str, str], ...]:
    """Return SHA-256 fingerprints of the databases in one resolution context.

    A fingerprint is of a database's contents, as PROJ reads them. In SQLite's
    WAL mode a committed change stays in the write-ahead log until a
    checkpoint, so a database whose log holds any is fingerprinted from one
    snapshot of its pages, which is what its file holds once checkpointed: the
    same contents give the same fingerprint wherever they are kept.
    """
    found = []
    for path, _, _, size, _, _, logged, _ in identity:
        if not size:
            continue
        found.append((path, _snapshot_digest(path) if logged else _file_digest(path)))
    return tuple(found)


def _file_digest(path: str) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _snapshot_digest(path: str) -> str:
    """The SHA-256 of a database's pages, read in one transaction.

    What its file holds once the write-ahead log is checkpointed. Should the
    database not open, the file and the log as they are stand in for it, so
    that a change in either still changes the fingerprint.
    """
    try:
        with closing(read_only(path)) as connection:
            return hashlib.sha256(connection.serialize()).hexdigest()
    except sqlite3.Error as error:
        logger.debug("could not read a snapshot of %s: %s", path, error)
    digest = hashlib.sha256()
    for part in (path, f"{path}-wal"):
        try:
            with Path(part).open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
        except OSError:
            pass
    return digest.hexdigest()


@lru_cache(maxsize=8)
def registered_chains(
    identity: DatabaseIdentity,
) -> Mapping[tuple[str, ...], tuple[str, str, str]]:
    """Unique active concatenations by endpoint CRS IDs and ordered step IDs."""
    chains: dict[tuple[str, ...], tuple[str, str, str]] = {}
    ambiguous: set[tuple[str, ...]] = set()
    for path, *_ in identity:
        database = Path(path)
        if not database.is_file():
            continue
        try:
            with closing(read_only(database)) as connection:
                if not _has_table(connection, "concatenated_operation_step"):
                    break
                rows = connection.execute(
                    "SELECT c.auth_name, c.code, c.name, "
                    "c.source_crs_auth_name || ':' || c.source_crs_code, "
                    "s.step_auth_name || ':' || s.step_code, "
                    "c.target_crs_auth_name || ':' || c.target_crs_code "
                    "FROM concatenated_operation c JOIN concatenated_operation_step s "
                    "ON c.auth_name = s.operation_auth_name "
                    "AND c.code = s.operation_code "
                    "WHERE c.deprecated = 0 ORDER BY c.auth_name, c.code, s.step_number"
                )
                steps: dict[tuple[str, str, str, str, str], list[str]] = {}
                for auth, code, name, source, step, target in rows:
                    chain = (auth, str(code), name, source, target)
                    steps.setdefault(chain, []).append(step)
        except sqlite3.Error as error:
            logger.debug("could not read operation chains of %s: %s", database, error)
            break
        for (auth, code, name, source, target), ids in steps.items():
            key = (source, *ids, target)
            if key in chains or key[::-1] in chains:
                ambiguous.update((key, key[::-1]))
            chains[key] = (auth, code, name)
        break
    return {key: value for key, value in chains.items() if key not in ambiguous}


def bound_definition(auth_name: str, code: str) -> str | None:
    """The stored ``BOUNDCRS`` WKT for an authority code, if there is one.

    Args:
        auth_name: Authority of the CRS, for example ``"Example"``.
        code: Its code.

    Returns:
        The WKT, or None when the code names no CRS, names one that is not
        bound, or no readable database defines it.

    Example:
        >>> bound_definition("Example", "1100001")  # doctest: +SKIP
        'BOUNDCRS[SOURCECRS[GEOGCRS["ED50",...'
    """
    return _definitions(database_identity()).by_code.get(
        (auth_name.casefold(), stored_code(str(code)))
    )


def bound_codes() -> frozenset[tuple[str, str]]:
    """Every CRS the active database stores as a ``BOUNDCRS``.

    Returns:
        ``(auth_name, code)`` of each, the authority case folded.
    """
    return frozenset(_definitions(database_identity()).by_code)


def bound_definition_by_name(name: str) -> str | None:
    """The stored ``BOUNDCRS`` WKT going by a CRS's name.

    Needed because PROJ answers a bound CRS's own code with the *base* CRS,
    which reports the base's authority rather than the custom authority, so
    its code is no way back to the definition. The name survives that unwrapping.

    A name defined by more than one bound CRS is not resolved, since there
    would be no way to tell which was meant.

    Args:
        name: The CRS name, compared case insensitively.

    Returns:
        The WKT, or None when no single bound CRS goes by that name.
    """
    return _definitions(database_identity()).by_name.get(name.strip().casefold())


def bound_code_by_name(name: str) -> tuple[str, str] | None:
    """The authority and code of the bound CRS going by a name.

    The code of the row :func:`bound_definition_by_name` reads, for a caller
    that has to say which CRS it restored.

    Args:
        name: The CRS name, compared case insensitively.

    Returns:
        ``(auth_name, code)`` as the database stores them, or None when no
        single bound CRS goes by that name: two codes sharing one name are
        not told apart, even where they share a definition.
    """
    return _definitions(database_identity()).code_by_name.get(name.strip().casefold())


@dataclass(frozen=True, slots=True)
class _BoundDefinitions:
    """Bound CRS definitions, reachable by code and by name."""

    by_code: Mapping[tuple[str, str], str]
    by_name: Mapping[str, str]
    code_by_name: Mapping[str, tuple[str, str]]


@lru_cache(maxsize=8)
def _definitions(identity: DatabaseIdentity) -> _BoundDefinitions:
    """Every bound CRS definition in the databases PROJ is currently reading.

    Read once per data directory and kept, because the alternative is a query
    for every CRS resolved. Directories are searched in PROJ's own order, so
    the first database defining a code wins, exactly as PROJ resolves it.
    """
    found: dict[tuple[str, str], str] = {}
    names: dict[str, str] = {}
    codes: dict[str, tuple[str, str]] = {}
    for path, *_ in identity:
        database = Path(path)
        if not database.is_file():
            continue
        try:
            _read_into(found, names, codes, database)
        except sqlite3.Error as error:
            # A database that cannot be read tells us nothing about bound CRSs;
            # it must not stop an ordinary CRS from resolving.
            logger.debug("could not read %s: %s", database, error)
        break
    if found:
        logger.debug("%d bound CRS definitions available", len(found))
    return _BoundDefinitions(by_code=found, by_name=names, code_by_name=codes)


def skip_reason(definition: str) -> str | None:
    """Why the build left this CRS out, if that is why it cannot be resolved.

    An object the register defines but PROJ cannot represent is skipped when the
    database is built, with the reason recorded in the build history. Without
    this, naming such a CRS gives only PROJ's "unknown name", which is true but
    says nothing about a definition that was deliberately not written.

    Args:
        definition: What the caller named the CRS by: its name, ``"AUTH:CODE"``,
            or an identifier another scheme gives it, such as an OSDU record
            id without its partition.

    Returns:
        A sentence naming the object and the reason, or None when the build
        recorded no such skip.
    """
    return _skips(database_identity()).get(definition.strip().casefold())


@lru_cache(maxsize=8)
def _skips(identity: DatabaseIdentity) -> Mapping[str, str]:
    """Skipped objects of the databases PROJ is reading, by name and by code.

    Every build appends its own report, so a database written by more than one
    source carries more than one; later reports win, being the later word on
    what the database now holds.
    """
    found: dict[str, str] = {}
    for path, *_ in identity:
        database = Path(path)
        if not database.is_file():
            continue
        try:
            _read_skips_into(found, database)
        except (sqlite3.Error, ValueError) as error:
            # No build history, or an unreadable one, only means this database
            # cannot explain itself; it must not stop a CRS from resolving.
            logger.debug("could not read build history of %s: %s", database, error)
        break
    return found


def _read_skips_into(found: dict[str, str], database: Path) -> None:
    """Collect the skipped objects recorded in one database's build history."""
    with closing(read_only(database)) as connection:
        if not _has_table(connection, _BUILD_HISTORY_TABLE):
            return
        reports = connection.execute(
            f"SELECT report FROM {_BUILD_HISTORY_TABLE} ORDER BY sequence"
        )
        for (report,) in reports:
            for entry in json.loads(report).get("skipped") or ():
                if not isinstance(entry, dict) or not entry.get("reason"):
                    continue
                identifier = f"{entry.get('auth_name')}:{entry.get('code')}"
                explanation = (
                    f"the build that wrote this database left out {identifier} "
                    f"because {entry['reason']}"
                )
                for key in (entry.get("name"), identifier, entry.get("identifier")):
                    if key:
                        found[str(key).strip().casefold()] = explanation


def objects_named(auth_name: str, code: str) -> tuple[tuple[str, str], ...] | None:
    """Every object the active database holds under one authority code.

    A code is unique within a kind of object, not across kinds: EPSG:1612 is a
    transformation and an extent. Asked for a CRS by a code that names
    something else, PROJ says only that there is no such CRS, which is what
    it says of a code that names nothing. This tells the two apart.

    Args:
        auth_name: The authority, in any case.
        code: The code, in any spelling PROJ takes for it, ``"01612"`` for
            ``"1612"``.

    Returns:
        ``(table_name, name)`` of each object, the table in the vocabulary of
        PROJ's ``object_view``, CRSs and coordinate operations first; empty
        when the code names nothing; None when no database could be read, so
        that it cannot be told.

    Example:
        >>> objects_named("EPSG", "1612")  # doctest: +SKIP
        (('helmert_transformation', 'ED50 to WGS 84 (23)'), ('extent', ...))
    """
    identity = database_identity()
    return _objects_named(
        identity, registered_authority(auth_name, identity), stored_code(str(code))
    )


def described_objects(objects: tuple[tuple[str, str], ...]) -> str:
    """What :func:`objects_named` found, in words for an error message.

    Example:
        >>> described_objects((("helmert_transformation", "ED50 to WGS 84 (23)"),))
        "the helmert transformation 'ED50 to WGS 84 (23)'"
    """
    return " and ".join(
        f"the {table.replace('_', ' ')} {name!r}" for table, name in objects
    )


@lru_cache(maxsize=1024)
def _objects_named(
    identity: DatabaseIdentity, auth_name: str, code: str
) -> tuple[tuple[str, str], ...] | None:
    """Read what one code names from the first database PROJ reads."""
    for path, *_ in identity:
        database = Path(path)
        if not database.is_file():
            continue
        try:
            with closing(read_only(database)) as connection:
                rows = connection.execute(
                    "SELECT table_name, name FROM object_view "
                    "WHERE auth_name = ? AND code = ?",
                    (auth_name, code),
                ).fetchall()
        except sqlite3.Error as error:
            logger.debug("could not read the objects of %s: %s", database, error)
            return None
        named = {
            (str(table), "" if name is None else str(name)) for table, name in rows
        }
        return tuple(
            sorted(
                named,
                key=lambda found: (
                    found[0] not in CRS_OBJECT_TABLES | OPERATION_OBJECT_TABLES,
                    found,
                ),
            )
        )
    return None


@dataclass(frozen=True, slots=True)
class IdentifiedObject:
    """The object an identifier from another scheme names in proj.db.

    Attributes:
        table_name: The object's table, in the vocabulary of PROJ's
            ``object_view``, for example ``"projected_crs"`` or
            ``"helmert_transformation"``.
        auth_name: The object's authority, for example ``"EPSG"``.
        code: The object's code.
        deprecated: Whether the identifying scheme marks it inactive. This is
            the scheme's own flag, independent of whether the authority has
            deprecated the object.
    """

    table_name: str
    auth_name: str
    code: str
    deprecated: bool

    @property
    def authority_code(self) -> str:
        """``"AUTH:CODE"``, as PROJ resolves it."""
        return f"{self.auth_name}:{self.code}"

    @property
    def is_crs(self) -> bool:
        """Whether the object is a coordinate reference system."""
        return self.table_name in CRS_OBJECT_TABLES

    @property
    def is_operation(self) -> bool:
        """Whether the object is a coordinate operation."""
        return self.table_name in OPERATION_OBJECT_TABLES


def identified_object(scheme: str, identifier: str) -> IdentifiedObject | None:
    """The object an identifier names in the active database, if it names one.

    The identifier is matched exactly. Nothing is normalized here beyond what
    the caller has already done, and nothing is matched approximately: an
    identifier one character away from another names a different object, or
    none.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.
        identifier: The identifier, as the build recorded it.

    Returns:
        The object, or None when the active database records no such
        identifier, or records none at all.

    Example:
        >>> identified_object(
        ...     "OSDU",
        ...     "reference-data--CoordinateReferenceSystem:Projected:EPSG::23031",
        ... )  # doctest: +SKIP
        IdentifiedObject(table_name='projected_crs', auth_name='EPSG', ...)
    """
    return _identified(database_identity(), scheme, identifier)


def identifier_scheme_present(scheme: str) -> bool:
    """Whether the active database records any identifier of a scheme.

    Tells "this database was never built to answer such identifiers" apart
    from "it was, and this one is not among them".
    """
    return scheme in _schemes(database_identity())


def object_identifiers(
    table_name: str, auth_name: str, code: str, *, scheme: str
) -> tuple[str, ...]:
    """Every identifier of a scheme recorded for one object.

    Args:
        table_name: The object's table, in ``object_view`` vocabulary.
        auth_name: The object's authority.
        code: The object's code.
        scheme: The identifying scheme, for example ``"OSDU"``.

    Returns:
        The identifiers, sorted; empty when there are none.
    """
    return _identifiers_of(
        database_identity(), scheme, table_name, auth_name, str(code)
    )


def identifiers_by_object(
    scheme: str,
) -> Mapping[tuple[str, str, str], tuple[str, ...]]:
    """Every identifier of a scheme the active database records, by object.

    For reading many objects at once, where :func:`object_identifiers` would
    query once per object.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.

    Returns:
        The identifiers of each object, sorted, keyed by its ``table_name``,
        ``auth_name`` and ``code``; empty when the database records none.
    """
    return _identifiers_by_object(database_identity(), scheme)


@lru_cache(maxsize=8)
def _identifiers_by_object(
    identity: DatabaseIdentity, scheme: str
) -> Mapping[tuple[str, str, str], tuple[str, ...]]:
    """Read every identifier of a scheme once per database."""
    rows = _query_identifiers(
        identity,
        "SELECT table_name, auth_name, code, identifier FROM {table} "
        "WHERE scheme = ? ORDER BY identifier",
        (scheme,),
    )
    found: dict[tuple[str, str, str], list[str]] = {}
    for table_name, auth_name, code, identifier in rows:
        key = (str(table_name), str(auth_name), str(code))
        found.setdefault(key, []).append(str(identifier))
    return {key: tuple(identifiers) for key, identifiers in found.items()}


@lru_cache(maxsize=1024)
def _identified(
    identity: DatabaseIdentity, scheme: str, identifier: str
) -> IdentifiedObject | None:
    """Look one identifier up in the active database, once per database."""
    rows = _query_identifiers(
        identity,
        "SELECT table_name, auth_name, code, deprecated FROM {table} "
        "WHERE scheme = ? AND identifier = ?",
        (scheme, identifier),
    )
    if not rows:
        return None
    table_name, auth_name, code, deprecated = rows[0]
    return IdentifiedObject(
        table_name=str(table_name),
        auth_name=str(auth_name),
        code=str(code),
        deprecated=bool(deprecated),
    )


@lru_cache(maxsize=8)
def _schemes(identity: DatabaseIdentity) -> frozenset[str]:
    """The identifier schemes the active database records."""
    rows = _query_identifiers(identity, "SELECT DISTINCT scheme FROM {table}", ())
    return frozenset(str(scheme) for (scheme,) in rows)


@lru_cache(maxsize=1024)
def _identifiers_of(
    identity: DatabaseIdentity,
    scheme: str,
    table_name: str,
    auth_name: str,
    code: str,
) -> tuple[str, ...]:
    """The identifiers recorded for one object, through the reverse index."""
    rows = _query_identifiers(
        identity,
        "SELECT identifier FROM {table} WHERE table_name = ? AND auth_name = ? "
        "AND code = ? AND scheme = ? ORDER BY identifier",
        (table_name, auth_name, code, scheme),
    )
    return tuple(str(identifier) for (identifier,) in rows)


def _query_identifiers(
    identity: DatabaseIdentity, statement: str, parameters: tuple[str, ...]
) -> list[tuple[object, ...]]:
    """Run a query against the identifier table of the first database PROJ reads.

    A database without either table, which is every database not built by this
    package and every one built before identifiers were recorded, answers with
    nothing rather than failing. The former table name remains readable until
    an appended build migrates it.
    """
    for path, *_ in identity:
        database = Path(path)
        if not database.is_file():
            continue
        try:
            with closing(read_only(database)) as connection:
                table = next(
                    (
                        candidate
                        for candidate in (
                            _IDENTIFIER_TABLE,
                            _LEGACY_IDENTIFIER_TABLE,
                        )
                        if _has_table(connection, candidate)
                    ),
                    None,
                )
                if table is None:
                    return []
                return list(
                    connection.execute(statement.format(table=table), parameters)
                )
        except sqlite3.Error as error:
            logger.debug("could not read identifiers of %s: %s", database, error)
            return []
    return []


def _has_table(connection: sqlite3.Connection, table: str) -> bool:
    """Whether a table exists in this database."""
    return bool(
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
    )


# A database file as read at one moment: its resolved path, device, inode,
# size and modification time, then the size and modification time of its
# write-ahead log, zeros when it has none. Results are cached against this, so
# a database rebuilt in place, or changed in SQLite's WAL mode, where a
# committed change stays in the log until a checkpoint, is read afresh.
type DatabaseFile = tuple[str, int, int, int, int, int, int]


@dataclass(frozen=True, slots=True)
class StoredReferenceRow:
    """One persistableReference a build recorded, with the object it is for.

    Attributes:
        identifier: The id of the record that publishes it, without the data
            partition.
        table_name: The table of the object the id names, in the vocabulary of
            PROJ's ``object_view``.
        auth_name: The object's authority.
        code: The object's code.
        deprecated: Whether the identifying scheme marks the record inactive.
        kind: The kind of definition stated, for example ``"EBC"``.
        name: The name the reference states, if any.
        stated_auth_name: The authority of the ``authCode`` the reference
            states, which is provenance and may disagree with ``auth_name``.
        stated_code: The code of that ``authCode``.
        version: The producer version the reference states.
        sha256: Hex SHA-256 of ``payload`` encoded as UTF-8.
        payload: The reference, exactly as the catalogue published it.
        source: What the build read it from.
    """

    identifier: str
    table_name: str
    auth_name: str
    code: str
    deprecated: bool
    kind: str
    name: str | None
    stated_auth_name: str | None
    stated_code: str | None
    version: str | None
    sha256: str
    payload: str
    source: str | None


def database_file(database: Path | None = None) -> DatabaseFile | None:
    """Identify a database file, or the one PROJ reads first.

    Args:
        database: A proj.db to read. When omitted, the first proj.db on PROJ's
            search path, the one PROJ itself resolves names against.

    Returns:
        The file's identity, or None when there is no such file.
    """
    if database is None:
        for (
            entry,
            device,
            inode,
            size,
            modified,
            _,
            logged,
            log_modified,
        ) in database_identity():
            if Path(entry).is_file():
                return (entry, device, inode, size, modified, logged, log_modified)
        return None
    path = Path(database)
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    resolved = str(path.resolve())
    return (
        resolved,
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        *write_ahead_log(resolved),
    )


def persistable_references_present(database: Path | None = None) -> bool:
    """Whether a database records any persistable references at all.

    Tells "this database was never built to answer such lookups" apart from
    "it was, and this object has none".

    Args:
        database: The proj.db to read; PROJ's first by default.
    """
    found = database_file(database)
    return found is not None and _references_recorded(found)


def stored_reference_rows(
    scheme: str,
    *,
    identifiers: tuple[str, ...] | None = None,
    table_names: frozenset[str] | None = None,
    auth_name: str | None = None,
    code: str | None = None,
    kinds: frozenset[str] | None = None,
    authorities: frozenset[str] | None = None,
    include_deprecated: bool = True,
    database: Path | None = None,
) -> tuple[StoredReferenceRow, ...]:
    """The persistable references a database records, filtered.

    Every filter given must hold. A database that records no persistable
    references, or cannot be read, answers with nothing rather than failing.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.
        identifiers: Only references recorded against these ids.
        table_names: Only those for objects in these ``object_view`` tables.
        auth_name: Only those for objects of this authority, matched without
            case.
        code: Only those for objects with this code.
        kinds: Only those stating these kinds, for example ``{"EBC"}``.
        authorities: Only those for objects of these authorities, matched
            without case.
        include_deprecated: Include records the scheme marks inactive.
        database: The proj.db to read; PROJ's first by default.

    Returns:
        The references, ordered by identifier.
    """
    found = database_file(database)
    if found is None:
        return ()
    clauses = ["i.scheme = ?"]
    parameters: list[str] = [scheme]
    for column, values in (
        ("i.identifier", identifiers),
        ("i.table_name", table_names),
        ("r.kind", kinds),
    ):
        if values is not None:
            ordered = sorted(values)
            clauses.append(f"{column} IN ({', '.join('?' * len(ordered))})")
            parameters.extend(ordered)
    if authorities is not None:
        folded = sorted({authority.casefold() for authority in authorities})
        clauses.append(f"lower(i.auth_name) IN ({', '.join('?' * len(folded))})")
        parameters.extend(folded)
    if auth_name is not None:
        clauses.append("i.auth_name = ? COLLATE NOCASE")
        parameters.append(auth_name)
    if code is not None:
        clauses.append("i.code = ?")
        parameters.append(str(code))
    if not include_deprecated:
        clauses.append("i.deprecated = 0")
    return _stored_rows(found, " AND ".join(clauses), tuple(parameters))


def recorded_identifiers(
    scheme: str,
    *,
    identifiers: tuple[str, ...] | None = None,
    table_names: frozenset[str] | None = None,
    auth_name: str | None = None,
    code: str | None = None,
    database: Path | None = None,
) -> tuple[str, ...]:
    """The ids of a scheme a database records, filtered like the references.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.
        identifiers: Only these ids.
        table_names: Only ids naming objects in these ``object_view`` tables.
        auth_name: Only ids naming objects of this authority, without case.
        code: Only ids naming objects with this code.
        database: The proj.db to read; PROJ's first by default.

    Returns:
        The ids, sorted; empty when the database records none.
    """
    found = database_file(database)
    if found is None:
        return ()
    clauses = ["scheme = ?"]
    parameters: list[str] = [scheme]
    for column, values in (("identifier", identifiers), ("table_name", table_names)):
        if values is not None:
            ordered = sorted(values)
            clauses.append(f"{column} IN ({', '.join('?' * len(ordered))})")
            parameters.extend(ordered)
    if auth_name is not None:
        clauses.append("auth_name = ? COLLATE NOCASE")
        parameters.append(auth_name)
    if code is not None:
        clauses.append("code = ?")
        parameters.append(str(code))
    return _recorded_ids(found, " AND ".join(clauses), tuple(parameters))


def unrecorded_reference_reasons(database: Path | None = None) -> Mapping[str, str]:
    """Why a build recorded no persistable reference for a record, by its id.

    Read from the build history, where each build's report lists the records
    that stated none and those whose reference could not be used. Later
    reports win, being the later word on what the database holds.

    Args:
        database: The proj.db to read; PROJ's first by default.

    Returns:
        A sentence for each id, empty when the history records none.
    """
    found = database_file(database)
    return {} if found is None else _reference_gaps(found)


@dataclass(frozen=True, slots=True)
class BoundRecord:
    """A bound CRS record binding a pair, with the reference recorded for it.

    Attributes:
        identifier: The id of the bound CRS record, without the data partition.
        deprecated: Whether the identifying scheme marks the record inactive.
        reference: The persistable reference recorded for the record, or None
            when the database records none for it.
        table_name: The table of the bound CRS the id names, in the
            vocabulary of PROJ's ``object_view``.
        auth_name: Its authority, as the database stores it.
        code: Its code.
    """

    identifier: str
    deprecated: bool
    reference: StoredReferenceRow | None
    table_name: str = ""
    auth_name: str = ""
    code: str = ""


def required_database_file(database: Path | None = None) -> DatabaseFile:
    """Identify a database file that has to be there.

    The readers below take the file identified rather than a path, so that a
    caller can read several facts from one database and then check that it is
    still the one it identified. A database replaced between two reads would
    otherwise have one fact of each.

    Args:
        database: The proj.db to read; PROJ's first by default.

    Raises:
        FileNotFoundError: If there is no such database.
    """
    found = database_file(database)
    if found is None:
        raise FileNotFoundError(
            "no proj.db is on PROJ's data path"
            if database is None
            else f"{database} is not a proj.db file"
        )
    return found


def unpaired_bound_records(scheme: str, found: DatabaseFile) -> tuple[str, ...]:
    """The recorded bound CRS ids that have no pair recorded for them.

    A lookup by pair can only say a pair is unpublished when every bound
    record has its pair recorded. A database built before pairs were
    recorded has none, and appending another catalogue to it records only
    that catalogue's, so the table existing is not enough.

    Unlike the lookups by id, a database that cannot be read is not answered
    for with "none": the caller would take that for a complete database.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.
        found: The proj.db to read, as :func:`required_database_file` gives it.

    Returns:
        The ids naming a ``BOUNDCRS`` with no pair, sorted; empty when the
        database records no ids.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    return _unpaired_bound_records(found, scheme)


def unidentified_bound_records(
    scheme: str, found: DatabaseFile
) -> tuple[tuple[str, str], ...]:
    """The bound CRSs a catalogue build wrote with a bound record under no id.

    A pair is recorded against the id of the record stating it, so a bound
    record with no id recorded has its pair recorded nowhere, and
    :func:`unpaired_bound_records` does not see it. That is one that states no
    id, shares one with a record of another object or binding another pair, or
    shares its code with another bound record whose bound CRS the database
    holds, and every one in a database built before ids were recorded. Each
    record counts on its own: an id another record of the code has does not
    vouch for it. A record restating a recorded id with another pair is not
    one of them, since its pair is known: see :func:`restated_bound_records`.

    Told from the build history, which lists what each build wrote and the
    records whose id it did not record. Only what a catalogue build wrote is
    looked for, so a bound CRS of another source, such as an organisation's
    register, is not taken for one, however many of them the database holds
    without an id.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.
        found: The proj.db to read, as :func:`required_database_file` gives it.

    Returns:
        Each such bound CRS as ``"AUTH:CODE"`` with why, sorted; empty when the
        database has no build history.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    return _bound_gaps(found, scheme).unidentified


def restated_bound_records(
    scheme: str,
    found: DatabaseFile,
    *,
    base_auth_name: str,
    base_code: str,
    transformation_auth_name: str,
    transformation_code: str,
) -> tuple[tuple[str, str, str], ...]:
    """Bound records stating a pair a build could not record for their id.

    A bound record restating a recorded id with another pair, when the build
    cannot write the bound CRS it states, leaves the id with the pair recorded
    before, so a lookup by the pair the record now states would find nothing.
    Such a record counts, as :func:`unidentified_bound_records` counts one,
    whatever its code holds now, until a later build changes what is recorded
    for its id, writes its bound CRS again or moves its id off it.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.
        found: The proj.db to read, as :func:`required_database_file` gives it.
        base_auth_name: The CRS's authority, in any case.
        base_code: The CRS's code.
        transformation_auth_name: The transformation's authority, in any case.
        transformation_code: The transformation's code.

    Returns:
        Each record stating the pair, as the ``"AUTH:CODE"`` of its bound
        CRS, its id, and why the pair is not recorded, sorted.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    pair = _compared_pair(
        (base_auth_name, base_code, transformation_auth_name, transformation_code)
    )
    return tuple(
        (code, identifier, why)
        for stated, code, identifier, why in _bound_gaps(found, scheme).restated
        if stated == pair
    )


def recorded_object(
    scheme: str, identifiers: tuple[str, ...], found: DatabaseFile
) -> IdentifiedObject | None:
    """The object the first of several identifiers names in a database.

    Like :func:`identified_object`, but for any database file, not only the
    one PROJ reads, and without taking a database that cannot be read for one
    that records no such identifier.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.
        identifiers: The identifiers to try, in order.
        found: The proj.db to read, as :func:`required_database_file` gives it.

    Returns:
        The object, or None when the database records none of them.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    for identifier in identifiers:
        if (named := _recorded_object(found, scheme, identifier)) is not None:
            return named
    return None


def bound_records(
    scheme: str,
    found: DatabaseFile,
    *,
    base_auth_name: str,
    base_code: str,
    transformation_auth_name: str,
    transformation_code: str,
) -> tuple[BoundRecord, ...]:
    """The bound CRS records binding one pair, with their references.

    Matched on the codes the bound records state for their CRS and their
    transformation, the authorities without case, as Unicode folds case: not
    as SQLite's ``NOCASE``, which folds ASCII alone. A record is returned whether
    or not a reference is recorded for it, so a pair the catalogue publishes
    without a usable reference is told apart from one it does not publish.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.
        found: The proj.db to read, as :func:`required_database_file` gives it.
        base_auth_name: The authority of the CRS being bound.
        base_code: Its code, spelled as :func:`stored_code` spells it, which
            is how a pair is recorded.
        transformation_auth_name: The authority of the transformation.
        transformation_code: Its code, spelled the same way.

    Returns:
        The records, ordered by id; empty when no recorded pair matches.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    return _bound_records(
        found,
        scheme,
        base_auth_name,
        str(base_code),
        transformation_auth_name,
        str(transformation_code),
    )


@dataclass(frozen=True, slots=True)
class BoundBinding:
    """A bound CRS record, with the pair a build recorded for it.

    Attributes:
        identifier: The id of the bound CRS record, without the data partition.
        deprecated: Whether the identifying scheme marks the record inactive.
        auth_name: The authority of the bound CRS the id names.
        code: Its code.
        pair: The authority and code of the CRS the record binds, then those of
            the transformation, as the record states them; None when no pair
            is recorded for the record.
    """

    identifier: str
    deprecated: bool
    auth_name: str
    code: str
    pair: tuple[str, str, str, str] | None


def bound_binding(
    scheme: str, identifier: str, found: DatabaseFile
) -> BoundBinding | None:
    """The bound CRS record an identifier names in a database, with its pair.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.
        identifier: The identifier, matched exactly.
        found: The proj.db to read, as :func:`required_database_file` gives it.

    Returns:
        The record, or None when the database records no such identifier or
        records it for an object that is not stored as a ``BOUNDCRS``.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    return next(iter(_bound_bindings(found, scheme, "identifier", identifier)), None)


def bound_bindings(
    scheme: str, found: DatabaseFile, *, auth_name: str, code: str
) -> tuple[BoundBinding, ...]:
    """The bound CRS records naming one bound CRS, with their pairs.

    Args:
        scheme: The identifying scheme, for example ``"OSDU"``.
        found: The proj.db to read, as :func:`required_database_file` gives it.
        auth_name: The authority of the bound CRS, in any case, as Unicode
            folds case.
        code: Its code, spelled as :func:`stored_code` spells it.

    Returns:
        The records, ordered by id; empty when no recorded id names a
        ``BOUNDCRS`` under that code.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    folded = auth_name.casefold()
    return tuple(
        binding
        for binding in _bound_bindings(found, scheme, "code", str(code))
        if binding.auth_name.casefold() == folded
    )


def stored_bound_definition(
    found: DatabaseFile, table_name: str, auth_name: str, code: str
) -> str | None:
    """The ``BOUNDCRS`` WKT one database file stores for an object.

    Like :func:`bound_definition`, but for any database file, not only the
    one PROJ reads, and without taking a database that cannot be read for one
    that stores no such definition.

    Args:
        found: The proj.db to read, as :func:`required_database_file` gives it.
        table_name: The object's table, in ``object_view`` vocabulary.
        auth_name: The object's authority, as the database stores it.
        code: Its code.

    Returns:
        The WKT, or None when the object is not stored as a ``BOUNDCRS``.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    return _stored_bound_definition(found, table_name, auth_name, str(code))


def forget_bound_lookups() -> None:
    """Drop what the readers above keep for the files they were given.

    For a caller that finds the database was replaced while it read: what it
    read under the earlier file's identity may be of either file.
    """
    for kept in (
        _unpaired_bound_records,
        _bound_gaps,
        _recorded_object,
        _bound_records,
        _bound_bindings,
        _stored_bound_definition,
    ):
        kept.cache_clear()


@dataclass(frozen=True, slots=True)
class EsriDefinitionRow:
    """The ESRI WKT a build recorded for one object from Esri's data.

    Attributes:
        table_name: The object's table, in ``object_view`` vocabulary.
        auth_name: The object's authority.
        code: The object's code.
        esri_type: The Esri list it is from: ``"projcs"``, ``"geogtran"``...
        wkid: The code Esri lists the definition under.
        latest_auth_name: The authority of the code Esri lists the
            definition under now, this object's unless Esri superseded it.
        latest_code: That code.
        name: Esri's name for it.
        wkt: Esri's ESRI WKT 1, verbatim; None where Esri states none, as for
            a few transformations it states in WKT 2 only.
        wkt2: Esri's WKT 2, verbatim; None where Esri states none, or the
            database was built before it was recorded.
        esri_version: The Projection Engine version Esri added it in.
        deprecated: Whether Esri marks it deprecated or superseded.
        release: The release of Esri's data it is from, such as ``"3.6.0"``.
        source: The project and commit that release was read at.
    """

    table_name: str
    auth_name: str
    code: str
    esri_type: str
    wkid: int
    latest_auth_name: str
    latest_code: str
    name: str
    wkt: str | None
    wkt2: str | None
    esri_version: str | None
    deprecated: bool
    release: str
    source: str | None


def esri_definitions_recorded(found: DatabaseFile) -> bool:
    """Whether a database file records Esri definitions at all.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    return _esri_definitions_recorded(found)


def esri_definition_rows(
    found: DatabaseFile, auth_name: str, code: str
) -> tuple[EsriDefinitionRow, ...]:
    """The Esri definitions a database file records under one code.

    Args:
        found: The proj.db to read, as :func:`required_database_file` gives it.
        auth_name: The authority, in any ASCII case.
        code: The code, spelled as :func:`stored_code` spells it.

    Returns:
        The rows, one per object of that code, ordered by table; empty when
        none is recorded or the database records no Esri definitions.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    return _esri_definition_rows(found, auth_name, str(code))


def object_tables(found: DatabaseFile, auth_name: str, code: str) -> tuple[str, ...]:
    """The ``object_view`` tables one code names objects in, in a database file.

    Like :func:`objects_named`, but for any database file, and raising on a
    database that cannot be read rather than answering that it cannot say.

    Raises:
        sqlite3.Error: If the database cannot be read.
    """
    return _object_tables(found, auth_name, str(code))


@lru_cache(maxsize=8)
def _esri_definitions_recorded(found: DatabaseFile) -> bool:
    return bool(_esri_columns(found))


@lru_cache(maxsize=8)
def _esri_columns(found: DatabaseFile) -> frozenset[str]:
    """The columns of a database file's Esri table; none when it has no table."""
    with closing(_read_only(found)) as connection:
        return frozenset(
            str(column)
            for (column,) in connection.execute(
                f"SELECT name FROM pragma_table_info('{_ESRI_DEFINITION_TABLE}')"
            )
        )


@lru_cache(maxsize=1024)
def _esri_definition_rows(
    found: DatabaseFile, auth_name: str, code: str
) -> tuple[EsriDefinitionRow, ...]:
    columns = _esri_columns(found)
    if not columns:
        return ()
    # A database built before WKT 2 was recorded has no wkt2 column.
    wkt2 = "wkt2" if "wkt2" in columns else "NULL"
    with closing(_read_only(found)) as connection:
        rows = connection.execute(
            "SELECT table_name, auth_name, code, esri_type, wkid, latest_auth_name, "
            f"latest_code, name, wkt, {wkt2}, esri_version, deprecated, release, "
            f"source FROM {_ESRI_DEFINITION_TABLE} "
            "WHERE auth_name = ? COLLATE NOCASE AND code = ? ORDER BY table_name",
            (auth_name, code),
        ).fetchall()
    return tuple(
        EsriDefinitionRow(
            str(table),
            str(auth),
            str(stored),
            str(esri_type),
            int(wkid),
            str(latest_auth),
            str(latest_code),
            str(name),
            _optional(wkt),
            _optional(wkt2_text),
            _optional(esri_version),
            bool(deprecated),
            str(release),
            _optional(source),
        )
        for (
            table,
            auth,
            stored,
            esri_type,
            wkid,
            latest_auth,
            latest_code,
            name,
            wkt,
            wkt2_text,
            esri_version,
            deprecated,
            release,
            source,
        ) in rows
    )


@lru_cache(maxsize=1024)
def _object_tables(found: DatabaseFile, auth_name: str, code: str) -> tuple[str, ...]:
    with closing(_read_only(found)) as connection:
        rows = connection.execute(
            "SELECT DISTINCT table_name FROM object_view "
            "WHERE auth_name = ? COLLATE NOCASE AND code = ? ORDER BY table_name",
            (auth_name, code),
        ).fetchall()
    return tuple(str(table) for (table,) in rows)


_STORED_COLUMNS = (
    "i.identifier, i.table_name, i.auth_name, i.code, i.deprecated, r.kind, "
    "r.name, r.stated_auth_name, r.stated_code, r.version, r.sha256, "
    "r.persistable_reference, r.source"
)
# The same columns for a database that has no persistable reference table.
_UNREFERENCED_COLUMNS = (
    "i.identifier, i.table_name, i.auth_name, i.code, i.deprecated" + ", NULL" * 8
)


@lru_cache(maxsize=8)
def _references_recorded(found: DatabaseFile) -> bool:
    """Whether one database file has the persistable reference table."""
    try:
        with closing(_read_only(found)) as connection:
            return _has_table(connection, _PERSISTABLE_REFERENCE_TABLE)
    except sqlite3.Error as error:
        logger.debug("could not read %s: %s", found[0], error)
        return False


def names_bound_crs(alias: str) -> str:
    """SQL true when the identifier row ``alias`` names a ``BOUNDCRS``.

    proj.db stores a bound CRS as a geodetic or projected CRS row whose text
    definition is the whole ``BOUNDCRS`` WKT.
    """
    return " OR ".join(
        f"({alias}.table_name = '{table}' AND EXISTS (SELECT 1 FROM {table} o "
        f"WHERE o.auth_name = {alias}.auth_name AND o.code = {alias}.code "
        f"AND ltrim(o.text_definition) LIKE '{_BOUND_KEYWORD}%'))"
        for table in _BOUND_TABLES
    )


def bound_crs_row(table: str, text_definition: object) -> bool:
    """Whether a CRS row is a ``BOUNDCRS``, as :func:`names_bound_crs` tells one.

    Args:
        table: The row's table, in PROJ's ``object_view`` vocabulary.
        text_definition: The row's text definition, None when it has none.
    """
    if table not in _BOUND_TABLES or text_definition is None:
        return False
    # As SQLite's ltrim and LIKE take it: spaces trimmed, ASCII case ignored.
    prefix = str(text_definition).lstrip(" ")[: len(_BOUND_KEYWORD)]
    return prefix.isascii() and prefix.upper() == _BOUND_KEYWORD


def _identifier_table(connection: sqlite3.Connection) -> str | None:
    """The identifier table a database has: the current one, else the former."""
    return next(
        (
            candidate
            for candidate in (_IDENTIFIER_TABLE, _LEGACY_IDENTIFIER_TABLE)
            if _has_table(connection, candidate)
        ),
        None,
    )


@lru_cache(maxsize=8)
def _unpaired_bound_records(found: DatabaseFile, scheme: str) -> tuple[str, ...]:
    """The bound CRS ids of one database file that have no pair.

    A failed read is raised, not cached and not answered with none.
    """
    with closing(_read_only(found)) as connection:
        table = _identifier_table(connection)
        if table is None:
            return ()
        unpaired = (
            f" AND NOT EXISTS (SELECT 1 FROM {_BOUND_CRS_TABLE} b "
            "WHERE b.scheme = i.scheme AND b.identifier = i.identifier)"
            if _has_table(connection, _BOUND_CRS_TABLE)
            else ""
        )
        rows = connection.execute(
            f"SELECT i.identifier FROM {table} i WHERE i.scheme = ? "
            f"AND ({names_bound_crs('i')}){unpaired} ORDER BY i.identifier",
            (scheme,),
        ).fetchall()
    return tuple(str(identifier) for (identifier,) in rows)


@dataclass(frozen=True, slots=True)
class _BoundGaps:
    """What the bound records of one database file leave a lookup by pair unsure of.

    Attributes:
        unidentified: Each bound CRS with a record whose pair is recorded
            nowhere, as ``"AUTH:CODE"``, with why: every lookup is refused.
        restated: Each record restating a recorded id with a pair not recorded
            for it: the pair, authorities casefolded and codes as stored, the
            ``"AUTH:CODE"`` of its bound CRS, its id, and why. A lookup by that
            pair is refused.
    """

    unidentified: tuple[tuple[str, str], ...] = ()
    restated: tuple[tuple[tuple[str, str, str, str], str, str, str], ...] = ()


@lru_cache(maxsize=8)
def _bound_gaps(found: DatabaseFile, scheme: str) -> _BoundGaps:
    """The bound records of one database file whose pair a build did not record.

    A failed read is raised, not cached and not answered with none.
    """
    with closing(_read_only(found)) as connection:
        history = _catalogue_bound_crs(connection, scheme)
        claimed = history.claimed
        if not claimed and not history.restated:
            return _BoundGaps()
        table = _identifier_table(connection)
        held: dict[tuple[str, str], bool] = {}
        for crs in _BOUND_TABLES:
            named = (
                "0"
                if table is None
                else f"EXISTS (SELECT 1 FROM {table} i WHERE i.scheme = ? "
                f"AND i.table_name = '{crs}' AND i.auth_name = o.auth_name "
                "AND i.code = o.code)"
            )
            rows = connection.execute(
                f"SELECT o.auth_name, o.code, {named} FROM {crs} o "
                f"WHERE ltrim(o.text_definition) LIKE '{_BOUND_KEYWORD}%'",
                () if table is None else (scheme,),
            ).fetchall()
            for auth_name, code, has_id in rows:
                key = (str(auth_name), str(code))
                if key in claimed:
                    held[key] = held.get(key, False) or bool(has_id)
        # Restated records count whatever their code holds now; the others
        # only while their bound CRS is in the database.
        stated = set(history.restated) | {
            identifier
            for key, claim in claimed.items()
            if key in held
            for identifier in claim.records
            if identifier
        }
        recordings = (
            {}
            if table is None or not stated
            else _recordings(connection, table, scheme, stated)
        )
    fallback = (
        "the database was built before OSDU ids were recorded"
        if table is None
        else "no OSDU id is recorded for it"
    )
    unidentified: list[tuple[str, str]] = []
    for (auth_name, code), has_id in held.items():
        claim = claimed[(auth_name, code)]
        # Each record counts on its own: an id naming the bound CRS vouches
        # for its own record, and a record recorded since under another code
        # is accounted for there.
        unaccounted = sorted(
            (
                (identifier, record)
                for identifier, record in claim.records.items()
                if _unaccounted(identifier, record, recordings)
            ),
            key=lambda item: item[0],
        )
        if unaccounted:
            identifier, record = unaccounted[0]
            if not identifier:
                reason = f"another record of it: {record.why}" if has_id else record.why
            else:
                reason = f"its record {identifier!r} has no id recorded: {record.why}"
        elif has_id or claim.records or not claim.written:
            continue
        else:
            # Written by a catalogue build that reported no record of it, as
            # one before ids were recorded did.
            reason = fallback
        unidentified.append((f"{auth_name}:{code}", reason))
    # Its pair known, a record restating its id refuses that pair alone.
    restated = sorted(
        (record.pair, record.code, identifier, record.why)
        for identifier, record in history.restated.items()
        if record.pair is not None and _unaccounted(identifier, record, recordings)
    )
    return _BoundGaps(tuple(sorted(unidentified)), tuple(restated))


# How an id is recorded: the table, authority and code, as stored, of the
# object it names, and the pair recorded for it, authorities casefolded and
# codes as stored, None for none.
type _Recording = tuple[str, str, str, tuple[str, str, str, str] | None]


@dataclass(frozen=True, slots=True)
class _Unrecorded:
    """A catalogue bound record whose binding a build did not record.

    Attributes:
        why: Why, as a clause.
        kept: How its id was recorded and kept as it was, for a record an
            earlier build recorded the id of otherwise; None for one whose id
            was not recorded.
        pair: The pair such a record states, compared as a lookup compares
            one; None for one whose id was not recorded.
        code: The ``"AUTH:CODE"`` such a record states.
    """

    why: str
    kept: _Recording | None = None
    pair: tuple[str, str, str, str] | None = None
    code: str = ""


@dataclass
class _Claim:
    """What the build history tells of a bound CRS a catalogue had the word on.

    Attributes:
        records: Each bound record of it whose id a build did not record, by
            its id, ``""`` for one that states none.
        written: Whether a catalogue build wrote it and no id has been moved
            off it since: with no record of it reported and no id naming it,
            its records are then not known, as in a database built before ids
            were recorded.
    """

    records: dict[str, _Unrecorded] = field(default_factory=dict)
    written: bool = False


@dataclass
class _History:
    """What a database's build history tells of the bound records left out.

    Attributes:
        claimed: The bound CRSs a catalogue had the latest word on, by
            authority and code, the code as proj.db stores it.
        restated: Each bound record restating a recorded id with a pair not
            recorded for it, by its id, with the ``"AUTH:CODE"`` it states.
            Kept by id, not by that code, whatever a later build writes
            there: only what is recorded for the id settles it.
    """

    claimed: dict[tuple[str, str], _Claim] = field(default_factory=dict)
    restated: dict[str, _Unrecorded] = field(default_factory=dict)


def _unaccounted(
    identifier: str, record: _Unrecorded, recordings: Mapping[str, _Recording]
) -> bool:
    """Whether a record's binding is still not what is recorded for its id.

    One whose id was not recorded is accounted for once it is, under whichever
    code and pair: a later build recorded it, and said so last. One whose id
    was kept as it was, once that recording changed, for the same reason. One
    that states no id never is.
    """
    if not identifier:
        return True
    now = recordings.get(identifier)
    return now is None if record.kept is None else now == record.kept


def _recordings(
    connection: sqlite3.Connection, table: str, scheme: str, identifiers: set[str]
) -> dict[str, _Recording]:
    """How some ids of a scheme are recorded, for those the database records."""
    paired = _has_table(connection, _BOUND_CRS_TABLE)
    pair = (
        "b.base_crs_auth_name, b.base_crs_code, b.transformation_auth_name, "
        "b.transformation_code"
        if paired
        else "NULL, NULL, NULL, NULL"
    )
    joined = (
        f" LEFT JOIN {_BOUND_CRS_TABLE} b "
        "ON b.scheme = i.scheme AND b.identifier = i.identifier"
        if paired
        else ""
    )
    found: dict[str, _Recording] = {}
    ordered = sorted(identifiers)
    for start in range(0, len(ordered), 500):
        chunk = ordered[start : start + 500]
        rows = connection.execute(
            f"SELECT i.identifier, i.table_name, i.auth_name, i.code, {pair} "
            f"FROM {table} i{joined} WHERE i.scheme = ? "
            f"AND i.identifier IN ({', '.join('?' * len(chunk))})",
            (scheme, *chunk),
        )
        for identifier, table_name, auth_name, code, *stated in rows:
            found[str(identifier)] = (
                str(table_name),
                str(auth_name),
                stored_code(str(code)),
                _compared_pair(stated),
            )
    return found


def _compared_pair(values: object) -> tuple[str, str, str, str] | None:
    """A pair as one is compared: authorities casefolded, codes as stored."""
    if not isinstance(values, (list, tuple)) or len(values) != 4:
        return None
    if any(value is None or value == "" for value in values):
        return None
    base_auth, base_code, operation_auth, operation_code = (str(v) for v in values)
    return (
        base_auth.casefold(),
        stored_code(base_code),
        operation_auth.casefold(),
        stored_code(operation_code),
    )


def _catalogue_bound_crs(connection: sqlite3.Connection, scheme: str) -> _History:
    """The bound CRSs a catalogue had the latest word on, and the records left out.

    The build history is read in order, and each object goes to the build that
    last wrote it, or a catalogue that later stated a bound record of it
    without its id being recorded. So a bound CRS a register wrote last is the
    register's, even where a catalogue once wrote that code, and one a register
    wrote is the catalogue's too once a catalogue states a bound record of it.
    One a catalogue build moved an id off, to another object, is no longer
    that record's, unless that build wrote it again.

    Each bound record whose id a catalogue build did not record is kept, by its
    id, until a later build writes the object, or moves that record's id off
    it: a move leaves the other records of the object as they were. A record
    restating a recorded id with a pair not recorded for it is kept by its id
    alone, whatever a later build writes at the code it states, until a later
    catalogue build states the id again, moves it or reports it settled, with
    the pair recorded for it. Whether a later build recorded either kind since
    is for the caller to tell.
    """
    history = _History()
    claimed, restated = history.claimed, history.restated
    if not _has_table(connection, _BUILD_HISTORY_TABLE):
        return history
    reports = connection.execute(
        f"SELECT report FROM {_BUILD_HISTORY_TABLE} ORDER BY sequence"
    ).fetchall()
    for (text,) in reports:
        try:
            report = json.loads(text)
        except ValueError:
            continue
        if not isinstance(report, dict):
            continue
        catalogue = _catalogue_build(report)
        identifiers = report.get("identifiers")
        if not (
            catalogue
            and isinstance(identifiers, dict)
            and identifiers.get("scheme") == scheme
        ):
            identifiers = None
        if identifiers is not None:
            # Before what it wrote: an object it moved an id off and wrote
            # again is the catalogue's still. The moved record is no longer
            # one of its records, but any other left without its binding is.
            for key, identifier in _moved_off(report):
                restated.pop(identifier, None)
                if (claim := claimed.get(key)) is not None:
                    claim.records.pop(identifier, None)
                    claim.written = False
            for identifier in identifiers.get("restatements_settled") or ():
                restated.pop(str(identifier), None)
        for entry in _entries(report.get("imported")):
            table, auth_name, code = (
                str(entry.get(part) or "") for part in ("table", "auth_name", "code")
            )
            if table not in _BOUND_TABLES or not auth_name or not code:
                continue
            key = (auth_name, stored_code(code))
            if catalogue:
                claimed[key] = _Claim(written=True)
            else:
                claimed.pop(key, None)
        if identifiers is None:
            continue
        for entry in _entries(identifiers.get("unmapped")):
            auth_name = str(entry.get("auth_name") or "")
            code = str(entry.get("code") or "")
            if not auth_name or not code:
                continue
            key = (auth_name, stored_code(code))
            if key in claimed or _bound_record(entry):
                claimed.setdefault(key, _Claim()).records[
                    str(entry.get("identifier") or "")
                ] = _Unrecorded(str(entry.get("reason") or "its id is not recorded"))
        for entry in _entries(identifiers.get("warnings")):
            if (found := _restatement(entry)) is not None:
                restated[found[0]] = found[1]
    return history


def _restatement(entry: Mapping[str, object]) -> tuple[str, _Unrecorded] | None:
    """A report's warning of a bound record restating a recorded id, by its id.

    None for any other warning: one stating no record, pair or recording.
    """
    kept = entry.get("recorded")
    identifier = str(entry.get("identifier") or "")
    auth_name = str(entry.get("auth_name") or "")
    code = str(entry.get("code") or "")
    pair = _compared_pair(entry.get("pair"))
    if not (
        isinstance(kept, dict)
        and identifier
        and auth_name
        and code
        and pair is not None
        and _bound_record(entry)
    ):
        return None
    return identifier, _Unrecorded(
        str(entry.get("reason") or "its binding is not recorded"),
        (
            str(kept.get("table_name") or ""),
            str(kept.get("auth_name") or ""),
            stored_code(str(kept.get("code") or "")),
            _compared_pair(kept.get("pair")),
        ),
        pair,
        f"{auth_name}:{stored_code(code)}",
    )


def open_restatements(connection: sqlite3.Connection, scheme: str) -> frozenset[str]:
    """The ids of bound records restated with a pair a build could not record.

    For a build to tell which of them it settles, by recording the id again
    with the pair recorded for it. Read from the build history of the database
    the connection is to.

    Args:
        connection: A connection to the database, its build history included.
        scheme: The identifying scheme, for example ``"OSDU"``.
    """
    return frozenset(_catalogue_bound_crs(connection, scheme).restated)


def _moved_off(report: Mapping[str, object]) -> list[tuple[tuple[str, str], str]]:
    """The bound CRSs a build moved an id off, and the id.

    A build reports each id it moved with the object it named before and the
    one it names now, or none for one it removed, as it removes an id the
    catalogue now publishes for more than one object: either way the id is off
    the earlier object. A change of only the inactive flag moves nothing.

    Read from the entry's ``previous_object`` and ``now_object``; a report from
    before those were written states the objects only as text, ``"<table>
    <auth>:<code>"`` or ``"nothing: <why>"``, which is read instead.

    Returns:
        By authority and code, the code as proj.db stores it, with the id.
    """
    overrides = report.get("overrides")
    if not isinstance(overrides, dict):
        return []
    moved: list[tuple[tuple[str, str], str]] = []
    for entry in _entries(overrides.get("identifiers")):
        if "previous_object" in entry:
            previous = _stated_object(entry.get("previous_object"))
            now = _stated_object(entry.get("now_object"))
            removed = entry.get("now_object") is None
        else:
            previous = _named_object(entry.get("previous"))
            now = _named_object(entry.get("now"))
            removed = str(entry.get("now") or "").startswith("nothing:")
        if previous is None or (now is None and not removed) or previous == now:
            continue
        if previous[0] in _BOUND_TABLES:
            moved.append((previous[1:], str(entry.get("identifier") or "")))
    return moved


def _stated_object(value: object) -> tuple[str, str, str] | None:
    """The table, authority and stored code of an object a report states."""
    if not isinstance(value, dict):
        return None
    table, auth_name, code = (
        str(value.get(part) or "") for part in ("table_name", "auth_name", "code")
    )
    if not (table and auth_name and code):
        return None
    return table, auth_name, stored_code(code)


_NAMED_OBJECT = re.compile(r"(\w+) ([^:]+):(.+?)(?: \(inactive\))?")


def _named_object(text: object) -> tuple[str, str, str] | None:
    """The table, authority and stored code of an object a report names."""
    found = _NAMED_OBJECT.fullmatch(str(text or ""))
    if found is None:
        return None
    table, auth_name, code = found.groups()
    return table, auth_name, stored_code(code)


def _bound_record(entry: Mapping[str, object]) -> bool:
    """Whether a report's entry is of a bound CRS record.

    Its type is stated from this version on; an earlier entry says so only in
    an id of the record, when it has one.
    """
    if "type" in entry:
        return entry["type"] == "BoundCRS"
    return ":Bound" in str(entry.get("identifier") or "")


def _catalogue_build(report: Mapping[str, object]) -> bool:
    """Whether a build report is of a catalogue build, not of a register's.

    Only a catalogue build records ids, so only its report fills in their
    sections; a register's writes them empty. One from before ids were recorded
    is told by its source: a register is read over the GeoRepository API, at a
    URL, and a catalogue from a manifest file.
    """
    if report.get("identifiers") or report.get("persistable_references"):
        return True
    return (
        not str(report.get("source") or "").lower().startswith(("http://", "https://"))
    )


def _entries(value: object) -> list[Mapping[str, object]]:
    """The entries of a report's list, those that are objects."""
    return (
        [entry for entry in value if isinstance(entry, dict)]
        if isinstance(value, list)
        else []
    )


@lru_cache(maxsize=1024)
def _recorded_object(
    found: DatabaseFile, scheme: str, identifier: str
) -> IdentifiedObject | None:
    """Look one identifier up in one database file, the former table too.

    A failed read is raised, not cached and not answered with none.
    """
    with closing(_read_only(found)) as connection:
        table = _identifier_table(connection)
        if table is None:
            return None
        row = connection.execute(
            f"SELECT table_name, auth_name, code, deprecated FROM {table} "
            "WHERE scheme = ? AND identifier = ?",
            (scheme, identifier),
        ).fetchone()
    if row is None:
        return None
    table_name, auth_name, code, deprecated = row
    return IdentifiedObject(
        table_name=str(table_name),
        auth_name=str(auth_name),
        code=str(code),
        deprecated=bool(deprecated),
    )


@lru_cache(maxsize=256)
def _bound_records(
    found: DatabaseFile,
    scheme: str,
    base_auth_name: str,
    base_code: str,
    transformation_auth_name: str,
    transformation_code: str,
) -> tuple[BoundRecord, ...]:
    """The bound records of one database file binding one pair.

    The reference is joined from the left, so a record without one is still
    found. A failed read is raised, not cached and not answered with none.
    """
    with closing(_read_only(found)) as connection:
        if not _has_table(connection, _BOUND_CRS_TABLE):
            return ()
        referenced = _has_table(connection, _PERSISTABLE_REFERENCE_TABLE)
        reference = (
            f"LEFT JOIN {_PERSISTABLE_REFERENCE_TABLE} r "
            "ON r.scheme = i.scheme AND r.identifier = i.identifier "
            if referenced
            else ""
        )
        rows = connection.execute(
            f"SELECT {_STORED_COLUMNS if referenced else _UNREFERENCED_COLUMNS}, "
            "b.base_crs_auth_name, b.transformation_auth_name "
            f"FROM {_BOUND_CRS_TABLE} b JOIN {_IDENTIFIER_TABLE} i "
            f"ON i.scheme = b.scheme AND i.identifier = b.identifier {reference}"
            "WHERE b.scheme = ? AND b.base_crs_code = ? "
            "AND b.transformation_code = ? ORDER BY i.identifier",
            (scheme, base_code, transformation_code),
        ).fetchall()
    authorities = (base_auth_name.casefold(), transformation_auth_name.casefold())
    return tuple(
        BoundRecord(
            identifier=str(row[0]),
            deprecated=bool(row[4]),
            # The digest is never NULL in a reference row, so NULL is no row.
            reference=None if row[10] is None else _stored_reference(row[:13]),
            table_name=str(row[1]),
            auth_name=str(row[2]),
            code=str(row[3]),
        )
        for row in rows
        if (str(row[13]).casefold(), str(row[14]).casefold()) == authorities
    )


@lru_cache(maxsize=256)
def _bound_bindings(
    found: DatabaseFile, scheme: str, column: str, value: str
) -> tuple[BoundBinding, ...]:
    """The bound CRS ids of one database file matching on one identifier column.

    The pair is joined from the left, so a record without one is still found,
    and the former identifier table is read too: a database built before
    pairs were recorded has the ids of its bound records and no pair for any.
    A failed read is raised, not cached and not answered with none.
    """
    with closing(_read_only(found)) as connection:
        table = _identifier_table(connection)
        if table is None:
            return ()
        paired = _has_table(connection, _BOUND_CRS_TABLE)
        pair = (
            "b.base_crs_auth_name, b.base_crs_code, b.transformation_auth_name, "
            "b.transformation_code"
            if paired
            else "NULL, NULL, NULL, NULL"
        )
        joined = (
            f"LEFT JOIN {_BOUND_CRS_TABLE} b "
            "ON b.scheme = i.scheme AND b.identifier = i.identifier "
            if paired
            else ""
        )
        rows = connection.execute(
            f"SELECT i.identifier, i.deprecated, i.auth_name, i.code, {pair} "
            f"FROM {table} i {joined}WHERE i.scheme = ? AND i.{column} = ? "
            f"AND ({names_bound_crs('i')}) ORDER BY i.identifier",
            (scheme, value),
        ).fetchall()
    return tuple(
        BoundBinding(
            identifier=str(identifier),
            deprecated=bool(deprecated),
            auth_name=str(auth_name),
            code=str(code),
            # The four are NOT NULL in a pair row, so one NULL is no row.
            pair=None
            if pair[0] is None
            else (str(pair[0]), str(pair[1]), str(pair[2]), str(pair[3])),
        )
        for identifier, deprecated, auth_name, code, *pair in rows
    )


@lru_cache(maxsize=256)
def _stored_bound_definition(
    found: DatabaseFile, table_name: str, auth_name: str, code: str
) -> str | None:
    """Read the ``BOUNDCRS`` WKT of one row of one database file.

    A failed read is raised, not cached and not answered with none.
    """
    if table_name not in _BOUND_TABLES:
        return None
    with closing(_read_only(found)) as connection:
        if not _has_text_definition(connection, table_name):
            return None
        row = connection.execute(
            f"SELECT text_definition FROM {table_name} "
            "WHERE auth_name = ? AND code = ?",
            (auth_name, code),
        ).fetchone()
    if row is None or not bound_crs_row(table_name, row[0]):
        return None
    return str(row[0])


@lru_cache(maxsize=256)
def _stored_rows(
    found: DatabaseFile, where: str, parameters: tuple[str, ...]
) -> tuple[StoredReferenceRow, ...]:
    """Run one filtered query for persistable references, once per database."""
    if not _references_recorded(found):
        return ()
    statement = (
        f"SELECT {_STORED_COLUMNS} FROM {_IDENTIFIER_TABLE} i "
        f"JOIN {_PERSISTABLE_REFERENCE_TABLE} r "
        "ON r.scheme = i.scheme AND r.identifier = i.identifier "
        f"WHERE {where} ORDER BY i.identifier"
    )
    try:
        with closing(_read_only(found)) as connection:
            rows = connection.execute(statement, parameters).fetchall()
    except sqlite3.Error as error:
        logger.debug("could not read persistable references of %s: %s", found[0], error)
        return ()
    return tuple(_stored_reference(row) for row in rows)


def _stored_reference(row: tuple[object, ...]) -> StoredReferenceRow:
    """One row of ``_STORED_COLUMNS`` as the reference it records."""
    (
        identifier,
        table_name,
        auth_name,
        code,
        deprecated,
        kind,
        name,
        stated_auth_name,
        stated_code,
        version,
        digest,
        payload,
        source,
    ) = row
    return StoredReferenceRow(
        identifier=str(identifier),
        table_name=str(table_name),
        auth_name=str(auth_name),
        code=str(code),
        deprecated=bool(deprecated),
        kind=str(kind),
        name=_optional(name),
        stated_auth_name=_optional(stated_auth_name),
        stated_code=_optional(stated_code),
        version=_optional(version),
        sha256=str(digest),
        payload=str(payload),
        source=_optional(source),
    )


@lru_cache(maxsize=256)
def _recorded_ids(
    found: DatabaseFile, where: str, parameters: tuple[str, ...]
) -> tuple[str, ...]:
    """Run one filtered query against the identifier table, once per database."""
    try:
        with closing(_read_only(found)) as connection:
            if not _has_table(connection, _IDENTIFIER_TABLE):
                return ()
            rows = connection.execute(
                f"SELECT identifier FROM {_IDENTIFIER_TABLE} WHERE {where} "
                "ORDER BY identifier",
                parameters,
            ).fetchall()
    except sqlite3.Error as error:
        logger.debug("could not read identifiers of %s: %s", found[0], error)
        return ()
    return tuple(str(identifier) for (identifier,) in rows)


@lru_cache(maxsize=8)
def _reference_gaps(found: DatabaseFile) -> Mapping[str, str]:
    """The records each build of one database recorded no reference for."""
    gaps: dict[str, str] = {}
    try:
        with closing(_read_only(found)) as connection:
            if not _has_table(connection, _BUILD_HISTORY_TABLE):
                return gaps
            reports = connection.execute(
                f"SELECT report FROM {_BUILD_HISTORY_TABLE} ORDER BY sequence"
            ).fetchall()
    except sqlite3.Error as error:
        logger.debug("could not read build history of %s: %s", found[0], error)
        return gaps
    for (report,) in reports:
        try:
            stated = json.loads(report).get("persistable_references") or {}
        except (ValueError, AttributeError):
            continue
        for group, described in (
            ("missing", "the catalogue record {id} states no persistableReference"),
            (
                "invalid",
                "the persistableReference the catalogue record {id} states was "
                "not recorded because {reason}",
            ),
        ):
            for entry in stated.get(group) or ():
                if not isinstance(entry, dict) or not entry.get("identifier"):
                    continue
                identifier = str(entry["identifier"])
                gaps[identifier] = described.format(
                    id=repr(identifier), reason=entry.get("reason") or "it is unusable"
                )
    return gaps


def _read_only(found: DatabaseFile) -> sqlite3.Connection:
    """Open one database file for reading."""
    return read_only(found[0])


def _optional(value: object) -> str | None:
    """A nullable column as text."""
    return None if value is None else str(value)


def _read_into(
    found: dict[tuple[str, str], str],
    names: dict[str, str],
    codes: dict[str, tuple[str, str]],
    database: Path,
) -> None:
    """Collect the bound CRS rows of one database, by code and by name."""
    ambiguous: set[str] = set()
    shared: set[str] = set()
    with closing(read_only(database)) as connection:
        for table in _CRS_TABLES:
            if not _has_text_definition(connection, table):
                continue
            rows = connection.execute(
                f"SELECT auth_name, code, name, text_definition FROM {table} "
                "WHERE text_definition IS NOT NULL"
            )
            for auth_name, code, name, text in rows:
                if not str(text).lstrip().upper().startswith(_BOUND_KEYWORD):
                    continue
                found.setdefault((str(auth_name).casefold(), str(code)), str(text))
                if not name:
                    continue
                key = str(name).strip().casefold()
                if key in names and names[key] != str(text):
                    ambiguous.add(key)
                names.setdefault(key, str(text))
                if codes.setdefault(key, (str(auth_name), str(code))) != (
                    str(auth_name),
                    str(code),
                ):
                    shared.add(key)
    for key in ambiguous:
        del names[key]
    for key in ambiguous | shared:
        del codes[key]


def _has_text_definition(connection: sqlite3.Connection, table: str) -> bool:
    """Whether a table exists in this database and carries a text definition."""
    columns = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return any(column[1] == "text_definition" for column in columns)


@dataclass(frozen=True, slots=True)
class GridDataset:
    """A grid transformation identified by the grid files it reads.

    Attributes:
        method_code: EPSG code of the method, for example ``"9615"`` for NTv2.
        method_name: EPSG name of that method.
        files: The grid file parameters, each as an EPSG parameter code, the
            parameter's name, and the file name the database states. NADCON
            states two, one per direction; NTv2 states one.
    """

    method_code: str
    method_name: str
    files: tuple[tuple[str, str, str], ...]


def grid_dataset(name: str) -> GridDataset | None:
    """Find a grid transformation by the bare name of the grid it reads.

    A grid is named differently by every dialect that references it -- EPSG
    states ``A66 National (13.09.01).gsb``, another dialect
    ``A66_National_13_09_01``, PROJ ships it as
    ``au_icsm_A66_National_13_09_01.tif``. Punctuation is normalized, and PROJ's
    grid-alternatives table supplies modern and legacy filename aliases. The
    result retains the original method and file parameters PROJ accepts in a
    definition; provider prefixes are never guessed or stripped.

    Args:
        name: The grid name, with or without an extension. Punctuation, case
            and spacing are ignored; ``A66_National_13_09_01`` and
            ``A66 National (13.09.01)`` are the same grid.

    Returns:
        The transformation, or None when the database references no such grid,
        or references it from transformations that disagree on the method or on
        which files it reads, in which case there is no single answer to give.

    Example:
        >>> grid_dataset("conus").method_name  # doctest: +SKIP
        'NADCON'
    """
    index, reads = _grid_datasets(database_identity())
    found = index.get(_grid_key(name))
    if not found:
        return None
    # Rows that agree on the method and on the files PROJ reads are the same
    # transformation written two ways, which several EPSG entries are: one
    # states "rdtrans2008", another "rdtrans2008.gsb".
    shapes = {
        (
            dataset.method_code,
            tuple(reads.get(k, k) for k in (_grid_key(f) for _, _, f in dataset.files)),
        )
        for dataset in found
    }
    if len(shapes) != 1:
        return None
    # The spelling that carries file extensions is the one PROJ's own grid
    # alternatives are keyed by.
    return max(found, key=_spelling)


def _spelling(dataset: GridDataset) -> tuple[int, tuple[str, ...]]:
    """Rank one spelling of a grid transformation against another."""
    names = tuple(file for _, _, file in dataset.files)
    return sum("." in name for name in names), names


def _grid_key(name: str) -> str:
    """Normalize punctuation and extensions without guessing filename aliases."""
    text = name.strip()
    # Only a known grid extension is dropped. Taking everything after the last
    # dot would cut "A66 National (13.09.01)" down to "A66 National (13.09".
    if (suffix := PurePosixPath(text).suffix.casefold()) in _GRID_SUFFIXES:
        text = text[: -len(suffix)]
    return "".join(character for character in text if character.isalnum()).casefold()


@lru_cache(maxsize=8)
def _grid_datasets(
    identity: DatabaseIdentity,
) -> tuple[Mapping[str, tuple[GridDataset, ...]], Mapping[str, str]]:
    """Every grid transformation in the active databases, by grid name.

    Also returns the file PROJ reads for each grid name it has an alternative
    for. Read once per data directory, like the bound CRS definitions above,
    and for the same reason.
    """
    found: dict[str, set[GridDataset]] = {}
    reads: dict[str, str] = {}
    for path, *_ in identity:
        database = Path(path)
        if not database.is_file():
            continue
        try:
            _read_grids_into(found, reads, database)
        except sqlite3.Error as error:
            logger.debug(
                "could not read grid transformations of %s: %s", database, error
            )
        break
    return {key: tuple(datasets) for key, datasets in found.items()}, reads


def _read_grids_into(
    found: dict[str, set[GridDataset]], reads: dict[str, str], database: Path
) -> None:
    """Index one database's grid transformations by each grid name it reads."""
    with closing(read_only(database)) as connection:
        if not _has_table(connection, "grid_transformation"):
            return
        rows = connection.execute(
            "SELECT method_code, method_name, "
            "grid_param_code, grid_param_name, grid_name, "
            "grid2_param_code, grid2_param_name, grid2_name "
            "FROM grid_transformation WHERE deprecated = 0 AND grid_name IS NOT NULL"
        )
        for (
            method_code,
            method_name,
            code,
            parameter,
            grid,
            code2,
            parameter2,
            grid2,
        ) in rows:
            files = [(str(code), str(parameter), str(grid))]
            if grid2:
                files.append((str(code2), str(parameter2), str(grid2)))
            dataset = GridDataset(
                method_code=str(method_code),
                method_name=str(method_name),
                files=tuple(files),
            )
            # Every file of one transformation shares a name in practice, but
            # each is indexed so that a reference to either one resolves.
            for _, _, file_name in files:
                found.setdefault(_grid_key(file_name), set()).add(dataset)

        if not _has_table(connection, "grid_alternatives"):
            return
        aliases: dict[str, set[GridDataset]] = {}
        for original, current, legacy in connection.execute(
            "SELECT original_grid_name, proj_grid_name, old_proj_grid_name "
            "FROM grid_alternatives"
        ):
            datasets = found.get(_grid_key(original), ())
            if current:
                key, read = _grid_key(original), _grid_key(current)
                # Names that normalize alike but read different files stay apart.
                reads[key] = read if reads.get(key, read) == read else key
            for alias in (current, legacy):
                if alias:
                    aliases.setdefault(_grid_key(alias), set()).update(datasets)
        for key, datasets in aliases.items():
            found.setdefault(key, set()).update(datasets)


@dataclass(frozen=True, slots=True)
class GridDownload:
    """Where PROJ downloads a grid file from, as proj.db gives it."""

    url: str
    open_license: bool


@dataclass(frozen=True, slots=True)
class _GridFileNames:
    """What proj.db's ``grid_alternatives`` says of the files PROJ reads."""

    newer: Mapping[str, str]
    """PROJ's current name for a file, by the name of its older release."""
    older: Mapping[str, str]
    """The name of a file's older release, by PROJ's current name for it."""
    downloads: Mapping[str, GridDownload]
    """Files PROJ may download directly, by either name."""


# A file's own address and terms where it states them, else its package's, as
# PROJ reads them.
_GRID_FILES_QUERY = (
    "SELECT ga.proj_grid_name, ga.old_proj_grid_name, "
    "COALESCE(NULLIF(ga.url, ''), gp.url), "
    "COALESCE(ga.direct_download, gp.direct_download), "
    "COALESCE(ga.open_license, gp.open_license) "
    "FROM grid_alternatives ga "
    "LEFT JOIN grid_packages gp ON gp.package_name = ga.package_name"
)


def other_grid_file_name(name: str) -> str | None:
    """The other name PROJ looks for a grid file under, where it does not find it.

    PROJ looks for a name with ``.tif`` in it under the name of its older
    release too, and any other name under the name of the release that
    replaced it, as proj.db's ``grid_alternatives`` gives them.

    Returns:
        The other name, or None where the database gives none.
    """
    names = _grid_file_names(database_identity())
    return (names.older if ".tif" in name else names.newer).get(name)


def grid_download(name: str) -> GridDownload | None:
    """Where PROJ downloads a grid file from when it may fetch it, if it knows.

    Only for a file proj.db marks as a direct download, by PROJ's name for it
    or by that of its older release.
    """
    return _grid_file_names(database_identity()).downloads.get(name)


@lru_cache(maxsize=8)
def _grid_file_names(identity: DatabaseIdentity) -> _GridFileNames:
    """Read once per data directory, like the grid transformations above."""
    newer: dict[str, str] = {}
    older: dict[str, str] = {}
    downloads: dict[str, GridDownload] = {}
    for path, *_ in identity:
        database = Path(path)
        if not database.is_file():
            continue
        try:
            with closing(read_only(database)) as connection:
                tables = ("grid_alternatives", "grid_packages")
                if not all(_has_table(connection, table) for table in tables):
                    break
                rows = connection.execute(_GRID_FILES_QUERY).fetchall()
        except sqlite3.Error as error:
            logger.debug("could not read grid files of %s: %s", database, error)
            break
        for current, legacy, url, direct, open_license in rows:
            if current and legacy and legacy != current:
                newer.setdefault(str(legacy), str(current))
                older.setdefault(str(current), str(legacy))
            if url and direct:
                download = GridDownload(url=str(url), open_license=bool(open_license))
                for name in filter(None, (current, legacy)):
                    downloads.setdefault(str(name), download)
        break
    return _GridFileNames(newer=newer, older=older, downloads=downloads)
