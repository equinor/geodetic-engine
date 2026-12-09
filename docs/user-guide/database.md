---
file_format: mystnb
kernelspec:
  name: python3
  display_name: Python 3
---

# Which database answers

`geodetic_engine.database` is the one place to ask what an installation runs
and which `proj.db` answers it. It reports:

- the releases of this package, pyproj and PROJ;
- the proj-data grid release this package pins;
- the dataset version and date of every authority in the database;
- the database's own `metadata` table;
- a fingerprint of every `proj.db` on PROJ's search path.

```python
from geodetic_engine import database

database.info().versions()
```

**Use it when** you report versions, from a service's version endpoint, a log
line or a support request, or when you record which database a result came
from. Answers do not carry this information. A catalogue listing's JSON
describes the query and what it found. A transformation result records only
the fingerprints.

## What answers

{func}`~geodetic_engine.database.info` describes the database PROJ reads now,
as a {class}`~geodetic_engine.database.DatabaseInfo`:

```{code-cell} python
from geodetic_engine import database

info = database.info()
print("PROJ", info.proj_version, "| proj-data", info.proj_data_version)
print("EPSG", info.epsg_version)
```

| Attribute | Holds |
|---|---|
| `path` | The `proj.db` PROJ resolves codes against: the first on its search path |
| `proj_version` | The PROJ release this package runs |
| `proj_data_version` | The proj-data grid release this package pins to that PROJ release |
| `authorities` | Every authority the database holds objects of, with the version and date of its dataset |
| `metadata` | The database's own `metadata` table, as a dict |
| `fingerprints` | `(path, SHA-256)` of every `proj.db` on PROJ's search path, in search order |

`proj_data_version` is the release this package is built and tested with. If
a database states a proj-data release of its own, that release is
`metadata["PROJ_DATA.VERSION"]`.

Each call returns a new object. Its parts are read once per database and
kept, so asking again costs nothing until PROJ's search path, or a database
on it, changes.

## Authorities

{func}`~geodetic_engine.database.authorities` lists the authorities the
database holds objects of. Any catalogue `authority=` filter must name one of
them:

```{code-cell} python
for authority in database.authorities():
    print(f"{authority.name:10} {authority.version or '-':16} {authority.date or '-'}")
```

## Versions, for a version endpoint

{meth}`~geodetic_engine.database.DatabaseInfo.versions` returns a flat
mapping from name to version, ready to return as it is:

```{code-cell} python
info.versions()
```

`geodetic-engine`, `pyproj`, `PROJ` and `PROJ-data` come first. Every
authority whose dataset version the database states follows, in the order of
`authorities`. An authority that states no version is left out. The `PROJ`
authority's version is the PROJ release the database was built for. It never
replaces the `PROJ` this package runs, and stays in `metadata` as
`PROJ.VERSION`.

## JSON without file paths

{meth}`~geodetic_engine.database.DatabaseInfo.to_json_dict` gives the
database as JSON with no file path in it. Each fingerprint names only its
file, so the output is safe to return from a service:

```{code-cell} python
document = info.to_json_dict()
print(list(document))
print(document["fingerprints"][0])
```

`paths=True` adds the database's `path`, and the `path` of every
fingerprinted file, for a log kept on the same machine:

```{code-cell} python
print(list(info.to_json_dict(paths=True)))
print(sorted(info.to_json_dict(paths=True)["fingerprints"][0]))
```

```{warning}
This holds for `DatabaseInfo` alone.
{meth}`TransformationResult.to_json_dict()
<geodetic_engine.geodesy.TransformationResult.to_json_dict>` records
`database_fingerprints` keyed by the full path of each database, and has no
`paths` option. Leave that field out, or keep only its digests, before
returning a result from a service.
```

## Tying answers to a database

A catalogue listing names the database that answered it through
{attr}`~geodetic_engine.catalog.Listing.database`, read when asked for and not
part of its JSON. A {class}`~geodetic_engine.geodesy.TransformationResult`
records the same fingerprints as
{attr}`~geodetic_engine.geodesy.TransformationResult.database_fingerprints`,
so a listing and a transformation made against one database can be tied
together:

```{code-cell} python
from geodetic_engine import catalog
from geodetic_engine.geodesy import transform

listing = catalog.crs(code="EPSG:4326")
result = transform("EPSG:4230", "EPSG:4326", (2.5, 63.5), operation="EPSG:1612")
listing.database.fingerprints == result.database_fingerprints
```

To tie records made on different machines together, compare the digests
alone. The paths differ from one installation to the next, but the SHA-256
of the same database does not.

`listing.database` raises {class}`~geodetic_engine.catalog.CatalogError` once
PROJ's database has been switched after the listing was made, as reading or
exporting the listing does ({doc}`catalog/output`).

## Errors

{func}`~geodetic_engine.database.info` and
{func}`~geodetic_engine.database.authorities` raise
{class}`~geodetic_engine.database.DatabaseError` when PROJ has no data
directory, when there is no `proj.db` on PROJ's search path, or when its
`metadata` table cannot be read. A listing raises
{class}`~geodetic_engine.catalog.CatalogError` instead, as it does for any
other failure.

## From the catalogue

`catalog.database()` and `catalog.authorities()`, with `catalog.DatabaseInfo`
and `catalog.Authority`, are the same objects as
{func}`~geodetic_engine.database.info`,
{func}`~geodetic_engine.database.authorities` and the classes of the same
names. They are kept for code written before this module existed.
