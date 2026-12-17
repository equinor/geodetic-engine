"""Table and column contracts for the PROJ database.

Column lists are frozen here rather than discovered at runtime so that a PROJ
upgrade which renames or reorders a column fails loudly at
:func:`verify_schema` instead of silently writing rows into the wrong shape.
Table and column identifiers are only ever taken from this module, never from
remote data, so no identifier can be injected into SQL.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import Final

from geodetic_engine.projdb.errors import SchemaDriftError

# Columns written by the builder, in the order they are bound. A subset of each
# table's real columns is allowed; verify_schema only requires that every column
# named here exists.
TABLE_COLUMNS: Final[Mapping[str, tuple[str, ...]]] = {
    "unit_of_measure": (
        "auth_name",
        "code",
        "name",
        "type",
        "conv_factor",
        "proj_short_name",
        "deprecated",
    ),
    "ellipsoid": (
        "auth_name",
        "code",
        "name",
        "description",
        "celestial_body_auth_name",
        "celestial_body_code",
        "semi_major_axis",
        "uom_auth_name",
        "uom_code",
        "inv_flattening",
        "semi_minor_axis",
        "deprecated",
    ),
    "prime_meridian": (
        "auth_name",
        "code",
        "name",
        "longitude",
        "uom_auth_name",
        "uom_code",
        "deprecated",
    ),
    "coordinate_system": ("auth_name", "code", "type", "dimension"),
    "axis": (
        "auth_name",
        "code",
        "name",
        "abbrev",
        "orientation",
        "coordinate_system_auth_name",
        "coordinate_system_code",
        "coordinate_system_order",
        "uom_auth_name",
        "uom_code",
    ),
    "geodetic_datum": (
        "auth_name",
        "code",
        "name",
        "description",
        "ellipsoid_auth_name",
        "ellipsoid_code",
        "prime_meridian_auth_name",
        "prime_meridian_code",
        "publication_date",
        "frame_reference_epoch",
        "ensemble_accuracy",
        "anchor",
        "anchor_epoch",
        "deprecated",
    ),
    "vertical_datum": (
        "auth_name",
        "code",
        "name",
        "description",
        "publication_date",
        "frame_reference_epoch",
        "ensemble_accuracy",
        "anchor",
        "anchor_epoch",
        "deprecated",
    ),
    # engineering_datum has no description column; do not add one.
    "engineering_datum": (
        "auth_name",
        "code",
        "name",
        "publication_date",
        "anchor",
        "anchor_epoch",
        "deprecated",
    ),
    "geodetic_crs": (
        "auth_name",
        "code",
        "name",
        "description",
        "type",
        "coordinate_system_auth_name",
        "coordinate_system_code",
        "datum_auth_name",
        "datum_code",
        "text_definition",
        "deprecated",
    ),
    "projected_crs": (
        "auth_name",
        "code",
        "name",
        "description",
        "coordinate_system_auth_name",
        "coordinate_system_code",
        "geodetic_crs_auth_name",
        "geodetic_crs_code",
        "conversion_auth_name",
        "conversion_code",
        "text_definition",
        "deprecated",
    ),
    "vertical_crs": (
        "auth_name",
        "code",
        "name",
        "description",
        "coordinate_system_auth_name",
        "coordinate_system_code",
        "datum_auth_name",
        "datum_code",
        "deprecated",
    ),
    "engineering_crs": (
        "auth_name",
        "code",
        "name",
        "description",
        "coordinate_system_auth_name",
        "coordinate_system_code",
        "datum_auth_name",
        "datum_code",
        "deprecated",
    ),
    "compound_crs": (
        "auth_name",
        "code",
        "name",
        "description",
        "horiz_crs_auth_name",
        "horiz_crs_code",
        "vertical_crs_auth_name",
        "vertical_crs_code",
        "deprecated",
    ),
    "conversion_param": (
        "auth_name",
        "code",
        "name",
    ),
    "conversion_table": (
        "auth_name",
        "code",
        "name",
        "description",
        "method_auth_name",
        "method_code",
        *(
            f"param{i}_{suffix}"
            for i in range(1, 8)
            for suffix in ("auth_name", "code", "value", "uom_auth_name", "uom_code")
        ),
        "deprecated",
    ),
    "helmert_transformation_table": (
        "auth_name",
        "code",
        "name",
        "description",
        "method_auth_name",
        "method_code",
        "source_crs_auth_name",
        "source_crs_code",
        "target_crs_auth_name",
        "target_crs_code",
        "accuracy",
        "tx",
        "ty",
        "tz",
        "translation_uom_auth_name",
        "translation_uom_code",
        "rx",
        "ry",
        "rz",
        "rotation_uom_auth_name",
        "rotation_uom_code",
        "scale_difference",
        "scale_difference_uom_auth_name",
        "scale_difference_uom_code",
        "rate_tx",
        "rate_ty",
        "rate_tz",
        "rate_translation_uom_auth_name",
        "rate_translation_uom_code",
        "rate_rx",
        "rate_ry",
        "rate_rz",
        "rate_rotation_uom_auth_name",
        "rate_rotation_uom_code",
        "rate_scale_difference",
        "rate_scale_difference_uom_auth_name",
        "rate_scale_difference_uom_code",
        "epoch",
        "epoch_uom_auth_name",
        "epoch_uom_code",
        "px",
        "py",
        "pz",
        "pivot_uom_auth_name",
        "pivot_uom_code",
        "operation_version",
        "deprecated",
    ),
    "grid_transformation": (
        "auth_name",
        "code",
        "name",
        "description",
        "method_auth_name",
        "method_code",
        "method_name",
        "source_crs_auth_name",
        "source_crs_code",
        "target_crs_auth_name",
        "target_crs_code",
        "accuracy",
        "grid_param_auth_name",
        "grid_param_code",
        "grid_param_name",
        "grid_name",
        "grid2_param_auth_name",
        "grid2_param_code",
        "grid2_param_name",
        "grid2_name",
        *(
            f"param{i}_{suffix}"
            for i in range(1, 3)
            for suffix in (
                "auth_name",
                "code",
                "name",
                "value",
                "uom_auth_name",
                "uom_code",
            )
        ),
        "interpolation_crs_auth_name",
        "interpolation_crs_code",
        "operation_version",
        "deprecated",
    ),
    "other_transformation": (
        "auth_name",
        "code",
        "name",
        "description",
        "method_auth_name",
        "method_code",
        "method_name",
        "source_crs_auth_name",
        "source_crs_code",
        "target_crs_auth_name",
        "target_crs_code",
        "accuracy",
        *(
            f"param{i}_{suffix}"
            for i in range(1, 10)
            for suffix in (
                "auth_name",
                "code",
                "name",
                "value",
                "uom_auth_name",
                "uom_code",
            )
        ),
        "grid_param_auth_name",
        "grid_param_code",
        "grid_param_name",
        "grid_name",
        "interpolation_crs_auth_name",
        "interpolation_crs_code",
        "operation_version",
        "deprecated",
    ),
    "concatenated_operation": (
        "auth_name",
        "code",
        "name",
        "description",
        "source_crs_auth_name",
        "source_crs_code",
        "target_crs_auth_name",
        "target_crs_code",
        "accuracy",
        "operation_version",
        "deprecated",
    ),
    "concatenated_operation_step": (
        "operation_auth_name",
        "operation_code",
        "step_number",
        "step_auth_name",
        "step_code",
        "step_direction",
    ),
    "scope": ("auth_name", "code", "scope", "deprecated"),
    "extent": (
        "auth_name",
        "code",
        "name",
        "description",
        "south_lat",
        "north_lat",
        "west_lon",
        "east_lon",
        "deprecated",
    ),
    "usage": (
        "auth_name",
        "code",
        "object_table_name",
        "object_auth_name",
        "object_code",
        "extent_auth_name",
        "extent_code",
        "scope_auth_name",
        "scope_code",
    ),
    "alias_name": ("table_name", "auth_name", "code", "alt_name", "source"),
    "supersession": (
        "superseded_table_name",
        "superseded_auth_name",
        "superseded_code",
        "replacement_table_name",
        "replacement_auth_name",
        "replacement_code",
        "source",
        "same_source_target_crs",
    ),
    "authority_to_authority_preference": (
        "source_auth_name",
        "target_auth_name",
        "allowed_authorities",
    ),
    # The authorities PROJ will look an object up under. An object written
    # under an authority absent from this table cannot be found by code at all.
    "builtin_authorities": ("auth_name",),
}

# Tables keyed by (auth_name, code) that the builder may populate with custom
# authority objects, in an order that satisfies foreign keys.
OBJECT_TABLES: Final[tuple[str, ...]] = (
    "unit_of_measure",
    "ellipsoid",
    "prime_meridian",
    "coordinate_system",
    "axis",
    "geodetic_datum",
    "vertical_datum",
    "engineering_datum",
    "geodetic_crs",
    "projected_crs",
    "vertical_crs",
    "engineering_crs",
    "compound_crs",
    "conversion_table",
    "helmert_transformation_table",
    "grid_transformation",
    "other_transformation",
    "concatenated_operation",
)

# Tables whose rows legitimately reference authorities other than the custom
# ones, so the per-row authority guard does not apply to them. conversion_param
# is EPSG's shared vocabulary of parameter names, not an object of its own.
FOREIGN_AUTHORITY_ALLOWED: Final[frozenset[str]] = frozenset(
    {
        "authority_to_authority_preference",
        "supersession",
        "alias_name",
        "conversion_param",
    }
)

# The column naming the authority that owns a row. Most tables use auth_name;
# the step table is keyed by the operation it belongs to.
AUTHORITY_COLUMN: Final[Mapping[str, str]] = {
    "concatenated_operation_step": "operation_auth_name",
}

# The object table vocabulary accepted by the CHECK constraints on
# usage.object_table_name, alias_name.table_name and supersession.*_table_name.
# PROJ spells the operation tables without their _table suffix; using the real
# table name there violates the constraint.
OBJECT_TABLE_NAME: Final[Mapping[str, str]] = {
    "unit_of_measure": "unit_of_measure",
    "celestial_body": "celestial_body",
    "ellipsoid": "ellipsoid",
    "extent": "extent",
    "prime_meridian": "prime_meridian",
    "geodetic_crs": "geodetic_crs",
    "projected_crs": "projected_crs",
    "vertical_crs": "vertical_crs",
    "engineering_crs": "engineering_crs",
    "compound_crs": "compound_crs",
    "geodetic_datum": "geodetic_datum",
    "vertical_datum": "vertical_datum",
    "engineering_datum": "engineering_datum",
    "conversion_table": "conversion",
    "helmert_transformation_table": "helmert_transformation",
    "grid_transformation": "grid_transformation",
    "other_transformation": "other_transformation",
    "concatenated_operation": "concatenated_operation",
}

# Written by this package, not by PROJ: the append-only record of every build
# that contributed to a database.
BUILD_HISTORY_TABLE: Final = "geodetic_engine_build_history"

# Written by this package, not by PROJ: OSDU record identifiers for objects in
# proj.db, keyed by scheme and identifier. Rows name their object in the
# vocabulary of PROJ's object_view, so the table joins with crs_view,
# coordinate_operation_view and usage the way alias_name does, and an object
# of any authority can be identified, EPSG's included.
IDENTIFIER_TABLE: Final = "geodetic_engine_osdu_object_identifier"
LEGACY_IDENTIFIER_TABLE: Final = "geodetic_engine_object_identifier"

IDENTIFIER_COLUMNS: Final[tuple[str, ...]] = (
    "scheme",
    "identifier",
    "table_name",
    "auth_name",
    "code",
    "deprecated",
    "source",
)

# Not in TABLE_COLUMNS: verify_schema requires those tables to exist in the
# base proj.db, and this one only ever exists once a build has created it. The
# trigger is PROJ's own alias_name_insert_trigger, applied to this table.
IDENTIFIER_DDL: Final[tuple[str, ...]] = (
    f"""CREATE TABLE IF NOT EXISTS {IDENTIFIER_TABLE}(
    scheme TEXT NOT NULL CHECK (length(scheme) >= 1),
    identifier TEXT NOT NULL CHECK (length(identifier) >= 1),
    table_name TEXT NOT NULL CHECK (length(table_name) >= 1),
    auth_name TEXT NOT NULL CHECK (length(auth_name) >= 1),
    code INTEGER_OR_TEXT NOT NULL CHECK (length(code) >= 1),
    deprecated BOOLEAN NOT NULL CHECK (deprecated IN (0, 1)),
    source TEXT,
    CONSTRAINT pk_{IDENTIFIER_TABLE} PRIMARY KEY (scheme, identifier)
) WITHOUT ROWID""",
    f"CREATE INDEX IF NOT EXISTS idx_{IDENTIFIER_TABLE}_object "
    f"ON {IDENTIFIER_TABLE}(table_name, auth_name, code)",
    f"""CREATE TRIGGER IF NOT EXISTS {IDENTIFIER_TABLE}_insert_trigger
BEFORE INSERT ON {IDENTIFIER_TABLE}
FOR EACH ROW BEGIN
    SELECT RAISE(ABORT, 'insert on {IDENTIFIER_TABLE} violates constraint: new entry refers to unexisting code')
        WHERE NOT EXISTS (SELECT 1 FROM object_view o WHERE o.table_name = NEW.table_name AND o.auth_name = NEW.auth_name AND o.code = NEW.code);
END""",  # noqa: E501
)


# Written by this package, not by PROJ: the OSDU persistableReference each
# catalogue record publishes, verbatim. Keyed like the identifier table, by the
# record's id, because a persistableReference belongs to the record rather than
# to the object it names: two records, or two releases of a catalogue, may state
# one object differently. The object is reached through the identifier row, so
# it is not repeated here, and a real foreign key keeps the two in step.
PERSISTABLE_REFERENCE_TABLE: Final = "geodetic_engine_osdu_persistable_reference"
PERSISTABLE_REFERENCE_VIEW: Final = "geodetic_engine_osdu_persistable_reference_view"

PERSISTABLE_REFERENCE_COLUMNS: Final[tuple[str, ...]] = (
    "scheme",
    "identifier",
    "kind",
    "name",
    "stated_auth_name",
    "stated_code",
    "version",
    "sha256",
    "persistable_reference",
    "source",
)

# The kinds of definition a persistableReference states; see
# geodetic_engine.persistablereference.envelope.Kind.
PERSISTABLE_REFERENCE_KINDS: Final[tuple[str, ...]] = (
    "LBC",
    "EBC",
    "ST",
    "CT",
    "USO",
    "UAD",
)

# An ordinary rowid table rather than WITHOUT ROWID like the identifier table:
# a payload is around a kilobyte, and SQLite stores a WITHOUT ROWID row whole in
# its primary key b-tree, which suits rows a twentieth of a page or smaller.
PERSISTABLE_REFERENCE_DDL: Final[tuple[str, ...]] = (
    f"""CREATE TABLE IF NOT EXISTS {PERSISTABLE_REFERENCE_TABLE}(
    scheme TEXT NOT NULL CHECK (length(scheme) >= 1),
    identifier TEXT NOT NULL CHECK (length(identifier) >= 1),
    kind TEXT NOT NULL CHECK (kind IN ({", ".join(f"'{kind}'" for kind in PERSISTABLE_REFERENCE_KINDS)})),
    name TEXT,
    stated_auth_name TEXT,
    stated_code TEXT,
    version TEXT,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    persistable_reference TEXT NOT NULL CHECK (length(persistable_reference) >= 2),
    source TEXT,
    CONSTRAINT pk_{PERSISTABLE_REFERENCE_TABLE} PRIMARY KEY (scheme, identifier),
    CONSTRAINT fk_{PERSISTABLE_REFERENCE_TABLE}_identifier FOREIGN KEY (scheme, identifier)
        REFERENCES {IDENTIFIER_TABLE}(scheme, identifier) ON DELETE CASCADE
)""",  # noqa: E501
    f"""CREATE VIEW IF NOT EXISTS {PERSISTABLE_REFERENCE_VIEW} AS
SELECT i.table_name, i.auth_name, i.code, i.scheme, i.identifier, i.deprecated,
    r.kind, r.name, r.stated_auth_name, r.stated_code, r.version, r.sha256,
    r.persistable_reference, r.source
FROM {IDENTIFIER_TABLE} i
JOIN {PERSISTABLE_REFERENCE_TABLE} r
    ON r.scheme = i.scheme AND r.identifier = i.identifier""",
)


# Written by this package, not by PROJ: the CRS and the transformation each
# bound CRS record binds, as the record states them, keyed like the identifier
# table by the record's id. proj.db cannot answer "which bound CRS binds these
# two": the BOUNDCRS WKT it stores keeps the base CRS's code, but a chain is
# collapsed into one step that has no code. Codes are as the record states them,
# not resolved, so a lookup by a pair never depends on how a definition reads.
# They are spelled as proj.db stores a code, "001" as "1", which is what a
# record id resolves to and so what a pair is looked up by.
BOUND_CRS_TABLE: Final = "geodetic_engine_osdu_bound_crs"

BOUND_CRS_COLUMNS: Final[tuple[str, ...]] = (
    "scheme",
    "identifier",
    "base_crs_auth_name",
    "base_crs_code",
    "transformation_auth_name",
    "transformation_code",
    "source",
)

BOUND_CRS_DDL: Final[tuple[str, ...]] = (
    f"""CREATE TABLE IF NOT EXISTS {BOUND_CRS_TABLE}(
    scheme TEXT NOT NULL CHECK (length(scheme) >= 1),
    identifier TEXT NOT NULL CHECK (length(identifier) >= 1),
    base_crs_auth_name TEXT NOT NULL CHECK (length(base_crs_auth_name) >= 1),
    base_crs_code TEXT NOT NULL CHECK (length(base_crs_code) >= 1),
    transformation_auth_name TEXT NOT NULL CHECK (length(transformation_auth_name) >= 1),
    transformation_code TEXT NOT NULL CHECK (length(transformation_code) >= 1),
    source TEXT,
    CONSTRAINT pk_{BOUND_CRS_TABLE} PRIMARY KEY (scheme, identifier),
    CONSTRAINT fk_{BOUND_CRS_TABLE}_identifier FOREIGN KEY (scheme, identifier)
        REFERENCES {IDENTIFIER_TABLE}(scheme, identifier) ON DELETE CASCADE
) WITHOUT ROWID""",  # noqa: E501
    f"CREATE INDEX IF NOT EXISTS idx_{BOUND_CRS_TABLE}_pair ON {BOUND_CRS_TABLE}"
    "(base_crs_code, transformation_code)",
)


# Written by this package, not by PROJ: the ESRI WKT 1 Esri's projection engine
# states for a CRS or coordinate transformation proj.db holds, verbatim from a
# release of Esri's projection-engine-db-doc (catalogs/esri/<release>/), the
# release PROJ took its ESRI objects from. Keyed by the object, in object_view's
# vocabulary like the identifier table, so it joins with crs_view and
# coordinate_operation_view: one Esri definition per object. wkt is Esri's ESRI
# WKT 1 and wkt2 its WKT 2, which names methods and parameters as Esri does,
# both verbatim; either is NULL where Esri states none, but not both. wkid is
# the code
# Esri lists the definition under, latest_auth_name and latest_code the object
# Esri has since moved it to when Esri superseded the code, and the same object
# otherwise. A build importing a release replaces every row, so the table only
# ever holds one release, the one recorded in each row.
ESRI_DEFINITION_TABLE: Final = "geodetic_engine_esri_definition"

ESRI_DEFINITION_COLUMNS: Final[tuple[str, ...]] = (
    "table_name",
    "auth_name",
    "code",
    "esri_type",
    "wkid",
    "latest_auth_name",
    "latest_code",
    "name",
    "wkt",
    "wkt2",
    "esri_version",
    "deprecated",
    "release",
    "source",
)

# The pe_list_<type>.json lists of a release that are imported: those of CRSs
# and coordinate transformations.
ESRI_DEFINITION_TYPES: Final[tuple[str, ...]] = (
    "geogcs",
    "projcs",
    "vertcs",
    "hvcoordsys",
    "gxyzcs",
    "geogtran",
    "verttran",
)

ESRI_DEFINITION_DDL: Final[tuple[str, ...]] = (
    f"""CREATE TABLE IF NOT EXISTS {ESRI_DEFINITION_TABLE}(
    table_name TEXT NOT NULL CHECK (length(table_name) >= 1),
    auth_name TEXT NOT NULL CHECK (length(auth_name) >= 1),
    code INTEGER_OR_TEXT NOT NULL CHECK (length(code) >= 1),
    esri_type TEXT NOT NULL CHECK (esri_type IN ({", ".join(f"'{kind}'" for kind in ESRI_DEFINITION_TYPES)})),
    wkid INTEGER NOT NULL,
    latest_auth_name TEXT NOT NULL CHECK (length(latest_auth_name) >= 1),
    latest_code TEXT NOT NULL CHECK (length(latest_code) >= 1),
    name TEXT NOT NULL CHECK (length(name) >= 1),
    wkt TEXT CHECK (wkt IS NULL OR length(wkt) >= 2),
    wkt2 TEXT CHECK (wkt2 IS NULL OR length(wkt2) >= 2),
    esri_version TEXT,
    deprecated BOOLEAN NOT NULL CHECK (deprecated IN (0, 1)),
    release TEXT NOT NULL CHECK (length(release) >= 1),
    source TEXT,
    CONSTRAINT pk_{ESRI_DEFINITION_TABLE} PRIMARY KEY (table_name, auth_name, code),
    CONSTRAINT ck_{ESRI_DEFINITION_TABLE}_wkt CHECK (wkt IS NOT NULL OR wkt2 IS NOT NULL)
)""",  # noqa: E501
    # As the lookup by code compares the authority, without case.
    f"CREATE INDEX IF NOT EXISTS idx_{ESRI_DEFINITION_TABLE}_code "
    f"ON {ESRI_DEFINITION_TABLE}(auth_name COLLATE NOCASE, code, table_name)",
    f"""CREATE TRIGGER IF NOT EXISTS {ESRI_DEFINITION_TABLE}_insert_trigger
BEFORE INSERT ON {ESRI_DEFINITION_TABLE}
FOR EACH ROW BEGIN
    SELECT RAISE(ABORT, 'insert on {ESRI_DEFINITION_TABLE} violates constraint: new entry refers to unexisting code')
        WHERE NOT EXISTS (SELECT 1 FROM object_view o WHERE o.table_name = NEW.table_name AND o.auth_name = NEW.auth_name AND o.code = NEW.code);
END""",  # noqa: E501
)


def identifier_alias_source(scheme: str) -> str:
    """The ``alias_name.source`` an identifier scheme's aliases are written under.

    Kept apart from the naming systems a source's own aliases come from, so
    refreshing an object's aliases never removes its identifiers, and the
    reverse.

    Example:
        >>> identifier_alias_source("OSDU")
        'OSDU_ID'
    """
    return f"{scheme}_ID"


def verify_schema(connection: sqlite3.Connection) -> None:
    """Check that every table and column this builder writes exists.

    Args:
        connection: Open connection to the database about to be written.

    Raises:
        SchemaDriftError: If a table is absent or is missing an expected column.
    """
    drift: list[str] = []
    for table, columns in TABLE_COLUMNS.items():
        present = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM pragma_table_info(?)", (table,)
            )
        }
        if not present:
            drift.append(f"table {table!r} is absent")
            continue
        missing = [column for column in columns if column not in present]
        if missing:
            drift.append(f"table {table!r} is missing columns {missing}")
    if drift:
        raise SchemaDriftError(
            "base proj.db schema is not the one this builder was written "
            "against: " + "; ".join(drift)
        )


def database_layout_version(connection: sqlite3.Connection) -> str:
    """Return the proj.db layout version, for example ``1.6``.

    Args:
        connection: Open connection to a PROJ database.

    Returns:
        ``MAJOR.MINOR`` layout version recorded in the ``metadata`` table.
    """
    rows = dict(
        connection.execute(
            "SELECT key, value FROM metadata WHERE key IN (?, ?)",
            (
                "DATABASE.LAYOUT.VERSION.MAJOR",
                "DATABASE.LAYOUT.VERSION.MINOR",
            ),
        )
    )
    return (
        f"{rows.get('DATABASE.LAYOUT.VERSION.MAJOR', '?')}."
        f"{rows.get('DATABASE.LAYOUT.VERSION.MINOR', '?')}"
    )


def metadata(connection: sqlite3.Connection) -> dict[str, str]:
    """Return the full ``metadata`` table of a PROJ database as a dict."""
    return dict(connection.execute("SELECT key, value FROM metadata"))
