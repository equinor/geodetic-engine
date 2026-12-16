"""OSDU record ids, recorded against the objects they name.

A caller holding OSDU data names a CRS by the id of the record that publishes
it, ``opendes:reference-data--CoordinateReferenceSystem:Projected:EPSG::23031``,
not by ``EPSG:23031``. So every record in the catalogue has its id recorded
against the object it names. That includes the EPSG records the base proj.db
already defines and this build leaves alone: those are most of the ids a
caller will use.

The id is recorded without its data partition, which differs between operators
while the rest of the id does not. It is not decoded from its spelling. The
record's own ``CodeSpace`` and ``Code`` decide what it names, since OSDU's
convention for spelling ids is good practice, not a guarantee.

An id that names nothing in the database is reported, with the reason, rather
than recorded against a guess. An id the catalogue publishes for two different
objects, or for bound records binding two different pairs, is reported and
recorded for neither.

A bound CRS record also has the CRS and the transformation it binds recorded
against its id, as its ``SourceCRS`` and ``Transformation`` state them, so the
catalogue's bound record can be found by the pair a caller names. A pair and a
reference describe the bound CRS this build assembles from the record, so they
are recorded only when that is the bound CRS the database holds: this build
wrote it, or found it exactly so. Otherwise, because the build left the record
out, does not import its authority, or appended without overwriting a bound CRS
an earlier build wrote differently, nothing is recorded or changed for the
record: its id, pair and reference stay as an earlier build recorded them, and
the record is reported when it states anything else.

This runs after every object has been written, because the identifier table,
like PROJ's ``alias_name``, refuses a row for an object that does not exist.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from pathlib import Path
from typing import Any

from geodetic_engine._referencing.database import open_restatements, stored_code
from geodetic_engine._referencing.osdu_id import SCHEME
from geodetic_engine.osdudb import translate as tr
from geodetic_engine.osdudb.catalog import (
    BOUND_CRS,
    COMPOUND_CRS,
    ENGINEERING_CRS,
    GEODETIC_CRS,
    PROJECTED_CRS,
    VERTICAL_CRS,
    Record,
)
from geodetic_engine.osdudb.context import OsduBuildContext
from geodetic_engine.projdb.schema import OBJECT_TABLE_NAME

logger = logging.getLogger(__name__)

# The tables a CRS record's object can be in, by CoordinateReferenceSystemType.
_CRS_TABLES: dict[str, tuple[str, ...]] = {
    GEODETIC_CRS: ("geodetic_crs",),
    PROJECTED_CRS: ("projected_crs",),
    VERTICAL_CRS: ("vertical_crs",),
    COMPOUND_CRS: ("compound_crs",),
    ENGINEERING_CRS: ("engineering_crs",),
    # proj.db stores a bound CRS on the table of the CRS it wraps.
    BOUND_CRS: ("geodetic_crs", "projected_crs"),
}

_OPERATION_TABLES: tuple[str, ...] = (
    "helmert_transformation_table",
    "grid_transformation",
    "other_transformation",
    "concatenated_operation",
)


def collect_identifiers(context: OsduBuildContext) -> dict[str, Any]:
    """Record the id of every catalogue record that names an object here.

    Inactive records follow ``include_deprecated``, as they do for import,
    except that an id an earlier build recorded as active is marked inactive
    when its record now is. The configured authorities do not limit this: an
    EPSG record names an EPSG object whether or not EPSG objects are being
    imported. An object published under one id both active and inactive is
    recorded once, from its active record.

    Returns:
        The report's account of it: how many ids were recorded, how many of
        those this build wrote, how many aliases, every id that names nothing
        and why, and where the catalogue and proj.db disagree about an object
        an id names.
    """
    skipped = {(item.auth_name, item.code): item.reason for item in context.skipped}
    left_out = {
        item.identifier: item.reason
        for item in context.skipped
        if item.identifier is not None
    }
    imported = {name.casefold() for name in context.config.authorities}
    source = catalogue_source(context)
    unmapped: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    by_identifier: dict[str, list[Record]] = defaultdict(list)
    excluded: dict[str, list[Record]] = defaultdict(list)

    for record in context.catalog.records():
        if tr.is_deprecated(record.data) and not context.config.include_deprecated:
            if record.osdu_id is not None:
                excluded[record.osdu_id].append(record)
            continue
        if record.osdu_id is None:
            unmapped.append(_entry(record, "the record states no id"))
            continue
        by_identifier[record.osdu_id].append(record)

    rows: list[dict[str, Any]] = []
    ambiguous: list[tuple[str, str, str]] = []
    # The bound records whose id this build records, with the object it names.
    stated_bound: dict[str, tuple[tuple[str, str, str], Record]] = {}
    for identifier, records in by_identifier.items():
        # Before asking whether the object is here: an id published for two
        # objects is ambiguous even when only one of them was imported. The
        # inactive flag is not part of what an id names, so one object
        # published both active and inactive is not ambiguous.
        targets = {(record.auth_name, record.code) for record in records}
        # Among the records that speak for the id, as its reference does: a
        # pair and a reference recorded for it must state one binding.
        speaking = [
            item for item in records if not tr.is_deprecated(item.data)
        ] or records
        bindings = {_binding(item): _binding_text(item) for item in speaking}
        if len(targets) > 1 or len(bindings) > 1:
            what, named = (
                ("object", ", ".join(sorted(f"{a}:{c}" for a, c in targets)))
                if len(targets) > 1
                else ("binding", "; ".join(sorted(bindings.values())))
            )
            for record in records:
                unmapped.append(
                    _entry(
                        record,
                        f"the catalogue publishes {identifier!r} for more than "
                        f"one {what} ({named}), so it is recorded for none",
                    )
                )
            ambiguous.append(
                (
                    SCHEME,
                    identifier,
                    f"the catalogue publishes it for more than one {what} ({named})",
                )
            )
            continue
        # An active record speaks for the object over an inactive one.
        record = speaking[0]
        table = _table(context, record)
        if table is None:
            missing = _missing(context, record, skipped)
            # A bound record restating a recorded id under a code this build
            # did not write: the id keeps what it named, as when the bound CRS
            # there is not the one assembled, and so is not reported as
            # naming nothing.
            kept = (
                context.writer.recorded_identifier(SCHEME, identifier)
                if record.type == BOUND_CRS
                else None
            )
            if kept:
                warnings.append(_kept_as_it_was(context, record, kept, missing))
            else:
                unmapped.append(_entry(record, missing))
            continue
        target = (OBJECT_TABLE_NAME[table], record.auth_name, record.code)
        # The bound CRS there is not what this build assembled for the record,
        # so a pair and reference from the record cannot be told to describe
        # it: what was recorded is kept, and reported unless the record states
        # the same object and pair again.
        assembled = record.type != BOUND_CRS or _holds_assembled(context, record, table)
        if not assembled and not context.writer.records_binding(
            SCHEME, identifier, target, _stated_pair(record)
        ):
            unassembled = _unassembled(
                context, record, table, identifier, left_out, imported
            )
            if recorded := context.writer.recorded_identifier(SCHEME, identifier):
                warnings.append(_kept_as_it_was(context, record, recorded, unassembled))
            else:
                unmapped.append(
                    _entry(
                        record,
                        f"{unassembled}, so whether {record.auth_name}:"
                        f"{record.code}, which an earlier build wrote, binds "
                        "what the record states cannot be told",
                    )
                )
            continue
        rows.append(
            {
                "scheme": SCHEME,
                "identifier": identifier,
                "table_name": target[0],
                "auth_name": record.auth_name,
                "code": record.code,
                "deprecated": tr.deprecated_flag(record.data),
                "source": source,
            }
        )
        if assembled:
            # Only then are a pair and a reference recorded for the id.
            context.recorded_identifiers[identifier] = record
        if record.type == BOUND_CRS:
            stated_bound[identifier] = (target, record)
        warnings.extend(_drift(context, record, table))

    retired = _retired(context, excluded, by_identifier, source)
    rows.extend(retired)

    # An earlier build may have recorded an id this catalogue makes ambiguous;
    # left alone, it would go on resolving while the report says it does not.
    context.writer.remove_identifiers(ambiguous)
    written, aliased = context.writer.write_identifiers(
        rows, aliases=context.config.osdu_id_aliases
    )
    # Once the ids exist: a pair is recorded against the bound record's id.
    pairs, incomplete = _bound_pairs(context, source)
    warnings.extend(incomplete)
    pairs_written, _ = context.writer.write_bound_crs_pairs(pairs)
    # Once the objects are final: a record restated as an unbound CRS keeps
    # its id, so the pair recorded for it would otherwise outlive the binding.
    context.writer.remove_stale_bound_crs_pairs(SCHEME)
    settled = _settled_restatements(context, stated_bound)
    logger.info(
        "%s ids: %d recorded (%d written by this build, %d aliases), %d naming "
        "nothing in this database, %d bound CRS pairs (%d written)",
        SCHEME,
        len(rows),
        written,
        aliased,
        len(unmapped),
        len(pairs),
        pairs_written,
    )
    for item in unmapped:
        logger.debug(
            "%s id %s not recorded: %s", SCHEME, item["identifier"], item["reason"]
        )
    return {
        "scheme": SCHEME,
        "mapped": len(rows),
        "written": written,
        "aliases_written": aliased,
        "marked_inactive": len(retired),
        "bound_crs_pairs": len(pairs),
        "bound_crs_pairs_written": pairs_written,
        "unmapped": unmapped,
        "warnings": warnings,
        "restatements_settled": settled,
    }


def _settled_restatements(
    context: OsduBuildContext,
    stated_bound: dict[str, tuple[tuple[str, str, str], Record]],
) -> list[str]:
    """The ids an earlier build restated that this build states as recorded.

    A bound record an earlier build could not record restates its id with
    another pair, and lookups by that pair are refused while the id keeps the
    one recorded before. Once a later catalogue states the id again with the
    object and pair recorded for it, that restatement is no longer the
    catalogue's latest word, and the build history is told so.
    """
    restated = open_restatements(context.writer.connection, SCHEME)
    return sorted(
        identifier
        for identifier in restated & stated_bound.keys()
        if context.writer.records_binding(
            SCHEME,
            identifier,
            stated_bound[identifier][0],
            _stated_pair(stated_bound[identifier][1]),
        )
    )


def _bound_pairs(
    context: OsduBuildContext, source: str
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """The CRS and transformation each recorded bound CRS record binds.

    Read from the record's ``SourceCRS`` and ``Transformation``, exactly as the
    build read them to assemble the bound CRS, so that the catalogue's bound
    record can be found by the pair a caller names. A record that states
    either one without a code is reported rather than recorded under a guess.

    Returns:
        The rows, and a warning for each bound record that states no pair.
    """
    rows: list[dict[str, Any]] = []
    warnings: list[dict[str, str]] = []
    for identifier, record in context.recorded_identifiers.items():
        if record.type != BOUND_CRS:
            continue
        pair = _stated_pair(record)
        if None in pair:
            warnings.append(
                {
                    "identifier": identifier,
                    "warning": (
                        "the bound CRS record does not state both its SourceCRS "
                        "and its Transformation by authority code, so it cannot "
                        "be found by the pair"
                    ),
                }
            )
            continue
        base_auth, base_code, operation_auth, operation_code = pair
        rows.append(
            {
                "scheme": SCHEME,
                "identifier": identifier,
                "base_crs_auth_name": base_auth,
                "base_crs_code": base_code,
                "transformation_auth_name": operation_auth,
                "transformation_code": operation_code,
                "source": source,
            }
        )
    return rows, warnings


def _holds_assembled(context: OsduBuildContext, record: Record, table: str) -> bool:
    """Whether the database holds the very bound CRS this build assembled for a record.

    Read once every object is written, so it is so whether this build wrote it
    or found it exactly so, and it is so for each record on its own: another
    record of the same code may have been assembled differently.
    """
    assembled = context.bound_definitions.get(id(record))
    return assembled is not None and assembled == (
        table,
        _stored_definition(context, record, table),
    )


def _stored_definition(
    context: OsduBuildContext, record: Record, table: str
) -> str | None:
    """The text definition the database holds under a record's code."""
    stored = context.writer.connection.execute(
        f"SELECT text_definition FROM {table} WHERE auth_name = ? AND code = ?",
        (record.auth_name, record.code),
    ).fetchone()
    return None if stored is None or stored[0] is None else str(stored[0])


def _unassembled(
    context: OsduBuildContext,
    record: Record,
    table: str,
    identifier: str,
    left_out: dict[str, str],
    imported: set[str],
) -> str:
    """Why the bound CRS a record names is not the one this build assembled."""
    if identifier in left_out:
        return (
            f"this build left {record.auth_name}:{record.code} out "
            f"({left_out[identifier]})"
        )
    if record.auth_name.casefold() not in imported:
        return f"this build does not import {record.auth_name}"
    held = (table, _stored_definition(context, record, table))
    for other in context.catalog.records(BOUND_CRS):
        if (
            other is not record
            and (other.auth_name, other.code) == (record.auth_name, record.code)
            and context.bound_definitions.get(id(other)) == held
        ):
            return (
                f"{record.auth_name}:{record.code} is the bound CRS of another "
                f"record of the code, binding {_binding_text(other)}: the "
                "catalogue publishes more than one bound CRS under it (give "
                "each a code of its own)"
            )
    return (
        f"{record.auth_name}:{record.code} is not what this build assembles from "
        "the record, and was not written again (append with overwrite_rows to "
        "write it)"
    )


def _stated_pair(
    record: Record,
) -> tuple[str | None, str | None, str | None, str | None]:
    """The authority and code of the CRS and of the transformation a record binds."""
    return (
        *tr.authority_code(record.data.get("SourceCRS")),
        *tr.authority_code(record.data.get("Transformation")),
    )


def _kept_as_it_was(
    context: OsduBuildContext,
    record: Record,
    recorded: tuple[str, str, str, bool],
    reason: str,
) -> dict[str, Any]:
    """The warning for a bound record whose recorded id this build leaves alone."""
    return {
        "identifier": str(record.osdu_id),
        "warning": (
            f"{reason}, so what an earlier build recorded for the id is kept "
            "as it was: the bound CRS it names, and the pair and "
            "persistableReference recorded for it, if any. The record now "
            "states another bound CRS or pair, or no pair is recorded to "
            "compare with"
        ),
    } | _unrecorded_binding(context, record, recorded, reason)


def _unrecorded_binding(
    context: OsduBuildContext,
    record: Record,
    recorded: tuple[str, str, str, bool],
    reason: str,
) -> dict[str, Any]:
    """How a bound record whose id is kept as it was states a pair not recorded.

    A lookup by the pair the record states would otherwise find nothing and
    generate a reference, though the catalogue publishes one. So the record,
    and the binding kept for its id, are stated in the report's warning, for
    the build history to tell until a later build changes what is recorded for
    the id. Nothing is stated when the record states no whole pair, or the one
    recorded for the id: a lookup by it finds the record.
    """
    identifier = str(record.osdu_id)
    pair = _stated_pair(record)
    if None in pair or context.writer.records_binding(
        SCHEME, identifier, recorded[:3], pair
    ):
        return {}
    kept = context.writer.recorded_pair(SCHEME, identifier)
    return {
        "type": record.type,
        "auth_name": record.auth_name,
        "code": record.code,
        "pair": list(pair),
        "reason": reason,
        "recorded": {
            "table_name": recorded[0],
            "auth_name": recorded[1],
            "code": recorded[2],
            "pair": None if kept is None else list(kept),
        },
    }


def _binding(record: Record) -> tuple[str | None, ...] | None:
    """The pair a bound record binds, as a lookup matches it; None for another.

    An authority in any case and a code as proj.db stores one, so two
    spellings of one pair are one binding.
    """
    if record.type != BOUND_CRS:
        return None
    base_auth, base_code, operation_auth, operation_code = _stated_pair(record)
    return (
        base_auth and base_auth.casefold(),
        base_code and stored_code(base_code),
        operation_auth and operation_auth.casefold(),
        operation_code and stored_code(operation_code),
    )


def _binding_text(record: Record) -> str:
    """What a record binds, for a report."""
    if record.type != BOUND_CRS:
        return f"a {record.type}, binding nothing"
    base_auth, base_code, operation_auth, operation_code = _stated_pair(record)
    base = f"{base_auth}:{base_code}" if base_auth and base_code else "no CRS"
    operation = (
        f"{operation_auth}:{operation_code}"
        if operation_auth and operation_code
        else "no transformation"
    )
    return f"{base} to {operation}"


def _retired(
    context: OsduBuildContext,
    excluded: dict[str, list[Record]],
    included: dict[str, list[Record]],
    source: str,
) -> list[dict[str, Any]]:
    """Ids recorded as active whose records the catalogue now marks inactive.

    With ``include_deprecated`` off an inactive record is left out, but an id
    an earlier build recorded for it would otherwise go on resolving as
    active. Only the flag is brought up to date, which like any change to a
    recorded id needs ``overwrite_rows``: the id keeps naming the object it
    did, and one whose inactive records name another object is left alone.
    """
    rows: list[dict[str, Any]] = []
    for identifier, records in excluded.items():
        if identifier in included:
            continue
        recorded = context.writer.recorded_identifier(SCHEME, identifier)
        if recorded is None or recorded[3]:
            continue
        table_name, auth_name, code, _ = recorded
        if any(
            (record.auth_name, record.code) != (auth_name, code) for record in records
        ):
            continue
        rows.append(
            {
                "scheme": SCHEME,
                "identifier": identifier,
                "table_name": table_name,
                "auth_name": auth_name,
                "code": code,
                "deprecated": 1,
                "source": source,
            }
        )
    return rows


def _table(context: OsduBuildContext, record: Record) -> str | None:
    """The table the object a record names is in, or None when it is absent."""
    tables = (
        _OPERATION_TABLES if record.is_operation else _CRS_TABLES.get(record.type, ())
    )
    for table in tables:
        if not context.is_new(table, record.auth_name, record.code):
            return table
    return None


def _missing(
    context: OsduBuildContext,
    record: Record,
    skipped: dict[tuple[str, str], str],
) -> str:
    """Why the object a record names is not in the database."""
    if (reason := skipped.get((record.auth_name, record.code))) is not None:
        return f"this build left {record.auth_name}:{record.code} out: {reason}"
    allowed = {name.casefold() for name in context.config.authorities}
    if record.auth_name.casefold() not in allowed:
        return (
            f"{record.auth_name}:{record.code} is not in the base proj.db, and "
            f"{record.auth_name} is not among the authorities this build imports "
            f"{sorted(context.config.authorities)}"
        )
    if record.type not in _CRS_TABLES and not record.is_operation:
        return f"a {record.type} record names no kind of object proj.db stores"
    return f"{record.auth_name}:{record.code} was not imported"


def _drift(
    context: OsduBuildContext, record: Record, table: str
) -> list[dict[str, str]]:
    """Where the catalogue and proj.db disagree about the object an id names.

    Reported, never acted on: the object stays as proj.db defines it, and the
    id names it all the same. A catalogue and the EPSG dataset PROJ ships are
    rarely at the same version, so an EPSG rename is the usual cause.
    """
    found = context.writer.connection.execute(
        f"SELECT name, deprecated FROM {table} WHERE auth_name = ? AND code = ?",
        (record.auth_name, record.code),
    ).fetchone()
    if found is None:
        return []
    name, deprecated = found
    warnings: list[dict[str, str]] = []
    if record.name != "unknown" and str(name) != record.name:
        warnings.append(
            {
                "identifier": str(record.osdu_id),
                "warning": (
                    f"{record.auth_name}:{record.code} is named {name!r} in "
                    f"proj.db but {record.name!r} in the catalogue"
                ),
            }
        )
    if deprecated and not tr.is_deprecated(record.data):
        warnings.append(
            {
                "identifier": str(record.osdu_id),
                "warning": (
                    f"{record.auth_name}:{record.code} is deprecated in proj.db "
                    "but active in the catalogue"
                ),
            }
        )
    return warnings


def _entry(record: Record, reason: str) -> dict[str, str]:
    """One id the report lists as naming nothing."""
    return {
        "identifier": record.osdu_id or "",
        "type": record.type,
        "auth_name": record.auth_name,
        "code": record.code,
        "name": record.name,
        "reason": reason,
    }


def catalogue_source(context: OsduBuildContext) -> str:
    """What the identifiers were read from, recorded on every row."""
    path = Path(context.catalog.path or context.config.catalog)
    version = context.config.catalog_version
    return f"{path.name} ({version})" if version else path.name
