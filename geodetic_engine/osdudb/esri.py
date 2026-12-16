"""Record the ESRI WKT of Esri's projection engine data in a built proj.db.

A release of Esri's `projection-engine-db-doc
<https://github.com/Esri/projection-engine-db-doc>`_, committed in
``catalogs/esri/<release>/`` by :mod:`geodetic_engine.osdudb.esri_download`,
lists the ESRI WKT 1 Esri's Projection Engine states for every CRS and
coordinate transformation it defines. A build configured with one records
that WKT, and the WKT 2 Esri states beside it, verbatim, against the object
proj.db holds under the same code, in ``geodetic_engine_esri_definition``:

* An entry Esri lists under its current code, ``wkid == latestWkid``, is the
  object of that code: EPSG's when Esri's ``authority`` is EPSG, ESRI's
  otherwise, and of the kind the list is of, a geographic CRS for
  ``pe_list_geogcs.json`` and so on.
* An entry Esri superseded by another code, ``deprecated == "codechange"``, is
  recorded for the object of the old code too, when proj.db still holds it,
  with the code Esri moved it to. Esri states the same WKT for both.
* An entry naming no object of its kind in proj.db, or with no WKT, is left
  out and reported.

The release has to be the one PROJ took its ESRI objects from, the
``ESRI.VERSION`` the database states, so that a code names the object PROJ
imported for it: a build refuses any other. Every file read is checked against
the SHA-256 the release's ``source.json`` records.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from geodetic_engine.osdudb.errors import ConfigurationError
from geodetic_engine.osdudb.esri_download import ESRI_PROJECT, PROVENANCE_FILE
from geodetic_engine.projdb.schema import ESRI_DEFINITION_TYPES, metadata

logger = logging.getLogger(__name__)

ESRI_VERSION_KEY: Final = "ESRI.VERSION"
"""The proj.db ``metadata`` key naming the Esri release its ESRI objects are from."""

_TRANSFORMATIONS: Final = frozenset(
    {
        "helmert_transformation",
        "grid_transformation",
        "other_transformation",
        "concatenated_operation",
    }
)
# The proj.db tables, in object_view's vocabulary, an entry of each list can be.
EXPECTED_TABLES: Final[dict[str, frozenset[str]]] = {
    "geogcs": frozenset({"geodetic_crs"}),
    "gxyzcs": frozenset({"geodetic_crs"}),
    "projcs": frozenset({"projected_crs"}),
    "vertcs": frozenset({"vertical_crs"}),
    "hvcoordsys": frozenset({"compound_crs"}),
    "geogtran": _TRANSFORMATIONS,
    "verttran": _TRANSFORMATIONS,
}
# How many entries left out a report lists, per reason; the counts are whole.
_LISTED: Final = 500


@dataclass(frozen=True, slots=True)
class EsriRelease:
    """A release of Esri's projection engine data, as committed.

    Attributes:
        path: The directory it is in.
        release: The release, such as ``"3.6.0"``.
        arcgis_pro: The ArcGIS Pro release it documents, such as ``"3.6"``.
        provenance: Its ``source.json``.
    """

    path: Path
    release: str
    arcgis_pro: str
    provenance: dict[str, Any]

    @property
    def esri_version(self) -> str:
        """The ``ESRI.VERSION`` a proj.db built from this release states."""
        return f"ArcGIS Pro {self.arcgis_pro}"

    @property
    def source(self) -> str:
        """Where it came from, as recorded in each row: project and commit."""
        return f"{ESRI_PROJECT}@{self.provenance.get('commit') or self.release}"

    def entries(self, esri_type: str) -> list[dict[str, Any]]:
        """The entries of one ``pe_list_<esri_type>.json``, verified.

        Raises:
            ConfigurationError: If the file is missing, does not match the
                SHA-256 ``source.json`` records, or is not one of Esri's lists.
        """
        name = f"pe_list_{esri_type}.json"
        path = self.path / name
        files = self.provenance.get("files")
        recorded = files.get(name) if isinstance(files, dict) else None
        if not isinstance(recorded, dict):
            raise ConfigurationError(
                f"{PROVENANCE_FILE} of the Esri release in {self.path} records no "
                f"SHA-256 for {name}; download the release again with "
                "geodetic-osdudb download-esri"
            )
        try:
            content = path.read_bytes()
        except OSError as error:
            raise ConfigurationError(
                f"cannot read {name} of the Esri release in {self.path}: {error}"
            ) from error
        if hashlib.sha256(content).hexdigest() != recorded.get("sha256"):
            raise ConfigurationError(
                f"{path} does not match the SHA-256 {PROVENANCE_FILE} records for "
                "it; download the release again with geodetic-osdudb download-esri"
            )
        try:
            listed = json.loads(content)
        except ValueError as error:
            raise ConfigurationError(f"{path} is not JSON: {error}") from error
        lists = (
            [value for value in listed.values() if isinstance(value, list)]
            if isinstance(listed, dict)
            else []
        )
        if len(lists) != 1:
            raise ConfigurationError(f"{path} is not one of Esri's pe_list files")
        return [entry for entry in lists[0] if isinstance(entry, dict)]


def read_release(directory: Path) -> EsriRelease:
    """The release in a directory, from its ``source.json``.

    Raises:
        ConfigurationError: If it has no readable ``source.json`` naming a
            release, or no licence beside the data.
    """
    path = directory / PROVENANCE_FILE
    try:
        provenance = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ConfigurationError(
            f"{directory} holds no release of Esri's projection engine data: "
            f"cannot read {path}: {error}"
        ) from error
    release = provenance.get("release") if isinstance(provenance, dict) else None
    arcgis_pro = provenance.get("arcgis_pro") if isinstance(provenance, dict) else None
    if not isinstance(release, str) or not isinstance(arcgis_pro, str):
        raise ConfigurationError(f"{path} names no release and ArcGIS Pro version")
    if not (directory / "license.txt").is_file():
        raise ConfigurationError(
            f"the Esri release in {directory} has no license.txt; Esri's licence "
            "has to stay with its data"
        )
    return EsriRelease(directory, release, arcgis_pro, provenance)


def release_key(release: str) -> tuple[int, ...]:
    """A release's numbers, to order releases by: ``"3.6.10"`` after ``"3.6.2"``.

    Example:
        >>> release_key("3.6.10") > release_key("3.6.2")
        True
    """
    return tuple(int(number) for number in re.findall(r"\d+", release))


def select_release(path: Path, esri_version: str | None) -> EsriRelease:
    """The release a path names, or the one of a directory of releases.

    Args:
        path: A release directory, with a ``source.json``, or a directory of
            them, such as ``catalogs/esri``.
        esri_version: The ``ESRI.VERSION`` the database states.

    Raises:
        ConfigurationError: If the path holds no release, the release is not
            the one the database's ESRI objects come from, or a directory of
            releases holds none that is.
    """
    if (path / PROVENANCE_FILE).is_file():
        release = read_release(path)
    else:
        candidates = (
            sorted(
                child for child in path.iterdir() if (child / PROVENANCE_FILE).is_file()
            )
            if path.is_dir()
            else []
        )
        releases = [read_release(child) for child in candidates]
        matching = [item for item in releases if item.esri_version == esri_version]
        if not matching:
            raise ConfigurationError(
                f"{path} holds no release of Esri's projection engine data for "
                f"{esri_version or 'this database'}"
                + (
                    f", only {', '.join(item.release for item in releases)}"
                    if releases
                    else ""
                )
                + "; add it with geodetic-osdudb download-esri"
            )
        # The latest by number: 3.6.10 after 3.6.2.
        release = max(matching, key=lambda item: release_key(item.release))
    if release.esri_version != esri_version:
        stated = esri_version or "no Esri release"
        raise ConfigurationError(
            f"the Esri release in {release.path} documents {release.esri_version}, "
            f"but this database's ESRI objects come from {stated}; "
            "its codes would not name the objects PROJ imported. Use the release "
            "geodetic-osdudb download-esri fetches for the PROJ release in use"
        )
    return release


def esri_definition_rows(
    connection: sqlite3.Connection, release: EsriRelease
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The rows recording a release's ESRI WKT against a database's objects.

    Args:
        connection: The database being built.
        release: The release to record, already checked to be the one the
            database's ESRI objects come from.

    Returns:
        The rows, and what was left out and why, by Esri list.
    """
    tables = sorted(frozenset().union(*EXPECTED_TABLES.values()))
    held: dict[tuple[str, str], set[str]] = {}
    placeholders = ", ".join("?" * len(tables))
    for table, auth, code in connection.execute(
        "SELECT table_name, auth_name, code FROM object_view "
        f"WHERE auth_name IN ('EPSG', 'ESRI') AND table_name IN ({placeholders})",
        tables,
    ):
        held.setdefault((str(auth), str(code)), set()).add(str(table))

    rows: list[dict[str, Any]] = []
    claimed: set[tuple[str, str, str]] = set()
    counts: dict[str, Counter[str]] = {}
    left_out: list[dict[str, Any]] = []
    for esri_type in ESRI_DEFINITION_TYPES:
        entries = release.entries(esri_type)
        current = {
            entry.get("latestWkid"): entry
            for entry in entries
            if entry.get("wkid") == entry.get("latestWkid")
        }
        tally = counts.setdefault(esri_type, Counter())
        # Current entries first, so a code is the object Esri lists it for.
        ordered = sorted(
            entries, key=lambda entry: entry.get("wkid") != entry.get("latestWkid")
        )
        for entry in ordered:
            wkid, latest = entry.get("wkid"), entry.get("latestWkid")
            superseded = wkid != latest
            auth = _authority(entry)
            reason: str | None = None
            wkt, wkt2 = _text(entry.get("wkt")), _text(entry.get("wkt2"))
            if not _code(wkid) or not _code(latest):
                reason = "no code"
            elif wkt is None and wkt2 is None:
                reason = "no WKT"
            elif not entry.get("name"):
                reason = "no name"
            else:
                found = held.get((auth, str(wkid)), set()) & EXPECTED_TABLES[esri_type]
                if not found:
                    other = held.get((auth, str(wkid)))
                    reason = (
                        f"proj.db's {auth}:{wkid} is a {', '.join(sorted(other))}"
                        if other
                        else f"proj.db has no {auth}:{wkid}"
                    )
                elif len(found) > 1:
                    reason = f"{auth}:{wkid} names more than one object in proj.db"
                else:
                    (table,) = found
                    key = (table, auth, str(wkid))
                    if key in claimed:
                        reason = "listed twice"
                    else:
                        claimed.add(key)
                        latest_entry = current.get(latest, entry)
                        rows.append(
                            {
                                "table_name": table,
                                "auth_name": auth,
                                "code": str(wkid),
                                "esri_type": esri_type,
                                "wkid": wkid,
                                "latest_auth_name": _authority(latest_entry),
                                "latest_code": str(latest),
                                "name": str(entry["name"]),
                                "wkt": wkt,
                                "wkt2": wkt2,
                                "esri_version": entry.get("version"),
                                "deprecated": int(
                                    entry.get("deprecated", "no") != "no"
                                ),
                                "release": release.release,
                                "source": release.source,
                            }
                        )
                        tally["superseded_recorded" if superseded else "recorded"] += 1
                        continue
            if (
                superseded
                and reason is not None
                and reason.startswith("proj.db has no")
            ):
                # Esri's old code for a definition recorded under its new one.
                tally["superseded_not_in_database"] += 1
                continue
            tally["left_out"] += 1
            if len(left_out) < _LISTED:
                left_out.append(
                    {
                        "esri_type": esri_type,
                        "authority": str(entry.get("authority")),
                        "wkid": wkid,
                        "name": entry.get("name"),
                        "reason": reason,
                    }
                )
    summary = {
        "by_type": {
            kind: dict(sorted(tally.items())) for kind, tally in counts.items()
        },
        "left_out": left_out,
    }
    return rows, summary


def collect_esri_definitions(context: Any) -> dict[str, Any]:
    """Record the configured Esri release's ESRI WKT, for the build report.

    Does nothing, and leaves whatever an earlier build recorded as it was, when
    no release is configured.

    Args:
        context: The build context, an
            :class:`~geodetic_engine.osdudb.context.OsduBuildContext`.

    Returns:
        The report section: the release, and how many definitions were
        recorded, removed and left out, by Esri list.

    Raises:
        ConfigurationError: If the release is missing, altered, or not the one
            the database's ESRI objects come from.
    """
    path: Path | None = context.config.esri_release
    if path is None:
        return {"enabled": False}
    writer = context.writer
    esri_version = metadata(writer.connection).get(ESRI_VERSION_KEY)
    release = select_release(path, esri_version)
    rows, summary = esri_definition_rows(writer.connection, release)
    written, removed = writer.write_esri_definitions(rows)
    logger.info(
        "recorded the ESRI WKT of %d objects from Esri's projection engine data %s",
        written,
        release.release,
    )
    return {
        "enabled": True,
        "release": release.release,
        "esri_version": release.esri_version,
        "source": release.source,
        "license": release.provenance.get("license"),
        "recorded": written,
        "removed": removed,
        **summary,
    }


def _code(value: object) -> bool:
    """Whether a JSON value is an Esri code: an integer, and not a boolean."""
    return isinstance(value, int) and not isinstance(value, bool)


def _text(value: object) -> str | None:
    """A WKT Esri states, or None for none."""
    return value if isinstance(value, str) and value.strip() else None


def _authority(entry: dict[str, Any]) -> str:
    """The proj.db authority of an entry's code: EPSG's, or ESRI's for Esri's."""
    return "EPSG" if str(entry.get("authority")).upper() == "EPSG" else "ESRI"
