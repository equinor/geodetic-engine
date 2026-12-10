"""Fetch the source archives of the pyproj wheel build, each from its mirrors.

pyproj's build script downloads PROJ and libtiff from download.osgeo.org with
a bare curl, so an error page from that server is saved as the archive and the
build fails on it. The script uses an archive already in its ``archives``
directory instead, so the checked ones are put there first. Every mirror of an
archive is tried in turn, and only a download with the pinned SHA-256 is kept.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import os
import re
import ssl
import sys
import time
import urllib.request
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import IO

# For each read, so that a stalled download fails over instead of hanging.
READ_TIMEOUT = 60

# The timeout is met by a single byte, so a mirror that trickles would hold
# the build without it. A mirror must also average LOW_SPEED_LIMIT bytes a
# second over every SPEED_TIME seconds, as curl's --speed-limit requires.
LOW_SPEED_LIMIT = 10_000
SPEED_TIME = 60

# The libtiff release pyproj's build script names, and the SHA-256 of its
# archive, which MacPorts and Homebrew publish and every mirror below serves.
LIBTIFF_VERSION = "4.7.2"
LIBTIFF_SHA256 = "672bd7d10aee4606171afb864f3570b83340f6a33e2c186dc0512f7145ffdf6a"


class MirrorError(Exception):
    """One mirror did not deliver the pinned archive; the next one may."""


# download.osgeo.org is the canonical host of both archives and comes last: it
# is the one that answers 502 or stalls. The pinned SHA-256 makes the archive
# the same whichever mirror delivers it. A mirror that has dropped a release
# answers 404 and is passed over.
def proj_urls(version: str) -> list[str]:
    """Where a PROJ release's source archive is published, most reliable first."""
    archive = f"proj-{version}.tar.gz"
    return [
        f"https://github.com/OSGeo/PROJ/releases/download/{version}/{archive}",
        f"https://pkg.freebsd.org/ports-distfiles/{archive}",
        f"https://ftp2.osuosl.org/pub/osgeo/download/proj/{archive}",
        f"https://download.osgeo.org/proj/{archive}",
    ]


def libtiff_urls(version: str) -> list[str]:
    """Where a libtiff release's source archive is published, as for PROJ."""
    archive = f"tiff-{version}.tar.gz"
    return [
        f"https://distfiles.macports.org/tiff/{archive}",
        f"https://downloads.yoctoproject.org/mirror/sources/{archive}",
        f"https://ftp2.osuosl.org/pub/osgeo/download/libtiff/{archive}",
        f"https://download.osgeo.org/libtiff/{archive}",
    ]


def _ssl_context() -> ssl.SSLContext:
    # Python 3.13 turned VERIFY_X509_STRICT on, which refuses a certificate
    # without an Authority Key Identifier, as a proxy that inspects TLS signs
    # them; curl accepts those. The chain and the host name are still
    # verified, and only a download with the pinned SHA-256 is kept.
    context = ssl.create_default_context()
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


def _chunks(url: str) -> Iterator[bytes]:
    # Only the network is read here, so that an error writing the archive is
    # not taken for a mirror's failure and tried again on the next one.
    try:
        with urllib.request.urlopen(
            url, timeout=READ_TIMEOUT, context=_ssl_context()
        ) as response:
            started, received = time.monotonic(), 0
            # read1 returns what has arrived instead of waiting for a full
            # chunk, so the speed is checked however slowly the bytes come.
            read = getattr(response, "read1", response.read)
            while chunk := read(1 << 16):
                yield chunk
                received += len(chunk)
                elapsed = time.monotonic() - started
                if elapsed >= SPEED_TIME:
                    if received < LOW_SPEED_LIMIT * elapsed:
                        raise MirrorError(
                            f"slower than {LOW_SPEED_LIMIT} bytes a second "
                            f"for {elapsed:.0f} seconds"
                        )
                    started, received = time.monotonic(), 0
    except (OSError, http.client.HTTPException) as error:
        raise MirrorError(str(error)) from error


def _download(url: str, sha256: str, archive: IO[bytes]) -> None:
    archive.seek(0)
    archive.truncate(0)
    digest = hashlib.sha256()
    for chunk in _chunks(url):
        digest.update(chunk)
        archive.write(chunk)
    actual = digest.hexdigest()
    if actual != sha256:
        raise MirrorError(f"SHA-256 is {actual}, but {sha256} is pinned")


def fetch(urls: Sequence[str], sha256: str, destination: Path) -> str:
    """Save the first download with the pinned SHA-256, and return its URL.

    Nothing is left at ``destination`` unless a mirror delivered the pinned
    archive, so the build script never finds one that was not checked.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.unlink(missing_ok=True)
    partial = destination.with_name(f"{destination.name}.part")
    errors: list[str] = []
    try:
        with partial.open("wb") as archive:
            for url in urls:
                try:
                    _download(url, sha256, archive)
                except MirrorError as error:
                    errors.append(f"{url}: {error}")
                    print(f"{url}: {error}", file=sys.stderr, flush=True)
                else:
                    delivered = url
                    break
            else:
                raise SystemExit(
                    f"no mirror delivered {destination.name}:\n  " + "\n  ".join(errors)
                )
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)
    return delivered


def libtiff_version(build_script: Path) -> str:
    """The libtiff release pyproj's build script downloads and builds."""
    found = re.findall(
        r"^LIBTIFF_VERSION=(\S+)$",
        build_script.read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    if len(found) != 1:
        raise SystemExit(f"{build_script}: expected LIBTIFF_VERSION= exactly once")
    return str(found[0])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="where the build script looks for archives"
    )
    parser.add_argument(
        "--build-script",
        type=Path,
        help="pyproj's ci/proj-compile-wheels.sh; fetch the libtiff it builds too",
    )
    args = parser.parse_args()

    version = os.environ["PROJ_VERSION"]
    sources = [
        (f"proj-{version}.tar.gz", os.environ["PROJ_SHA256"], proj_urls(version))
    ]
    if args.build_script is not None:
        wanted = libtiff_version(args.build_script)
        # Otherwise the build script would download its libtiff unchecked.
        if wanted != LIBTIFF_VERSION:
            raise SystemExit(
                f"{args.build_script} builds libtiff {wanted}, but the SHA-256 "
                f"pinned in {Path(__file__).name} is for {LIBTIFF_VERSION}; "
                "pin the new release there"
            )
        sources.append((f"tiff-{wanted}.tar.gz", LIBTIFF_SHA256, libtiff_urls(wanted)))
    for name, sha256, urls in sources:
        url = fetch(urls, sha256, args.directory / name)
        print(f"{name}: fetched from {url}", flush=True)


if __name__ == "__main__":
    main()
