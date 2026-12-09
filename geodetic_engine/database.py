"""Which ``proj.db`` answers, and the versions of everything behind an answer.

The one place to ask what this installation runs: the releases of this
package, pyproj and PROJ, the proj-data grid release this package pins, the
``proj.db`` PROJ resolves codes against, the dataset version of every
authority it holds, and a fingerprint of every ``proj.db`` on PROJ's search
path.

Answers do not repeat any of this. A catalogue listing names the database
that answered it through :attr:`~geodetic_engine.catalog.Listing.database`,
read when asked for and never part of its JSON. A
:class:`~geodetic_engine.geodesy.TransformationResult` records the same
fingerprints as :attr:`DatabaseInfo.fingerprints`, so a listing and a
transformation made against one database can be tied together.

Example:
    >>> from geodetic_engine import database
    >>> info = database.info()
    >>> info.versions()["PROJ"] == info.proj_version
    True
    >>> "path" in info.to_json_dict()
    False
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import pyproj
from pyproj.database import get_authorities
from pyproj.exceptions import DataDirError

import geodetic_engine
from geodetic_engine._environment import PINNED_PROJ_DATA_VERSION
from geodetic_engine._referencing.database import (
    DatabaseIdentity,
    database_fingerprints,
    database_identity,
)
from geodetic_engine._sqlite import read_only
from geodetic_engine.errors import GeodeticEngineError

__all__ = [
    "Authority",
    "DatabaseError",
    "DatabaseInfo",
    "authorities",
    "info",
]


class DatabaseError(GeodeticEngineError):
    """PROJ has no ``proj.db`` to read, or the one it reads cannot be read.

    Raised when PROJ finds no data directory at all, when there is no
    ``proj.db`` on its search path, and when the database's ``metadata``
    table cannot be read.
    """


@dataclass(frozen=True, slots=True)
class Authority:
    """An authority whose objects the active database holds.

    Attributes:
        name: The authority as the database spells it, for example ``"EPSG"``.
        version: The version of its dataset the database holds, for example
            ``"v12.013"``, or None when the database states none.
        date: The date of that dataset, or None.
    """

    name: str
    version: str | None
    date: str | None

    def __str__(self) -> str:
        return self.name if self.version is None else f"{self.name} {self.version}"

    def to_json_dict(self) -> dict[str, str | None]:
        """The authority as JSON: ``name``, ``version`` and ``date``."""
        return {"name": self.name, "version": self.version, "date": self.date}


@dataclass(frozen=True, slots=True)
class DatabaseInfo:
    """The ``proj.db`` that answers, and the versions behind its answers.

    Attributes:
        path: The database PROJ resolves codes against: the first ``proj.db``
            on its search path.
        proj_version: The PROJ release this package runs.
        proj_data_version: The proj-data grid release this package pins to
            that PROJ release. The database's own claim, if it makes one, is
            ``metadata["PROJ_DATA.VERSION"]``.
        authorities: Every authority the database holds objects of, with the
            version and date of its dataset, as :func:`authorities` lists them.
        metadata: The database's own ``metadata`` table, for example
            ``{"EPSG.VERSION": "v12.013", ...}``.
        fingerprints: ``(path, SHA-256)`` of every ``proj.db`` on PROJ's
            search path, in search order. The same function computes
            :attr:`~geodetic_engine.geodesy.TransformationResult.database_fingerprints`,
            so equal fingerprints tie a listing to the transformations made
            against the same database. :meth:`to_json_dict` leaves the paths
            out unless asked for them.
    """

    path: str
    proj_version: str
    proj_data_version: str
    authorities: tuple[Authority, ...] = field(repr=False)
    metadata: Mapping[str, str] = field(repr=False, hash=False)
    fingerprints: tuple[tuple[str, str], ...] = field(repr=False)

    @property
    def epsg_version(self) -> str | None:
        """The EPSG dataset version, for example ``"v12.013"``."""
        return self.metadata.get("EPSG.VERSION")

    def versions(self) -> dict[str, str]:
        """Every component behind an answer, by name, ready for a version endpoint.

        ``geodetic-engine``, ``pyproj``, ``PROJ`` and ``PROJ-data`` first,
        then every authority whose dataset version the database states, in
        :attr:`~DatabaseInfo.authorities` order. An authority without a stated
        version is left out. The ``PROJ`` authority, whose version is the PROJ
        release the database was built for, does not replace the ``PROJ``
        this package runs; it stays in :attr:`~DatabaseInfo.metadata` as
        ``PROJ.VERSION``.

        Example:
            >>> from geodetic_engine import database
            >>> list(database.info().versions())[:4]
            ['geodetic-engine', 'pyproj', 'PROJ', 'PROJ-data']
        """
        found = {
            "geodetic-engine": geodetic_engine.__version__,
            "pyproj": pyproj.__version__,
            "PROJ": self.proj_version,
            "PROJ-data": self.proj_data_version,
        }
        for authority in self.authorities:
            if authority.version is not None and authority.name not in found:
                found[authority.name] = authority.version
        return found

    def to_json_dict(self, *, paths: bool = False) -> dict[str, Any]:
        """The database as JSON, with no file path unless asked for.

        Args:
            paths: Add the database's ``path``, and the ``path`` of every
                fingerprinted file. Without it, each fingerprint names only
                its file, so the output is safe to return from a service.
        """
        document: dict[str, Any] = {"path": self.path} if paths else {}
        document.update(
            proj_version=self.proj_version,
            proj_data_version=self.proj_data_version,
            authorities=[authority.to_json_dict() for authority in self.authorities],
            metadata=dict(self.metadata),
            fingerprints=[
                _fingerprint(path, digest, paths) for path, digest in self.fingerprints
            ],
        )
        return document


def info() -> DatabaseInfo:
    """The ``proj.db`` that answers, with its versions and fingerprints.

    Read for the database PROJ reads now. Each call returns a new object; the
    parts are read once per database and kept.

    Raises:
        DatabaseError: If PROJ has no data directory, there is no ``proj.db``
            on its search path, or the database's ``metadata`` table cannot
            be read.

    Example:
        >>> from geodetic_engine import database
        >>> database.info().epsg_version  # doctest: +SKIP
        'v12.013'
    """
    return _info(_identity())


def authorities() -> tuple[Authority, ...]:
    """Every authority the active database holds objects of.

    Each with the version and date of its dataset, where the database states
    them. Any catalogue ``authority`` filter must name one of these.

    Returns:
        The authorities, in the order PROJ lists them.

    Raises:
        DatabaseError: As :func:`info` does.

    Example:
        >>> from geodetic_engine import database
        >>> "EPSG" in [authority.name for authority in database.authorities()]
        True
    """
    return _authorities(_identity())


def _identity() -> DatabaseIdentity:
    """The databases PROJ reads now, by the identity every cache here is keyed by.

    pyproj raises its own ``DataDirError`` when it finds no data directory;
    callers of this module catch :class:`DatabaseError` alone.
    """
    try:
        return database_identity()
    except DataDirError as error:
        raise DatabaseError(
            f"PROJ has no data directory to read a proj.db from: {error}"
        ) from error


def _info(identity: DatabaseIdentity) -> DatabaseInfo:
    """The database of one resolution context, which the caller has checked."""
    return DatabaseInfo(
        path=str(_path(identity)),
        proj_version=pyproj.proj_version_str,
        proj_data_version=PINNED_PROJ_DATA_VERSION,
        authorities=_authorities(identity),
        # A dict of its own for every caller, which may change it.
        metadata=dict(_metadata(identity)),
        fingerprints=database_fingerprints(identity),
    )


@lru_cache(maxsize=8)
def _authority_names(identity: DatabaseIdentity) -> tuple[str, ...]:
    """The authorities PROJ knows in this database, as it spells them.

    Read through the calling thread's PROJ context, which
    :func:`database_identity` has pointed at ``identity``.
    """
    del identity
    return tuple(get_authorities())


@lru_cache(maxsize=8)
def _authorities(identity: DatabaseIdentity) -> tuple[Authority, ...]:
    metadata = dict(_metadata(identity))
    return tuple(
        Authority(
            name=name,
            version=metadata.get(f"{name}.VERSION"),
            date=metadata.get(f"{name}.DATE"),
        )
        for name in _authority_names(identity)
    )


@lru_cache(maxsize=8)
def _metadata(identity: DatabaseIdentity) -> tuple[tuple[str, str], ...]:
    path = _path(identity)
    try:
        with closing(read_only(path)) as connection:
            rows = connection.execute(
                "SELECT key, value FROM metadata ORDER BY key"
            ).fetchall()
    except sqlite3.Error as error:
        raise DatabaseError(f"cannot read the metadata of {path}: {error}") from error
    return tuple((str(key), str(value)) for key, value in rows if value is not None)


def _path(identity: DatabaseIdentity) -> Path:
    """The proj.db PROJ resolves codes against: the first on its search path."""
    for path, *_ in identity:
        candidate = Path(path)
        if candidate.is_file():
            return candidate
    raise DatabaseError("there is no proj.db on PROJ's search path")


def _fingerprint(path: str, digest: str, with_path: bool) -> dict[str, str]:
    found = {"file": Path(path).name, "sha256": digest}
    if with_path:
        found["path"] = path
    return found
