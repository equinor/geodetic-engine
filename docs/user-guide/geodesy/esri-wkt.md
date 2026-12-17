---
file_format: mystnb
kernelspec:
  name: python3
  display_name: Python 3
---

(esri-wkt)=
# ESRI WKT from Esri's projection engine data

```{code-cell} python
:tags: [remove-cell]

%xmode Minimal
```

ESRI WKT 1 is the WKT dialect ArcGIS reads and writes: `GEOGCS`, `PROJCS`,
`VERTCS` and `HVCOORDSYS` for CRSs, `GEOGTRAN` and `VERTTRAN` for
transformations. A CRS or an operation exports it like any other version of
WKT, with `to_wkt(version=...)`, from two sources:

| `version` | What is written | From |
|---|---|---|
| `"WKT1_ESRI"` | ESRI WKT 1, names mapped to Esri's | PROJ's definition: PROJ writes a CRS, this package a transformation's `GEOGTRAN` |
| `"WKT1_ESRI_PE"` | The ESRI WKT 1 ArcGIS states for the code, verbatim | Esri's Projection Engine data |
| `"WKT2_ESRI_PE"` | Esri's WKT 2 of it, verbatim | Esri's Projection Engine data |

Every other version, `"WKT2_2019"` by default, is PROJ's, as
{meth}`pyproj.crs.CRS.to_wkt` writes it. The methods are
{meth}`CoordinateReferenceSystem.to_wkt
<geodetic_engine.geodesy.CoordinateReferenceSystem.to_wkt>` and
{meth}`Operation.to_wkt
<geodetic_engine.geodesy.Operation.to_wkt>`, and
{data}`~geodetic_engine.geodesy.WktVersionName` names every version.

## Where Esri's text comes from

Esri documents every CRS and transformation its Projection Engine defines in
[Esri/projection-engine-db-doc](https://github.com/Esri/projection-engine-db-doc),
one tagged release per ArcGIS Pro release, licensed under the
[Apache License 2.0](https://github.com/Esri/projection-engine-db-doc/blob/master/license.txt),
© Esri. Each `json/pe_list_<type>.json` lists Esri's code (`wkid`), the code it
lists the definition under now (`latestWkid`), its name, its ESRI WKT 1 and its
WKT 2. All text the `_PE` versions give is Esri's, as Esri publishes it; this
package only stores it against the object of the same code and gives it back.

The release used is not the newest Esri publishes but the one PROJ took its
ESRI objects from: the `ESRI.VERSION` PROJ's `data/sql/esri.sql` states, which
proj.db records in its metadata. A code then names the object PROJ imported
for it. The release is committed, byte for byte, in `catalogs/esri/<release>/`
beside a `source.json` recording the tag, the commit, the ArcGIS Pro and EPSG
versions, and the SHA-256 of every file, and ships in the wheel with Esri's
licence:

```{code-cell} python
import sqlite3
from contextlib import closing

import pyproj

from geodetic_engine import database

print("PROJ", pyproj.proj_version_str, "took its ESRI objects from",
      pyproj.database.get_database_metadata("ESRI.VERSION"))
with closing(sqlite3.connect(f"file:{database.info().path}?mode=ro", uri=True)) as db:
    print(db.execute(
        "SELECT release, source, count(*) FROM geodetic_engine_esri_definition"
    ).fetchone())
```

Esri's EPSG entries come from the EPSG version that ArcGIS release was built
on, older than proj.db's, so Esri's definition of a code is not always EPSG's;
see {ref}`esri-differs`.

## Exporting

A CRS or operation gives Esri's text for the code it was resolved from: an
authority code, an OSDU record id, or a definition that states a code and
equals the registered object.

```{code-cell} python
from geodetic_engine.geodesy import CoordinateReferenceSystem, Operation

crs = CoordinateReferenceSystem.from_user_input("EPSG:23031")
print(crs.to_wkt("WKT1_ESRI_PE"))
print(crs.to_wkt("WKT1_ESRI"))

shift = Operation.from_osdu_id("reference-data--CoordinateTransformation:EPSG::1612")
print(shift.to_wkt("WKT1_ESRI_PE", pretty=True))
```

PROJ maps the names it can, `ED_1950_UTM_Zone_31N` here, but not every name:
of Esri's projected CRSs, PROJ's rendering is Esri's text for about half.
`WKT1_ESRI` of a transformation is assembled from PROJ's definition, with the
EPSG name, and works for a transformation Esri does not list, such as one of
OSDU's own. Neither ESRI version states the `AUTHORITY`: ArcGIS writes none.
The OSDU catalogue adds it inside a `persistableReference`; see below.

A code Esri has moved to another, as it moved `ESRI:102100` to `EPSG:3857`, is
answered with the definition Esri lists under both:

```{code-cell} python
moved = CoordinateReferenceSystem.from_user_input("ESRI:102100")
mercator = CoordinateReferenceSystem.from_user_input("EPSG:3857")
print(moved.to_wkt("WKT1_ESRI_PE") == mercator.to_wkt("WKT1_ESRI_PE"))
```

### Esri's WKT 2

`"WKT2_ESRI_PE"` gives the WKT 2 Esri states beside the ESRI WKT 1, verbatim,
with the object's `ID`:

```{code-cell} python
print(crs.to_wkt("WKT2_ESRI_PE", pretty=True))
```

It is Esri's dialect of WKT 2: methods and parameters keep Esri's names and
units, `METHOD["Transverse_Mercator"]` and `X_Axis_Rotation` in arc-seconds,
where WKT 2 uses EPSG's. PROJ reads a geographic CRS stated so as the
registered one, but a projected CRS or a transformation with a method it does
not know, so it is for software that reads Esri's WKT 2. For WKT 2 any reader
applies, use PROJ's, `to_wkt()`.

```{code-cell} python
from pyproj import CRS

read = CRS.from_wkt(crs.to_wkt("WKT2_ESRI_PE"))
print("PROJ reads the method as", repr(read.coordinate_operation.method_name),
      "| the registered one is", repr(crs.crs.coordinate_operation.method_name))
```

A database built before WKT 2 was recorded gives `"WKT1_ESRI_PE"` as before,
and raises {class}`~geodetic_engine.geodesy.NoEsriDefinitionError` for
`"WKT2_ESRI_PE"` until it is built again.

Esri states a few transformations in WKT 2 alone: in release 3.6.0, the
eleven velocity-grid transformations between realizations of NAD83(CSRS),
EPSG:10708 to EPSG:10718. For those `"WKT1_ESRI_PE"` raises
{class}`~geodetic_engine.geodesy.NoEsriDefinitionError` and says to ask for
`"WKT2_ESRI_PE"`. Their persistableReference is refused, as it is without
Esri's data: ESRI WKT 1 has no method for a velocity grid.

## What it does not write

ESRI WKT states geographic, geocentric, projected, vertical and compound CRSs
and transformations. Anything else is refused, with an error a service can
map to a status of its own:

| Error | Raised for | A service answers |
|---|---|---|
| {class}`~geodetic_engine.geodesy.NoEsriDefinitionError` | A CRS or transformation Esri's release does not list: OSDU's own objects, and objects PROJ has from elsewhere | Not found |
| {class}`~geodetic_engine.geodesy.UnsupportedEsriObjectError` | A CRS bound to a transformation, of which PROJ's `WKT1_ESRI` would state the base CRS alone; an engineering CRS, a conversion; a chain or a method `WKT1_ESRI` cannot state; a CRS resolved from no code, or an operation that is not the one registered under its code | Bad request |
| {class}`~geodetic_engine.geodesy.EsriDataUnavailableError` | A `_PE` version asked of a database built without Esri's data, such as PROJ's own | Server error |

All three are {class}`~geodetic_engine.geodesy.EsriDefinitionError`. A CRS
PROJ cannot write as `WKT1_ESRI`, such as a geocentric one, raises
{class}`~geodetic_engine.geodesy.UnsupportedCRSError`.

```{code-cell} python
from geodetic_engine.geodesy import EsriDefinitionError

for export in (
    lambda: CoordinateReferenceSystem.from_osdu_id(
        "reference-data--CoordinateReferenceSystem:BoundProjected:EPSG::23031_EPSG::1612"
    ).to_wkt("WKT1_ESRI"),
    lambda: Operation.from_user_input("EPSG:16031").to_wkt("WKT1_ESRI_PE"),
    lambda: Operation.from_user_input("EPSG:8517").to_wkt("WKT1_ESRI"),
):
    try:
        export()
    except EsriDefinitionError as error:
        print(f"{type(error).__name__}: {error}")
```

A bound CRS has no ESRI WKT of its own: export the CRS and the transformation
each, or the `persistableReference`, which states the pair; see
{ref}`bound-persistable-reference`.

(esri-differs)=
## When Esri's definition is not EPSG's

The `_PE` text is what ArcGIS applies for the code, which is not always what
EPSG defines and PROJ applies. Esri's definitions of some transformations
state other parameters, or another method; some state another ellipsoid for
the same datum name. An export of Esri's text gives Esri's definition, because
that is what was asked for. Compare it with PROJ's where it matters:

```{code-cell} python
from geodetic_engine.persistablereference import operation_from_geogtran

for code in ("EPSG:1612", "EPSG:1640"):
    found = Operation.from_user_input(code)
    esri = operation_from_geogtran(found.to_wkt("WKT1_ESRI_PE"))
    print(code, found.operation.name, "| Esri's reads back the same:",
          esri == found.operation)
```

## In generated persistable references

{func}`~geodetic_engine.persistablereference.to_persistable_reference` writes
a transformation, each step of a concatenated one, and the transformation of
a bound CRS in Esri's words when the database records Esri's `GEOGTRAN` for it
and that reads back as the same transformation: Esri's text and name, with
`AUTHORITY` added, as the OSDU catalogue publishes them. Of the catalogue's 350
transformation strings, 325 are then written byte for byte; the rest differ
where the catalogue keeps an older Esri spelling or Esri's definition is not
EPSG's, and those are assembled from PROJ's definition as before. A CRS is
still written from PROJ's definition.

## Building it into proj.db

The database the wheel ships records Esri's data, and so does `build/proj.db`
in the devcontainer, built by `scripts/install-osdu-projdb.sh`. Another build
records it when given a release, or a directory of releases of which the one
matching the database is taken:

```bash
# The official catalogue, with the committed Esri release.
geodetic-osdudb build --official

# Any catalogue, with a release given.
geodetic-osdudb build CRS_CT.json --esri catalogs/esri

# Add the release the pinned PROJ was built from to catalogs/esri/, for review.
geodetic-osdudb download-esri
```

A build records each entry Esri lists under its current code against the
proj.db object of that code: EPSG's where Esri's `authority` is EPSG, ESRI's
otherwise, of the kind the list is of. An entry Esri superseded by another code
is recorded for its old code too, where proj.db still has it. Entries naming
nothing of their kind in proj.db, most of Esri's vertical transformations
among them, are left out and listed in the build report. The table, and what a
build records, are described in {ref}`osdu-esri-definitions`.

A release Esri publishes for another ArcGIS Pro version than the database's
is refused. When PROJ is upgraded to a release built from a newer Esri
release, add that release with `geodetic-osdudb download-esri`; the test
suite fails until it is committed.
