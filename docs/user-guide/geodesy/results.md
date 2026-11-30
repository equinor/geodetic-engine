---
file_format: mystnb
kernelspec:
  name: python3
  display_name: Python 3
---

# Results and provenance

Every call returns a {class}`~geodetic_engine.geodesy.TransformationResult`
containing the coordinates and a record of how they were produced. The record
is enough to reproduce or audit the result later.

```{code-cell} python
from geodetic_engine.geodesy import transform

result = transform("EPSG:4230", "EPSG:4326", (2.5, 63.5), operation="EPSG:1612")
```

## What the result records

```{code-cell} python
print("coordinates     :", result.coordinates)
print("count           :", result.count)
print("coordinate order:", result.coordinate_order)          # always "xy"
print("source          :", result.source_crs, result.source_axes, result.source_units)
print("target          :", result.target_crs, result.target_axes, result.target_units)
print("epoch           :", result.coordinate_epoch)
print("grids           :", result.grids, "missing:", result.missing_grids)
```

`coordinate_order` is always `"xy"`, the order of the values: easting or
longitude first wherever the target has one. `source_axes`,
`target_axes` and the unit tuples are in EPSG's *declared* order, which for a
geographic CRS is latitude first. They are reported side by side so the two
cannot be confused. The value order of each axis is
`result.target_crs.value_axis_abbreviations`, which is also what tells a
south/west or north/west CRS apart: those keep their declared order.

## The applied operation

{attr}`~geodetic_engine.geodesy.TransformationResult.operation` is an
{class}`~geodetic_engine.geodesy.AppliedOperation`:

```{code-cell} python
op = result.operation
print("requested     :", op.requested)
print("applied       :", op.authority_code, "-", op.name)
print("method        :", op.method_name)
print("accuracy      :", op.accuracy, "m")
print("route         :", op.route)
print("steps         :", op.steps)
print("ballpark      :", op.ballpark)
print("requires epoch:", op.requires_epoch)
print("direction     :", op.execution_direction)
print("bound         :", op.bound_operations)
```

`route` records how the transformer was obtained
({class}`~geodetic_engine.geodesy.OperationRoute`):

| Route | Meaning |
|---|---|
| `transformer_group` | Your named operation, found among the candidates PROJ offers for the pair |
| `chained` | Your named or stated operation, wrapped in same-datum conversions to fit the pair; or several, each applied to its own part of the CRSs |
| `bound` | Taken from a bound CRS's own definition; `bound_operations` names it, or both of them when both CRSs are bound and no single code fits |
| `proj_default` | Nothing named, no datum change; PROJ's conversion, recorded |
| `any_operation` | Legacy value in old serialised results; never produced now |

Only `chained` is a pipeline this package put together.
{ref}`who-built-the-pipeline` says when it does, and which steps it writes.

### Several operations

A horizontal and a vertical operation applied together
({ref}`horizontal-and-vertical-operations`) are a chain. `operation` then
describes the chain, and
{attr}`~geodetic_engine.geodesy.AppliedOperation.parts` each operation of it,
in the order applied:

```{code-cell} python
both = transform(
    "EPSG:7405", "EPSG:4937", (530000.0, 180000.0, 20.0),
    operation=["EPSG:11509", "EPSG:11879"],
)
chain = both.operation
print(chain.name, "|", chain.authority_code, "|", chain.accuracy, "m")
for part in chain.parts:
    print(part.authority_code, "|", part.name, "|", part.execution_direction.name, "|", part.accuracy, "m")
```

The chain has no code, method or definition of its own, and its accuracy is
the sum of its parts' accuracies. Each part is described by its own
definition, as published or stated. Its `execution_direction` is `INVERSE`
when it was applied in reverse, and its name then begins "Inverse of". Two
steps of a concatenated horizontal operation, named separately, are one part.
In the serialised form the parts are `operation.parts`.

(who-built-the-pipeline)=

## Who built the pipeline

PROJ builds every operation and every conversion applied between two CRSs. A
Helmert step, a grid shift or a map projection is always PROJ's, made from
its code or from the definition you stated. What differs is who puts those
pieces in order:

| Who | When | `route` |
|---|---|---|
| **PROJ builds the whole pipeline** | Nothing is named and there is no datum change; or the operation is one PROJ offers for the pair; or a bound CRS states it | `proj_default`, `transformer_group`, `bound` |
| **This package joins pieces PROJ built** | One operation that is not among the candidates PROJ offers for the pair | `chained` |
| **This package composes the pipeline** | Operations applied each to its own part, between CRSs that have a horizontal part and a height | `chained` |

In the first row nothing in the pipeline comes from this package. The other
two rows are described below. Only the last has steps the package writes
itself.

### Joined: one operation PROJ does not offer for the pair

A stated operation is never among PROJ's candidates, and neither is a
deprecated one. An operation published on a realisation of the datum ensemble
your CRS is on is there only beside a second transformation, which was not
named. PROJ then builds three pieces, each on its own: the conversion from
your source CRS to the operation's, the operation, and the conversion from
the operation's CRS to your target. The package runs them one after the
other, the operation in reverse where the pair requires it. It writes no
step.

Between two CRSs that both have a height above the ellipsoid, PROJ builds an
operation published between geographic 2D CRSs between their 3D forms
instead, as it does for the candidates it offers. A Helmert transformation
then changes the height with the position, stated or named.

```{code-cell} python
joined = transform("EPSG:27700", "EPSG:4258", (530000.0, 180000.0), operation="EPSG:11509")
print(joined.operation.route)
print(joined.pipeline.replace(" step ", "\n  step "))
```

The first two steps are PROJ's conversion from British National Grid to
OSGB36. The next three are `EPSG:11509` as PROJ builds it. The last is PROJ's
conversion to ETRS89, which has nothing to do.

### Composed: operations applied each to its own part

This is the one case where the package writes steps of the pipeline. It
applies between two CRSs that each have a horizontal part and a height, at
least one of them a compound CRS, when any of these holds:

- more than one operation is named;
- an operation is stated;
- a height is a depth, or is not in metres;
- one operation is named, and PROJ's candidates hold none that applies it
  and no other.

Otherwise one named operation between such CRSs is the candidate PROJ offers,
with the route `transformer_group`. And where the operations named cannot be
applied part by part, a candidate PROJ offers with exactly those operations
is still taken.

PROJ still builds each operation on its own. The change of horizontal CRS is
resolved as it is between any two-dimensional CRSs, so it is a candidate PROJ
offers or the joined pieces above. The package decides the order
({ref}`horizontal-and-vertical-operations`) and writes these steps around
them:

| Step the package writes | Why |
|---|---|
| `push v_1 v_2` and `pop v_1 v_2` | Around a vertical operation. The position is set aside and put back, so the operation reads it and cannot move it |
| `push v_3` and `pop v_3` | Around the horizontal operations. The height is held, so they are given it and cannot change it. When it runs, the package keeps the height itself and puts it back |
| `unitconvert xy_in=deg xy_out=rad`, and back | A vertical operation's own steps read the position in radians |
| `longlat pm=...`, inverted, and back | Before an operation between two vertical CRSs, at a position whose longitude does not count from Greenwich, which is where the operation's steps count it from |
| `unitconvert z_in=... z_out=...` | A height in another unit, such as feet |
| `axisswap order=1,2,-3` | A depth as a height, or back |
| The operation's steps three times, with a `push` and `pop` of the position and of the height between them | A vertical operation whose steps move the position, run in reverse. Reversed, forwards and reversed again, they give the height at the position as it stands |

```{code-cell} python
print(both.operation.route)
print(both.pipeline.replace(" step ", "\n  step "))
```

The four `push` and `pop` steps are the package's, and so are the two
`unitconvert` steps on either side of the geoid grid. The steps between
`push v_3` and `pop v_3` are the joined pipeline above. The `vgridshift` step
is `EPSG:11879`, taken from PROJ's own definition of it and run in reverse.
A Helmert transformation between two-dimensional CRSs has a `push v_3` and a
`pop v_3` of PROJ's own, inside the package's.

`parts` lists the operations of a composed pipeline when there are several.
The route is `chained` whether the pieces were joined or composed. Between
CRSs that do not both have a horizontal part and a height, the package only
ever joins.

### Corrections to a pipeline

Two workarounds change a pipeline after it is built, whoever built it. Both
are for the axis order PROJ leaves ({doc}`/background/axis-order`,
{doc}`/workarounds`):

- From a vertical CRS, the position given beside the height is transposed
  before PROJ reads it, where PROJ's pipeline reads it latitude first. The
  reported pipeline then begins with an `axisswap order=2,1` step.
- At an engineering CRS, and for a Similarity or Affine parametric
  transformation whose evaluation point is stated northing first, an
  `axisswap` step is added or removed. `operation.axis_order_corrected` is
  then `True`.

### Elsewhere in the package

Four other features run steps or parameters that this package writes:

- A `persistableReference` that states EPSG's reversible polynomial, which
  PROJ does not implement, is run as PROJ's `horner` operation
  ({doc}`/persistable-reference/usage`).
- A chain of Helmert transformations embedded in a bound CRS is collapsed
  into one, whose parameters the package computes and checks against the
  chain ({doc}`/background/bound-crs`).
- A P6 bin grid is converted to and from its map grid by a PROJ `affine`
  step ({doc}`/user-guide/bingrid/p6`).
- The `ENU` method of a well trajectory runs PROJ's `topocentric` and `cart`
  steps at the wellhead ({doc}`/user-guide/welltrajectory/georeferencing`).

## Replaying the pipeline

{attr}`~geodetic_engine.geodesy.TransformationResult.pipeline` is the exact
PROJ pipeline that ran, including axis swaps, unit conversions and inversions.
Plain pyproj can replay it without this package:

```{code-cell} python
print(result.pipeline)
```

```{code-cell} python
from pyproj import Transformer

Transformer.from_pipeline(result.pipeline).transform(2.5, 63.5)
```

Use the pipeline, not the operation's WKT, to reproduce a result.
{meth}`~geodetic_engine.geodesy.AppliedOperation.to_wkt` gives the WKT2 of the
applied operation, but returns None when WKT2 cannot state it faithfully, for
example when a step was applied inverted:

```{code-cell} python
print(result.operation.to_wkt()[:300], "...")
```

## Which database answered

The same EPSG code can mean different parameters in different `proj.db`
files. Every result stores SHA-256 fingerprints of the databases PROJ was
reading:

```{code-cell} python
result.database_fingerprints
```

A result produced from a {doc}`custom database </user-guide/projdb>` can
therefore be traced back to that database, and through its build report to
the register entries it was built from ({doc}`/background/provenance`).

## Serialising

{meth}`~geodetic_engine.geodesy.TransformationResult.to_json` gives a JSON
string and
{meth}`~geodetic_engine.geodesy.TransformationResult.to_json_dict` gives the
same as a dict. Both include the full WKT of both CRSs, so the record does not
depend on a database being present when it is read:

```{code-cell} python
import json

record = result.to_json_dict()
print(sorted(record))
print(json.dumps(record["operation"], indent=2)[:800])
```
