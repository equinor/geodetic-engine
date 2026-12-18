---
file_format: mystnb
kernelspec:
  name: python3
  display_name: Python 3
---

# Geometries

```{code-cell} python
:tags: [remove-cell]

%xmode Minimal
```

{meth}`Transformation.transform_geometry <geodetic_engine.geodesy.Transformation.transform_geometry>`
and {meth}`~geodetic_engine.geodesy.Transformation.transform_geometries`
transform vector geometries, and
{mod}`geodetic_engine.geodesy.geometry` reads, writes and rounds them. They
read and write the encodings databases, GDAL and web services exchange:

| Encoding | Read | Written by | CRS stated |
|---|---|---|---|
| WKT | text | `wkt()` | none |
| WKB, hex WKB | bytes, hex in either case | `wkb()`, `wkb_hex()` (ISO) | none |
| PostGIS EWKT | `SRID=<n>;...` | `ewkt()` | SRID |
| PostGIS EWKB, hex EWKB | bytes, hex | `ewkb()`, `ewkb_hex()` (extended) | SRID |
| GeoJSON geometry object | mapping or JSON text | `geojson()` | none |
| Esri JSON geometry | mapping or JSON text | `esrijson()` | `spatialReference` |
| Shapely geometry, `__geo_interface__` | object | `geometry` | SRID, if set |

Every coordinate goes through
{meth}`~geodetic_engine.geodesy.Transformation.transform_arrays`, in one call
per number of values per position, so geometries have the guarantees points
have: a named operation for a datum change, no ballpark results, required
grids and a coordinate epoch where the operation reads one. The coordinates
are bit for bit those `transform_arrays` gives for the same points.

**Use it when** geometries come from or go to a database, a file or a web
service in one of these encodings. **Use
{func}`~geodetic_engine.geojson.convert_geojson` instead** for whole GeoJSON
documents, with features and properties; see {doc}`/user-guide/geojson`.

## Transform a geometry

```{code-cell} python
from geodetic_engine.geodesy import Transformation

tfm = Transformation("EPSG:4230", "EPSG:32631", operation="EPSG:1612")
result = tfm.transform_geometry(
    "SRID=4230;POLYGON ((2.5 63.5, 3 63.5, 3 64, 2.5 63.5))"
)
result.wkt(decimals=2)
```

The result holds the geometry in the target CRS at full precision, and
writes it in any encoding:

```{code-cell} python
print(result.ewkt(decimals=2))
print(result.ewkb_hex(decimals=2))
print(result.geojson(decimals=2))
print(result.esrijson(decimals=2))
```

and its provenance, directly on the result (`operation`, `grids`,
`coordinate_epoch`, `pipeline`) or serialised as a dict via `transformation`:

```{code-cell} python
print(result.operation.name, result.operation.authority_code)
print(result.pipeline)
```

An SRID or Esri `spatialReference` must name the transformation's source CRS;
a geometry stating another is refused with
{class}`~geodetic_engine.geodesy.GeometryError`. When the source CRS is an
early-bound CRS (such as an OSDU bound CRS), an unbound geometry SRID or Esri
WKID naming its underlying base CRS is also accepted, since those encodings
cannot carry a binding; a differently bound CRS is still refused. SRID 0 means
unknown. An SRID is a bare integer, so `srid_authority` says which authority it
is a code of: `"EPSG"` by default, or any other in the active `proj.db`, such as
`"ESRI"` or one a custom database adds. EWKT and EWKB are written with the
target CRS's integer code in its own authority; a CRS without one, such as an
early-bound CRS, cannot be written as EWKT or EWKB.

## Many geometries

```{code-cell} python
import pandas as pd

shapes = pd.Series(
    ["POINT (2.5 63.5)", None, "LINESTRING (2.5 63.5, 3 64)"],
    index=["well", "none", "pipeline"],
)
tfm.transform_geometries(shapes).wkt(decimals=1)
```

A sequence, a numpy array, a pandas Series or a GeoPandas GeoSeries goes in,
and the encodings come back in the same container, with the same index. A
GeoSeries comes back as one, with the target CRS set, and its own CRS must be
the source CRS. GeoPandas is not a dependency.

One position that cannot be transformed fails the whole batch, naming the
geometry, part, ring and vertex:

```{code-cell} python
:tags: [raises-exception]

tfm.transform_geometries(["POINT (2.5 63.5)", "LINESTRING (2.5 63.5, 3 95)"])
```

## Heights and measures

A Z value is transformed where the CRSs have a height, as in a compound CRS
with a vertical transformation, and carried through unchanged otherwise. M
values are carried through unchanged and written to every encoding but
GeoJSON, which has no place for them. None and empty geometries come back as
they are. Curved geometries (`CIRCULARSTRING` and the like) are refused.
Esri JSON requires finite ordinates and uniform Z/M dimensions. Write
mixed-dimensional parts separately rather than padding them with `NaN`.

## Rounding

`decimals` rounds each coordinate **half up**, by the decimal a reader sees:
with 2 decimals, `2.675` is `2.68` and `-0.125` is `-0.13`. Python's `round()`
and numpy's `round` give `2.67` and `-0.12`. Rounding is applied to the values
before they are written, so WKT, WKB, hex and GeoJSON hold the same numbers,
`-0.0` becomes `0.0`, and rounding twice gives the same as rounding once. One
number applies to every axis, or give one per axis, in the order x, y, z, m:

```{code-cell} python
from geodetic_engine.geodesy.geometry import round_geometry, write_geometry
import shapely

point = shapely.Point(10.123456789, 60.987654321, 2.345)
write_geometry(point, "wkt", decimals=(8, 8, 2))
```

Rounding keeps every vertex, which can make a polygon self-intersect or a ring
collapse. That is reported with a
{class}`~geodetic_engine.geodesy.GeometryValidityWarning`, or raised with
`validate="raise"`. `grid_size` snaps to a grid instead, which keeps polygons
valid but may remove vertices:

```{code-cell} python
notch = shapely.from_wkt("POLYGON ((0 0, 10 0, 10 1, 5 0.004, 0 1, 0 0))")
print(round_geometry(notch, 2, validate="off"))  # touches itself at (5 0)
round_geometry(notch, grid_size=0.01)
```

WKT is written at full precision with the shortest form of each number that
reads back as the same value, so nothing is cut that was not asked to be.

## Axis order, densifying and orientation

Coordinates are `xy`: longitude or easting first, as WKT, WKB and Esri JSON
are in practice. For data written in a CRS's declared order, such as latitude
first for EPSG:4326 from some WFS 2.0 or Oracle sources, give
`axis_order="crs"`: geometries are read in the source CRS's declared order and
written in the target's.

A straight edge in one CRS is not straight in another. `densify` inserts
vertices first, so that no segment is longer than the given length in source
CRS units. That keeps an edge straight in the source CRS, as WKT, WKB, GeoJSON
and Esri JSON draw it: along a parallel, say, for a licence block in ED50.

Boundaries are as often defined by geodesics, the shortest lines on the
ellipsoid, as boundaries at sea commonly are. `segments="geodesic"` inserts the
vertices along the geodesic on the source CRS's ellipsoid, through its
geographic CRS for a projected one, and `densify` is then in metres along it.
Over 500 km at 65°N, the two differ by 9 km:

```{code-cell} python
ed50_utm = Transformation("EPSG:4230", "EPSG:23032")
edge = "LINESTRING (5 62, 10 66)"
geodesic = ed50_utm.transform_geometry(edge, densify=1000, segments="geodesic")
straight = ed50_utm.transform_geometry(edge, densify=0.01)
round(geodesic.geometry.hausdorff_distance(straight.geometry))
```

The vertices given are kept as they are, bit for bit, and only those inserted
are computed, the same as for a {doc}`GeoJSON document </user-guide/geojson>`.
Nothing else changes: an invalid polygon is densified as it is, not repaired,
and a multipart geometry keeps an empty part.

For straight source edges, `max_error` instead measures curvature in **target
CRS units**. For example, `Transformation(3413, 4326).transform_geometry(
edge, max_error=0.01)` bisects edges until the transformed source midpoint
is within 0.01 degrees of the target chord midpoint. The distance is Euclidean
in the two horizontal coordinates. A longitude jump uses the short difference
only if the transformed midpoint confirms a crossing. A straight segment from
170° to −170° through Greenwich therefore stays straight. It is a midpoint
test, not a bound on the entire curve. With `antimeridian=None`, the test
uses the returned, uncut chord. A jump at the seam may then prevent the
requested tolerance from being met.
Combine it with `densify` to sample long edges before testing their midpoints.

`transform_geometry`, `transform_geometries` and `EsriBatch.transform` share
these independent limits for straight edges:

| Option | What it limits |
|---|---|
| `max_source_step` | Horizontal length in source CRS units, before projection. Each edge is divided into equal intervals; 200,000 means feet for a CRS in feet. On the geometry methods use this **instead of** `densify`. |
| `max_target_step` | Horizontal chord length in target CRS units, including Cartesian engineering grids. Unlike `max_error`, it does not require a geographic or projected target. |
| `max_longitude_step`, `max_latitude_step` | Each geographic target axis in its own angular units. |
| `max_error` | Midpoint error, Euclidean by default. With `error_metric="geographic"`, the larger of absolute latitude error and absolute longitude error times the cosine of the transformed midpoint latitude. |

Source subdivision happens first. `max_source_step` checks the resulting
coordinates after following a curved projection seam. It bisects intervals
that rounding or seam adjustment made too long, within `max_refinements`,
and keeps the new samples on the same side of the seam. It raises
`GeometryError` if no representable midpoint can meet the limit. The legacy
`densify` option does not perform this additional check.
With step limits alone, the engine skips
midpoint tests for acceptable chords when the source rules out a hidden
longitude turn. For geographic targets, nearby endpoints can be the ends of
a long path across the Pacific. If the projection or source span leaves
that ambiguous, a midpoint probe distinguishes the two arcs. For geographic
sources and projections with easting linear in longitude, the engine
compares signed longitude changes in matching units. This also applies
with `max_error` alone: a straight Web Mercator line can make two complete
turns while its endpoints and midpoint all map to the same longitude.
`max_error` always requests a midpoint test.

Segments failing a target limit are bisected in the **source** CRS.
Seam and pole edges created by cutting have
no source segment. They are subdivided in the target CRS to meet the step
limits, under the same vertex and refinement budgets. Parts are independent
and repeated positions are retained. The step limits and `max_error` default
to no refinement. When any is set, the default vertex limit is the input count plus one million
across all features. `densify` alone still has no default limit.
An explicit `max_vertices` caps the total, including points, ring closures
and vertices inserted at projection seams. For a target polar overlay the
engine counts the actual replacement rings, including any extra subdivision
of closure edges. It checks the total before expanding those edges and
rechecks the actual coordinates after rounding to `float64`. Repeated input
vertices removed by the overlay are not counted again. The input must also
fit the budget.
`max_refinements` allows 12 bisections per edge by default.
Exceeding either limit raises `GeometryError` rather than
returning a partial result. Adaptive refinement interpolates Z and preserves
measures on points and multipoints, including those in collections. Point
members are projected in blocks grouped by their Z and M dimensions. An
invalid height on an XYZ line is not treated as an absent Z dimension.
`EsriBatch` interpolates M as a weighted sum of the endpoint measures,
including at projection seams. The Shapely geometry methods reject densifying
measured lines and polygons. If a midpoint fails to transform, the
error identifies the starting vertex of its original source segment. The
final geometry reuses projected endpoints and accepted midpoints, including Z.

Ring orientation is kept as transformed by default, which follows the
standards: neither Simple Features nor RFC 7946 rejects either winding. A
left-handed target CRS or an axis swap reverses it. `orient="ccw"` winds
exterior rings counterclockwise (RFC 7946's right-hand rule) and `orient="cw"`
clockwise.

## The antimeridian and the poles

PROJ gives longitudes within half a turn of the prime meridian, so a geometry
crossing the antimeridian, transformed into a geographic CRS, has positions at
both ends of that range. Read as straight in longitude and latitude, as every
encoding here reads it, a segment across would go the long way round. In a
geographic target CRS, such a part is cut at the antimeridian into parts of a
multipart geometry, as RFC 7946 (3.1.9) and `ogr2ogr -wrapdateline` do, and
every encoding is written from the cut geometry: WKT, WKB, EWKB, GeoJSON and
Esri JSON alike. A ring round a pole, as a polar projection draws one, is
closed along the antimeridian through the pole enclosing the smaller spherical
cap (north for a tie). This uses the area swept by straight longitude/latitude
edges, so extra samples on an edge do not change the choice. Splitting follows the target
longitude axis even for latitude-first, west-positive coordinates. When
projecting from a geographic CRS, `antimeridian="split"` cuts unwrapped
lines and polygons at discontinuous projection seams, including those inside
nested geometry collections. It does not cut projected-to-projected inputs.
Scalar and batch transformations use the same path cutter, so a continuous
path from a geographic batch can be projected directly as a Shapely line.
The seam depends on the source prime meridian and the projection's central
meridian. A line or polygon that only touches the seam stays intact, with
its endpoints on the same side of the map as the rest of the part.
When a datum shift moves the seam, its source longitude is solved
at the vertices' latitudes and heights using the selected operation. Geodesic
lines and rings are sampled before clipping, so the cut follows the sampled arc rather
than the original chord. Source coordinates are range-checked before clipping.

```{code-cell} python
utm60 = Transformation("EPSG:32660", "EPSG:4326")
utm60.transform_geometry("LINESTRING (600000 7000000, 800000 7000000)").wkt(decimals=2)
```

`antimeridian="unwrap"` keeps the part whole instead, its longitudes carried
on past ±180°, and `antimeridian=None` keeps it as transformed. A segment that
does go the long way round, from a geographic source CRS, is kept: a segment is
cut only where the middle of its source segment lands past the antimeridian.
No position moves; a cut part gains a vertex on the antimeridian, where the
straight line between the positions either side crosses it, so densify first
to keep that vertex on the path. A cut polygon is a multipolygon, which a
database column typed for polygons refuses: write it unwrapped there. A
line or polygon with M values that needs cutting is refused, as cutting would
lose them. Other measured members of the same collection are preserved.

For geometries already in WGS 84 (for example built from `transform_arrays` or
produced directly on the sphere), {func}`~geodetic_engine.geodesy.cut_antimeridian`
runs the same splitting, polar closure and RFC 7946 ring orientation directly,
without constructing a no-op `Transformation`. When passing `crs`, use the
CRS's value order, including latitude first for a north/west axis pair.
A valid polygon inside the
longitude window with a contained hole keeps its planar footprint even if
the hole spans more than half a turn. Full-world shells are an exception:
their holes can cross the seam.

```{code-cell} python
from geodetic_engine.geodesy import cut_antimeridian
import shapely

crossing = shapely.LineString([(175.0, 10.0), (-175.0, 10.0)])
cut_antimeridian(crossing).wkt
```

## Esri JSON rings and ragged batches

Esri JSON `wkid: 102113` is read as Web Mercator (EPSG:3857). Writing the
returned CRS back to Esri JSON preserves `wkid: 102113` and adds
`latestWkid: 3857`. This alias does not override explicit WKT or change
the registry definition of `ESRI:102113` used outside Esri JSON.

Esri JSON geometries are built directly from NumPy `float64` arrays and pair
polygon holes with the smallest enclosing shell. Repeated containment checks
reuse prepared shell edges. Each `shapely.STRtree` query considers at most
65,536 shell-hole pairs, even when all bounding boxes overlap. For geographic
CRSs, rings unwrap across the antimeridian, close pole-winding rings through
the pole, and match holes across whole turns in the CRS's angular units.
In shortest mode, a periodic index filters by latitude and longitude bounds
before shifting rings for ownership or validity checks. A wide clockwise ring that
would otherwise be an unowned polar hole stays planar. A contained ordinary
hole also establishes planar ownership in either hemisphere. Standalone wide
planar shells can gain collinear vertices so that a later `cut_antimeridian`
preserves the long edges. Custom geographic
CRSs with west- or south-positive axes use `wkt2` to retain those directions.

Esri readers skip empty rings and paths. Real-world ArcGIS layers
occasionally hold unenclosed counterclockwise rings;
pass `esri_rings="lenient"` to `read_geometry`, `transform_geometry`, or
`transform_geometries` to treat unenclosed counterclockwise rings as outer
rings and drop short paths, zero-area rings and holes coincident with their
exterior instead of raising `GeometryError`. By default both modes require coverage of
the entire hole, including across longitude sheets, not just an interior point.
Even a slight protrusion makes a ring unenclosed. Lenient mode does not
repair overlaps, so the resulting multipolygon can still be invalid.

For large homogeneous ArcGIS Feature Service layers feeding NumPy or WebGL
pipelines, {func}`~geodetic_engine.geodesy.geometry.read_esri_batch` reads a
sequence of Esri JSON geometries directly into one contiguous `float64`
coordinate array and `int64` ragged offsets ({class}`~geodetic_engine.geodesy.geometry.EsriBatch`).
Direct construction validates coordinate width and every offset level and
normally requires each polygon ring to end at its first XY position. The Esri JSON
reader closes open rings unless given `preserve=True`. Nonempty features set
the batch's Z/M dimensions. Empty features supply dimension flags only when
the entire batch is empty.
Compatible writable `float64` coordinates are reused; offsets are copied
and made read-only.
`batch.bounds` (and `EsriBatch.merge_bounds(...)` across paged batches) computes
a CRS-aware `(xmin, ymin, xmax, ymax)` extent ready for
`available_operations(..., extent=...)` — including circular antimeridian spans
and polar caps for geographic CRSs. Polyline bounds cover straight segments:
175° to −175° passes through Greenwich; use 175° to 185° for the short path.
`batch.transform(tfm)` reports failed coordinates by feature, part, ring and
vertex as applicable. It transforms large inputs and checks seam midpoints in
blocks of at most 16,384 positions. Adaptive refinement splits growing
blocks of edges and writes completed runs in order. This bounds the work
per projection and avoids rebuilding the entire page at each bisection.
Source rows, part indices, projected endpoints, output buffers and separate
provenance columns still scale with vertex count. Use `max_vertices` to cap
growth and page the input between features to limit total memory.
When projecting from a geographic CRS to
a projection such as Web Mercator, unwrapped paths and polygons crossing
the seam are split before adaptive refinement
and projection. Paths retain their direction, with Z and M interpolated at
the cut. Only affected polygons need Shapely for this step. For static
Helmert shifts, the engine skips
iterative seam checks where the maximum displacement cannot reach the seam.
Unbounded or unfamiliar operations retain the exact checks.
Splitting rejects measured polygons rather than
discarding M values. A continuous projection across the seam, such as UTM
zone 60, keeps the polygon intact. A polygon wholly on an adjacent longitude
sheet is shifted by one turn without splitting or losing measures. Geographic
batch outputs keep polyline paths and polygon rings continuous across the antimeridian, including
after a datum change, so longitudes may extend beyond ±180°.

```{code-cell} python
from geodetic_engine.geodesy.geometry import read_esri_batch

batch = read_esri_batch(
    [{"x": 450000.0, "y": 6500000.0}, None, {"x": 460000.0, "y": 6510000.0}],
    crs="EPSG:23031",
)
moved = batch.transform(Transformation("EPSG:23031", "EPSG:4326", operation="EPSG:1613"))
moved.coordinates.shape, moved.within_area_of_use
```

### Migrating from 0.5.1

No changes are needed for existing calls. To delay interpretation, use
`preserve=True` on `read_esri_batch` or `read_geometry` for Esri JSON points,
multipoints, polylines, or polygons in xy order (leave `preserve=False` for
Esri envelopes, which the batch reader does not support). The latter returns a
**one-feature batch** and its CRS, not a Shapely
polygon: Shapely would close it. Raw batches retain nonempty rings and paths
in input order, including repeated vertices, singleton paths, self-intersections
and collinear rings. Empty features still have an offset entry. Esri's flat
`rings` list states no owners: each raw ring occupies one part. No shell,
hole or pole is inferred. A polar annulus therefore remains two winding rings.
Without `preserve=True`, the single reader keeps typed empty geometries
distinct from `None`, including when selecting an edge or containment policy.

```{code-cell} python
from geodetic_engine.geodesy.geometry import EsriBatch, read_geometry

square = {"rings": [[[0, 0], [0, 10], [10, 10], [10, 0]]]}
raw, crs = read_geometry(square, crs=4326, preserve=True)
assert raw.vertex_count == 4
polygon = raw.normalize().to_shapely()[0]
assert len(polygon.exterior.coords) == 5
```

Raw transformation maps the supplied vertices without splitting projection
seams, closing caps or unwrapping the target. This also applies when
`edges="shortest"` has unwrapped the source over multiple turns. For raw
geographic batches, refinement tests the actual uncut chord by default: if a
jump from 179° to −179° cannot meet a requested step or error limit, the
transformation raises `GeometryError` rather than measuring it as a 2° step.
For raw batches transforming from a non-geographic (e.g. projected) source CRS,
refinement measures a short edge across the antimeridian as a short step by
default, while keeping output longitudes in `[-180, 180]` without seam splits.
Pass `wrap_longitude` to `EsriBatch.transform` to choose either behaviour for
a raw batch. Normalized batches always wrap, so they reject
`wrap_longitude=False`. Raw bounds cover supplied runs only.

Call `normalize()` **before** transforming for conventional source-CRS
ownership and seam handling. To group polygon rings into `(outer, hole)` parts
without closing open rings, dropping `>= 3`-vertex zero-area rings (under
`rings="lenient"`), or seam-cutting polar annuli, call `group_rings()` instead;
it returns a grouped batch with `preserve=True`. With `containment="valid"` it
skips the zero-area rings that `rings="lenient"` keeps. After transformation,
polygon normalization rejects changes to vertex rows or feature boundaries that
would misalign provenance. Lenient path filtering removes the corresponding
provenance rows. Raw lines and polygons must be normalized before
`to_shapely()`.

`normalize()` uses the edge policy selected at read time unless you pass
an explicit override. This includes rechecking edited point and multipoint
coordinates in shortest mode. An override interprets the current coordinates;
it does not restore the original JSON.

- `edges="auto"` retains the mixed geographic polygon heuristics above.
  `edges="planar"` treats longitudes literally, including continuous values
  beyond 180°. A line from −100° to 100° goes through Greenwich. Normalized
  batches retain the direction and number of turns across geographic datum
  changes even without refinement. To make that
  interpretation explicit for a spherical consumer, transform to the same CRS
  with `max_source_step=100`: the two 100° edges meet at Greenwich.
  `edges="shortest"` explicitly unwraps each path or ring independently,
  even on a raw read; exact half-turns keep their sign, including the
  implicit closing edge of an open ring. Exact full turns, such as 400 grads
  or −0.1° to 359.9°, collapse to a zero longitude step. Editing either endpoint longitude
  makes the current coordinates determine that closing direction.
  This policy checks the original coordinates, including points and
  multipoints, against the geographic range first: for example,
  a supplied 400° longitude is rejected, not reduced to 40°. If unwrapping
  would exceed the CRS's one-turn longitude limit, the entire run can move
  by a whole turn. For example, 350° to 10° becomes −10° to 10° rather
  than 350° to 370°. A longer path such as −10°, 120°, −120°, 10° spans
  380° and cannot fit on one sheet. `EsriBatch.transform` interpolates
  along the continuous path and folds generated longitudes only for
  projection. Holes follow their exterior onto the same longitude sheet.
  Normalized geographic batches retain the resolved edge direction across
  datum changes, even when the target chord is just under half a turn.
  Near a displaced pole, the engine checks the affected parts in the target
  CRS and closes rings around the target pole when necessary. It checks
  target step limits on the final coordinates. A
  discontinuous projection such as Web Mercator splits normalized paths at
  its seam. A Shapely geometry cannot distinguish generated turns from
  invalid input, so `read_geometry` splits parts exceeding one turn of
  longitude from the prime meridian before returning them. Use
  `read_esri_batch` to keep such a path continuous.
  Use planar for intentional whole-turn edges.
- `containment="covers"` checks the entire hole, including its boundary.
  `"representative"` instead checks its bounding box, one point on its surface,
  and that the shell has strictly larger area than the hole (so a smaller
  concave shell cannot claim a larger counterclockwise ring). Both choose the
  smallest qualifying shell and can produce invalid geometry.
  `"valid"` uses full coverage and also rejects invalid polygon results,
  including overlapping parts. With `edges="shortest"` it checks across
  whole turns without moving the returned coordinates. Distinct parts may
  touch at isolated points but cannot share a boundary segment. It materializes
  Shapely objects. Use
  `rings="lenient"` on batches (or `esri_rings="lenient"` on the single
  reader) to promote unowned holes in their original input part order. Raw
  reads defer ownership entirely.

### Array-native processing and page boundaries

```{code-cell} python
line = read_esri_batch([{"paths": [[[0, 0], [10_000_000, 0]]]}], crs=3857)
sampled = line.transform(
    Transformation(3857, 4326), max_source_step=200_000, max_target_step=15,
    max_error=0.01, error_metric="geographic", max_vertices=2_000_000,
)
assert sampled.coordinates.shape == (51, 2)
pages = EsriBatch.concatenate([sampled, sampled])
assert pages.slice(1, 2).vertex_count == 51
```

`slice(start, stop)` uses Python feature indices. It rebases the small offset
arrays and shares writable coordinates and corresponding provenance columns;
copy before modifying if isolation is required. A polar overlay can add
closure vertices or remove duplicate positions. Provenance retains the
original projected positions, before lifting longitudes onto a continuous
path or adding overlay vertices. Slicing and
concatenation track these positions by feature, so the provenance row count
can differ from the output vertex count. `concatenate` checks kind, CRS,
dimensions, preservation mode, retained edge policy and transformation provenance, then allocates
new arrays. Input JSON, projection and refinement require new storage. For
preallocated input use the `EsriBatch` constructor. Output sizes can change
at seams or during refinement, so transformations allocate their own results
rather than writing partial results to caller buffers.

The bottom-up offsets index coordinates, then rings, then parts for polygons.
They are compatible with Shapely's multipolygon ragged layout after grouping
and handling empty features. GeoArrow nested list buffers use the opposite
order (feature offsets first); use large lists for `int64` offsets and supply
validity separately if needed. The batch does not distinguish `None` from
empty. Neither Arrow nor pandas is needed to process these arrays.
Importing the reader and projecting raw arrays does not load Shapely.
Operations such as polygon containment checks, polar overlays and
`to_shapely()` load it on first use.

### Streaming geographic coverage

`EsriBatch.merge_bounds` merges **envelopes**, including any gaps they have
already filled. To find the tightest envelope of all features, give
{class}`~geodetic_engine.geodesy.geometry.GeographicCoverage` the actual pages.
It merges longitude intervals per path or polygon part (per vertex for
points) into a disjoint union and tracks latitude extrema. Repeated coverage
does not increase storage. Use one geographic CRS throughout; angular
units and longitudes are relative to its own prime meridian. Equal largest
gaps prefer the non-wrapping result, then the first gap in longitude order.
Only an endpoint exactly on the antimeridian can use either sign.
Partition between features, not through an edge.

```{code-cell} python
from geodetic_engine.geodesy.geometry import GeographicCoverage

coverage = GeographicCoverage(crs=4326)
for page in ([0, 100], [160, 210, 290]):
    coverage.add(read_esri_batch([{"x": x, "y": 0} for x in page], crs=4326))
assert coverage.bounds() == (100, 0, 0, 0)
```

## Without a CRS change

{func}`~geodetic_engine.geodesy.geometry.read_geometry` reads any encoding
above and the CRS it states, and
{func}`~geodetic_engine.geodesy.geometry.write_geometry` writes one:

```{code-cell} python
from geodetic_engine.geodesy.geometry import read_geometry

geometry, crs = read_geometry("0101000020E6100000C7726EBA353F24405B39F0746B7E4E40")
print(geometry, crs)
write_geometry(geometry, "ewkt", crs=crs, decimals=3)
```
