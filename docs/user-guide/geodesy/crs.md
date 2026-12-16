---
file_format: mystnb
kernelspec:
  name: python3
  display_name: Python 3
---

# Coordinate reference systems

```{code-cell} python
:tags: [remove-cell]

%xmode Minimal
```

{class}`~geodetic_engine.geodesy.CoordinateReferenceSystem` wraps a
{class}`pyproj.crs.CRS` and reports what EPSG declares about it: axis names,
abbreviations, directions and units, in the declared order. You rarely need to
build one, because {func}`~geodetic_engine.geodesy.transform` and
{class}`~geodetic_engine.geodesy.Transformation` accept the same inputs. Use it
to check what a CRS expects before you transform into or out of it.

## Resolving a CRS

Anything pyproj accepts works, plus OSDU `persistableReference` payloads:

```{code-cell} python
from pyproj import CRS

from geodetic_engine.geodesy import CoordinateReferenceSystem

for value in (
    "EPSG:4326",                                  # authority code
    4326,                                         # bare integer: EPSG assumed
    "urn:ogc:def:crs:EPSG::25832",                # OGC URN
    CRS.from_epsg(5941),                          # a pyproj CRS
    "+proj=utm +zone=32 +ellps=GRS80 +units=m",   # PROJ string
):
    crs = CoordinateReferenceSystem.from_user_input(value)
    print(f"{crs.authority_code or '-':12} {crs.name}")
```

A string that is a `persistableReference` is recognised automatically. Use
{meth}`~geodetic_engine.geodesy.CoordinateReferenceSystem.from_persistable_reference`
to require one, so any other input is refused. See
{doc}`/persistable-reference/usage`.

The id of an OSDU CRS record is recognised too, with or without its data
partition. A bound CRS's id gives the bound CRS, transformation and all, and
{meth}`~geodetic_engine.geodesy.CoordinateReferenceSystem.from_osdu_id`, which
takes nothing but OSDU ids, also takes a record's bare `data.ID`:

```python
utm31 = CoordinateReferenceSystem.from_user_input(
    "opendes:reference-data--CoordinateReferenceSystem:Projected:EPSG::23031"
)
utm31.authority_code  # 'EPSG:23031'

bound = CoordinateReferenceSystem.from_osdu_id(
    "BoundProjected:EPSG::23031_EPSG::1133"
)
bound.crs.is_bound  # True: it carries EPSG:1133
```

```{important}
An OSDU id resolves only against a `proj.db` built by `geodetic-osdudb` from a
catalogue that publishes the record, put first on PROJ's data path. Against the
standard PROJ database, which records no OSDU ids, it is refused with
{class}`~geodetic_engine.geodesy.UnresolvableCRSError`, never read as the
`EPSG:23031` its spelling suggests. The id is looked up exactly, so one
character off is refused too. That is why the examples above are not run on
this page. {ref}`osdu-record-ids` shows how to build the database and has more
examples, and section 8 of the
{doc}`worked examples notebook </examples/notebooks/geodetic-engine-examples>`
runs them against a small database built on the spot.
```

An unresolvable input raises
{class}`~geodetic_engine.geodesy.UnresolvableCRSError`, not a raw pyproj error.
For an identifier, an authority code, its OGC URN or an OSDU record id, the
error says which of two things went wrong. PROJ reports both as "crs not found":

- {class}`~geodetic_engine.geodesy.CRSNotFoundError`: the identifier names
  nothing in the database.
- {class}`~geodetic_engine.geodesy.NotACRSError`: it names another kind of
  object, and the message says which.

Both are `UnresolvableCRSError`s, so code that catches that keeps working. A
service can answer the first with "not found" and the second with "bad
request".

```{code-cell} python
:tags: [raises-exception]

CoordinateReferenceSystem.from_user_input("EPSG:999999")
```

```{code-cell} python
:tags: [raises-exception]

CoordinateReferenceSystem.from_user_input("EPSG:1612")  # a transformation
```

(stated-authority-code)=
## The code a CRS was given by

A CRS has two codes to offer, and they answer different questions:

```{code-cell} python
for value in (
    "epsg:25832",                                 # looked up by code
    CRS.from_epsg(25832).to_wkt(),                # WKT stating its ID
    "+proj=utm +zone=32 +ellps=GRS80 +units=m",   # a definition stating none
):
    crs = CoordinateReferenceSystem.from_user_input(value)
    print(f"stated {crs.stated_authority_code!s:11} identified {crs.authority_code}")
```

{attr}`~geodetic_engine.geodesy.CoordinateReferenceSystem.stated_authority_code`
is the code that was asked for or stated, and is the one to store beside a
definition so that reading the code back gives the same CRS:

1. the code of the database object the CRS was looked up as, spelled as the
   database spells it. A bound CRS has its own code, whether it was named by
   that code or by the id of the OSDU record publishing it;
2. else the code the definition states: the `authCode` of a
   `persistableReference`, or the `ID` of the CRS PROJ built, which is the one
   WKT or PROJJSON states at its top level, or the registered CRS PROJ took a
   name, a URN or recognised ESRI WKT for;
3. else `None`.

{attr}`~geodetic_engine.geodesy.CoordinateReferenceSystem.authority_code` is
PROJ's identification: it compares the definition with the registered ones and
gives the code of the closest, at 70 % confidence. That is useful as a label,
and wrong as a code to store, because the CRS identified can differ from the
one in hand. The ESRI definition of NGO 1948 (Oslo) / NGO zone VIII has easting
first; `EPSG:27398`, which it is identified as, has northing first:

```{code-cell} python
from geodetic_engine.persistablereference import to_persistable_reference

registered = CRS.from_epsg(27398)
# ESRI WKT as another system writes it: no authCode, no AUTHORITY.
payload = to_persistable_reference(CRS.from_wkt(registered.to_wkt("WKT1_ESRI")))
read = CoordinateReferenceSystem.from_persistable_reference(payload)

print("identified:", read.authority_code, "| stated:", read.stated_authority_code)
print("axes      :", read.axis_abbreviations, "against", [a.abbrev for a in registered.axis_info])
print("same CRS  :", read.crs.equals(registered))
```

A bound CRS shows the other side of it: PROJ identifies no code for one,
although it was looked up by one.

```python
bound = CoordinateReferenceSystem.from_user_input("OSDU:23031023")
bound.authority_code  # None
bound.stated_authority_code  # 'OSDU:23031023'

by_id = CoordinateReferenceSystem.from_osdu_id("BoundProjected:EPSG::23031_EPSG::1612")
by_id.stated_authority_code  # 'OSDU:23031023'
```

The CRS and the transformation such a record binds are given by
{func}`~geodetic_engine.persistablereference.bound_pair`; see
{ref}`bound-pair`.

(bound-crs-of-a-pair)=
## A CRS bound to a transformation

{func}`~geodetic_engine.geodesy.bound_crs` binds a CRS to a transformation,
both named by code or by OSDU record id, and checks that they belong together.
The result is a {term}`bound CRS`, which settles the datum shift on its own
and exports as one `BOUNDCRS`:

```{code-cell} python
from geodetic_engine.geodesy import bound_crs, transform

# ED50 / UTM zone 29N bound by ED50 to WGS 84 (23).
bound = bound_crs("EPSG:23029", "EPSG:1612")
print(bound.crs.is_bound, "|", bound.crs.coordinate_operation.name)
print(bound.to_wkt()[:70], "...")

result = transform(bound, "EPSG:4326", (500000.0, 7000000.0))
print(result.operation.route, result.operation.authority_code)
```

- The transformation has to start from the CRS's geodetic CRS, and a
  concatenated transformation is collapsed into the one step a bound CRS
  carries. A pair that cannot be bound raises
  {class}`~geodetic_engine.persistablereference.BindingError`.
- When the OSDU catalogue the database was built from publishes a bound record
  for the pair, the result is that record's bound CRS, and
  `stated_authority_code` is its code. Otherwise the CRS is bound from PROJ's
  definitions and states no code of its own; its WKT keeps the codes of the CRS
  and the transformation.
- {func}`~geodetic_engine.persistablereference.bound_persistable_reference`
  finds and checks the pair the same way and gives it as an OSDU
  `persistableReference`: {ref}`bound-persistable-reference`. It also refuses
  a pair ESRI WKT cannot state, such as NTF bound by `EPSG:9327`, whose method
  ESRI has no equivalent for. `bound_crs()` binds that pair, since WKT 2 states
  it, and it takes a catalogue record whose persistable reference is missing.

{meth}`~geodetic_engine.geodesy.CoordinateReferenceSystem.to_wkt` exports
the CRS in any WKT version PROJ writes, and in the ESRI WKT ArcGIS states for
its code, from Esri's own data, rather than PROJ's rendering of its own
definition; see {ref}`esri-wkt`.

## Declared axes versus value order

EPSG declares `EPSG:4326` latitude-first. This package passes values
longitude-first. The CRS reports both:

```{code-cell} python
wgs84 = CoordinateReferenceSystem.from_user_input("EPSG:4326")

print("declared  :", wgs84.axis_abbreviations)        # EPSG's order
print("values    :", wgs84.value_axis_abbreviations)  # the order you pass
print("mapping   :", wgs84.value_axis_order)          # value i is declared axis mapping[i]
print("units     :", wgs84.axis_units)
print("dimension :", wgs84.dimension)
```

`value_axis_order` gives, for each value you pass, the index of the declared
axis it is. `(1, 0)` means the first value is the second declared axis
(longitude).

Each axis has full detail in
{attr}`~geodetic_engine.geodesy.CoordinateReferenceSystem.axes`:

```{code-cell} python
for axis in wgs84.axes:
    print(axis)
```

Projected CRSs are usually declared easting-first, so declared order and value
order agree:

```{code-cell} python
utm = CoordinateReferenceSystem.from_user_input("EPSG:25832")
utm.axis_abbreviations, utm.value_axis_abbreviations, utm.axis_units
```

Some are not. `EPSG:2044` (Hanoi 1972 / Gauss-Kruger zone 18) is declared
northing-first, and you still pass easting first:

```{code-cell} python
gk = CoordinateReferenceSystem.from_user_input("EPSG:2044")
gk.axis_abbreviations, gk.value_axis_abbreviations
```

## Units

Units come from the CRS. This package does not convert them. Values go in and
come out in the CRS's own axis units. `EPSG:4807` (NTF (Paris)) is in grads,
with the pole at 100:

```{code-cell} python
ntf_paris = CoordinateReferenceSystem.from_user_input("EPSG:4807")
ntf_paris.axis_units
```

A projected CRS in US survey feet reports that too:

```{code-cell} python
texas = CoordinateReferenceSystem.from_user_input("EPSG:2278")  # NAD83 / Texas South Central (ftUS)
texas.name, texas.axis_units
```

## Vertical, compound and 3D CRSs

{attr}`~geodetic_engine.geodesy.CoordinateReferenceSystem.dimension` is the
number of values each point has in this CRS:

```{code-cell} python
for code in ("EPSG:5941", "EPSG:4979", "EPSG:6172", "EPSG:4978"):
    crs = CoordinateReferenceSystem.from_user_input(code)
    print(f"{code:10} dim={crs.dimension}  {crs.value_axis_abbreviations!s:18} {crs.name}")
```

`EPSG:5941` is NN2000:2018 height (1D). `EPSG:4979` is WGS 84 geographic 3D.
`EPSG:6172` is a compound CRS, ETRS89 / UTM 32N + NN54 height. `EPSG:4978` is
WGS 84 geocentric.

## Dynamic CRSs

{attr}`~geodetic_engine.geodesy.CoordinateReferenceSystem.is_dynamic` is true
for a datum with a frame reference epoch, such as an ITRF realisation. A
dynamic CRS does **not** by itself make a coordinate epoch mandatory. That
depends on whether the operation reads one; see
{ref}`time-dependent-transformations`.

```{code-cell} python
for code in ("EPSG:4326", "EPSG:7789", "EPSG:4258"):
    crs = CoordinateReferenceSystem.from_user_input(code)
    print(f"{code:10} dynamic={crs.is_dynamic!s:5}  {crs.name}")
```

## The underlying pyproj CRS

{attr}`~geodetic_engine.geodesy.CoordinateReferenceSystem.crs` is the
{class}`pyproj.crs.CRS`, for anything this wrapper does not expose.
{attr}`~geodetic_engine.geodesy.CoordinateReferenceSystem.definition` is the
text it was resolved from.

```{code-cell} python
wgs84.crs.datum.name, wgs84.definition
```
