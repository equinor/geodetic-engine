"""Download a release of Esri's projection engine data into the repository.

Esri documents the definitions its Projection Engine (PE) holds in the
`projection-engine-db-doc <https://github.com/Esri/projection-engine-db-doc>`_
repository on GitHub, one tagged release per ArcGIS Pro release, under the
Apache License 2.0. Among them is the ESRI WKT 1 of every CRS and coordinate
transformation PE defines, in ``json/pe_list_<type>.json``.

The release taken is the one PROJ took its ESRI objects from, not the newest:
the ``ESRI.VERSION`` that PROJ's ``data/sql/esri.sql`` states, read at the
PROJ release this package pins. Esri's codes and definitions then name the
objects proj.db holds, as PROJ imported them; a newer release would add codes
proj.db does not have and may define a code otherwise.

A release is committed in this repository, at
``catalogs/esri/<release>/``, byte for byte as Esri publishes it, so that a
build needs no network and is reproducible from the repository alone. This
module adds a release, for the change to be reviewed and committed:

* the release's ``json/pe_list_*.json`` files, the licence and the README,
  all read at the commit the tag names, so that a release cannot change
  under the same name;
* a ``source.json`` beside them, recording the project, the tag, the commit,
  the ArcGIS Pro and EPSG versions the README states, the PROJ release it
  was chosen for, and the SHA-256 of each file, so that a build can verify
  what it reads and record where it came from.

Each file is checked against the git blob SHA GitHub lists for it. Nothing is
written unless every file arrived and matches, so a failed download leaves a
committed release as it was.
"""

from __future__ import annotations

import filecmp
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx

from geodetic_engine import _pins
from geodetic_engine.osdudb.errors import CatalogDownloadError
from geodetic_engine.projdb.schema import ESRI_DEFINITION_TYPES

logger = logging.getLogger(__name__)

ESRI_PROJECT: Final = "Esri/projection-engine-db-doc"
"""The GitHub repository Esri documents its projection engine data in."""

DEFAULT_ESRI_DESTINATION: Final = Path("catalogs/esri")
"""Where releases are committed, one directory each, relative to the repository."""

PROVENANCE_FILE: Final = "source.json"
"""The name of the file recording where a release came from."""

PROJ_PROJECT: Final = "OSGeo/PROJ"
"""The GitHub repository of PROJ, whose ``esri.sql`` names the release to take."""

_API: Final = "https://api.github.com"
_RAW: Final = "https://raw.githubusercontent.com"
_PROJ_ESRI_SQL: Final = "data/sql/esri.sql"
_ESRI_VERSION: Final = re.compile(
    r"""INSERT INTO "?metadata"? VALUES\('ESRI\.VERSION', *'([^']*)'\)"""
)
_ARCGIS_PRO: Final = re.compile(r"ArcGIS Pro (\d+(?:\.\d+){1,2})")
_LICENSE: Final = "Apache-2.0"
# Besides the JSON lists: the licence a copy has to keep, and the README that
# states the versions and Esri's copyright.
_ROOT_FILES: Final = ("license.txt", "README.md")
_LIST: Final = re.compile(r"pe_list_\w+\.json")
_TAG: Final = re.compile(r"v(\d+\.\d+\.\d+)")
# A PROJ release, which PROJ tags as it is, 9.9.0.
_PROJ_RELEASE: Final = re.compile(r"\d+\.\d+\.\d+")
# esri.sql states its version in its first lines; it is a few MB in all.
_HEAD_LINES: Final = 50
# A release is some 25 MB; no single file of one comes near this.
_MAX_BYTES: Final = 128 * 1024 * 1024
_CHUNK_BYTES: Final = 1 << 16


@dataclass(frozen=True, slots=True)
class EsriDownload:
    """A release of Esri's projection engine data, downloaded and verified.

    Attributes:
        path: The directory the release is in.
        release: The release, such as ``"3.6.0"``.
        ref: The tag it was read at, such as ``"v3.6.0"``.
        commit: The commit the tag names.
        proj_version: The PROJ release it was chosen for.
        esri_version: The ``ESRI.VERSION`` that PROJ release states, such as
            ``"ArcGIS Pro 3.6"``.
        changed: Whether the directory changed. False when it already held
            this release, file for file.
    """

    path: Path
    release: str
    ref: str
    commit: str
    proj_version: str
    esri_version: str
    changed: bool


def download_esri_release(
    destination: Path = DEFAULT_ESRI_DESTINATION,
    *,
    proj_version: str | None = None,
    timeout: float = 120.0,
    transport: httpx.BaseTransport | None = None,
) -> EsriDownload:
    """Download the release of Esri's projection engine data PROJ is built from.

    The release is the ``ESRI.VERSION`` PROJ's ``data/sql/esri.sql`` states
    at ``proj_version``: ``ArcGIS Pro 3.6`` is tag ``v3.6.0``.

    Args:
        destination: The directory releases are kept in; this one is written
            to ``destination/<release>``, replaced only once every file of it
            is verified, and left untouched when it already holds it.
        proj_version: The PROJ release, such as ``"9.9.0"``. Defaults to the
            one this package pins in ``.devcontainer/pins.env``.
        timeout: Seconds to wait for GitHub, per network operation.
        transport: An httpx transport, for tests.

    Returns:
        What was downloaded, and whether it changed the release directory.

    Raises:
        CatalogDownloadError: If GitHub cannot be reached or does not answer
            with PROJ's ``esri.sql`` or the release, Esri has published no
            release for the ArcGIS Pro version PROJ states, a file does not
            match the blob GitHub lists, or the release cannot be written; a
            release already there is then left as it was.

    Example:
        >>> download_esri_release().release  # doctest: +SKIP
        '3.6.0'
    """
    proj_version = proj_version or _pins.read().proj_version
    if not _PROJ_RELEASE.fullmatch(proj_version):
        raise CatalogDownloadError(
            f"{proj_version!r} is not a PROJ release, such as 9.9.0"
        )
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    with httpx.Client(
        timeout=timeout, transport=transport, headers=headers, follow_redirects=True
    ) as client:
        esri_version = _proj_esri_version(client, proj_version)
        tag = _tag(esri_version, proj_version)
        commit = _commit(client, tag, esri_version)
        release = _release(tag)
        listed = _listing(client, "json", commit, _LIST) | _listing(
            client, "", commit, re.compile("|".join(map(re.escape, _ROOT_FILES)))
        )
        # Every list a build reads: one missing would be a build without it.
        wanted = (
            *_ROOT_FILES,
            *(f"pe_list_{kind}.json" for kind in ESRI_DEFINITION_TYPES),
        )
        missing = [name for name in wanted if name not in listed]
        if missing:
            raise CatalogDownloadError(
                f"{ESRI_PROJECT} at {tag} ({commit}) has no {', '.join(missing)}; "
                "it is not a release of Esri's projection engine data"
            )
        destination.mkdir(parents=True, exist_ok=True)
        target = destination / release
        staged = Path(tempfile.mkdtemp(prefix=f".{release}.", dir=destination))
        try:
            files: dict[str, dict[str, Any]] = {}
            for name, (path, blob) in sorted(listed.items()):
                logger.info("downloading %s at %s", path, tag)
                files[name] = _fetch(client, commit, path, blob, staged / name)
            try:
                readme = (staged / "README.md").read_text(encoding="utf-8")
            except UnicodeDecodeError as error:
                raise CatalogDownloadError(
                    f"the README.md of {ESRI_PROJECT} at {tag} is not UTF-8: {error}"
                ) from error
            _write_provenance(
                staged / PROVENANCE_FILE,
                tag=tag,
                commit=commit,
                release=release,
                readme=readme,
                files=files,
                proj_version=proj_version,
                esri_version=esri_version,
            )
            changed = not _same_release(target, staged)
            if changed:
                _publish(staged, target)
        except OSError as error:
            # A note says where a release there was left, when it could not be
            # put back.
            kept = "; ".join(getattr(error, "__notes__", ())) or (
                "a release already there was left as it was"
            )
            raise CatalogDownloadError(
                f"could not write the Esri release to {target}: {error}; {kept}"
            ) from error
        finally:
            shutil.rmtree(staged, ignore_errors=True)
    logger.info(
        "%s Esri's projection engine data %s (%s) in %s",
        "wrote" if changed else "already had",
        release,
        commit,
        target,
    )
    return EsriDownload(
        target, release, tag, commit, proj_version, esri_version, changed
    )


def _proj_esri_version(client: httpx.Client, proj_version: str) -> str:
    """The ``ESRI.VERSION`` a PROJ release's ``esri.sql`` states."""
    # The tag, not a branch that could be named the same.
    url = f"{_RAW}/{PROJ_PROJECT}/refs/tags/{proj_version}/{_PROJ_ESRI_SQL}"
    try:
        with client.stream("GET", url) as response:
            if response.status_code == 404:
                raise CatalogDownloadError(
                    f"{PROJ_PROJECT} has no {_PROJ_ESRI_SQL} at {proj_version!r} "
                    "(HTTP 404); is it a PROJ release, such as 9.9.0?"
                )
            if response.status_code != 200:
                raise CatalogDownloadError(
                    f"{url} answered HTTP {response.status_code}"
                )
            for number, line in enumerate(response.iter_lines()):
                if (found := _ESRI_VERSION.search(line)) is not None:
                    return found[1]
                if number >= _HEAD_LINES:
                    break
    except httpx.HTTPError as error:
        raise CatalogDownloadError(f"could not download {url}: {error}") from error
    raise CatalogDownloadError(
        f"PROJ {proj_version}'s {_PROJ_ESRI_SQL} states no ESRI.VERSION, so which "
        "release of Esri's data it was built from is not known"
    )


def _tag(esri_version: str, proj_version: str) -> str:
    """The tag of the release an ``ESRI.VERSION``, ``"ArcGIS Pro 3.6"``, names."""
    if (found := _ARCGIS_PRO.fullmatch(esri_version)) is None:
        raise CatalogDownloadError(
            f"PROJ {proj_version} states ESRI.VERSION {esri_version!r}, which names "
            "no ArcGIS Pro release, such as 'ArcGIS Pro 3.6'"
        )
    parts = found[1].split(".")
    return "v" + ".".join([*parts, "0"][:3])


def _get(client: httpx.Client, path: str, **params: str) -> Any:
    """One answer of GitHub's REST API, as JSON."""
    url = f"{_API}/repos/{ESRI_PROJECT}/{path}".rstrip("/")
    try:
        response = client.get(url, params=params)
    except httpx.HTTPError as error:
        raise CatalogDownloadError(f"could not reach {url}: {error}") from error
    if response.status_code == 404:
        raise _Missing(f"{url} answered HTTP 404")
    if response.status_code != 200:
        raise CatalogDownloadError(
            f"{url} answered HTTP {response.status_code}"
            + (
                "; GitHub limits unauthenticated requests, set GITHUB_TOKEN"
                if response.status_code in (403, 429)
                else ""
            )
        )
    try:
        return response.json()
    except ValueError as error:
        raise CatalogDownloadError(f"{url} answered with no JSON: {error}") from error


class _Missing(CatalogDownloadError):
    """GitHub has no such object."""


def _commit(client: httpx.Client, tag: str, esri_version: str) -> str:
    """The commit a tag names, so that every file is read at the same one."""
    try:
        found = _get(client, f"commits/{tag}")
    except _Missing:
        raise CatalogDownloadError(
            f"{ESRI_PROJECT} has no tag {tag}, the release for {esri_version} "
            "that PROJ states it was built from"
        ) from None
    commit = found.get("sha") if isinstance(found, dict) else None
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise CatalogDownloadError(f"{ESRI_PROJECT} names no commit for {tag!r}")
    return commit


def _release(tag: str) -> str:
    """The release a tag names, ``"v3.6.0"`` as ``"3.6.0"``."""
    if (match := _TAG.fullmatch(tag)) is None:
        raise CatalogDownloadError(
            f"{tag!r} is not a release tag of {ESRI_PROJECT}, such as v3.6.0"
        )
    return match[1]


def _listing(
    client: httpx.Client, directory: str, commit: str, wanted: re.Pattern[str]
) -> dict[str, tuple[str, str]]:
    """The files of one directory wanted, by name, with their path and git blob."""
    entries = _get(client, f"contents/{directory}", ref=commit)
    if not isinstance(entries, list):
        raise CatalogDownloadError(f"{ESRI_PROJECT} has no directory {directory!r}")
    return {
        str(entry["name"]): (str(entry["path"]), str(entry["sha"]))
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("type") == "file"
        and wanted.fullmatch(str(entry.get("name")))
    }


def _fetch(
    client: httpx.Client, commit: str, path: str, blob: str, written: Path
) -> dict[str, Any]:
    """Download one file at a commit, checking it against its git blob."""
    url = f"{_RAW}/{ESRI_PROJECT}/{commit}/{path}"
    sha256 = hashlib.sha256()
    content = bytearray()
    try:
        with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise CatalogDownloadError(
                    f"{url} answered HTTP {response.status_code}"
                )
            for chunk in response.iter_bytes(_CHUNK_BYTES):
                content.extend(chunk)
                if len(content) > _MAX_BYTES:
                    raise CatalogDownloadError(
                        f"{url} sent more than {_MAX_BYTES} bytes; refusing it"
                    )
    except httpx.HTTPError as error:
        raise CatalogDownloadError(f"could not download {url}: {error}") from error
    git = hashlib.sha1(
        f"blob {len(content)}\0".encode() + content, usedforsecurity=False
    )
    if git.hexdigest() != blob:
        raise CatalogDownloadError(
            f"{path} downloaded from {url} is not the blob {blob} GitHub lists for "
            "it; the download is incomplete or was altered on the way"
        )
    sha256.update(content)
    written.write_bytes(content)
    written.chmod(0o644)
    return {
        "path": path,
        "git_blob": blob,
        "sha256": sha256.hexdigest(),
        "size": len(content),
    }


def _write_provenance(
    path: Path,
    *,
    tag: str,
    commit: str,
    release: str,
    readme: str,
    files: dict[str, dict[str, Any]],
    proj_version: str,
    esri_version: str,
) -> None:
    """Record where a release came from, and the digest of every file."""
    arcgis = re.search(r"based on ArcGIS Pro version ([\d.]+)", readme)
    epsg = re.search(r"from the ([\d.]+) version of the EPSG database", readme)
    stated = arcgis[1].rstrip(".") if arcgis else None
    if stated is None or f"ArcGIS Pro {stated}" != esri_version:
        raise CatalogDownloadError(
            f"the README of {ESRI_PROJECT} at {tag} documents ArcGIS Pro "
            f"{stated or '(not stated)'}, not {esri_version} as PROJ "
            f"{proj_version} states; refusing it"
        )
    copyright = re.search(
        r"Copyright\s*(?:©|&copy;|\(c\))?\s*([\d\s\-\u2013]+Esri)", readme
    )
    record = {
        "project": f"https://github.com/{ESRI_PROJECT}",
        "license": _LICENSE,
        "copyright": (
            f"Copyright © {copyright[1].strip()}" if copyright else "Copyright Esri"
        ),
        "ref": tag,
        "commit": commit,
        "release": release,
        "arcgis_pro": stated,
        "epsg": epsg[1].rstrip(".") if epsg else None,
        "proj_version": proj_version,
        "proj_esri_version": esri_version,
        "files": files,
    }
    path.write_text(
        json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _same_release(target: Path, staged: Path) -> bool:
    """Whether a release directory already holds what was downloaded, byte for byte.

    Every file is compared, not only ``source.json``: a list altered in place
    beside an unchanged record is what downloading again has to repair.
    """
    if not target.is_dir():
        return False
    names = sorted(path.name for path in staged.iterdir())
    if names != sorted(path.name for path in target.iterdir()):
        return False
    try:
        return all(
            filecmp.cmp(target / name, staged / name, shallow=False) for name in names
        )
    except OSError:
        return False


def _publish(staged: Path, target: Path) -> None:
    """Replace a release directory with a staged one, keeping the old on failure.

    The old one is moved aside into a directory of its own, so that two
    downloads at once never share, or remove, each other's.
    """
    staged.chmod(0o755)
    aside: Path | None = None
    moved = False
    try:
        if target.exists():
            aside = Path(
                tempfile.mkdtemp(prefix=f".{target.name}.previous.", dir=target.parent)
            )
            os.replace(target, aside / target.name)
            moved = True
        os.replace(staged, target)
    except OSError as error:
        if aside is not None:
            if moved:
                try:
                    os.replace(aside / target.name, target)
                except OSError as restoring:
                    # The failure to publish is raised, not this one.
                    error.add_note(
                        f"the release that was in {target} could not be put back, and "
                        f"is in {aside / target.name}: {restoring}"
                    )
                else:
                    shutil.rmtree(aside, ignore_errors=True)
            else:
                shutil.rmtree(aside, ignore_errors=True)
        raise
    if aside is not None:
        shutil.rmtree(aside, ignore_errors=True)
