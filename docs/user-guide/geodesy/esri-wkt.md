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
transformations. PROJ writes a CRS in this dialect from its own definition,
mapping the names to Esri's as best it can, and writes no transformation in it
at all. For the ESRI WKT ArcGIS itself states for a code, this package uses
Esri's own data.

## Where it comes from

Esri documents every CRS and transformation its Projection Engine defines in
[Esri/projection-engine-db-doc](https://github.com/Esri/projection-engine-db-doc),
one tagged release per ArcGIS Pro release, licensed under the
[Apache License 2.0](https://github.com/Esri/projection-engine-db-doc/blob/master/license.txt),
© Esri. Each `json/pe_list_<type>.json` lists Esri's code (`wkid`), the code it
lists the definition under now (`latestWkid`), its name and its ESRI WKT 1. All
ESRI WKT this page describes is Esri's, as Esri publishes it; this package
only stores it against the object of the same code and gives it back.

The release used is not the newest Esri publishes but the one PROJ took its
ESRI objects from: the `ESRI.VERSION` PROJ's `data/sql/esri.sql` states, which
proj.db records in its metadata. A code then names the object PROJ imported
for it. The release is committed, byte for byte, in `catalogs/esri/<release>/`
beside a `source.json` recording the tag, the commit, the ArcGIS Pro and EPSG
versions, and the SHA-256 of every file, and ships in the wheel with Esri's
licence:

```{code-cell} python
import pyproj

from geodetic_engine.geodesy import esri_definition

print("PROJ", pyproj.proj_version_str, "took its ESRI objects from",
      pyproj.database.get_database_metadata("ESRI.VERSION"))
found = esri_definition("EPSG:23031")
print("release", found.release, "from", found.source)
```

Esri's EPSG entries come from the EPSG version that ArcGIS release was built
on, older than proj.db's, so Esri's definition of a code is not always EPSG's;
see {ref}`esri-differs`.

## Looking a definition up

{func}`~geodetic_engine.geodesy.esri_definition` takes `"AUTH:CODE"`, an OSDU
record id, a {class}`~geodetic_engine.geodesy.CoordinateReferenceSystem` or
pyproj CRS, or a {class}`~geodetic_engine.geodesy.ResolvedOperation` or
pyproj `CoordinateOperation`, and gives an
{class}`~geodetic_engine.geodesy.EsriDefinition`:

```{code-cell} python
from geodetic_engine.geodesy import resolve_operation

crs = esri_definition("EPSG:23031")
print(crs.name, "|", crs.esri_type, "|", crs.to_wkt()[:60], "...")

# A transformation, by OSDU record id or resolved first; entity= keeps a code
# naming a CRS and a transformation apart.
shift = esri_definition("reference-data--CoordinateTransformation:EPSG::1612")
print(shift.name, "|", shift.authority_code)
print(esri_definition(resolve_operation("EPSG:1612"), entity="operation").name)
```

{meth}`~geodetic_engine.geodesy.EsriDefinition.to_wkt` gives Esri's text
verbatim. `authority=True` ends it with the object's `AUTHORITY`, as the OSDU
catalogue writes it in a `persistableReference`; `pretty=True` lays it out for
reading:

```{code-cell} python
print("...", shift.to_wkt(authority=True)[-46:])
print(shift.to_wkt(pretty=True))
```

### Esri's WKT 2

Esri also states each definition as WKT 2, which the database keeps beside the
ESRI WKT 1. {meth}`~geodetic_engine.geodesy.EsriDefinition.to_wkt2` gives it
verbatim, with the object's `ID`:

```{code-cell} python
print(crs.to_wkt2(pretty=True))
```

It is Esri's dialect of WKT 2: methods and parameters keep Esri's names and
units, `METHOD["Transverse_Mercator"]` and `X_Axis_Rotation` in arc-seconds,
where WKT 2 uses EPSG's. PROJ reads a geographic CRS stated so as the
registered one, but a projected CRS or a transformation with a method it does
not know, so it is for software that reads Esri's WKT 2. For WKT 2 any reader
applies, export PROJ's definition with `to_wkt()`; see {doc}`crs`.

```{code-cell} python
from pyproj import CRS

read = CRS.from_wkt(crs.to_wkt2())
print("PROJ reads the method as", repr(read.coordinate_operation.method_name),
      "| the registered one is", repr(CRS.from_epsg(23031).coordinate_operation.method_name))
```

A database built before WKT 2 was recorded gives the ESRI WKT 1 as before, and
`to_wkt2()` raises {class}`~geodetic_engine.geodesy.NoEsriDefinitionError`
until it is built again.

A code Esri has moved to another, as it moved `ESRI:102100` to `EPSG:3857`, is
answered with the definition Esri lists under both, and says where it went:

```{code-cell} python
moved = esri_definition("ESRI:102100")
print(moved.superseded, moved.deprecated, "->", moved.latest_authority_code)
```

## What it does not answer

Esri's data defines geographic, geocentric, projected, vertical and compound
CRSs and transformations. Anything else is refused, with an error a service
can map to a status of its own:

| Error | Raised for | A service answers |
|---|---|---|
| {class}`~geodetic_engine.geodesy.NoEsriDefinitionError` | An identifier naming nothing, or a CRS or transformation Esri's release does not list: OSDU's own objects, and objects PROJ has from elsewhere | Not found |
| {class}`~geodetic_engine.geodesy.UnsupportedEsriObjectError` | A CRS bound to a transformation, an engineering CRS, a conversion, a datum; an object of the other kind than `entity`; a definition stated outright that is not the registered object | Bad request |
| {class}`~geodetic_engine.geodesy.EsriDataUnavailableError` | A database built without Esri's data, such as PROJ's own | Server error |

All three are {class}`~geodetic_engine.geodesy.EsriDefinitionError`.

```{code-cell} python
from geodetic_engine.geodesy import EsriDefinitionError

for value in (
    "EPSG:99999",
    "EPSG:16031",
    "reference-data--CoordinateReferenceSystem:BoundProjected:EPSG::23031_EPSG::1612",
):
    try:
        esri_definition(value)
    except EsriDefinitionError as error:
        print(f"{type(error).__name__}: {error}")
```

A bound CRS has no ESRI WKT 1 of its own: ask for the CRS and the
transformation each, or for the `persistableReference`, which states the pair;
see {ref}`bound-persistable-reference`.

(esri-differs)=
## When Esri's definition is not EPSG's

The WKT is what ArcGIS applies for the code, which is not always what EPSG
defines and PROJ applies. Esri's definitions of some transformations state
other parameters, or another method; some of its CRSs use another ellipsoid
for the same datum name. An export by code gives Esri's definition, because
that is what was asked for. Compare it with PROJ's where it matters:

```{code-cell} python
from pyproj.crs import CoordinateOperation

from geodetic_engine.persistablereference import operation_from_geogtran

for code in ("1612", "1640"):
    registered = CoordinateOperation.from_authority("EPSG", code)
    esri = operation_from_geogtran(esri_definition(f"EPSG:{code}").to_wkt())
    print(f"EPSG:{code}", registered.name, "| Esri's reads back the same:",
          esri == registered)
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
