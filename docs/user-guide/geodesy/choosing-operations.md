---
file_format: mystnb
kernelspec:
  name: python3
  display_name: Python 3
---

# Choosing an operation

When a datum changes you must name the operation. You choose it with
{func}`~geodetic_engine.geodesy.available_operations`. It lists every operation
PROJ offers between two CRSs, including ones this package would refuse to run,
and describes each so you can decide.

## Listing candidates

```{code-cell} python
from geodetic_engine.geodesy import available_operations

candidates = available_operations("EPSG:4230", "EPSG:4326")  # ED50 -> WGS 84
print(len(candidates), "candidates")
for c in candidates[:8]:
    print(f"{c.authority_code or '(none)':14} {c.accuracy!s:>5} m  usable={c.usable!s:5}  {c.name}")
```

They are in PROJ's ranking order. Each is an
{class}`~geodetic_engine.geodesy.OperationCandidate`:

| Field | Meaning |
|---|---|
| `authority_code` | `"EPSG:1612"`, or None for an operation PROJ assembled with no code of its own |
| `name`, `method_name` | As published |
| `accuracy` | Stated accuracy in metres, or None; a ballpark always has None |
| `area_of_use` | Where the operation is valid, as an {class}`~geodetic_engine.geodesy.AreaOfUse` |
| `usable` | Whether it could be applied here: PROJ builds it, it is not a ballpark, and every grid is installed |
| `ballpark` | Whether it is a ballpark approximation, or applies one among its operations |
| `grids` | {class}`~geodetic_engine.geodesy.GridUsage` for each grid file it reads, named as PROJ reads it |
| `requires_epoch` | Whether it reads a coordinate epoch |
| `steps`, `is_chained`, `references` | The individual operations, for a chain |
| `available` | Whether PROJ built the candidate, even if it is a ballpark |
| `datum_steps`, `datum_operation` | Datum changes in application order, and their single or registered concatenated identity when known |

For a projected input the complete route can have no code even though
the datum change does. Inspect the identity and metadata from one search:

```{code-cell} python
routes = available_operations(23031, 4326, extent=(450000, 6500000, 460000, 6510000))
for route in routes:
    datum = route.datum_operation
    if datum is not None and datum.authority_code == "EPSG:1613":
        print(datum.name, route.accuracy, route.area_of_use, route.usable)
```

For EPSG:27573 to EPSG:4326 the datum operation is EPSG:8094, not just
its last step (EPSG:1193). When PROJ has flattened the chain, identification
requires a unique sequence matching the endpoints and step IDs in the
registry used for the candidate search.
`datum_operation` is `None` for conversions alone or a datum change without
an authority code, such as a ballpark offset or an unidentified chain.
`datum_steps` still lists individual changes. Accuracy, area, grids, epoch
requirements and usability describe the offered route. No candidate is
automatically authorized: pass the chosen candidate as `operation=`.

## Filtering

`available_operations` filters with the same keywords pyproj's
`TransformerGroup` uses:

```{code-cell} python
precise = available_operations(
    "EPSG:4230", "EPSG:4326",
    authority="EPSG",        # only EPSG's operations; "any" (default) searches all
    accuracy=1.0,            # stated accuracy of 1 m or better
    allow_ballpark=False,    # drop the ballpark fallback
    allow_superseded=False,  # drop operations EPSG has superseded
)
for c in precise:
    print(f"{c.authority_code:10} {c.accuracy} m  {c.area_of_use.name}")
```

PROJ never offers deprecated EPSG operations, so there is no
`allow_deprecated` option. To see them, and every other operation the registry
publishes whether or not PROJ would choose it, use
{func}`catalog.operations <geodetic_engine.catalog.operations>`; see
{doc}`/user-guide/catalog/operations`.

## Picking by area of use

A candidate is only valid inside its area of use. Pass `extent=(xmin, ymin, xmax, ymax)`
in the source CRS's `xy` coordinates to filter `available_operations` to
candidates whose `area_of_use` covers the entire extent, or test Greenwich
`(lon, lat)` points directly with
{meth}`AreaOfUse.contains <geodetic_engine.geodesy.AreaOfUse.contains>` and
{meth}`~geodetic_engine.geodesy.AreaOfUse.contains_points` (which handle
antimeridian-crossing `west > east` boxes over scalars and NumPy arrays):

```{code-cell} python
from geodetic_engine.geodesy import Transformation

lon, lat = 4.12789451, 63.58496782  # offshore Norway, north of 62°N

candidates = [
    c for c in available_operations(
        "EPSG:4230",
        "EPSG:32631",
        allow_ballpark=False,
        extent=(lon, lat, lon, lat),
    )
    if c.usable and c.accuracy is not None
]
best = min(candidates, key=lambda c: c.accuracy)
print("chosen:", best.name, f"({best.accuracy} m)")
print("steps :", best.references)
print("area  :", best.area_of_use.name)

tfm = Transformation("EPSG:4230", "EPSG:32631", operation=best)
result = tfm.transform((lon, lat))
print(result.coordinates, "within area:", result.within_area_of_use)
```

`extent=` converts source bounds to Greenwich degrees without changing datum —
handling grad and radian angular units, non-Greenwich prime meridians (such as
Paris in `EPSG:4807`), antimeridian-crossing geographic extents, and densified
projected grids so curved parallels near datum boundaries are not missed.
Canonical degree endpoints are checked exactly, including across the
antimeridian. Converted or wrapped endpoints allow for rounding. At a pole,
longitude is immaterial; an extent that also includes nonpolar latitudes
still has to fit the longitude bounds.

`available_operations` returns `()` when no candidate covers a valid extent.
An invalid extent or one that cannot be converted raises `ValueError`.
Check the source units and `xy` order. Swapped axes cannot be detected if
the resulting coordinates are still in range and convertible.

After constructing a `Transformation`, inspect `tfm.area_of_use` or call
`tfm.within_area_of_use(...)` with source coordinates or an extent.
For an operation with a known area, this coverage check returns `False`
if the positions cannot be converted.
`TransformationResult`, `ArrayTransformationResult` and a transformed
`EsriBatch` already hold the coordinates to check, so read
`result.within_area_of_use` as a property, without parentheses.

The bounding box is coarse. It is the rectangle around the area, so a point
inside the box can still be outside the area described in words. Read
`area_of_use.name` before trusting the box.

This package never refuses or auto-selects an operation based on area of use.
PROJ applies a named operation anywhere, and a Helmert fitted to the North Sea
gives plausible numbers in Australia. Choosing the operation and checking
`within_area_of_use` stay explicit in your code.

## Passing a candidate as the operation

Towards a projected CRS, PROJ adds the projection to each datum shift, so the
candidates have no code of their own. That is why `best` above had none.
Passing the candidate object, not its code, is how such a candidate is named.
It expands to its `references`, and each is checked independently against the
pipeline:

```{code-cell} python
for c in available_operations("EPSG:4230", "EPSG:32631")[:4]:
    print(f"{c.authority_code!s:6} {c.name:45} -> {c.references}")
```

## Ballpark candidates are listed but never applied

```{code-cell} python
ballpark = [c for c in available_operations("EPSG:4230", "EPSG:4326") if c.ballpark]
for c in ballpark:
    print(c.name, "| accuracy:", c.accuracy, "| usable:", c.usable)
```

Jamaica 1875 has no published transformation at all, so between it and GDA94 a
ballpark is PROJ's only option. No result can be produced for that pair:

```{code-cell} python
[(c.name, c.ballpark) for c in available_operations("EPSG:4241", "EPSG:4283")]
```

## Candidates whose grid is not installed

A candidate PROJ cannot build here, because a grid it reads is not installed,
is listed after the others with `usable` False. Its `grids` name the file
that is missing, under the name PROJ reads it by, which is the one to
install. It has nothing to export until then:
{meth}`~geodetic_engine.geodesy.OperationCandidate.to_wkt` and
{meth}`~geodetic_engine.geodesy.OperationCandidate.to_json_dict` return None.
Passed as `operation=` all the same, it is refused with a
{class}`~geodetic_engine.geodesy.MissingGridError` that names the file
({ref}`missing-grid-error`).

```{code-cell} python
nad27_to_nad83 = available_operations("EPSG:4267", "EPSG:4269", allow_ballpark=False)
for c in nad27_to_nad83:
    missing = [g.name for g in c.grids if not g.available]
    print(f"{c.authority_code!s:10} usable={c.usable!s:5} missing={missing}")
```

## Exporting a candidate

A candidate can be exported as WKT2 or PROJJSON for review or storage:

```{code-cell} python
candidate = available_operations("EPSG:4230", "EPSG:4326", authority="EPSG")[0]
print(candidate.to_wkt()[:400], "...")
```

{meth}`~geodetic_engine.geodesy.OperationCandidate.to_wkt` returns None when
WKT2 cannot faithfully describe the pipeline, for example when a step is
applied inverted.
