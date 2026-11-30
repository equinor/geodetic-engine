# Known issues and workarounds

This page lists every place where the package works around a defect or a gap
in PROJ, pyproj, the EPSG dataset, OSDU or ESRI WKT.
Each entry gives the symptom, the cause, what the package does, where the code
is, and when the workaround can be removed. An upstream issue is linked only
where the code cites one. "None referenced" means no upstream report is
recorded in this repository, not that the problem is unknown upstream.

Versions checked: PROJ {{ proj_version }} with EPSG {{ epsg_version }},
pyproj {{ pyproj_version }}, proj-data {{ proj_data_version }}.

## Overview

Each issue links to its full entry below.

**PROJ and pyproj**

| Issue | What the package does |
|---|---|
| [`always_xy` leaves an axis swap at a vertical end](#always_xy-leaves-an-axis-swap-at-a-vertical-end) | Detects the leftover swap and transposes the values first |
| [`always_xy` leaves an engineering CRS in declared order](#always_xy-leaves-an-engineering-crs-in-declared-order) | Adds the missing axis swap to the pipeline |
| [PROJ reads a Similarity transformation's ordinates in declared axis order](#proj-reads-a-similarity-transformations-ordinates-in-declared-axis-order) | Picks the reading that lands inside the area of use |
| [PROJ gives a Helmert transformation a depth as a height](#proj-gives-a-helmert-transformation-a-depth-as-a-height) | Applies the operation between the horizontal CRSs, with the height in metres and counted upwards |
| [PROJ reads a geoid model at a position on any datum](#proj-reads-a-geoid-model-at-a-position-on-any-datum) | Takes such a candidate only where the position is on the model's datum |
| [PROJ turns a datum ensemble into a datum](#proj-turns-a-datum-ensemble-into-a-datum) | Reads such a datum as the ensemble the registry defines |
| [A bound CRS looked up by code comes back unbound](#a-bound-crs-looked-up-by-code-comes-back-unbound) | Rebuilds the bound CRS from its stored definition |
| [A bound CRS cannot carry a concatenated operation](#a-bound-crs-cannot-carry-a-concatenated-operation) | Collapses a chain of Helmert steps into one, checked to 1 mm |
| [A parts-per-billion scale is exported unconverted in a bound CRS](#a-parts-per-billion-scale-is-exported-unconverted-in-a-bound-crs) | Restates every scale in ppm before embedding |
| [Exporting an inverted datum step reverses it silently](#exporting-an-inverted-datum-step-reverses-it-silently) | Detects inverted steps and returns no export for them |
| [EPSG's reversible polynomial is not implemented](#epsgs-reversible-polynomial-is-not-implemented) | Restates the series as PROJ's `horner` operation |
| [A grid is reported missing when PROJ reads a renamed copy](#a-grid-is-reported-missing-when-proj-reads-a-renamed-copy) | Checks the grid files the compiled pipeline will read |
| [PROJ reads no ESRI `GEOGTRAN`, and writes none](#proj-reads-no-esri-geogtran-and-writes-none) | Parses and writes ESRI WKT itself |
| [PROJJSON drops nested identifiers and unit codes](#projjson-drops-nested-identifiers-and-unit-codes) | Reads the codes from pyproj's sub-objects instead |
| [pyproj reports an engineering CRS as a plain CRS](#pyproj-reports-an-engineering-crs-as-a-plain-crs) | Reads each CRS's kind from `proj.db` |
| [The CRS search lists a CRS once per usage](#the-crs-search-lists-a-crs-once-per-usage) | Lists each CRS once, with every area of use |
| [Build configuration](#build-configuration) | Builds PROJ and pyproj from source so the pinned database is used |

**PROJ data**

| Issue | What the package does |
|---|---|
| [Missing `grid_alternatives` mapping for the 1′ EGM2008 geoid](#missing-grid_alternatives-mapping-for-the-1-egm2008-geoid) | Adds the mapping to a copy of `proj.db`, never the installed one |

**OSDU catalogue**

| Issue | What the package does |
|---|---|
| [No WKT for bound CRSs](#no-wkt-for-bound-crss) | Assembles each bound CRS with pyproj from its parts |
| [Bound CRS extent has no code](#bound-crs-extent-has-no-code) | Records the extent under the importing authority |

**ESRI WKT**

| Issue | What the package does |
|---|---|
| [`Bursa_Wolf` read as Coordinate Frame](#bursa_wolf-read-as-coordinate-frame) | Maps both methods to EPSG method 9607 |

**Known issues not worked around**

| Issue | What to do |
|---|---|
| [Projected CRSs with south or west axes keep their declared order](#projected-crss-with-south-or-west-axes-keep-their-declared-order) | Read `value_axis_abbreviations` for the order used |
| [A Similarity transformation into a northing-first engineering CRS](#a-similarity-transformation-into-a-northing-first-engineering-crs) | State the operation out of the grid instead |
| [Area of use is not enforced](#area-of-use-is-not-enforced) | Check points against `area_of_use` yourself |
| [Deprecated operations cannot be listed by PROJ](#deprecated-operations-cannot-be-listed-by-proj) | List them with `catalog.operations(deprecated=True)` |

## PROJ and pyproj

### `always_xy` leaves an axis swap at a vertical end

Symptom
: With `always_xy=True`, a pipeline between a geographic 3D CRS and a vertical
  CRS reads or writes the horizontal position latitude-first. `EPSG:4937` to
  `EPSG:5776` returns `(58.5, 5.5, 57.087)` for input `(5.5, 58.5, 100)`. With
  a vertical source, a geoid grid is interpolated at the transposed position,
  giving a plausible wrong height if that position is inside the grid.

Cause
: `always_xy` normalises each end against that end's declared horizontal axes.
  A vertical CRS has none, so the `axisswap` belonging to the operation's own
  internal geographic CRS is never stripped.

What the package does
: Before running a pipeline from a vertical source, it checks whether the entry
  step swaps the horizontal pair. If so, it transposes the values first, and
  adds the swap to the reported `pipeline` so that replaying it reproduces the
  result.

Code
: `_entry_step`, `_swaps_horizontal`, `_order_horizontal_for_pipeline` and
  `_report_horizontal_swap` in `geodetic_engine/geodesy/transformation.py`,
  and `_Pipeline.reads_declared_horizontal`. The call is in
  {meth}`Transformation.transform <geodetic_engine.geodesy.Transformation.transform>`.

Upstream
: None referenced.

Remove when
: PROJ strips the leftover `axisswap` itself. The block of functions above can
  then be deleted outright, together with its call in `Transformation.transform`.
  Nothing else depends on it.
  `test_vertical_source_reads_its_position_in_xy_order` in
  `tests/geodesy/test_axis_order.py` covers the behaviour. PROJ still leaves
  the swap, and the example above still returns `(58.5, 5.5, 57.087)`.

### `always_xy` leaves an engineering CRS in declared order

Symptom
: PROJ's `always_xy` never normalises an engineering CRS, whatever its axes.
  A plant grid declared (northing, easting) is read and written in that order
  while every other end of the pipeline is east-first, so a point given in
  this package's `xy` order lands hundreds of metres off. Nothing raises; the
  first point of a symmetric test set (`7000, 7000`) even agrees.

Cause
: PROJ's `mustAxisOrderBeSwitchedForVisualization` considers geographic,
  projected and derived projected CRSs only.

What the package does
: For an engineering end declared northing-first and used by anything other
  than Cartesian Grid Offsets, it adds the `axisswap` PROJ omits to the core
  of the pipeline and rebuilds it. Cartesian Grid Offsets (EPSG:9656) is left
  alone because PROJ renders it as an east-first affine and does not adapt an
  engineering end to it, so the `xy` values already are what the step
  consumes. A grid with no east/north pair at all (`EPSG:5800` declares north
  and west) keeps its declared order, which is what
  {attr}`~geodetic_engine.geodesy.CoordinateReferenceSystem.value_axis_order`
  reports for it. The rebuilt pipeline is what runs and what
  {attr}`~geodetic_engine.geodesy.TransformationResult.pipeline` reports, so
  replaying it reproduces the result from the caller's own values.

Code
: `_correct_engineering_axes` and `_add_engineering_swaps` in
  `geodetic_engine/geodesy/transformation.py`; the block comment above them
  is the full account.

Upstream
: None referenced.

Remove when
: PROJ normalises engineering CRSs under `always_xy`.
  `test_proj_still_leaves_engineering_axes_alone` in
  `tests/geodesy/test_engineering_axes.py` fails the day it does, at which
  point the swap must be removed rather than adapted, or it is applied twice.
  The test still passes.

### PROJ reads a Similarity transformation's ordinates in declared axis order

Symptom
: `EPSG:1035` (Astra Minas Grid to Campo Inchauspe / Argentina 2) returns
  `(4915661.95, 2590394.63)` for the grid point `(10000, 20000)`: northing
  first, under an `xy` label. Chained into the geographic CRS the same point
  lands in Paraguay, 1 500 km from the site. The same happens to plant grids
  in registers that state their origin easting-first.

Cause
: PROJ takes "Ordinate 1/2 of evaluation point in target CRS" (method 9621)
  and A0/B0 (method 9624) as the target CRS's first and second **declared**
  axes, then appends an `axisswap` to normalise a northing-first target.
  EPSG's own data for `EPSG:1035` is authored the other way: read in
  declared order the stated origin `(2610200.48, 4905282.73)` lies in
  Antarctica; read easting-first it lies at Comodoro Rivadavia, the
  operation's area of use. The two conventions coexist in published data.

What the package does
: For a Similarity or Affine parametric transformation whose evaluation point
  is stated in a northing-first projected CRS, it unprojects the point under
  both readings and keeps the one that lands inside the operation's area of
  use (the CRS's when the operation has none, allowing 1° of slack). When the
  ordinates turn out east-first, PROJ's appended `axisswap` -- which then
  transposes a result that was already `xy` -- is removed from the pipeline
  before it is rebuilt. When neither or both readings are plausible, the
  operation is refused with
  {class}`~geodetic_engine.geodesy.OperationNotAvailableError` rather than
  run under a guess. An evaluation point stated in an engineering CRS cannot
  be placed on the map, so PROJ's reading is kept there.

Code
: `_drop_spurious_ordinate_swap` and `_ordinate_convention` in
  `geodetic_engine/geodesy/transformation.py`.

Upstream
: None referenced. The convention question itself (whether EPSG methods
  9621/9624 refer to declared axes or to an easting-first frame) is open
  between EPSG's guidance and its data.

Remove when
: EPSG and PROJ agree on the convention and `EPSG:1035` is restated or read
  accordingly. `test_epsg_1035_states_its_evaluation_point_easting_first` in
  `tests/geodesy/test_engineering_axes.py` fails the day EPSG restates it.
  The origin is still stated easting-first and PROJ still reads it in
  declared order.

### PROJ gives a Helmert transformation a depth as a height

Symptom
: Between two compound CRSs, PROJ hands a Helmert transformation the third
  value as the target's vertical CRS states it. ED50 / UTM zone 31N + MSL
  depth to WGS 84 + MSL depth with `EPSG:1133` returns
  `(2.99835153, 59.53641593)` for a point 3 000 m down, and
  `(2.99834999, 59.53641540)` for the same point with an MSL height of
  −3 000 m: 10 cm apart. A depth in feet is read as a height in metres,
  which puts the same point 22 cm off.

Cause
: PROJ converts the height between the two vertical CRSs first, and
  transforms the position after, with `push v_3` and `pop v_3` around the
  Helmert steps so that the third value comes back as it was. In between,
  `cart` reads that value as a height above the ellipsoid in metres,
  whatever the vertical CRS says it is.

What the package does
: Between two CRSs that each have a horizontal part and a height, an
  operation requested with a height that is a depth, or is not in metres, is
  not applied by the candidate PROJ offers for the pair. It is applied
  between the horizontal CRSs, with the height beside it in metres and
  counted upwards, and the height is put back afterwards as it was
  ({ref}`horizontal-and-vertical-operations`). Several operations and stated
  ones are always applied that way. An unidentified candidate from
  {func}`~geodetic_engine.geodesy.available_operations`, passed as the
  operation, is still PROJ's pipeline as PROJ built it.

Code
: `_resolve`, `_heights_in_metres` and `_from_parts` in
  `geodetic_engine/geodesy/transformation.py`, and `_Pipeline.held`;
  `height_steps` and `metres_up` in `geodetic_engine/geodesy/_parts.py`.

Upstream
: None referenced.

Remove when
: PROJ gives the Helmert steps the height in metres and counted upwards.
  `test_proj_still_gives_a_helmert_transformation_a_depth_as_a_height` in
  `tests/geodesy/test_horizontal_and_vertical.py` fails the day it does.
  Applying operations part by part is not the workaround and stays; what can
  go is `_heights_in_metres`, the condition in `_resolve` that sends one
  named operation past PROJ's candidate. PROJ still reads the depth as a
  height.

### PROJ reads a geoid model at a position on any datum

Symptom
: Between a geographic CRS of three dimensions and a vertical CRS, PROJ
  offers the vertical CRS's geoid model whatever datum the geographic CRS is
  on, in a candidate that names the model and nothing else, and reads the
  model at the position as given. From ED50 with a height above its
  ellipsoid to EGM2008 height, `EPSG:3858` gives ED50 coordinates the height
  it gives the same numbers as WGS 84 coordinates. From WGS 84 with
  longitude counted from Paris, it reads the model at longitude 0 for a
  point 2.337° east of Greenwich: 52.913 m at 48.85° N for a height above
  the ellipsoid of 100 m, where the height is 55.378 m.

Cause
: PROJ builds the candidate from the model alone. It does not take the
  position to the model's datum to read the model, and does not report the
  candidate as a ballpark. To the compound CRS `EPSG:4326+3855`, from the
  same CRS counted from Paris, PROJ rotates the longitude first and gives
  55.378 m.

What the package does
: Takes a candidate that applies a vertical operation only where the
  position is on the datum the operation reads it on, followed through the
  candidate from the source CRS; a datum ensemble and a realisation of it
  are one there, as they are to PROJ. A request that leaves the position on
  another datum is refused, as it is with the model stated. The position is
  transformed to a CRS on the model's datum first, by an operation named for
  that.

Code
: `_reads_positions_on_their_datum` and `_from_transformer_group` in
  `geodetic_engine/geodesy/transformation.py`; `position_datum` in
  `geodetic_engine/geodesy/_parts.py`.

Upstream
: None referenced.

Remove when
: `test_proj_still_reads_a_geoid_model_at_a_position_on_any_datum` in
  `tests/geodesy/test_horizontal_and_vertical.py` fails because PROJ offers
  the model with a transformation to its datum, or not at all. PROJ still
  offers it alone.

### PROJ turns a datum ensemble into a datum

Symptom
: After a CRS on a datum ensemble has been given as PROJJSON, `EPSG:4258`
  and every other CRS PROJ builds on that ensemble has a datum in the
  ensemble's place: "European Terrestrial Reference System 1989", a geodetic
  reference frame without realisations, where it had "European Terrestrial
  Reference System 1989 ensemble". An operation stated between CRSs that
  still have the ensemble was then refused as an unrequested datum change,
  and an operation published on a realisation would not be applied to a CRS
  on the ensemble. Which of two requests came first decided it, in one
  process, until the search path was set again.

Cause
: PROJ keeps the datums and the ensembles it has built from the registry,
  each under its code. Identifying a CRS, comparing two with `==` and
  writing one as WKT1 all turn an ensemble into a datum, and where PROJ has
  not yet built that ensemble from the registry, the datum is kept under the
  ensemble's code. A CRS built from the registry afterwards is given it. A
  CRS read from PROJJSON has an ensemble PROJ did not build from the
  registry, so identifying it is enough: `CRS.from_json(...)`,
  `to_authority()`, then `CRS.from_epsg(4258)`.

What the package does
: Reads a datum that is no ensemble as the ensemble the registry defines,
  on evidence. A datum PROJ built from the registry states the ensemble's
  identifier, and the registry, asked for that identifier, still answers
  with the ensemble and its realisations; it is believed where the ellipsoid
  is the datum's own. A datum without an identifier, as a CRS has it once it
  has been through WKT, is read as the ensemble the registry lists under its
  name where its CRS is equivalent to a geographic CRS registered on that
  ensemble. That is the comparison a CRS from WKT1, which cannot state an
  ensemble, was already held to; the name only proposes the ensemble, as
  PROJ's identification of the CRS proposes one.

Code
: `_datum`, `_ensemble_under` and `_ensemble_named` in
  `geodetic_engine/geodesy/_parts.py`.

Upstream
: None referenced.

Remove when
: `test_proj_still_turns_a_datum_ensemble_into_a_datum` in
  `tests/geodesy/test_parts.py` fails because PROJ builds `EPSG:4937` on the
  ensemble whatever was identified before. `_ensemble_under` and the reading
  of the registered CRS's datum through it can then go. `_ensemble_named`
  also serves a CRS from WKT1 that PROJ identifies as another, and stays.
  PROJ still turns the ensemble into a datum.

### A bound CRS looked up by code comes back unbound

Symptom
: `CRS.from_authority` on a CRS stored as `BOUNDCRS` WKT returns the base CRS
  with `is_bound == False` and no transformation. Naming it would be refused as
  an ambiguous datum change, even though the CRS defines its operation.

Cause
: PROJ discards the `BOUNDCRS` wrapper when building a CRS from a code. It
  still uses the binding for operation selection.

What the package does
: Reads the stored `text_definition` back out of `proj.db` and rebuilds the
  bound CRS from it, by code first and then by name. Only `BOUNDCRS` rows are
  read, once per PROJ data directory. This is the only direct read of `proj.db`
  at runtime.

Code
: `_rebound` in `geodetic_engine/geodesy/crs.py`; `bound_definition` and
  `bound_definition_by_name` in `geodetic_engine/_referencing/database.py`.

Upstream
: None referenced.

Remove when
: `tests/geodesy/test_bound_from_database.py` fails because PROJ keeps the
  wrapper. It still discards it.

### A bound CRS cannot carry a concatenated operation

Symptom
: A register's bound CRS over a chain, such as `EPSG:8047` (two Helmerts
  through ED87), cannot be written as a `BOUNDCRS`.

Cause
: A `BOUNDCRS` holds exactly one `ABRIDGEDTRANSFORMATION`. This is a limit of
  the WKT2 model, not a PROJ bug.

What the package does
: Composes the Helmert steps into one
  ({func}`~geodetic_engine.geodesy.utils.collapse_concatenated`), then checks
  the result against PROJ's evaluation of the chain over the area of use to
  1 mm. A chain that does not compose is skipped with a reason, never
  approximated. See {doc}`/background/bound-crs`.

Code
: `geodetic_engine/_referencing/helmert.py`, used by
  `geodetic_engine/projdb/bound.py`, `geodetic_engine/osdudb/bound.py` and
  `geodetic_engine/persistablereference/reference.py`.

Upstream
: Not a defect. None referenced.

Remove when
: Permanent, unless the bound CRS model gains support for chains. A
  `BoundCRS` over `EPSG:8047` is still refused.

### A parts-per-billion scale is exported unconverted in a bound CRS

Symptom
: A bound CRS whose transformation gives its scale difference in ppb (most
  recent ITRF/ETRF transformations) is exported with the literal value. On
  reading it back, `0.33` ppb becomes a scale factor, and positions are
  kilometres out.

Cause
: PROJ converts to the abridged transformation's fixed units only from the
  units it expects. A ppb scale is written unchanged.

What the package does
: Restates every scale difference in ppm before embedding
  ({func}`~geodetic_engine.geodesy.utils.scale_in_parts_per_million`).

Code
: `geodetic_engine/_referencing/abridged.py`.

Upstream
: None referenced.

Remove when
: A `BoundCRS` built over `EPSG:10586` exports and re-reads with the correct
  scale. The scale is still written as `2.25`.

### Exporting an inverted datum step reverses it silently

Symptom
: When PROJ applies a Helmert backwards, it marks the step with an authority of
  `INVERSE(EPSG)`. WKT2 and PROJJSON cannot express that, so re-reading the
  export gives the *forward* operation: the datum shift with its sign reversed.

Cause
: No "apply backwards" flag exists in the export formats. PROJ keeps the
  forward parameters.

What the package does
: Detects inverted datum steps (`has_inverted_step` in
  `geodetic_engine/_referencing/projjson.py`). In that case
  {meth}`AppliedOperation.to_wkt <geodetic_engine.geodesy.AppliedOperation.to_wkt>`
  and {meth}`OperationCandidate.to_wkt <geodetic_engine.geodesy.OperationCandidate.to_wkt>`
  return None, `to_persistable_reference` refuses, and chain collapse refuses.
  When reading ESRI chains, a reversed Helmert is written out as the forward
  Helmert of its exact inverse.

Code
: `geodetic_engine/_referencing/projjson.py`,
  `geodetic_engine/geodesy/operation.py`,
  `geodetic_engine/persistablereference/emit.py`,
  `_reversed` in `geodetic_engine/persistablereference/reference.py`.

Upstream
: [OSGeo/PROJ#4866](https://github.com/OSGeo/PROJ/issues/4866).

Remove when
: PROJ exports an inverted step in a form that reads back inverted. The
  issue's own example, `EPSG:4837`, still re-imports from PROJJSON about
  176 m off.

### EPSG's reversible polynomial is not implemented

Symptom
: EPSG method 9651, "Reversible polynomial of degree 4", used for example by
  ED50 to ED87 (1), `EPSG:15753`, cannot be built by PROJ.

Cause
: PROJ implements no EPSG polynomial method.

What the package does
: When reading an ESRI `Reversible_polynomial_of_degree_4`, it states the
  series as PROJ's `horner` operation. This reproduces EPSG's worked example.

Code
: `_polynomial_method` in `geodetic_engine/persistablereference/reference.py`.

Upstream
: [OSGeo/PROJ#4867](https://github.com/OSGeo/PROJ/issues/4867).

Remove when
: PROJ implements method 9651. `CoordinateOperation.from_epsg(15753)` still
  fails with "coordinate operation not found".

### A grid is reported missing when PROJ reads a renamed copy

Symptom
: `EPSG:15851` cites `conus.las`/`conus.los`, which PROJ no longer ships.
  PROJ reads `us_noaa_conus.tif` instead, but reports the published names as
  unavailable. Believing that would refuse a transformation that runs
  correctly. The opposite failure exists too: PROJ keeps opened grids in
  memory, so a pipeline compiled while `us_noaa_conus.tif` was present still
  compiles once it is gone and fails at the first coordinate; and an
  operation stated outright (an OSDU payload) whose grid is absent fails to
  build with "Bad step definition", which says nothing about a grid.

Cause
: PROJ's grid availability is reported for the name the authority published,
  not for the file `grid_alternatives` substitutes, and compiling a pipeline
  is not proof that its files are on disk.

What the package does
: Reads the `grids=` of the compiled pipeline -- the complete statement of
  what will be read -- and checks each file on disk, across PROJ's search
  path and the user-writable directory. Every file present: the registry's
  "missing" names are taken as satisfied. Any file absent: it is reported
  under PROJ's own name in
  {class}`~geodetic_engine.geodesy.MissingGridError`, at construction. A
  stated operation PROJ cannot build for want of a file is refused the same
  way, naming the grids its definition cites. With PROJ's network access
  enabled a file may be fetched on demand, so its absence is then not held
  against it. The catalog does not ask PROJ about a registered operation
  either: `OperationEntry.grids()` and the `grids_available` filter map each
  name the database states to PROJ's file through `grid_alternatives`, and
  look for that file on disk the same way.

Code
: `_confirm_installed`, `_installed_grid` and `_stated_transformer` in
  `geodetic_engine/geodesy/transformation.py`; `usages` and `availability`
  in `geodetic_engine/catalog/_grids.py`.

Upstream
: None referenced.

Remove when
: PROJ reports availability for the substituted file and refuses to compile a
  step whose file is gone. `test_a_superseded_grid_filename_is_not_reported_missing`
  and the three `*_names_its_missing_grid` tests in
  `tests/geodesy/test_rules.py` cover both directions, and
  `test_grids_available_is_whether_geodesy_can_build_the_operation` in
  `tests/catalog/test_operations.py` the catalog. `conus.las` and
  `conus.los` are still reported unavailable, and a compiled pipeline still
  outlives its grid file.

### PROJ reads no ESRI `GEOGTRAN`, and writes none

Symptom
: PROJ parses ESRI WKT for CRSs, but not the `GEOGTRAN` element that states a
  transformation. It will not write a transformation as ESRI WKT, and for a
  bound CRS its ESRI WKT output silently drops the datum shift.

What the package does
: Parses and writes ESRI WKT itself, translating method and parameter names and
  units through fixed tables. Anything that cannot be stated exactly is
  refused ({doc}`/persistable-reference/usage`).

Code
: `geodetic_engine/persistablereference/esriwkt.py`,
  `geodetic_engine/persistablereference/methods.py`,
  `geodetic_engine/persistablereference/emit.py`.

Upstream
: Not a defect. None referenced.

Remove when
: Permanent. PROJ still neither reads nor writes a `GEOGTRAN`.

### PROJJSON drops nested identifiers and unit codes

Symptom
: A CRS's PROJJSON export omits the codes of its datum, ellipsoid and prime
  meridian, and gives units by name and factor with no code.

What the package does
: When importing OSDU records, reads nested codes from the pyproj sub-objects,
  and matches units against the `unit_of_measure` table. A unit that cannot be
  matched is refused, not guessed.

Code
: `geodetic_engine/osdudb/definition.py` (`identifier_of`, `UnitResolver`).

Upstream
: None referenced.

Remove when
: PROJJSON export includes these identifiers. They are still omitted.

### pyproj reports an engineering CRS as a plain CRS

Symptom
: {func}`pyproj.database.query_crs_info` gives an engineering CRS such as
  `EPSG:5800` the type `PJType.CRS`, and asked for
  `pj_types=PJType.ENGINEERING_CRS` it returns nothing.

Cause
: PROJ's CRS search maps the types it knows to `PJ_TYPE_*` values and leaves
  every other one, engineering included, as the generic `PJ_TYPE_CRS`.

What the package does
: {func}`geodetic_engine.catalog.crs` reads each CRS's kind from `proj.db`'s
  `crs_view`, so `kind="engineering"` finds them, and filters kinds itself
  rather than through pyproj.

Code
: `geodetic_engine/catalog/_crs.py` (`_KINDS`, `structures`).

Upstream
: None referenced.

Remove when
: `query_crs_info(pj_types=PJType.ENGINEERING_CRS)` returns the engineering
  CRSs. It returns none.

### The CRS search lists a CRS once per usage

Symptom
: {func}`pyproj.database.query_crs_info` returns a CRS with several usages,
  such as `EPSG:25832`, once for each, so a count of its results counts
  usages, not CRSs.

Cause
: PROJ joins each CRS with its usages and returns every row.

What the package does
: {func}`geodetic_engine.catalog.crs` lists each CRS once, with every area of
  use in {attr}`~geodetic_engine.catalog.LocatedEntry.areas_of_use`, the one
  PROJ reports first as `area_of_use`. An area of interest selects a CRS when
  any of its usages qualifies, as in PROJ.

Code
: `geodetic_engine/catalog/_crs.py` (`entries`).

Upstream
: None referenced.

Remove when
: Permanent; PROJ returns one row per usage by design.

### Build configuration

`-DEMBED_RESOURCE_FILES=OFF`
: With `proj.db` embedded in `libproj`, PROJ can ignore a custom database on
  disk. `.devcontainer/install-proj.sh` builds PROJ without embedding.

pyproj built from source
: PyPI wheels bundle their own PROJ, which would replace the pinned version
  silently. `pyproject.toml` sets `no-binary-package = ["pyproj"]`, and the
  image sets `PROJ_WHEEL=false`. `tests/test_environment.py` checks this.

## PROJ data

### Missing `grid_alternatives` mapping for the 1′ EGM2008 geoid

Symptom
: `EPSG:3859` / `EPSG:9618` (WGS 84 to EGM2008 height, 1′ grid) report their
  grid as missing even when `us_nga_egm2008_1.tif` is installed.

Cause
: PROJ's `proj.db` has a `grid_alternatives` row for the 2.5′ variant only.

What the package does
: `scripts/patch-grid-alternatives.sh` adds the row
  `Und_min1x1_egm2008_isw=82_WGS84_TideFree → us_nga_egm2008_1.tif` (and its
  `.gz` twin, plus `NNTrans2018B.gtx → no_kv_HREF2018B_NN54_NN2000.tif`) to a
  database **under the repository**: it runs as the last step of
  `scripts/build-projdb.sh` on `build/proj.db`, and
  `.devcontainer/link-local-grids.sh --patched-copy` writes a patched copy of
  the stock database to `local/proj-data/proj.db`, the database the
  devcontainer reads first. The installed `proj.db` is never modified;
  `tests/test_environment.py` fails if it is. The patch is idempotent and
  leaves an existing row untouched.

Upstream
: None referenced.

Remove when
: `SELECT * FROM grid_alternatives WHERE original_grid_name='Und_min1x1_egm2008_isw=82_WGS84_TideFree'`
  returns a row in a stock PROJ database. Each entry in the script states why it
  is still needed. None of the three rows is there yet, and every grid name
  is still cited by a current operation.


## OSDU catalogue

### No WKT for bound CRSs

OSDU bound CRSs are assembled with pyproj from their parts, so the embedded
transformation is one this package has checked
({doc}`/user-guide/osdudb`).

### Bound CRS extent has no code

OSDU gives the extent as the intersection of the CRS and transformation
extents, with no code. It is recorded under the importing authority, not
dropped.

## ESRI WKT

### `Bursa_Wolf` read as Coordinate Frame

ESRI documents the Coordinate Frame and Bursa-Wolf methods as the same in its
Projection Engine (ArcSDE 10.0 SDK), so both map to EPSG method 9607.

## Known issues not worked around

### Projected CRSs with south or west axes keep their declared order

`EPSG:5513` (S-JTSK / Krovak) and `EPSG:2065` declare axes pointing south
and west, and the engineering `EPSG:5800` declares north and west. PROJ's
`always_xy` leaves such axes alone, and so does this package: values go in
and come out in the declared order, while `coordinate_order` still says
`"xy"` -- which this package defines as easting-first *wherever there is an
easting to put first*. `value_axis_abbreviations` reports the order actually
used (`('X', 'Y')`), so read it for these CRSs.

### A Similarity transformation into a northing-first engineering CRS

The ordinate-convention check above needs to place the evaluation point on
the map, which an engineering CRS cannot do. An operation defined *into* a
northing-first plant grid (rare: EPSG's are all defined out of the grid) is
read as PROJ reads it, ordinates in declared order. State such an operation
out of the grid instead, or with the grid declared east-first.

### Area of use is not enforced

An operation is applied wherever PROJ can compute it. Check points against the
operation's `area_of_use` yourself
({doc}`/user-guide/geodesy/choosing-operations`).

### Deprecated operations cannot be listed by PROJ

PROJ's operation search always excludes deprecated EPSG operations, so
{func}`~geodetic_engine.geodesy.available_operations` has no option to include
them. {func}`catalog.operations(deprecated=True) <geodetic_engine.catalog.operations>`
lists them from the database, and a deprecated operation can still be named
explicitly by code.
