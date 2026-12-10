#!/usr/bin/env bash
#
# Build and install PROJ from source at a pinned version.
#
# PROJ is built from source rather than installed from apt so that the version
# is reproducible across the devcontainer, CI and contributor machines. Debian
# trixie ships an older PROJ, and pyproj's PyPI wheels bundle their own copy;
# neither is acceptable when the exact EPSG dataset version baked into proj.db
# is part of the answer we give callers.
#
# The versions and checksums come from pins.env beside this script, the one
# place they are stated. Each can still be overridden from the environment, for
# example PROJ_VERSION and PROJ_SHA256 to try a release before pinning it.
# --print-pins prints what would be built and exits.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly PINS="${PINS_FILE:-${script_dir}/pins.env}"

# One value from pins.env, which is read as KEY=VALUE lines, never sourced.
# A key set twice is refused, as geodetic_engine/_pins.py refuses it.
pin() {
    local key="$1" line value="" found=0
    if [[ ! -f "${PINS}" ]]; then
        echo "error: ${PINS} does not exist" >&2
        exit 1
    fi
    while IFS= read -r line || [[ -n "${line}" ]]; do
        line="${line%$'\r'}"
        if [[ "${line}" == "${key}="* ]]; then
            found=$((found + 1))
            value="${line#*=}"
        fi
    done <"${PINS}"
    if ((found > 1)); then
        echo "error: ${PINS}: ${key} is set twice" >&2
        exit 1
    fi
    if [[ -z "${value}" ]]; then
        echo "error: ${PINS} does not set ${key}" >&2
        exit 1
    fi
    printf '%s\n' "${value}"
}

PROJ_VERSION="${PROJ_VERSION:-$(pin PROJ_VERSION)}"
PROJ_SHA256="${PROJ_SHA256:-$(pin PROJ_SHA256)}"
PROJ_PREFIX="${PROJ_PREFIX:-/usr/local}"

# The transformation grids, which a PROJ source build does not include. The
# version matches the PROJ_DATA.VERSION recorded in this PROJ's proj.db.
# Set SKIP_PROJ_DATA=1 to omit them; the download is roughly 800 MB.
PROJ_DATA_VERSION="${PROJ_DATA_VERSION:-$(pin PROJ_DATA_VERSION)}"
PROJ_DATA_SHA256="${PROJ_DATA_SHA256:-$(pin PROJ_DATA_SHA256)}"

if [[ "${1:-}" == "--print-pins" ]]; then
    printf '%s=%s\n' \
        PROJ_VERSION "${PROJ_VERSION}" PROJ_SHA256 "${PROJ_SHA256}" \
        PROJ_DATA_VERSION "${PROJ_DATA_VERSION}" \
        PROJ_DATA_SHA256 "${PROJ_DATA_SHA256}"
    exit 0
fi

workdir="$(mktemp -d)"
trap 'rm -rf "${workdir}"' EXIT
cd "${workdir}"

# Tries each mirror in turn and keeps the first download that matches the
# pinned SHA-256, so no mirror is trusted on its own, and one that delivers an
# error page or half an archive is passed over. download.osgeo.org is the
# canonical source and comes last: it at times answers 502 or stalls, and is
# unreachable behind corporate proxies that intercept TLS with their own root
# CA. A mirror that has dropped a release answers 404 and is passed over.
# --speed-limit makes a download that stalls, or trickles at under 10 kB a
# second for a minute, fail over instead of holding the build.
fetch() {
    local output="$1" sha256="$2"
    shift 2
    local url actual
    for url in "$@"; do
        rm -f "${output}"
        if ! curl -fsSL --retry 3 --retry-max-time 30 --connect-timeout 30 \
            --speed-limit 10000 --speed-time 60 -o "${output}" "${url}"; then
            rm -f "${output}"
            echo "download failed, trying next mirror: ${url}" >&2
            continue
        fi
        actual="$(sha256sum "${output}" | cut -d' ' -f1)"
        if [[ "${actual}" == "${sha256}" ]]; then
            echo "fetched ${output} from ${url}"
            return 0
        fi
        rm -f "${output}"
        echo "SHA-256 is ${actual}, but ${sha256} is pinned," \
             "trying next mirror: ${url}" >&2
    done
    echo "error: no mirror delivered ${output} with SHA-256 ${sha256}" >&2
    return 1
}

tarball="proj-${PROJ_VERSION}.tar.gz"
fetch "${tarball}" "${PROJ_SHA256}" \
    "https://github.com/OSGeo/PROJ/releases/download/${PROJ_VERSION}/${tarball}" \
    "https://pkg.freebsd.org/ports-distfiles/${tarball}" \
    "https://ftp2.osuosl.org/pub/osgeo/download/proj/${tarball}" \
    "https://download.osgeo.org/proj/${tarball}"

tar xzf "${tarball}"

# EMBED_RESOURCE_FILES=OFF is required: when proj.db is embedded into libproj,
# a custom database on disk pointed to by PROJ_DATA can be silently ignored.
cmake -G Ninja -S "proj-${PROJ_VERSION}" -B build \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX="${PROJ_PREFIX}" \
    -DBUILD_SHARED_LIBS=ON \
    -DBUILD_TESTING=OFF \
    -DBUILD_APPS=ON \
    -DENABLE_TIFF=ON \
    -DENABLE_CURL=ON \
    -DEMBED_RESOURCE_FILES=OFF \
    -DUSE_ONLY_EMBEDDED_RESOURCE_FILES=OFF

cmake --build build -j "$(nproc)"
cmake --install build
ldconfig

installed="$(pkg-config --modversion proj)"
if [[ "${installed}" != "${PROJ_VERSION}" ]]; then
    echo "PROJ version mismatch: built ${PROJ_VERSION}, found ${installed}" >&2
    exit 1
fi
echo "PROJ ${installed} installed to ${PROJ_PREFIX}"

# Grids are not optional: without them a transformation that needs one either
# fails or silently degrades, so they are installed with PROJ rather than left
# for the user to discover they are missing.
if [[ "${SKIP_PROJ_DATA:-0}" == "1" ]]; then
    echo "skipping proj-data at the caller's request; grid-based transformations" \
         "will report their grids as unavailable" >&2
    exit 0
fi

data_tarball="proj-data-${PROJ_DATA_VERSION}.tar.gz"

# GitHub tags proj-data 1.25 as 1.25.0. That release has no archives attached,
# so GitHub answers 404 for it; earlier releases have them, and later ones may.
data_tag="${PROJ_DATA_VERSION}"
[[ "${data_tag}" == *.*.* ]] || data_tag="${data_tag}.0"
fetch "${data_tarball}" "${PROJ_DATA_SHA256}" \
    "https://pkg.freebsd.org/ports-distfiles/${data_tarball}" \
    "https://github.com/OSGeo/PROJ-data/releases/download/${data_tag}/${data_tarball}" \
    "https://ftp2.osuosl.org/pub/osgeo/download/proj/${data_tarball}" \
    "https://download.osgeo.org/proj/${data_tarball}"

# The archive is flat and extracts directly into the PROJ data directory.
tar xzf "${data_tarball}" -C "${PROJ_PREFIX}/share/proj"
echo "proj-data ${PROJ_DATA_VERSION} installed to ${PROJ_PREFIX}/share/proj"
