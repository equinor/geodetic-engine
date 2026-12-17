# Persistable references from a catalogue

An OSDU reference-data catalogue publishes a `PersistableReference` for each
CRS and transformation record. A `proj.db` built from the catalogue with
`geodetic-osdudb` keeps every one, **verbatim**, against the record's id. This
page reads them back: one at a time, as a listing, or as an export file.

**Use it when** you are writing an OSDU record that names a CRS or a
transformation, and the string in it should be the one the catalogue publishes,
not one generated from PROJ's definition. A generated payload describes the
same CRS but is not the same bytes. The lookups never fill a reference the
catalogue does not state in with a generated one. Only
{ref}`bound_persistable_reference() <bound-persistable-reference>` generates
one, for a CRS and a transformation the catalogue publishes no bound record
for, and it says when it has.

```{admonition} Needs a database built from a catalogue
:class: note

The examples read the database PROJ reads. In the devcontainer that is
`build/proj.db`, built from the official OSDU catalogue by default
({doc}`/getting-started/installation`). Elsewhere, build one from an OSDU
`CRS_CT.json` and put it first on PROJ's data path, as shown in
{ref}`osdu-record-ids`. The standard PROJ database records no references, so
every lookup returns `None` against it.
The outputs below were produced against a database built from a real catalogue
(2,852 references). The code is not run during the documentation build, since
the catalogue is large and usually internal. The
{doc}`worked examples notebook </examples/notebooks/geodetic-engine-examples>`
runs the same calls in section 6.
```

Every EPSG object that a catalogue record names has a reference, including the
EPSG objects the base `proj.db` already defines. So the lookup works for most of
what OSDU data names, not only for the OSDU bound CRSs the build imports.

## Looking one up

Name the object by the OSDU id of the record that publishes it, with or without
its data partition, by `AUTH:CODE`, or by a CRS object. The first `proj.db` on
PROJ's data path is read unless `database=` is given:

```python
from pathlib import Path

from geodetic_engine.persistablereference import (
    missing_reference_reason,
    persistable_reference_from_catalog,
)

# One CRS, named three ways: by code, by the record id, and by a bare data.ID.
by_code = persistable_reference_from_catalog("EPSG:4230")
by_id = persistable_reference_from_catalog(
    "opendes:reference-data--CoordinateReferenceSystem:Geographic2D:EPSG::4230"
)
bare = persistable_reference_from_catalog("Geographic2D:EPSG::4230", entity="crs")
by_code == by_id == bare  # True

by_code.identifier  # 'reference-data--CoordinateReferenceSystem:Geographic2D:EPSG::4230'
by_code.kind  # <Kind.LATE_BOUND_CRS: 'LBC'>
by_code.stated_authority  # EPSG:4230
by_code.version  # 'PE_10_9_1'
by_code.payload  # the string exactly as the catalogue publishes it
```

The result is a
{class}`~geodetic_engine.persistablereference.CatalogPersistableReference`. It
holds the verbatim `payload` and what the build recorded about it: the record
`identifier`, the object it names (`table_name`, `auth_name`, `code`),
`deprecated`, the `kind`, the `name` and `stated_authority` and `version` the
reference states, its `sha256` and the `source` catalogue. `parse()` reads the
payload into a reference object, as {doc}`usage` shows.

An `AUTH:CODE` that names a CRS and an operation alike is narrowed with
`entity="crs"` or `entity="operation"`. The same `entity=` lets a bare
`data.ID` such as `Projected:EPSG::23031` be given. If several active records
publish *different* references for one code,
{class}`~geodetic_engine.persistablereference.AmbiguousCatalogReferenceError`
is raised: name the record by its id instead.

```python
shift = persistable_reference_from_catalog("EPSG:1612", entity="operation")
shift.identifier  # 'reference-data--CoordinateTransformation:EPSG::1612'
shift.kind  # <Kind.TRANSFORMATION: 'ST'>
```

## Pretty-printing a bound CRS

{meth}`~geodetic_engine.persistablereference.CatalogPersistableReference.pretty`,
or {func}`~geodetic_engine.persistablereference.pretty_persistable_reference`
for any payload, gives indented JSON in the payload's own key order. This is
the early bound CRS for ED50 / UTM zone 31N bound by EPSG:1612. It is still
JSON:

```python
reference = persistable_reference_from_catalog(
    "opendes:reference-data--CoordinateReferenceSystem:"
    "BoundProjected:EPSG::23031_EPSG::1612"
)
print(reference.pretty())
```

```text
{
  "authCode": {
    "auth": "OSDU",
    "code": "23031023"
  },
  "lateBoundCRS": {
    "authCode": {
      "auth": "EPSG",
      "code": "23031"
    },
    "name": "ED_1950_UTM_Zone_31N",
    "type": "LBC",
    "ver": "PE_10_9_1",
    "wkt": "PROJCS[\"ED_1950_UTM_Zone_31N\",GEOGCS[\"GCS_European_1950\",...]"
  },
  "name": "ED50 * EPSG-Nor N62 2001 / UTM zone 31N [23031,1612]",
  "singleCT": { ... },
  "type": "EBC",
  "ver": "PE_10_9_1"
}
```

`pretty(wkt=True)` also lays each embedded ESRI WKT out over indented lines,
the way PROJ indents WKT. Only whitespace changes: every name and number is
kept exactly as written. The result is **for reading and is not JSON**; store
or send the verbatim payload. For the transformation EPSG:1612:

```python
print(shift.pretty(wkt=True))
```

```text
{
  "authCode": {
    "auth": "EPSG",
    "code": "1612"
  },
  "name": "ED_1950_To_WGS_1984_23",
  "type": "ST",
  "ver": "PE_10_9_1",
  "wkt":
    GEOGTRAN["ED_1950_To_WGS_1984_23",
      GEOGCS["GCS_European_1950",
        DATUM["D_European_1950",
          SPHEROID["International_1924",6378388.0,297.0]],
        PRIMEM["Greenwich",0.0],
        UNIT["Degree",0.0174532925199433]],
      GEOGCS["GCS_WGS_1984",
        DATUM["D_WGS_1984",
          SPHEROID["WGS_1984",6378137.0,298.257223563]],
        PRIMEM["Greenwich",0.0],
        UNIT["Degree",0.0174532925199433]],
      METHOD["Position_Vector"],
      PARAMETER["X_Axis_Translation",-116.641],
      PARAMETER["Y_Axis_Translation",-56.931],
      PARAMETER["Z_Axis_Translation",-110.559],
      PARAMETER["X_Axis_Rotation",0.893],
      PARAMETER["Y_Axis_Rotation",0.921],
      PARAMETER["Z_Axis_Rotation",-0.917],
      PARAMETER["Scale_Difference",-3.52],
      OPERATIONACCURACY[1.0],
      AUTHORITY["EPSG",1612]]
}
```

## From a CRS or an applied operation

A CRS and the operation a transformation applied both look their own reference
up:

```python
from geodetic_engine.geodesy import CoordinateReferenceSystem, Transformation

crs = CoordinateReferenceSystem.from_user_input("OSDU:23031023")
stored = crs.persistable_reference_from_catalog()
stored.kind  # <Kind.EARLY_BOUND_CRS: 'EBC'>

result = Transformation(
    "EPSG:23031", "EPSG:4326", operation="EPSG:1612"
).transform([(500000.0, 6600000.0)])
applied = result.operation.persistable_reference_from_catalog()
applied.identifier  # 'reference-data--CoordinateTransformation:EPSG::1612'
```

A CRS is looked up by the id or code it was resolved from. A bound CRS named by
its id therefore gets the bound CRS's reference, not the reference of the CRS it
wraps. A CRS given as WKT or PROJJSON is looked up by authority code only when
PROJ is certain which object it is. A CRS built from a payload has no authority
code and so no lookup, and an operation applied from one has none either.

## Using the stored payload

The stored string is a complete definition, so it goes wherever a CRS goes. The
difference between the early bound and the late bound reference of the same CRS
is the point:

```python
transform_bound = Transformation(stored.payload, "EPSG:4326")
transform_bound.transform([(500000.0, 6600000.0)]).coordinates[0]
# (2.9984073671068487, 59.536434448565075)

plain = CoordinateReferenceSystem.from_user_input("EPSG:23031")
late = plain.persistable_reference_from_catalog()
late.kind  # <Kind.LATE_BOUND_CRS: 'LBC'>
Transformation(late.payload, "EPSG:4326")
# AmbiguousOperationError: EPSG:23031 to EPSG:4326 involves a datum change;
# every datum operation must be named explicitly. ...
```

(bound-persistable-reference)=
## A CRS bound to a transformation

An OSDU record that pins its datum shift names a CRS together with a
transformation. {func}`~geodetic_engine.persistablereference.bound_persistable_reference`
gives the early bound (`EBC`) persistable reference of the pair. Both are
named the way a lookup names them: `AUTH:CODE`, or the id of the record
publishing it, with or without its partition or a version separator. An
authority is taken in any case and a code as proj.db stores one, so
`epsg:023031` names `EPSG:23031`.

```python
from geodetic_engine.persistablereference import (
    bound_persistable_reference,
    bound_persistable_reference_from_catalog,
)

# Published: the catalogue's bound record, found by the pair it binds.
reference = bound_persistable_reference("EPSG:23031", "EPSG:1612")
reference
# BoundPersistableReference(record='reference-data--CoordinateReferenceSystem:BoundProjected:EPSG::23031_EPSG::1612', generated=False)
reference.persistable_reference  # the string exactly as the record publishes it
reference.record.name  # 'ED50 * EPSG-Nor N62 2001 / UTM zone 31N [23031,1612]'

# The same pair, named by record ids.
by_id = bound_persistable_reference(
    "opendes:reference-data--CoordinateReferenceSystem:Projected:EPSG::23031:",
    "opendes:reference-data--CoordinateTransformation:EPSG::1612:",
)
by_id.persistable_reference == reference.persistable_reference  # True

# Not published: generated from PROJ's definitions.
generated = bound_persistable_reference("EPSG:23029", "EPSG:1612")
generated.record  # None
generated.is_generated  # True
print(generated.pretty(wkt=True))  # laid out for reading, published or generated

# Refused: ETRS89 to WGS 84 (1) does not start from ED50.
bound_persistable_reference("EPSG:23031", "EPSG:1149")
# BindingError: cannot bind EPSG:1149 to EPSG:23031: EPSG:1149 transforms from
# ETRS89, and ED50 / UTM zone 31N is on ED50
```

The catalogue's string always comes first, verbatim. The bound record is found
by the CRS and the transformation it states it binds, not by its id, so a chain
the build collapsed into one step is found too. When the catalogue publishes
no bound record for the pair, the pair is checked and one generated:

- The transformation has to start from the CRS's geodetic CRS, ignoring axis
  order. The error names both.
- A transformation stated from the hub to the CRS, such as EPSG:9690 (WGS 84 to
  GDA2020), is refused with a message of its own: it would have to be applied
  in reverse, which a bound CRS cannot yet state.
- A concatenated transformation is collapsed into one equivalent step, as the
  build does, and refused when it does not collapse.
- A method ESRI WKT cannot state exactly is refused, as
  {func}`~geodetic_engine.persistablereference.to_persistable_reference`
  refuses it. There is no approximate payload.
- A CRS that is already bound, or that is neither geographic nor projected, is
  refused.

A generated one states no `ver`, and no `authCode` of its own, since no
register has a code for the pair. Its `lateBoundCRS` and `singleCT` state the
codes of the CRS and the transformation, as the catalogue's bound records do,
except a chain collapsed into one step, which is no registered object. It is
read back before it is returned. It describes the same bound CRS but is not a
catalogue's string, so `record` is `None`. Every refusal raises
{class}`~geodetic_engine.persistablereference.BindingError`, and an identifier
that names nothing raises `ValueError`.

{func}`~geodetic_engine.persistablereference.bound_persistable_reference_from_catalog`
is the lookup alone. It returns the bound record's
{class}`~geodetic_engine.persistablereference.CatalogPersistableReference`, or
`None` when the database can tell that the catalogue publishes none for the
pair. A reference is only generated after that. When the database cannot tell,
or has no early bound reference for the record that binds the pair, both
functions raise
{class}`~geodetic_engine.persistablereference.CatalogDatabaseError` rather than
generate as if nothing were published:

- The database cannot be read, or is replaced every time it is read. One
  replaced or changed while it is read, its SQLite write-ahead log included,
  is read again from the start, so the pair is never
  looked up in a database other than the one checked, nor generated from
  another than the one PROJ read before and after; a failure to generate
  after a replacement is not taken for a refusal. A `database=` that is not a
  file raises `FileNotFoundError`.
- It lacks the pair of any bound record: one built before pairs were recorded,
  perhaps appended to since. Import the catalogue again with `geodetic-osdudb`.
- It holds a bound CRS of the catalogue with a bound record under no recorded
  OSDU id, because the record states none, shares one with a record of another
  object or binding another pair, or shares its code with another bound record
  whose bound CRS the database holds, or the database was built before ids
  were recorded. A pair is recorded against the record's id, so this one's is
  recorded nowhere, and an id another record of the code has does not vouch
  for it. Give each record an id and a code of its own and import the
  catalogue again. Only what a catalogue build wrote counts: a bound CRS
  of another source, such as an organisation's register, has no OSDU id either
  and publishes nothing, and nor does one a catalogue build moved the record's
  id off, to the code it now states, or removed it from, unless another record
  of it is left without its pair.
- A bound record restates a recorded id binding the pair, but the build that
  read it could not write the bound CRS it states, appending without
  overwriting or not importing the record's authority, so the id keeps the
  pair recorded before. Only that pair is refused, and the one recorded is
  still found. Import the catalogue again with `--overwrite-rows`.
- An active bound record binds the pair, but no early bound reference is
  recorded for it: the record states none or an unusable one, the database was
  built with references off, or the reference it publishes is not early bound.
  An inactive record binding the same pair is not returned in its place.

A generated reference is kept for each pair and database, so asking again costs
well under a millisecond. Collapsing a chain takes tens of milliseconds the
first time, since the collapsed step is checked against PROJ's own rendering of
the chain.

### The bound CRS and the transformation, as PROJ states them

Either kind comes with the bound CRS itself, a {class}`pyproj.crs.CRS`, and
with the transformation as it is registered, a
{class}`pyproj.crs.CoordinateOperation`:

```python
generated = bound_persistable_reference("EPSG:23029", "EPSG:1612")
generated.crs.is_bound  # True
wkt = generated.crs.to_wkt()
'ID["EPSG",23029]' in wkt, 'ID["EPSG",1612]' in wkt  # (True, True)
generated.transformation.name  # 'ED50 to WGS 84 (23)'

# The string read back states the same bound CRS, without the transformation's code.
read = generated.parse().to_crs()
generated.crs.equals(read, ignore_axis_order=True)  # True
'ID["EPSG",23029]' in read.to_wkt(), 'ID["EPSG",1612]' in read.to_wkt()  # (True, False)

# A chain is the chain here; the bound CRS carries the one step it collapsed into.
chain = bound_persistable_reference("EPSG:4160", "EPSG:8517")
chain.transformation.type_name  # 'Concatenated Operation'
chain.crs.coordinate_operation.name
# 'Chos Malal 1914 to WGS 84 (1) (collapsed to a single step)'
```

- For a catalogue record, `crs` is the `BOUNDCRS` the database stores for it,
  which is what the record's id resolves to:
  `CoordinateReferenceSystem.from_osdu_id(reference.record.identifier).crs`.
- For a generated reference, `crs` is the bound CRS the string was written
  from, built from PROJ's definitions of the pair. The string states the code
  of the transformation, but reading it back builds the transformation from
  its parameters, without the code. ESRI WKT also states the geographic CRS a
  projected CRS is based on longitude first, so the bound CRS read back
  compares equal only with `ignore_axis_order=True`. Use `crs` to export WKT 2
  or PROJJSON of the pair.
- `transformation` is read from the database PROJ reads, as every definition
  is. With a `database=` that PROJ does not read, a transformation only that
  file defines names no object, and the call raises `ValueError`.

Two results are equal when their strings and records are.

When only the bound CRS is wanted, to export or to transform with, and not its
persistable reference, {func}`~geodetic_engine.geodesy.bound_crs` gives it as
a {class}`~geodetic_engine.geodesy.CoordinateReferenceSystem`. It finds and
checks the pair the same way, so the two agree on the bound CRS, but writes no
persistable reference. So it also binds a pair ESRI WKT cannot state, and it
takes a catalogue record whose reference is missing or not early bound. An
identifier that names nothing, or the other kind of object, raises what
{class}`~geodetic_engine.geodesy.CoordinateReferenceSystem` and
{class}`~geodetic_engine.geodesy.Operation` raise for it, such as
{class}`~geodetic_engine.geodesy.CRSNotFoundError`, rather than `ValueError`:

```python
from geodetic_engine.geodesy import bound_crs

bound_crs("EPSG:23029", "EPSG:1612").to_wkt(pretty=True)
bound_crs("EPSG:23031", "EPSG:1612").stated_authority_code  # 'OSDU:23031023'
```

(bound-pair)=
### The pair a bound record binds

{func}`~geodetic_engine.persistablereference.bound_pair` goes the other way:
from a bound CRS record, named by its code or its id, to the codes of the CRS
and the transformation it binds.

```python
from geodetic_engine.persistablereference import bound_pair

bound_pair("OSDU:23032015")
# BoundPair(crs='EPSG:23032', transformation='EPSG:8047')
bound_pair(
    "opendes:reference-data--CoordinateReferenceSystem:"
    "BoundProjected:EPSG::23032_EPSG::8047:"
)
# BoundPair(crs='EPSG:23032', transformation='EPSG:8047')

bound_pair("EPSG:23032")  # None: no bound record publishes it
```

The pair is what the build recorded of the record, in
`geodetic_engine_osdu_bound_crs`. It is not read from the spelling of the id,
which is a convention and no guarantee, nor from the `BOUNDCRS` the database
stores: there `EPSG:8047`, a chain, is one collapsed step with no code. So this
is how to name the transformation of a bound CRS, and to give it as registered:
{meth}`Operation.from_user_input
<geodetic_engine.geodesy.Operation.from_user_input>` reads the code into the
operation.

`None` means no bound record publishes the CRS: it is not bound, is a bound CRS
of another source than an OSDU catalogue, or the database records no such id
or code. When the database cannot tell, the lookup raises
{class}`~geodetic_engine.persistablereference.CatalogDatabaseError`, as a
lookup by pair does: it cannot be read, it records the bound record without
its pair, or the code names a bound CRS of the catalogue with a bound record
under no recorded id. A code that several active bound records publish with
different pairs raises
{class}`~geodetic_engine.persistablereference.AmbiguousCatalogReferenceError`;
name the record by its id.

## Listing and exporting

```python
import io
import json
from collections import Counter

from geodetic_engine.persistablereference import (
    Kind,
    persistable_references_from_catalog,
)
from geodetic_engine.persistablereference import (
    export_persistable_references_from_catalog as export,
)

recorded = persistable_references_from_catalog(include_deprecated=False)
Counter(r.kind.value for r in recorded)
# Counter({'EBC': 1274, 'LBC': 1228, 'ST': 341, 'CT': 9})

# Every early bound CRS that carries EPSG:1612.
bound = persistable_references_from_catalog(kinds=[Kind.EARLY_BOUND_CRS])
[r.name for r in bound if r.identifier.endswith("_EPSG::1612")][:2]
# ['ED50 * EPSG-Nor N62 2001 [4230,1612]',
#  'ED50 * EPSG-Nor N62 2001 / UTM zone 31N [23031,1612]']

# Named objects, written in order. One with no reference still gets an entry.
buffer = io.StringIO()
export(buffer, pretty=True, values=["EPSG:4230", "EPSG:1612", "EPSG:99999"])  # 2
[e["query"] for e in json.loads(buffer.getvalue())]
# ['EPSG:4230', 'EPSG:1612', 'EPSG:99999']

# To a file, as JSON, JSONL or CSV.
export(Path("refs.json"), pretty=True)
export(Path("refs.csv"), format="csv", entity="operation")
```

Each entry carries the same fields as the lookup result, and
`persistable_reference`: the verbatim string, or the decoded object with
`pretty`. The formats are JSON, JSONL and CSV; `pretty` and the
WKT-laid-out display apply to JSON only. On the command line:

```bash
uv run geodetic-osdudb references build/proj.db                       # every one, JSON
uv run geodetic-osdudb references build/proj.db --kind EBC --format jsonl
uv run geodetic-osdudb references build/proj.db EPSG:23031 EPSG:1612 --pretty-wkt
uv run geodetic-osdudb references build/proj.db --format csv --output refs.csv
```

## When there is none

A missing reference never raises on lookup. The lookup returns `None`, and
{func}`~geodetic_engine.persistablereference.missing_reference_reason` says why
in a sentence. An export of named values writes
`"persistable_reference": null` with the same `reason`:

```python
persistable_reference_from_catalog("EPSG:99999")  # None
missing_reference_reason("EPSG:99999")
# 'no record of the catalogue the active proj.db was built from names EPSG:99999;
#  only an object a catalogue record names has a persistable reference'
```

Every geocentric CRS, for instance, has none, because ESRI WKT cannot state
one. {ref}`osdu-persistable-references` lists every situation, how the build
treats it, and how the references are stored in the database.
