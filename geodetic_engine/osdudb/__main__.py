"""Command line entry point for building a proj.db from an OSDU catalogue.

A build needs nothing but the catalogue file, so the common case is::

    geodetic-osdudb build CRS_CT.json

An installed package can build its bundled official catalogue offline with::

    geodetic-osdudb build --official

The official OSDU catalogue is committed in ``catalogs/osdu/``. It is updated
to the newest OSDU publishes, for the change to be reviewed and committed, with::

    geodetic-osdudb download

Esri's projection engine data, whose ESRI WKT a build records, is committed in
``catalogs/esri/<release>/``; the release PROJ's ESRI objects come from, for
the pinned PROJ release, is added with::

    geodetic-osdudb download-esri

Everything else has a default or lives in an optional ``geodetic-osdudb.toml``.
The persistable references a built database records are looked up or exported
with::

    geodetic-osdudb references build/proj.db EPSG:23031 --pretty
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from geodetic_engine._referencing.database import persistable_references_present
from geodetic_engine.errors import GeodeticEngineError
from geodetic_engine.osdudb.build import build
from geodetic_engine.osdudb.config import OsduBuildConfig, load_config
from geodetic_engine.osdudb.download import (
    DEFAULT_CATALOG_DESTINATION,
    LATEST,
    download_official_catalog,
)
from geodetic_engine.osdudb.esri_download import (
    DEFAULT_ESRI_DESTINATION,
    download_esri_release,
)
from geodetic_engine.osdudb.official import official_catalog, official_esri_releases
from geodetic_engine.persistablereference import (
    Kind,
    export_persistable_references_from_catalog,
)
from geodetic_engine.projdb.cli import inspect_database as _inspect
from geodetic_engine.projdb.cli import run_build
from geodetic_engine.projdb.cli import sidecar as sidecar
from geodetic_engine.projdb.settings import find_env_file
from geodetic_engine.projdb.validate import validate

logger = logging.getLogger("geodetic_engine.osdudb")

_FILE_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
_CONSOLE_FORMAT = "%(levelname)s %(name)s: %(message)s"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="geodetic-osdudb",
        description=(
            "Build a PROJ database enriched with the CRSs and transformations "
            "published in an OSDU coordinate reference catalogue."
        ),
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="log every imported object"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    build_cmd = sub.add_parser("build", help="build an enriched proj.db")
    build_cmd.add_argument(
        "catalog",
        type=Path,
        nargs="?",
        help="the OSDU manifest to read, for example CRS_CT.json",
    )
    build_cmd.add_argument(
        "--official",
        action="store_true",
        help="build the verified official catalogue included with this release",
    )
    build_cmd.add_argument(
        "--config", type=Path, help="TOML file with an [osdudb] table"
    )
    build_cmd.add_argument("--output", type=Path, help="path of the database to write")
    build_cmd.add_argument(
        "--authority",
        action="append",
        dest="authorities",
        help=(
            "code space to import; repeatable. Defaults to OSDU. Add EPSG to "
            "also import the catalogue's EPSG objects that this proj.db's EPSG "
            "dataset does not yet define."
        ),
    )
    build_cmd.add_argument(
        "--append",
        action="store_true",
        help=(
            "add to the database already at --output instead of rebuilding it "
            "from the base proj.db, so this build extends what another source "
            "already wrote there"
        ),
    )
    build_cmd.add_argument(
        "--replace",
        action="store_true",
        help=(
            "discard an existing --output database built by other authorities; "
            "without this a build that would drop another source's import is "
            "refused"
        ),
    )
    build_cmd.add_argument(
        "--overwrite-rows",
        action="store_true",
        help=(
            "replace a colliding row of this build's own authorities instead "
            "of aborting, so this catalogue's definitions win; each one "
            "replaced is listed in the build summary. Another authority's rows "
            "are still never touched"
        ),
    )
    build_cmd.add_argument(
        "--skip-validation",
        action="store_true",
        help="write the database without checking that PROJ can read it back",
    )
    build_cmd.add_argument(
        "--no-osdu-id-aliases",
        action="store_true",
        help=(
            "record OSDU record ids only in the identifier table, not also as "
            "PROJ aliases; PROJ matches aliases approximately"
        ),
    )
    build_cmd.add_argument(
        "--no-persistable-references",
        action="store_true",
        help=("do not record the PersistableReference each catalogue record publishes"),
    )
    build_cmd.add_argument(
        "--esri",
        type=Path,
        metavar="DIR",
        dest="esri_release",
        help=(
            "record the ESRI WKT of a release of Esri's projection engine data, "
            "a directory geodetic-osdudb download-esri wrote, or a directory of "
            "them such as catalogs/esri; --official uses the committed one "
            "unless this or the esri_release setting names one"
        ),
    )
    build_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "run the whole build and report what it would write, then discard "
            "it; nothing is left on disk"
        ),
    )

    download_cmd = sub.add_parser(
        "download",
        help="update the committed official OSDU catalogue to the newest",
        description=(
            "Download the CRS_CT.json catalogue OSDU publishes in its Data "
            "Definitions repository, verify its SHA-256, and replace the copy "
            "committed in this repository with it, recording where it came "
            "from beside it. Review and commit the change. Prints what was "
            "downloaded as JSON."
        ),
    )
    download_cmd.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_CATALOG_DESTINATION,
        help=f"where to write it; {DEFAULT_CATALOG_DESTINATION} by default",
    )
    download_cmd.add_argument(
        "--ref",
        default=LATEST,
        help=f"the revision to fetch; {LATEST}, the newest, by default",
    )
    download_cmd.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="seconds to wait for the server; 120 by default",
    )

    esri_cmd = sub.add_parser(
        "download-esri",
        help="add the release of Esri's projection engine data PROJ is built from",
        description=(
            "Download the release of Esri's projection-engine-db-doc repository "
            "on GitHub that the pinned PROJ release took its ESRI objects from, "
            "the ESRI.VERSION its data/sql/esri.sql states: its "
            "json/pe_list_*.json files, licence and README, each verified "
            "against the git blob GitHub lists, into OUTPUT/<release>/ with a "
            "source.json recording where they came from. Review and commit the "
            "change. Set GITHUB_TOKEN if GitHub limits the requests. Prints "
            "what was downloaded as JSON."
        ),
    )
    esri_cmd.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_ESRI_DESTINATION,
        help=f"the directory of releases; {DEFAULT_ESRI_DESTINATION} by default",
    )
    esri_cmd.add_argument(
        "--proj-version",
        help=(
            "the PROJ release whose esri.sql names the Esri release to fetch; "
            "the one pinned in .devcontainer/pins.env by default"
        ),
    )
    esri_cmd.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="seconds to wait for GitHub; 120 by default",
    )

    validate_cmd = sub.add_parser("validate", help="validate an existing proj.db")
    validate_cmd.add_argument("database", type=Path)
    validate_cmd.add_argument(
        "--authority",
        action="append",
        required=True,
        dest="authorities",
        help="authority to check; repeatable",
    )

    inspect_cmd = sub.add_parser(
        "inspect", help="summarise what a built database contains"
    )
    inspect_cmd.add_argument("database", type=Path)

    references_cmd = sub.add_parser(
        "references",
        help="look up or export the persistable references a built database records",
        description=(
            "Write the PersistableReference strings the catalogue publishes, as "
            "a database built from it recorded them, with the record id and the "
            "object each is for. Name objects to look them up, or name none to "
            "export every one. An object with no reference is written with a "
            "null reference and the reason."
        ),
    )
    references_cmd.add_argument("database", type=Path)
    references_cmd.add_argument(
        "values",
        nargs="*",
        metavar="VALUE",
        help=(
            "an OSDU record id, with or without its partition, or AUTH:CODE; "
            "every recorded reference when none is given"
        ),
    )
    references_cmd.add_argument(
        "--format",
        choices=("json", "jsonl", "csv"),
        default="json",
        help="output format; json by default",
    )
    references_cmd.add_argument(
        "--pretty",
        action="store_true",
        help="json only: give each reference as an indented object, not a string",
    )
    references_cmd.add_argument(
        "--pretty-wkt",
        action="store_true",
        help=(
            "json only: also lay each embedded ESRI WKT out over indented lines; "
            "the output is then for reading and is not JSON"
        ),
    )
    references_cmd.add_argument(
        "--entity",
        choices=("crs", "operation"),
        help="only CRSs, or only coordinate operations",
    )
    references_cmd.add_argument(
        "--kind",
        action="append",
        dest="kinds",
        choices=[kind.value for kind in Kind],
        help="only references of this kind; repeatable. Not with VALUE",
    )
    references_cmd.add_argument(
        "--authority",
        action="append",
        dest="authorities",
        help="only objects of this authority; repeatable. Not with VALUE",
    )
    references_cmd.add_argument(
        "--active-only",
        action="store_true",
        help="leave out records the catalogue marks inactive. Not with VALUE",
    )
    references_cmd.add_argument(
        "--output", type=Path, help="file to write; standard output by default"
    )

    config_cmd = sub.add_parser(
        "config", help="show the resolved settings and where they came from"
    )
    config_cmd.add_argument("catalog", type=Path, nargs="?")
    config_cmd.add_argument(
        "--config", type=Path, help="TOML file with an [osdudb] table"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the command line interface.

    Args:
        argv: Argument list, defaulting to :data:`sys.argv`.

    Returns:
        A process exit status: 0 on success, 1 on a build failure, 2 on a usage
        or configuration error.
    """
    args = _parser().parse_args(argv)
    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    console.setFormatter(logging.Formatter(_CONSOLE_FORMAT))
    root = logging.getLogger()
    # Handlers filter; the root passes everything so the log file can be fuller
    # than the console.
    root.setLevel(logging.DEBUG)
    root.addHandler(console)

    try:
        if args.command == "build":
            return _build(args)
        if args.command == "download":
            return _download(args)
        if args.command == "download-esri":
            return _download_esri(args)
        if args.command == "validate":
            print(
                json.dumps(
                    validate(args.database, authorities=args.authorities), indent=2
                )
            )
            return 0
        if args.command == "inspect":
            print(json.dumps(_inspect(args.database), indent=2))
            return 0
        if args.command == "references":
            return _references(args)
        if args.command == "config":
            print(json.dumps(_show_config(args), indent=2))
            return 0
    except GeodeticEngineError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        root.removeHandler(console)
        console.close()
    return 2


def _overrides(args: argparse.Namespace) -> dict[str, Any]:
    """The settings the command line states, if any."""
    overrides: dict[str, Any] = {}
    if getattr(args, "catalog", None) is not None:
        overrides["catalog"] = args.catalog
    if getattr(args, "output", None) is not None:
        overrides["output_db"] = args.output
    if getattr(args, "authorities", None):
        overrides["authorities"] = args.authorities
    if getattr(args, "append", False):
        overrides["append"] = True
    if getattr(args, "replace", False):
        overrides["replace"] = True
    if getattr(args, "overwrite_rows", False):
        overrides["overwrite_rows"] = True
    if getattr(args, "no_osdu_id_aliases", False):
        overrides["osdu_id_aliases"] = False
    if getattr(args, "no_persistable_references", False):
        overrides["osdu_persistable_references"] = False
    if getattr(args, "esri_release", None) is not None:
        overrides["esri_release"] = args.esri_release
    return overrides


def _build(args: argparse.Namespace) -> int:
    if args.official:
        if args.catalog is not None:
            print(
                "error: --official cannot be combined with a catalogue path",
                file=sys.stderr,
            )
            return 2
        with official_catalog() as (catalog, version):
            extra: dict[str, Any] = {"catalog": catalog, "catalog_version": version}
            config = load_config(config_file=args.config, **(_overrides(args) | extra))
            if config.esri_release is not None:
                # --esri, or the esri_release a file or the environment sets.
                return _run_build(args, config)
            with official_esri_releases() as esri:
                return _run_build(args, replace(config, esri_release=esri))
    return _run_build(args, load_config(config_file=args.config, **_overrides(args)))


def _run_build(args: argparse.Namespace, config: OsduBuildConfig) -> int:
    return run_build(
        config,
        build,
        source="osdudb",
        dry_run=args.dry_run,
        skip_validation=args.skip_validation,
    )


def _download(args: argparse.Namespace) -> int:
    """Download the official catalogue and print what was written."""
    result = download_official_catalog(args.output, ref=args.ref, timeout=args.timeout)
    print(
        json.dumps(
            {
                "path": str(result.path),
                "ref": result.ref,
                "commit": result.commit,
                "sha256": result.sha256,
                "changed": result.changed,
                "url": result.url,
            },
            indent=2,
        )
    )
    return 0


def _download_esri(args: argparse.Namespace) -> int:
    """Download a release of Esri's projection engine data and print it."""
    result = download_esri_release(
        args.output, proj_version=args.proj_version, timeout=args.timeout
    )
    print(
        json.dumps(
            {
                "path": str(result.path),
                "release": result.release,
                "ref": result.ref,
                "commit": result.commit,
                "proj_version": result.proj_version,
                "esri_version": result.esri_version,
                "changed": result.changed,
            },
            indent=2,
        )
    )
    return 0


def _references(args: argparse.Namespace) -> int:
    """Look up or export the persistable references a database records."""
    if (args.pretty or args.pretty_wkt) and args.format != "json":
        print("error: --pretty and --pretty-wkt need --format json", file=sys.stderr)
        return 2
    if args.values and (args.kinds or args.authorities or args.active_only):
        print(
            "error: --kind, --authority and --active-only filter a full export "
            "and cannot be combined with VALUE",
            file=sys.stderr,
        )
        return 2
    if not args.database.is_file():
        print(f"error: {args.database} does not exist", file=sys.stderr)
        return 1
    if not persistable_references_present(args.database):
        print(
            f"note: {args.database} records no persistable references",
            file=sys.stderr,
        )
    options: dict[str, Any] = {
        "format": args.format,
        "pretty": args.pretty,
        "wkt": args.pretty_wkt,
        "entity": args.entity,
        "database": args.database,
    }
    if args.values:
        options["values"] = args.values
    else:
        options |= {
            "kinds": args.kinds,
            "authorities": args.authorities,
            "include_deprecated": not args.active_only,
        }
    try:
        written = export_persistable_references_from_catalog(
            args.output or sys.stdout, **options
        )
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.output is not None:
        print(
            f"wrote {written} persistable reference(s) to {args.output}",
            file=sys.stderr,
        )
    return 0


def _show_config(args: argparse.Namespace) -> dict[str, Any]:
    """Resolve the configuration and describe where it came from."""
    resolved = load_config(config_file=args.config, **_overrides(args))
    env_file = find_env_file()
    return {
        "config_file": str(resolved.source_file) if resolved.source_file else None,
        "env_file": str(env_file) if env_file else None,
        "catalog": str(resolved.catalog),
        "catalog_version": resolved.catalog_version,
        "authorities": sorted(resolved.authorities),
        "naming_systems": sorted(resolved.naming_systems),
        "output_db": str(resolved.output_db),
        "base_proj_db": str(resolved.base_proj_db),
        "include_deprecated": resolved.include_deprecated,
        "authority_preference": resolved.authority_preference.value,
        "fallback_authorities": list(resolved.fallback_authorities),
        "unsupported_method_codes": sorted(resolved.unsupported_method_codes),
        "append": resolved.append,
        "overwrite_rows": resolved.overwrite_rows,
        "osdu_id_aliases": resolved.osdu_id_aliases,
        "osdu_persistable_references": resolved.osdu_persistable_references,
        "esri_release": str(resolved.esri_release) if resolved.esri_release else None,
    }


if __name__ == "__main__":
    raise SystemExit(main())
