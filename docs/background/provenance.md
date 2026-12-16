# Provenance

Every coordinate this package produces can be traced back through three
records: the result, the database, and, for a custom database, its build
report.

## On every result

A {class}`~geodetic_engine.geodesy.TransformationResult` records:

- the source and target CRSs, with their full WKT in the serialised form;
- the operation requested and the operation applied, its method, accuracy and
  route ({class}`~geodetic_engine.geodesy.AppliedOperation`);
- every grid read, with its path and availability;
- the coordinate epoch, if one was used;
- the exact PROJ pipeline, which plain pyproj can replay;
- SHA-256 fingerprints of every `proj.db` PROJ was reading.

The fingerprints are what make a result auditable after the database changes.
The same EPSG code can have different parameters in two `proj.db` files, and
the fingerprint says which one answered. A fingerprint is of the database's
contents as PROJ reads them: a change committed in SQLite's WAL mode, still in
the write-ahead log, changes it as it will change the file once checkpointed.
{doc}`/user-guide/geodesy/results` shows all of this with real output.

Operation metadata includes `execution_direction`, relative to the raw
operation definition rather than the registry entry. A chained operation run in
reverse keeps its forward definition with `execution_direction="INVERSE"`, and
its `operation.to_wkt()` returns None rather than exporting the wrong
direction. Use the result's `pipeline` to replay the whole transformation,
including inversions and surrounding conversions.

## The database that answered

{func}`geodetic_engine.database.info` describes the installation behind every
answer: the PROJ release this package runs, the proj-data release it pins, the
dataset version of every authority in the active `proj.db`, its `metadata`
table, and the same fingerprints a result records.
{meth}`~geodetic_engine.database.DatabaseInfo.versions` gives these as a flat
name-to-version mapping, for a service's version endpoint.

Catalogue listings leave it out of their JSON. A listing's JSON describes the
query and what it found. The database is the same on every page of every
listing, and its paths are no business of the listing's reader. A listing
names the database that answered through
{attr}`~geodetic_engine.catalog.Listing.database`, read when asked for, with
fingerprints equal to those of a transformation made against the same
database. {meth}`DatabaseInfo.to_json_dict()
<geodetic_engine.database.DatabaseInfo.to_json_dict>` gives file names, not
paths, unless asked for paths. A transformation result's JSON does not:
{meth}`TransformationResult.to_json_dict()
<geodetic_engine.geodesy.TransformationResult.to_json_dict>` records
`database_fingerprints` keyed by the full path of each database. Leave that
field out, or keep only its digests, before returning a result from a
service. See {doc}`/user-guide/database`.

## In a custom database

Builds use a locked staging database and validate it in an isolated subprocess
before atomically replacing the published database. A failed build or a dry run
leaves the previous database unchanged. Python
{func}`~geodetic_engine.projdb.build` calls follow the same workflow as the
command line. `skip_validation=True` is an explicit opt-out, and it is
recorded.

Each database contains an append-only `geodetic_engine_build_history` table
with the report of every build that wrote to it. The sidecar
`<output>.report.json` files are convenience exports of the same reports. A
report records:

- the PROJ version, EPSG dataset version and `proj.db` layout version;
- where the definitions came from, and at which register version;
- every imported object, and every skipped object with its reason;
- every supersession written or dropped;
- every authority preference rule applied;
- for an OSDU build, how many record ids were recorded, and every id that
  names nothing in the database, with the reason;
- the validation outcome, including grids that were not installed.

So a transformation result produced from a custom database can be traced back
to the register entries that defined it: the result's fingerprint identifies
the database, and the database's history identifies the inputs.

A database built from an OSDU catalogue also holds a
`geodetic_engine_osdu_object_identifier` table, recording each record id against
the object it names, with the catalogue it came from. Validation checks every
id still names an object the database defines. See {ref}`osdu-record-ids`.

It also holds `geodetic_engine_osdu_persistable_reference`, the
`PersistableReference` each record publishes, verbatim, keyed by the record id
with a foreign key to the identifier table, and a SHA-256 of each payload.
Validation runs the foreign key check, recomputes every digest, and checks each
reference states the kind of object its id names. The build report lists every
record that states none, or one that could not be used. See
{ref}`osdu-persistable-references`.

And it holds `geodetic_engine_osdu_bound_crs`, the CRS and the transformation
each bound CRS record states it binds, keyed and tied to the identifier table
the same way. Validation checks each belongs to an id naming a bound CRS.

## Caching and the search path

Resolution caches are keyed by database path and generation, so a changed
search path is never answered from a stale cache. Applications that change
PROJ's global search path must still serialise that change against their own
pyproj calls. Validation runs in a subprocess and does not change the caller's
PROJ context.

Publishing keeps an existing output file's permission bits on rebuilds and
appends. New output databases are private by default (`0600` on POSIX). Grant
access explicitly when sharing one with another account. Ownership and ACLs are
not copied to the replacement file.
