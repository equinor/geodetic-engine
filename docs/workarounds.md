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
| [pyproj reads and writes radians as degrees](#pyproj-reads-and-writes-radians-as-degrees) | Scales a radian end's values so that pyproj's conversion cancels; `ENU` writes radians as a number |
| [PROJ maps both edges of a projection to one side](#proj-maps-both-edges-of-a-projection-to-one-side) | Probes just inside the seam and keeps each part on its own side |
| [A bound CRS looked up by code comes back unbound](#a-bound-crs-looked-up-by-code-comes-back-unbound) | Rebuilds the bound CRS from its stored definition |
| [A bound CRS cannot carry a concatenated operation](#a-bound-crs-cannot-carry-a-concatenated-operation) | Collapses a chain of Helmert steps into one, checked to 1 mm |
| [A parts-per-billion scale is exported unconverted in a bound CRS](#a-parts-per-billion-scale-is-exported-unconverted-in-a-bound-crs) | Restates every scale in ppm before embedding |
| [Exporting an inverted datum step reverses it silently](#exporting-an-inverted-datum-step-reverses-it-silently) | Detects inverted steps and returns no export for them |
| [EPSG's reversible polynomial is not implemented](#epsgs-reversible-polynomial-is-not-implemented) | Restates the series as PROJ's `horner` operation |
| [A grid is reported missing when PROJ reads a renamed copy](#a-grid-is-reported-missing-when-proj-reads-a-renamed-copy) | Checks the grid files the compiled pipeline will read |
| [PROJ reads no ESRI `GEOGTRAN`, and writes none](#proj-reads-no-esri-geogtran-and-writes-none) | Parses and writes ESRI WKT itself |
| [PROJ writes a bound CRS's ESRI WKT as its base CRS alone](#proj-writes-a-bound-crss-esri-wkt-as-its-base-crs-alone) | Refuses ESRI WKT for a bound CRS |
| [An `AUTHORITY` can change the CRS PROJ reads from ESRI WKT](#an-authority-can-change-the-crs-proj-reads-from-esri-wkt) | Adds the `AUTHORITY` only when the CRS reads back the same |
| [pyproj finds a chain with an inverted step unequal to itself](#pyproj-finds-a-chain-with-an-inverted-step-unequal-to-itself) | Compares operations with `is_exact_same`, or not at all when looked up by code |
| [PROJJSON drops nested identifiers and unit codes](#projjson-drops-nested-identifiers-and-unit-codes) | Reads the codes from pyproj's sub-objects instead |
| [pyproj reports an engineering CRS as a plain CRS](#pyproj-reports-an-engineering-crs-as-a-plain-crs) | Reads each CRS's kind from `proj.db` |
| [The CRS search lists a CRS once per usage](#the-crs-search-lists-a-crs-once-per-usage) | Lists each CRS once, with every area of use |
| [A datum ensemble is read slowly once its members have lost their ids](#a-datum-ensemble-is-read-slowly-once-its-members-have-lost-their-ids) | Builds a wellhead's projection on a geographic CRS that states them |
| [PROJ flattens registered datum chains and drops endpoint IDs](#proj-flattens-registered-datum-chains-and-drops-endpoint-ids) | Recovers unique chains from `proj.db` and resolves endpoint IDs from the CRSs |
| [pyproj does not expose a projection's compiled cylinder radius](#pyproj-does-not-expose-a-projections-compiled-cylinder-radius) | Computes PROJ's cylindrical half-turn width per EPSG method before refining |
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
| [An identified CRS can turn a datum ensemble into a datum](#an-identified-crs-can-turn-a-datum-ensemble-into-a-datum) | Build a CRS on the ensemble before identifying one |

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
: Before running a pipeline from a vertical source, it checks whether the
  first step that runs and touches the horizontal pair swaps it. If so, it
  transposes the values first, and adds the swap to the reported `pipeline`
  so that replaying it reproduces the result. A step PROJ leaves out in the
  direction the pipeline runs (`omit_fwd`, `omit_inv`) does not count, and
  nor does one that only holds or restores the height.

Code
: `_steps_as_run`, `_swaps_horizontal`, `_order_horizontal_for_pipeline` and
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

### pyproj reads and writes radians as degrees

Symptom
: A geographic CRS whose axes are in radians gets values in degrees. WGS 84
  in radians, transformed from `EPSG:4326`, gave `(2.0, 60.0)` for
  `(2.0, 60.0)` rather than `(0.0349066, 1.0471976)`. Radians given as input
  were read as degrees: `(0.0349066, 1.0471976)` in it, transformed to
  `EPSG:32631`, landed at `(169965.8, 115903.1)` rather than
  `(444223.7, 6651832.7)`. Nothing was raised, and the reported pipeline was
  correct. A well trajectory placed by `ENU`, which runs a pipeline of its
  own, would likewise get degrees in such a CRS.

Cause
: Unless it is told the values are in radians, pyproj's
  `Transformer.transform` converts degrees to radians before PROJ at a
  pipeline end that reads radians, and radians to degrees after an end that
  writes them. A geographic CRS in degrees or grads meets PROJ through a
  `unitconvert` step, so neither applies. A geographic CRS in radians needs no
  `unitconvert`, so its values are converted. Passing `radians=True` instead
  converts an end in degrees, so neither setting suits every pair. pyproj goes
  by the unit PROJ reports for each end, not by the pipeline's text: one
  ending in `+inv +proj=cart` or `xy_out=rad` reports radians, one ending in
  an `xy_out` given as a number does not.

What the package does
: {class}`~geodetic_engine.geodesy.Transformation` reads from each CRS's
  axes whether it is a geographic CRS in radians. Before the pipeline runs,
  it converts the longitude and latitude of a source in radians to degrees,
  which pyproj converts back. After the run, it converts those of a target in
  radians back to radians. A chain run leg by leg gets the same conversions at
  each junction, in both directions, so they cancel. So does a pipeline that
  passes values through unchanged between two CRSs in radians. Every method
  of `Transformation` that transforms points runs through this. The reported
  `pipeline` is left as PROJ builds it, so replaying it through pyproj meets
  the same conversion. Pass `radians=True` where no end of the pipeline is in
  degrees. Where one is, keep the default and convert the values at the
  radian end by hand. The `ENU` placement of `welltrajectory` runs its own
  pipeline from the topocentric frame and converts its result to the
  geographic CRS's own unit inside it: degrees and grads by name, any other
  unit, radians included, as its size in radians (`xy_out=1.0`), which pyproj
  passes through either way. So that pipeline, recorded in
  {attr}`~geodetic_engine.welltrajectory.WellTrajectory.pipelines`, gives what
  the next one reads.

Code
: `_in_radians` and `Transformation._execute` in
  `geodetic_engine/geodesy/transformation.py`; `_NAMED_UNITS` and `_unit` in
  `geodetic_engine/welltrajectory/methods/enu.py`.

Upstream
: None referenced. pyproj documents the conversion: `radians` defaults to
  false.

Remove when
: pyproj can transform without converting either end. The scaling in
  `_execute` and `_in_radians` can then be deleted, and `ENU` can write
  radians by name.
  `test_a_geographic_crs_in_radians_reads_and_writes_radians` and
  `test_a_chain_into_a_crs_in_radians_writes_radians` in
  `tests/geodesy/test_rules.py` cover the behaviour, and
  `test_a_geographic_crs_in_radians_gets_radians` and
  `test_the_pipelines_replay_the_placement` in
  `tests/welltrajectory/test_methods.py` the placement's. pyproj still
  converts.

### PROJ maps both edges of a projection to one side

Symptom
: Projecting `LINESTRING (190 50, 210 50)` from EPSG:4807 to Mercator on
  NTF (Paris) draws a line across the map instead of two short segments.

Cause
: PROJ can normalize both exact endpoints to the same longitude during a
  meridian rotation. Even when the source and target share the Paris prime
  meridian, both -200 and +200 grads project to the western edge.

What the package does
: Probes just inside both edges. If they project to opposite sides, it
  places the cut endpoints just inside their respective edges too.

Code
: `_projection_window` and `_projection_seam` in `geodetic_engine/geodesy/_esri.py`,
  shared by scalar and batch transformations.

Upstream
: None referenced.

Remove when
: PROJ preserves distinct sides at exact seam longitudes after meridian
  rotations. Check `test_projection_seam_on_shared_paris_meridian` and
  `test_exact_seam_endpoints_stay_on_their_side` in
  `tests/geodesy/test_geometry_codecs.py` without the inset.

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
  bound CRS from it, by the code the CRS was looked up by. A CRS given without
  a code, such as WKT or a `pyproj.CRS`, goes by its identified code and then
  by its name. Only `BOUNDCRS` rows are read, once per PROJ data directory.
  This is the only direct read of `proj.db` at runtime.

Code
: `_rebound` in `geodetic_engine/geodesy/crs.py`; `CrsEntry._raw_crs` and
  `_text_definition` in `geodetic_engine/catalog/_crs.py`; `bound_definition`
  and `bound_definition_by_name` in `geodetic_engine/_referencing/database.py`.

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
  return None, {meth}`Operation.to_wkt <geodetic_engine.geodesy.Operation.to_wkt>`
  raises for every version but Esri's own, `to_persistable_reference` refuses,
  and chain collapse refuses. Esri's `GEOGTRAN` for the step's code is not
  written for it.
  When reading ESRI chains, a reversed Helmert is written out as the forward
  Helmert of its exact inverse.

Code
: `geodetic_engine/_referencing/projjson.py`,
  `geodetic_engine/geodesy/operation.py`,
  `operation_wkt` in `geodetic_engine/geodesy/_wkt.py`,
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
  correctly. A CRS bound by such an operation states the published names
  itself, and PROJ then reports every candidate through it as one it cannot
  build. The opposite failure exists too: PROJ keeps opened grids in
  memory, so a pipeline compiled while `us_noaa_conus.tif` was present still
  compiles once it is gone and fails at the first coordinate; and an
  operation stated outright (an OSDU payload) whose grid is absent fails to
  build with "Bad step definition", which says nothing about a grid.

Cause
: PROJ's grid availability is reported for the name the authority published,
  not for the file `grid_alternatives` substitutes, and compiling a pipeline
  is not proof that its files are on disk.

What the package does
: Reads the `grids=` of the pipeline, the `nadgrids=` and `geoidgrids=` any
  step may name, the `file=` of a triangulation and the `model=` of a
  deformation model -- the complete statement of what will be read -- and
  checks each file on disk, across PROJ's search path and the user-writable
  directory, under the name given and then under the other name
  `grid_alternatives` gives it, as PROJ does; or where PROJ opens a path as
  given, there. Each step is read as PROJ builds it, with the parameters its
  pipeline states for every step where it states none of its own, and only
  where it runs, in the order it runs. A grid PROJ does without (`@`) is
  reported where it is installed, or where PROJ may fetch it and
  `grid_alternatives` gives a direct download, and otherwise not, nor held
  against the pipeline. The grids of each part of a deformation model are
  read from its master file and required like it: PROJ opens one only at a
  point that falls in it, and fails there. A part that displaces nothing is
  skipped, as PROJ skips it without opening its grid. The pipeline is read
  from PROJ's export of it, which keeps a file name with a space in its
  quotes; PROJ's description of what it built does not. Those files are the
  grids reported, by a
  transformation, a result and a candidate of
  {func}`~geodetic_engine.geodesy.available_operations` alike, under the
  names PROJ reads them by. Any file absent: it is named in
  {class}`~geodetic_engine.geodesy.MissingGridError`, at construction. An
  operation PROJ cannot build for want of a file, stated outright or asked
  for by code or name, is refused the same way, naming the files its own
  pipeline would read. With PROJ's network access enabled a file PROJ looks
  for by name may be fetched on demand, so its absence is then not held
  against a pipeline PROJ could not have built without it. The part of a
  deformation model, which PROJ opens only at a point in it, is held to a
  download `grid_alternatives` gives. A candidate PROJ reports it cannot build
  though every file it reads is installed, as with a bound CRS carrying
  `EPSG:15851`, is built by the names of its files: asked for outright where
  it is the only one, otherwise with the operation of the bound CRS restated
  as the pipeline PROJ runs for it. It is then listed as usable and accepted
  as `operation=`, and applied where both CRSs declare their operation. The
  catalog does not ask PROJ about a registered operation either:
  `OperationEntry.grids()` and the `grids_available` filter map each name the
  database states to PROJ's file through `grid_alternatives`, and look for
  that file on disk the same way.

Code
: `_grids_read`, `_files_read`, `_installed_grid`, `_otherwise_offered`,
  `_built_by_file_name` and `_naming_proj_files` in
  `geodetic_engine/geodesy/transformation.py`; `exported` and
  `steps_as_built` in `geodetic_engine/geodesy/_pipeline_opt.py`;
  `other_grid_file_name` and `grid_download` in
  `geodetic_engine/_referencing/database.py`; `usages`
  and `availability` in `geodetic_engine/catalog/_grids.py`.

Upstream
: None referenced.

Remove when
: PROJ reports availability for the substituted file and refuses to compile a
  step whose file is gone. `test_a_superseded_grid_filename_is_not_reported_missing`,
  `test_a_candidate_withheld_over_a_published_grid_name_is_usable`,
  `test_multi_candidate_bound_crs_with_renamed_grid_recovers_all_usable`
  and the `*_names_its_missing_grid` tests in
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
  {meth}`Operation.to_wkt("WKT1_ESRI") <geodetic_engine.geodesy.Operation.to_wkt>`
  writes the `GEOGTRAN` a persistableReference would carry, where pyproj's
  `CoordinateOperation.to_wkt("WKT1_ESRI")` returns None.

Code
: `geodetic_engine/persistablereference/esriwkt.py`,
  `geodetic_engine/persistablereference/methods.py`,
  `geodetic_engine/persistablereference/emit.py`,
  `operation_wkt` in `geodetic_engine/geodesy/_wkt.py`.

Upstream
: Not a defect. None referenced.

Remove when
: Permanent. PROJ still neither reads nor writes a `GEOGTRAN`.

### PROJ writes a bound CRS's ESRI WKT as its base CRS alone

Symptom
: `CRS.to_wkt("WKT1_ESRI")` of a bound CRS, such as `EPSG:23029` bound by
  `EPSG:1612`, writes the `PROJCS` of the base CRS without the transformation,
  and says nothing. Read back, the CRS is not bound, so the datum shift it
  settled is a choice again.

Cause
: ESRI WKT 1 has no element binding a CRS to a transformation: Esri states a
  `GEOGTRAN` on its own. PROJ writes the part it can state.

What the package does
: {meth}`CoordinateReferenceSystem.to_wkt <geodetic_engine.geodesy.CoordinateReferenceSystem.to_wkt>`
  refuses `WKT1_ESRI` for a bound CRS with
  {class}`~geodetic_engine.geodesy.UnsupportedEsriObjectError`, and names
  what can be exported instead: the CRS and the transformation each, or the
  pair's persistableReference. It refuses `WKT1_ESRI_PE` and `WKT2_ESRI_PE`
  too, as Esri's data defines no WKT for a bound CRS.

Code
: `crs_wkt` in `geodetic_engine/geodesy/_wkt.py`.

Upstream
: None referenced.

Remove when
: Permanent while ESRI WKT has no bound CRS. PROJ still writes the base CRS
  alone.

### An `AUTHORITY` can change the CRS PROJ reads from ESRI WKT

Symptom
: PROJ writes a CRS's ESRI WKT without an `AUTHORITY`, and the OSDU catalogue
  ends each persistableReference's WKT with one. With
  `AUTHORITY["EPSG",8352]` added, PROJ reads S-JTSK [JTSK03] / Krovak's ESRI
  WKT with its axes east and north, not south and west as the WKT states, so
  coordinates come back swapped.

Cause
: Reading ESRI WKT, PROJ takes the `AUTHORITY` as the CRS's id, and for a few
  CRSs takes the coordinate system registered under it as well.

What the package does
: {func}`~geodetic_engine.persistablereference.to_persistable_reference` adds
  the `AUTHORITY` only when PROJ reads the WKT as the same CRS with it, and
  otherwise writes the WKT without it. Only the axis order of a geographic CRS
  may change, since its ESRI WKT states none. Each answer is kept per
  database PROJ reads.

Code
: `_identified` and `_reads_alike` in
  `geodetic_engine/persistablereference/emit.py`.

Upstream
: None referenced.

Remove when
: `test_an_authority_that_would_change_the_crs_read_back_is_not_written` in
  `tests/persistablereference/test_emit.py` fails because the `AUTHORITY` is
  written. PROJ still reads `EPSG:8352` back east and north.

### pyproj finds a chain with an inverted step unequal to itself

Symptom
: `CoordinateOperation.from_epsg(7811) == CoordinateOperation.from_epsg(7811)`
  is `False`, and so is `chain == chain`, for 31 of EPSG's 286 concatenated
  operations, such as `EPSG:4837`, and one of PROJ's: each applies a step
  inverted.
  {meth}`Operation.to_wkt <geodetic_engine.geodesy.Operation.to_wkt>`
  compared the operation with the one registered under its code, so it
  refused Esri's `GEOGTRAN` of `EPSG:7811` and gave "not the operation
  registered" where Esri defines none (#88).

Cause
: pyproj's `==` reads the right-hand side back from its PROJJSON first, as
  it does for a string. PROJ reads an inverted step from PROJJSON as a
  transformation of its own, which it does not take for the inverted one:
  the step's PROJJSON is equivalent to the step, but not the other way round.

What the package does
: An operation looked up by the code it states is the registered one, and is
  not compared. One stated outright is compared with `is_exact_same`, PROJ's
  strict comparison, which reads nothing back, or with `==`. A chain read back
  from its PROJJSON is still refused, rightly: its step is applied forward
  (see [Exporting an inverted datum step reverses it
  silently](#exporting-an-inverted-datum-step-reverses-it-silently)).

Code
: `_operation_named` in `geodetic_engine/geodesy/_wkt.py`.

Upstream
: None referenced.

Remove when
: `test_a_chain_with_an_inverted_step_is_the_one_registered_under_its_code`
  in `tests/geodesy/test_to_wkt.py` fails because `EPSG:7811` is `==` to
  itself. It still is not, with pyproj 3.8.0 and PROJ 9.9.0. The other
  comparison of operations, of projected CRSs' conversions in
  `geodetic_engine/bingrid/conversion.py`, is not affected: none of the
  12,019 projected CRSs' conversions is unequal to itself.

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

### A datum ensemble is read slowly once its members have lost their ids

Symptom
: PROJ takes 10 ms to read a projected CRS built on WGS 84 from PROJJSON, and
  80 ms to read one built on ETRS89, against under 1 ms for one on a datum
  that is no ensemble, such as ED50. Every `Transformer` built from or to
  such a CRS takes as long again. The `AzimuthalEquidistant` well trajectory
  method builds one projection, and one transformation from it, for each
  wellhead.

Cause
: PROJ reads each member of a PROJJSON datum ensemble from the database by
  its `id`, and searches every datum by name for a member that states none
  (`JSONParser::buildDatumEnsemble`). pyproj's `CRS.to_2d()` and
  `CRS.geodetic_crs` rebuild the CRS they return from WKT, which states no
  member ids, so the PROJJSON of a CRS that has been through either names
  its members without them. pyproj builds a `Transformer` from the text each
  CRS was built from, not from the CRS itself, so PROJ reads the ensemble
  again for every transformation.

What the package does
: `AzimuthalEquidistant` builds its projection on the geographic CRS read
  back from its own PROJJSON. PROJ exports the members it found with their
  ids, so the projection's definition states them, and PROJ reads it, and
  resolves transformations from it, without the search. The PROJJSON PROJ
  exports is kept for each geographic CRS and database, so the search is
  made once. The projection is the same CRS either way, with the same
  PROJJSON and WKT.

Code
: `_base` in
  `geodetic_engine/welltrajectory/methods/azimuthal_equidistant.py`.

Upstream
: None referenced.

Remove when
: `pyproj.crs.ProjectedCRS` builds a projection on
  `CRS("EPSG:4258").to_2d()` as fast as on that CRS read back with
  `CRS.from_json(crs.to_json())`. `local_crs()` can then build on the
  frame's geographic CRS as it is.
  `test_the_azimuthal_projection_names_no_ensemble_member_without_its_id` in
  `tests/welltrajectory/test_methods.py` covers what the workaround does.
  The first still takes 80 ms and the second under 1 ms.

### PROJ flattens registered datum chains and drops endpoint IDs

Symptom
: Between projected CRSs whose datum change is a registered concatenated
  operation (such as `EPSG:27573` to `EPSG:4326`, which uses `EPSG:8094`, or
  `EPSG:3107` to `EPSG:9057`, which uses `EPSG:9687`), PROJ's candidate
  pipeline lists the individual datum steps between the projection
  conversions and omits the outer concatenation's authority code. With
  `always_xy=True`, the candidate's PROJJSON also drops `id` from
  `source_crs` and `target_crs` on steps adjacent to an unnamed
  `Geographic/geocentric conversions` bridge.

Cause
: PROJ expands nested concatenated operations into a flat list of pipeline
  steps when composing a route across projected CRSs, and normalising axis
  order strips the `id` from rewritten CRS objects in the exported PROJJSON.

What the package does
: {func}`~geodetic_engine.geodesy.available_operations` populates
  {attr}`~geodetic_engine.geodesy.OperationCandidate.datum_operation` by
  matching the candidate's ordered datum step codes and geographic endpoints
  against active rows in `proj.db`'s `concatenated_operation` and
  `concatenated_operation_step` tables (matching both forward and inverse
  directions, and returning `None` if more than one active concatenation
  shares the same endpoints and steps). When a datum step is adjacent to an
  unnamed `Geographic/geocentric conversions` bridge and its PROJJSON
  endpoint lacks an `id`, the geographic endpoint authority code is taken
  from the non-bound source or target CRS's `geodetic_crs.to_authority()`.

Code
: `registered_chains` in `geodetic_engine/_referencing/database.py`;
  `_datum_operation`, `_geographic_endpoint_id` and `_is_geocentric_bridge`
  in `geodetic_engine/geodesy/transformation.py`.

Upstream
: None referenced.

Remove when
: PROJ preserves the registered concatenated operation identity on datum
  sub-chains inside projected-to-projected candidates and retains CRS `id`
  entries under `always_xy=True`. Verify with
  `test_datum_identity_spans_the_whole_registered_chain` and
  `test_registered_chain_recognizes_geocentric_bridges` in
  `tests/geodesy/test_authorization.py`. PROJ still flattens the chain.

### pyproj does not expose a projection's compiled cylinder radius

Symptom
: When refining edges from a cylindrical projected CRS into a geographic CRS
  (for example `EPSG:3857`, `EPSG:3785`, or projections using EPSG methods
  `1026`, `9805`, `1028`, `1029`, `9823`, `9834`, `9835`, `9841` and `9842`),
  a chord longer than half the cylinder's circumference can wrap across more
  than 180° of longitude while its endpoints appear close on the sphere.
  pyproj exposes the raw EPSG parameters and ellipsoid axes, but not the
  effective easting-per-radian scale PROJ compiles into the pipeline.

Cause
: PROJ applies method-specific radius conventions during pipeline compilation:
  method `1026` (`Mercator (Spherical)`) compiles with `+R_C` (using the
  ellipsoid semi-minor axis `b`), method `9834` on an oblate ellipsoid
  compiles with `+R_A` (a 3-term authalic radius series in `e²`), and
  methods carrying standard parallel `8823` (`lat_ts`) scale easting by
  `nu * cos(lat_ts)` (except `9834`, which multiplies `+R_A` by
  `cos(lat_ts)`), and methods `9804` and `9841` with scale factor `8805`
  scale easting by `k_0`. pyproj provides no API to query this compiled span.

What the package does
: `_projected_span_limit` computes the exact half-turn easting width PROJ
  uses for each supported linear cylindrical EPSG method so refinement knows
  when a projected chord can hide a half-turn in longitude and must be
  subdivided before checking target steps.

Code
: `_projected_span_limit` in `geodetic_engine/geodesy/_segments.py`.

Upstream
: None referenced.

Remove when
: pyproj exposes a projection's horizontal periodicity / half-turn width
  directly. Verify with
  `test_cylindrical_hidden_turns_respect_lat_ts_and_oblate_spherical_radii`
  in `tests/geodesy/test_geometry_transform.py`. No such API exists yet.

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

### An identified CRS can turn a datum ensemble into a datum

- **Symptom.** In a fresh process, identifying `EPSG:25832` read from its
  PROJJSON (`CoordinateReferenceSystem.from_user_input(projjson).authority_code`,
  or pyproj's `to_authority()`) makes every later `EPSG:25832` built in that
  thread state ETRS89 as a plain `datum` instead of a `datum_ensemble`. That
  includes `pyproj.CRS.from_epsg(25832)` and
  `catalog.crs(code="EPSG:25832").one().to_json_dict()`. The same happens to a
  CRS created before `pyproj.datadir.set_data_dir()` and identified after it,
  even when the path is unchanged. Another thread is unaffected.
- **Cause.** PROJ keeps the state per context, and pyproj keeps one context per
  thread. The ensemble is kept when a CRS on it is built from the database
  before the identification. Seen with PROJ 9.9.0 and pyproj 3.8.0. None
  referenced upstream.
- **What to do.** Build a CRS on the ensemble before identifying one read from
  PROJJSON. The tests make each switch to another `proj.db` in a thread of its
  own, with `reading_proj_data()` in `tests/support.py`, so the test thread's
  context is never reset.
- **Removal.** When identifying the PROJJSON in a fresh process no longer
  changes what `pyproj.CRS.from_epsg(25832)` returns.
