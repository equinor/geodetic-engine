---
file_format: mystnb
kernelspec:
  name: python3
  display_name: Python 3
---

# Conversions and transformations

```{code-cell} python
:tags: [remove-cell]

%xmode Minimal
```

Every example on this page runs during the documentation build, with PROJ
{{ proj_version }} and the `proj-data` grids installed in the devcontainer
image.

- A **conversion** stays on one datum, such as a map projection. There is one
  answer, so no operation needs naming.
- A **transformation** changes datum. Several are usually published, so you
  must say which one ({doc}`/getting-started/concepts`).

## Conversions

### Map projection

WGS 84 geographic (lon, lat in degrees) to WGS 84 / UTM zone 32N (E, N in
metres). Same datum, so no operation is named. The result records the
conversion PROJ chose, `EPSG:16032` UTM zone 32N:

```{code-cell} python
from geodetic_engine.geodesy import transform

result = transform("EPSG:4326", "EPSG:32632", (10.7522, 59.9139))
print(result.coordinates)
print(result.operation.authority_code, result.operation.name, "/", result.operation.route)
```

### Inverse projection, and projection to projection

A projected CRS can be the source, and two projections on the same datum
convert directly, through the geographic CRS they share:

```{code-cell} python
# ETRS89 / UTM 32N -> ETRS89 geographic (lon, lat)
print(transform("EPSG:25832", "EPSG:4258", (597979.90, 6643118.99)).coordinates)

# ETRS89 / UTM 32N -> ETRS89 / UTM 33N: same datum, different zone
print(transform("EPSG:25832", "EPSG:25833", (597979.90, 6643118.99)).coordinates)
```

### Geographic to geocentric

A 3D geographic CRS (lon, lat, ellipsoidal height) to Earth-centred X, Y, Z in
metres, on the same datum:

```{code-cell} python
transform("EPSG:4979", "EPSG:4978", (10.7522, 59.9139, 100.0)).coordinates
```

### Unit change

`EPSG:2278` is NAD83 / Texas South Central in US survey feet. `EPSG:32139` is
the same projection in metres. Only the units differ:

```{code-cell} python
feet = transform("EPSG:32139", "EPSG:2278", (900000.0, 4200000.0))
print(feet.coordinates, feet.target_units)
```

## Transformations

### Named operation

ED50 to WGS 84 in Norwegian waters north of 62°N, using `EPSG:1612`, a
seven-parameter Helmert with a stated accuracy of 1 m. Input and output are
(lon, lat, h), in degrees and metres:

```{code-cell} python
result = transform("EPSG:4230", "EPSG:4326", (2.5, 63.5, 100.0), operation="EPSG:1612")
print(result.coordinates)
print(result.operation.name, "|", result.operation.method_name, "|", result.operation.accuracy, "m")
```

An operation can be named as `"EPSG:1612"`, `1612`, an OGC URN, or an
{class}`~geodetic_engine.geodesy.OperationCandidate` returned by
{func}`~geodetic_engine.geodesy.available_operations`
({doc}`choosing-operations`).

### A datum change and a projection in one call

Named operations are wrapped in whatever conversions the two CRSs need. Here
ED50 geographic goes to WGS 84 / UTM zone 32N. The result reports the datum
shift, not the projection, because the shift is what you asked for and what
determines the accuracy:

```{code-cell} python
result = transform("EPSG:4230", "EPSG:32632", (11.12789451, 63.58496782), operation="EPSG:1612")
print(result.coordinates)
print(result.operation.authority_code, result.operation.route)
print(result.operation.steps)
```

### Concatenated operations, and naming each step

`EPSG:8047` (ED50 to WGS 84 (15)) is published as two steps: `EPSG:1147` (ED50
to ED87) then `EPSG:1146` (ED87 to WGS 84). Naming the concatenated code, or
naming both steps, gives the same result:

```{code-cell} python
point = (4.12789451, 63.58496782, 100.0)

by_code = transform("EPSG:4230", "EPSG:4326", point, operation="EPSG:8047")
by_steps = transform("EPSG:4230", "EPSG:4326", point, operation=["EPSG:1147", "EPSG:1146"])

print(by_code.coordinates)
print(by_steps.coordinates)
print(by_code.operation.authority_code, "vs", by_steps.operation.steps)
```

The steps are a **set**, not a sequence. Each is checked separately against
the pipeline PROJ built, so their order does not matter:

```{code-cell} python
reordered = transform("EPSG:4230", "EPSG:4326", point, operation=["EPSG:1146", "EPSG:1147"])
reordered.coordinates == by_steps.coordinates
```

### Grid-based horizontal transformation

NAD27 to NAD83 over the conterminous US, using `EPSG:1241` (NADCON). PROJ reads
the grid `us_noaa_conus.tif`. The result names every grid it read, and whether
each was installed:

```{code-cell} python
result = transform("EPSG:4267", "EPSG:4269", (-95.0, 30.0), operation="EPSG:1241")
print(result.coordinates)
for grid in result.grids:
    print(grid.name, "available" if grid.available else "MISSING", grid.full_name)
```

The newer NADCON5 transformation `EPSG:8555` reads a different grid, and
differs by a few centimetres:

```{code-cell} python
nadcon5 = transform("EPSG:4267", "EPSG:4269", (-95.0, 30.0), operation="EPSG:8555")
print(nadcon5.coordinates, [g.name for g in nadcon5.grids])
```

If a grid is not installed, the transformation is refused and the missing file
is named ({ref}`missing-grid-error`).

### Vertical: ellipsoidal height to a geoid height

WGS 84 3D (lon, lat, ellipsoidal height in metres) to EGM2008 height, using
`EPSG:3858` and the 2.5′ geoid grid. The target is a vertical CRS, so each
point has one output value, the height:

```{code-cell} python
result = transform("EPSG:4979", "EPSG:3855", (-144.0, 72.0, 548.4082), operation="EPSG:3858")
print(result.coordinates, result.target_axes, result.target_units)
print([g.name for g in result.grids])
```

### Compound target: position and height together

`EPSG:6172` is ETRS89 / UTM zone 32N + NN54 height. From ETRS89 3D
(`EPSG:4937`), only the vertical part needs a transformation, `EPSG:11559`,
which reads the Norwegian grid `no_kv_href2008a.tif`. Output is (E, N, H) in
metres:

```{code-cell} python
result = transform(
    "EPSG:4937", "EPSG:6172", (11.12789451, 63.58496782, 100.0), operation="EPSG:11559"
)
print(result.coordinates, result.target_axes)
```

From WGS 84 3D (`EPSG:4979`) there is also a horizontal datum change, so **both**
operations must be named. Each is applied to its own part of the CRSs,
`EPSG:11028` to the position and `EPSG:11559` to the height, and the result
describes each of them:

```{code-cell} python
result = transform(
    "EPSG:4979", "EPSG:6172", (11.12789451, 63.58496782, 100.0),
    operation=["EPSG:11028", "EPSG:11559"],
)
print(result.coordinates)
print(result.operation.name, "/", result.operation.route)
for part in result.operation.parts:
    print(part.authority_code, part.execution_direction.name, part.accuracy, "m")
```

Naming just the vertical one is refused, because the horizontal datum change
would be left for PROJ to choose:

```{code-cell} python
:tags: [raises-exception]

transform("EPSG:4979", "EPSG:6172", (11.12789451, 63.58496782, 100.0), operation="EPSG:11559")
```

(horizontal-and-vertical-operations)=

### A horizontal and a vertical operation together

Any two CRSs that each have a horizontal part and a height are transformed
this way: two compound CRSs, or a compound CRS and a geographic 3D one. The
position and the height can each change datum, by an operation published
between CRSs of its own, and the operations are named together in one list.
The list is a set. Where each operation applies follows from the CRSs it runs
between, each runs forwards or in reverse as the transformation requires, and
the order they are given in does not matter. An operation named twice is
named once, and reported as named once, also where it is named by its code
and by the name it is registered under, or stated as the registry defines it
beside either.

For most such requests this package, and not PROJ, puts the pipeline
together, from operations PROJ builds one by one.
{ref}`who-built-the-pipeline` says exactly when, and which steps of the
pipeline are the package's.

British National Grid with ODN heights (`EPSG:7405`) to ETRS89 3D takes OSTN15
for the position and OSGM15, in reverse, for the height:

```{code-cell} python
result = transform(
    "EPSG:7405", "EPSG:4937", (530000.0, 180000.0, 20.0),
    operation=["EPSG:11509", "EPSG:11879"],
)
print(result.coordinates)
for part in result.operation.parts:
    print(part.authority_code, "|", part.name, "|", part.execution_direction.name)
```

Either operation, or both, can be stated in full instead of named
({ref}`persistable-reference-stated-operation`). An operation is applied as
named, also one that is deprecated or that PROJ would not have chosen for the
pair, as long as it connects the datums of its own part. More than two can be
named: a height that goes from one vertical datum to another through the
ellipsoid takes two geoid models.

**Where a vertical operation is applied.** A geoid model reads a position, on
the datum of its geographic CRS. So does a vertical offset that has a slope
or a grid, on the datum of its interpolation CRS. The operation is applied
where the position is on that datum: before the horizontal operation when
that is the source's datum, after it when it is the target's. Above, OSGM15
is a model of ETRS89, so it follows OSTN15. EGM2008 is a model of WGS 84, so
from WGS 84 it runs first. Two codes joined by `+` name the compound CRS of a
horizontal and a vertical CRS:

```{code-cell} python
result = transform(
    "EPSG:4979", "EPSG:23031+3855", (2.0, 59.5, 70.0),
    operation=["EPSG:1133", "EPSG:3858"],
)
print(result.coordinates)
print([part.name for part in result.operation.parts])
```

**The height a horizontal operation is given.** A horizontal operation changes
the position only, and the height comes out of it exactly as it went in. A
Helmert transformation between two-dimensional CRSs still works in three
dimensions, and needs a height to do so. It is given the height the
transformation holds at that point, in metres and counted upwards, whatever
the unit and direction of the vertical CRS. In the example above that is the
EGM2008 height of 24 m, the geoid model having run. Given the ellipsoidal
height of 70 m instead, the position would be under a millimetre away. A
point 3 km below sea level lands in the same place whether its vertical CRS
states a height, a depth or a depth in feet:

```{code-cell} python
for vertical, z in (("5714", -3000.0), ("5715", 3000.0), ("8051", 3000.0 / 0.3048)):
    result = transform(
        f"EPSG:23031+{vertical}", f"EPSG:4326+{vertical}", (500000.0, 6600000.0, z),
        operation="EPSG:1133",
    )
    print(result.target_crs.name, result.coordinates)
```

The pipeline PROJ builds for such a pair gives the Helmert transformation the
depth as a height, which puts this point 10 cm away; see {doc}`/workarounds`.

**A height above the ellipsoid.** A height above the source's ellipsoid that a
geoid model on the target's datum is to read changes datum with the position,
in three dimensions. GDA94 3D to GDA2020 with AHD heights, by `EPSG:8048` and
the AUSGeoid2020 model `EPSG:8451`, is transformed so. `EPSG:8048` is
published between geographic 2D CRSs, and is applied between their 3D forms
here whether it is named or stated, which moves the height by 9 cm.

**Reversing.** Swapping the source and the target, with the same operations,
runs the same chain backwards: each operation the other way, in the opposite
order. An operation that states no datum for its position, such as a plain
vertical offset, runs before the horizontal operation as published and after
it in reverse, which keeps this true.

**Datum ensembles.** A CRS on a {term}`datum ensemble`, such as ETRS89, says
that its coordinates are on one of the ensemble's realisations, and not which.
An operation published on a realisation therefore applies to a CRS on the
ensemble, with no operation between the two. OSTN15 above runs to ETRS89-GBR
[OSNet v2009], and the target is on ETRS89. A vertical datum can be an
ensemble as well: DVR90 height is on one, and a geoid model published to
DVR90(2023) height applies to it.

The reverse is not assumed. Two realisations of one ensemble are different
datums, and an operation published on the ensemble is applied to a CRS on a
realisation only where PROJ offers a candidate that does so. Going from a CRS
on the ensemble to one on a realisation is otherwise a transformation the
database registers, which changes no coordinate and has the accuracy of the
ensemble. It is named with the other operations, and a height above the
ellipsoid goes through it with the position. Here the source is ETRS89 /
UTM zone 32N with NN54 heights, the target `EPSG:5972` is on the Norwegian
realisation with NN2000 heights, and two geoid models take the height from
one to the other through the ellipsoid:

```{code-cell} python
result = transform(
    "EPSG:25832+5776", "EPSG:5972", (605606.253, 7052523.904, 61.742),
    operation=["EPSG:11559", "EPSG:11556", "PROJ:ETRS89_TO_ETRS89-NOR[EUREF89]"],
)
print(result.coordinates)
for part in result.operation.parts:
    print(part.authority_code, "|", part.execution_direction.name, "|", part.accuracy, "m")
```

**What is refused.** Operations that leave a datum change of the position or
of the height unnamed, and an operation that connects neither part:

```{code-cell} python
:tags: [raises-exception]

transform("EPSG:4979", "EPSG:23031+3855", (2.0, 59.5, 70.0), operation="EPSG:1133")
```

A vertical operation is applied at a position in the source CRS or in the
target CRS. A geoid model on a third datum, which one horizontal operation
leads to and another leads on from, is refused together with them, and the
message says so. Such a request is divided at a CRS on the model's datum.
WGS 84 to KKJ with N60 heights, by the geoid model of ETRS89-FIN [EUREF-FIN],
is transformed to `EPSG:10690+5717` first and on from there, which gives what
the three operations give in one pipeline of PROJ.

Operations that can be applied in more than one way, to different results,
are refused as well, since nothing says which was meant:

- Two operations between the same two heights, such as two offsets from one
  vertical datum to another. Each way uses both, there by one and back by the
  other.
- Two operations that state no datum for their positions and are both
  published from a height that neither CRS states, beside a change of
  horizontal datum. Running them before the horizontal operation is as good
  as after it, and gives it another height. They are applied in a
  transformation of their own, between CRSs on one horizontal datum.

A datum is the one an operation is published on by its name, its ellipsoid
and its prime meridian together. A CRS that states the name of a registered
datum on another ellipsoid, or with another prime meridian, is on another
datum, and a geoid model of the registered one is not applied at its
positions. Going from one of the two to the other is a change of datum, and
takes an operation named for it. That holds to a vertical CRS alone as well,
where PROJ offers the model from a geographic CRS on any datum: the request
is refused, and the position is transformed to a CRS on the model's datum
first.

A geoid model can be a transformation of all three values, as
`EPSG:10675`, BES2020 Saba to Saba height (1), is a Helmert transformation
to the island's own ellipsoid. The height it gives is taken, and the
position is left as it was, since a vertical CRS has none. In reverse the
height is the one that the model, run forwards from that position, takes to
the height given, so that a height comes back as it went in.

(time-dependent-transformations)=

### Time-dependent: a coordinate epoch

`EPSG:6277` (ITRF2005 to GDA94) is a 14-parameter Helmert with rates of
change, so its result depends on when the coordinates were observed. Pass the
coordinate epoch as a decimal year. Input and output are geocentric X, Y, Z in
metres:

```{code-cell} python
from geodetic_engine.geodesy import Transformation

tfm = Transformation("EPSG:4896", "EPSG:4938", operation="EPSG:6277")
print("requires epoch:", tfm.requires_epoch)

point = [(-2593197.524, 5656917.6189, -1394397.8828)]
for epoch in (1994.0, 2024.0):
    print(epoch, tfm.transform(point, coordinate_epoch=epoch).coordinates)
```

Over 30 years the result moves by about 2 m, which is the Australian plate's
motion relative to ITRF. Leaving the epoch out is refused
({ref}`missing-epoch-error`).

A dynamic CRS alone does not require an epoch. WGS 72 to WGS 84 (`EPSG:1238`)
is a static Helmert and gives the same answer at every epoch:

```{code-cell} python
Transformation("EPSG:4322", "EPSG:4326", operation="EPSG:1238").requires_epoch
```

### Engineering CRS

Engineering CRSs are local plant or site grids. `EPSG:5817` is the Tombak LNG
plant grid, with axes x and y in metres. `EPSG:15747` is a similarity
transformation to Nakhl-e Ghanem / UTM zone 39N:

```{code-cell} python
result = transform("EPSG:5817", "EPSG:3307", (20000.0, 10000.0), operation="EPSG:15747")
print(result.coordinates, result.source_axes, "->", result.target_axes)
print(result.operation.method_name)

back = transform("EPSG:3307", "EPSG:5817", result.coordinates[0], operation="EPSG:15747")
print(back.coordinates)
```

A plant grid's axes need not be east and north. `EPSG:5800`, the Astra Minas
grid, declares X north and Y west, so its values are given in that declared
order -- there is no easting to put first -- while the projected result is
`xy` as always. PROJ on its own gets this pair wrong (see {doc}`/workarounds`);
the point below lands where it should, at Comodoro Rivadavia:

```{code-cell} python
result = transform("EPSG:5800", "EPSG:22192", (10000.0, 20000.0), operation="EPSG:1035")
print(result.coordinates, result.source_axes, "->", result.target_crs.value_axis_abbreviations)
print(transform("EPSG:5800", "EPSG:4221", (10000.0, 20000.0), operation="EPSG:1035").coordinates)
```

### Bound CRS: the CRS names its own transformation

A {term}`bound CRS` carries its transformation to a hub, so no operation needs
naming. It can be built with pyproj, parsed from an OSDU payload
({doc}`/persistable-reference/usage`), or looked up by code or by
{term}`OSDU record id` in a {doc}`custom database </user-guide/projdb>`:

```{code-cell} python
from pyproj import CRS
from pyproj.crs import CoordinateOperation
from pyproj.crs.crs import BoundCRS

ed50_utm31_via_1612 = BoundCRS(
    source_crs=CRS.from_epsg(23031),               # ED50 / UTM zone 31N
    target_crs=CRS.from_epsg(4326),                # hub: WGS 84
    transformation=CoordinateOperation.from_epsg(1612),
)
result = transform(ed50_utm31_via_1612, "EPSG:4326", (500000.0, 7000000.0))
print(result.coordinates)
print(result.operation.authority_code, result.operation.route)
```

The route is `bound`: the operation came from the CRS definition, not from a
search. {doc}`/background/bound-crs` covers bound CRSs over concatenated
operations and why looking them up by code needs a workaround.

### A stated operation: OSDU payloads and ESRI GEOGTRAN

Instead of a code, the operation can be given in full as an OSDU
`persistableReference` payload, an ESRI `GEOGTRAN` WKT string, or a parsed
{class}`~geodetic_engine.persistablereference.OperationReference`. It is then
applied exactly as written, parameters and all, not looked up in PROJ's
database. See {ref}`persistable-reference-stated-operation`.

### An operation by OSDU record id

`operation=` also takes the id of an OSDU `CoordinateTransformation` record,
with or without its data partition, wherever it takes a code. A CRS can be
named by its record's id too, so a transformation can be stated entirely in
OSDU ids:

```python
utm31 = "opendes:reference-data--CoordinateReferenceSystem:Projected:EPSG::23031"
wgs84 = "opendes:reference-data--CoordinateReferenceSystem:Geographic2D:EPSG::4326"

result = transform(
    utm31,
    wgs84,
    [(500000.0, 6600000.0)],
    operation="opendes:reference-data--CoordinateTransformation:EPSG::1612",
)
result.operation.authority_code  # 'EPSG:1612'

# A bound CRS's id needs no operation: the CRS carries its own.
bound = (
    "opendes:reference-data--CoordinateReferenceSystem:"
    "BoundProjected:EPSG::23031_EPSG::1133"
)
transform(bound, wgs84, [(500000.0, 6600000.0)]).operation.authority_code
# 'EPSG:1133'
```

The operation an id names is then applied and checked like one named by its
code. An id that names a CRS rather than a transformation is refused with a
`ValueError`; one the database does not record raises
{class}`~geodetic_engine.geodesy.OperationNotAvailableError`.

```{important}
OSDU ids resolve only against a `proj.db` built by `geodetic-osdudb` from a
catalogue that publishes the records, put first on PROJ's data path. Against
the standard PROJ database every one is refused, which is why the example
above is not run on this page. See {ref}`osdu-record-ids`, and section 8 of the
{doc}`worked examples notebook </examples/notebooks/geodetic-engine-examples>`,
which runs it against a small database built on the spot.
```

## Choosing between `transform` and `Transformation`

{func}`~geodetic_engine.geodesy.transform` caches its resolved transformations,
so repeating a call with the same CRSs and operation does not resolve again.
{class}`~geodetic_engine.geodesy.Transformation` makes this explicit. It
resolves when constructed, so a bad operation, missing grid or ambiguous datum
change is raised before any coordinates are passed. The object can then be
reused:

```{code-cell} python
tfm = Transformation("EPSG:4230", "EPSG:4326", operation="EPSG:1612")
print(tfm)
print(tfm.source_crs, "->", tfm.target_crs, "| grids:", tfm.grids, "| epoch:", tfm.requires_epoch)

for batch in ([(2.5, 63.5)], [(3.0, 64.0), (4.0, 65.0)]):
    print(tfm.transform(batch).coordinates)
```

Inverting a transformation means swapping source and target and naming the
same operation. PROJ applies it in reverse.
