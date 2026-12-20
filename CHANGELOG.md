# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

### Fixed

- Looking up a CRS or operation by authority code no longer leaves an
  in-memory SQLite connection open in each thread that does it.
  `ResourceWarning: unclosed database` is no longer emitted when such a thread
  exits (for example a retired thread-pool worker), in a forked child, or at
  interpreter exit (#97).

## 0.6.3 - 2026-12-20

### Added

- `EsriBatch.group_rings(rings=..., containment=..., edges=...)` groups
  `preserve=True` polygon rings into `(outer, hole)` parts without closing open
  rings or seam-cutting polar annuli, retaining `>= 3`-vertex zero-signed-area
  rings as standalone parts under `rings="lenient"` while keeping
  `preserve=True` on the returned batch. `containment="valid"` skips those
  zero-area rings (#85).
- `EsriBatch.transform(wrap_longitude=...)` chooses whether adaptive refinement
  on a raw (`preserve=True`) batch measures a short edge across the
  antimeridian as a short step. Normalized batches always wrap and reject
  `wrap_longitude=False` (#85).

### Changed

- `EsriBatch.transform()` on a raw (`preserve=True`) batch from a
  non-geographic source CRS now measures a short edge across the antimeridian
  as a short step by default. Step or error limits that used to raise
  `GeometryError` on the 360° jump are now met, and output longitudes stay in
  `[-180, 180]` without seam splits. Pass `wrap_longitude=False` for the
  previous behaviour. Raw geographic batches are unchanged (#85).
- Under `rings="lenient"`, promoted unenclosed counterclockwise rings keep their
  original Esri JSON part order relative to clockwise shells in both
  `EsriBatch.normalize()` and `EsriBatch.group_rings()` (#85).
- `containment="representative"` now enforces `outer_area > hole_area` so a
  smaller clockwise shell cannot claim a larger counterclockwise ring as its
  hole (#85).
- Exporting catalogue CRS definitions with `CrsEntry.to_json_dict()` or
  `Listing.to_json_dict(include_definitions=True)` is about four times as fast
  and no longer evicts the CRSs cached for transformations. Each definition is
  built by PROJ directly: a full catalogue of some 14,000 CRSs, 1,900 of them
  bound, takes about 4 s where it took 17 s, with the same output.
  `CrsEntry.resolve()` no longer searches for the code it already has (#76).

### Fixed

- `CoordinateReferenceSystem.from_authority()`, `from_user_input()` of an
  authority code or URN, and `CrsEntry.resolve()` no longer give a CRS the
  stored transformation of another bound CRS that goes by the same name. Only
  the code asked for is looked up. The name is still used for a CRS given
  without a code, such as WKT or a `pyproj.CRS` (#76).
- Reading, writing, rounding, cutting, and transforming geometries now raise
  `GeometryError` instead of raw Python or Shapely exceptions on unsupported
  and malformed inputs: curved sub-geometries nested inside a
  `GeometryCollection` (`NotImplementedError` / `GEOSException`), malformed
  GeoJSON `GeometryCollection` members, unhashable GeoJSON types, and GeoJSON
  or Esri JSON nested too deeply to read (`AttributeError` / `TypeError` /
  `RecursionError`), and JSON integers outside `float64` range or Python's
  integer-string limit in GeoJSON and Esri JSON (`OverflowError` /
  `ValueError`). An Esri `spatialReference` WKID too large to name any CRS
  raises `CRSNotFoundError` instead of `ValueError` (#94).
- Writing a `MultiPoint` containing an `EMPTY` point member (directly or inside
  a `GeometryCollection`) as GeoJSON omits the empty member points instead of
  raising `IndexError`, matching `esrijson` and `shapely.to_geojson` (#94).

## 0.6.2 - 2026-12-18

### Added

- `GeometryResult` and `GeometryResults` expose read-only `.operation`,
  `.grids`, `.coordinate_epoch`, and `.pipeline` properties forwarding directly
  from the underlying `ArrayTransformationResult`, avoiding the WKT/PROJJSON
  serialisation cost of `.transformation` when callers only need the applied
  operation or PROJ pipeline (#90).
- Geometry CRS checks (`transform_geometry`, `transform_geometries`,
  `read_geometry`, `read_esri_batch`, and `EsriBatch.transform`) accept an
  unbound geometry SRID or Esri `spatialReference` matching the base CRS of an
  early-bound source CRS (or a compound CRS with a bound component), while
  still refusing differently bound or mismatched CRSs (#90).

### Changed

- Layers of points are read, transformed and written several times as fast.
  For 20 000 points, `read_esri_batch` and `transform_geometries` of Esri JSON
  with a `spatialReference` take tens of milliseconds where they took about
  2 s, as the active `proj.db` is checked once per batch rather than once per
  feature. `transform_geometries` of GeoJSON points, the `wkt`, `ewkt`,
  `geojson` and `esrijson` encodings of point results, and `convert_geojson`
  of a `FeatureCollection` of points take a third of the time or less (#90).

### Fixed

- `round_geometry` and geometry format writers validate `decimals` eagerly
  (including for `None` and empty geometries, rejecting sequences shorter than
  2 or longer than 4 entries) and reject booleans for `grid_size` (#90).
- Esri JSON `spatialReference.wkt` and `wkt2` are parsed strictly as WKT with
  `pyproj.CRS.from_wkt`, raising `UnresolvableCRSError` on PROJ strings,
  authority codes, and other non-WKT inputs (#90).

## 0.6.1 - 2026-12-17

### Fixed

- `Operation.to_wkt("WKT1_ESRI_PE")` and `"WKT2_ESRI_PE"` give Esri's text of
  a registered concatenated operation that applies a step inverted, such as
  `EPSG:7811`, and raise `NoEsriDefinitionError` for one Esri does not define,
  such as `EPSG:4837`. Both raised `UnsupportedEsriObjectError`, saying the
  operation was not the one registered under its own code: pyproj's `==` finds
  such a chain unequal to itself (#88).

## 0.6.0 - 2026-12-17

### Breaking changes

The public API only grows, but what some released functions return changes:

- **Generated persistable references are written differently.**
  `to_persistable_reference()`, and `bound_persistable_reference()` for a pair
  no catalogue record publishes, write the members in alphabetical order
  (`authCode` first), end the ESRI WKT of a CRS with its `AUTHORITY`, state an
  `authCode` on each part of a `CT` or `EBC`, and state a `version=` on every
  part. A string compared with one written by 0.5 differs, though as JSON it
  states the same definition apart from the added codes.
- **A transformation is written in Esri's words where the database records
  Esri's data**, as the bundled database and `build/proj.db` now do: Esri's
  `GEOGTRAN`, name and `OPERATIONACCURACY`, `ED_1950_To_WGS_1984_23` rather
  than `ED50 to WGS 84 (23)`, wherever Esri's definition reads back as the same
  transformation. `name=` still sets the name.
- **A geographic CRS read back from a generated payload declares the
  registered axis order**: PROJ reads the `AUTHORITY` now stated, so
  `EPSG:4326` declares latitude first, as the catalogue's own string does.
  Coordinate values through this package stay `xy`; a caller handing the CRS
  to pyproj directly sees the declared order.
- **`geodetic-osdudb build --official` records Esri's data**, and refuses a
  base proj.db whose `ESRI.VERSION` no bundled Esri release documents, as one
  of another PROJ release than the pinned one would be.
- `BoundPersistableReference` has two more fields, `crs` and
  `transformation`, so code constructing one has to give them; it is returned,
  not usually built.

The persistable reference guide, under "Writing payloads", says what to
change: "Migrating from 0.5".

### Added

- `bound_persistable_reference()` returns the bound CRS and the transformation
  with the string, as pyproj objects: `BoundPersistableReference.crs` and
  `.transformation`. For a catalogue record, `crs` is the `BOUNDCRS` the
  database stores for it. For a generated reference it is the bound CRS the
  string was written from, which keeps the authority code of its
  transformation; the string read back builds the transformation from its
  parameters, without it. `transformation` is the operation as registered, a
  concatenated one as the chain. A catalogue record whose bound CRS the
  database no longer stores raises `CatalogDatabaseError` (#83).
- `geodesy.bound_crs(crs, transformation)` gives the bound CRS of a pair as a
  `CoordinateReferenceSystem`, for a caller that exports or transforms with
  the CRS and has no use for its persistable reference. The pair is found and
  checked as `bound_persistable_reference()` finds and checks it, so the two
  agree on the bound CRS: the catalogue's bound record for the pair gives
  that record's bound CRS, stating its code, and otherwise the CRS is bound
  from PROJ's definitions. No persistable reference is written, so a pair ESRI
  WKT cannot state, such as NTF bound by `EPSG:9327`, is bound all the same
  (#83).
- `bound_pair(crs)` gives the CRS and the transformation a catalogue's bound
  CRS record binds, as `AUTH:CODE`, for a record named by its code or its
  OSDU id: `bound_pair("OSDU:23032015")` is `EPSG:23032` and `EPSG:8047`. It
  is `None` when no bound record publishes the CRS, and raises
  `CatalogDatabaseError` when the database cannot tell (#83).
- `CoordinateReferenceSystem.stated_authority_code` is the code a CRS was
  looked up by, spelled as the database spells it, else the code its
  definition states: the `authCode` of a persistable reference or the `ID` of
  the CRS PROJ built. It is never found by comparing definitions, so a bound
  CRS looked up by `OSDU:23031023`, or by the id of its record, states
  `OSDU:23031023`, and a definition stating no code states `None`.
  `authority_code` is documented as PROJ's identification, which can give the
  code of a CRS that differs from the one it is asked of, for example in axis
  order (#83).
- `Operation`, the counterpart of `CoordinateReferenceSystem` for a
  coordinate operation on its own: `Operation.from_user_input(value)` reads
  one operation reference, as `Transformation(operation=...)` reads it, into
  the operation and its stated authority code, without a CRS pair. A code, an
  OGC URN or an OSDU transformation id gives the operation as registered, and
  a persistable reference, an ESRI `GEOGTRAN` or a `CoordinateOperation` the
  one stated. An operation given by name or as a PROJ pipeline is refused.
  `from_authority`, `from_osdu_id` and `from_persistable_reference` read only
  that kind of reference, as the `CoordinateReferenceSystem` constructors of
  those names do; `from_authority` takes every code `from_user_input` does,
  such as PROJ's `ETRS89_TO_ETRS89-DEU[ETRS89/DREF91/2016]`. An `Operation`
  is accepted as `operation=` wherever one is
  named: read from a code or an OSDU id, it is applied as that code is;
  stated outright, as its definition (#83).
- `CRSNotFoundError` and `NotACRSError` tell an authority code or OSDU record
  id that names nothing from one that names another kind of object, where
  both raised `UnresolvableCRSError` with PROJ's "crs not found".
  `OperationNotFoundError` and `NotAnOperationError` do the same for
  `Operation`, and an OSDU transformation id the database does not
  record raises `OperationNotFoundError` wherever an operation is named. Each
  is a subclass of the error raised before. A CRS given as an OGC URN,
  `urn:ogc:def:crs:EPSG::1612`, is told apart as one given as `AUTH:CODE`
  is, and `bound_crs()` raises these four for a CRS or a transformation that
  names nothing or the other kind of object (#83).
- ESRI WKT 1 from Esri's own data, for exporting a CRS or transformation as
  ArcGIS states it. Esri's
  [projection-engine-db-doc](https://github.com/Esri/projection-engine-db-doc)
  (Apache-2.0, © Esri) is committed in `catalogs/esri/<release>/` and ships in
  the wheel, at the release PROJ took its ESRI objects from: 3.6.0 for PROJ
  9.9.0. `geodetic-osdudb download-esri` adds the release the pinned PROJ
  names, each file checked against GitHub's blob and recorded with its SHA-256
  in `source.json`.
- `geodetic-osdudb build --esri DIR` (`esri_release`,
  `GEODETIC_ENGINE_ESRI_RELEASE`) records Esri's WKT against the proj.db
  object of each code, with Esri's WKT 2 beside it, in
  `geodetic_engine_esri_definition`, with the code
  Esri moved a superseded one to; `--official`, the bundled database and
  `scripts/install-osdu-projdb.sh` use the committed release, unless `--esri`
  or `esri_release` names another; of several releases for one ArcGIS Pro
  version, the latest by number is taken. A release for another ArcGIS Pro
  version than the database's is refused. An entry Esri states in WKT 2 alone,
  such as the velocity grids of NAD83(CSRS) from `EPSG:10708`, is recorded
  without ESRI WKT 1. The build report lists the entries left out, `inspect`
  counts the definitions, and validation refuses one whose object the database
  no longer defines. `download-esri` reads PROJ's `esri.sql` at the tag of the
  release asked for, and refuses a release missing any list a build reads.
- `CoordinateReferenceSystem.to_wkt(version=...)` and
  `Operation.to_wkt(version=...)` export in every WKT version
  pyproj writes, `WKT2_2019` by default, and in two more, typed by
  `WktVersionName`: `WKT1_ESRI_PE` and `WKT2_ESRI_PE`, the ESRI WKT 1 and
  WKT 2 Esri's Projection Engine states for the code the object was resolved
  from, verbatim from the database. Esri's WKT 2 keeps Esri's method and
  parameter names, so PROJ reads a projected CRS or a transformation stated
  in it with a method it does not know. `WKT1_ESRI` of a transformation, which
  PROJ does not write, is this package's `GEOGTRAN`; of a bound CRS, of which
  PROJ writes the base CRS alone, it is refused. A bound CRS, an engineering
  CRS, a conversion and other objects ESRI WKT cannot state raise
  `UnsupportedEsriObjectError`, an object Esri does not list
  `NoEsriDefinitionError`, and a database without Esri's data
  `EsriDataUnavailableError`. Esri's text is given only for the object
  registered under the code stated: a CRS that states no code, or is not the
  CRS registered under the one it states, raises `UnsupportedEsriObjectError`
  rather than taking the code PROJ identifies it with. An operation applying a
  datum step inverted, as some registered chains such as `EPSG:4837` do,
  raises `ValueError` for every version but the `_PE` ones: WKT states the
  step's forward parameters, so it would read back reversed.

### Changed

- `to_persistable_reference()` writes a transformation, each step of a chain
  and the transformation of a bound CRS in Esri's words, Esri's `GEOGTRAN`
  and name with `AUTHORITY` added, where the database records Esri's data and
  Esri's definition reads back as the same transformation, as
  `esri_geogtran()` gives it. 325 of the official catalogue's 350
  transformation strings are then generated byte for byte; elsewhere the
  `GEOGTRAN` is assembled from PROJ's definition, as before. A `version=` is
  stated on every part, as the catalogue states it.
- `to_persistable_reference()` identifies the parts of a payload where an OSDU
  catalogue does. The ESRI WKT of a CRS ends with `AUTHORITY` from the CRS's
  own id, as a `GEOGTRAN` already did from the transformation's, so the WKT of
  `EPSG:23031` is the catalogue's. Each step of a `CT`, and the
  `lateBoundCRS` and `singleCT` of an `EBC`, state their own id as their
  `authCode`, so the bound CRS `bound_persistable_reference()` generates for
  `EPSG:23029` and `EPSG:1612` names both, as the catalogue's bound records
  name theirs. A
  part with no id, such as a collapsed chain or a CRS from WKT without `ID`,
  states none, nor does ESRI WKT of two elements (a compound or projected 3D
  CRS) or a CRS PROJ would read back as another with its `AUTHORITY`, such as
  `EPSG:8352`, whose coordinates it would swap. The payload's own `authCode`
  is still written only when
  `authority=` is given. Members are written in alphabetical order, as all of
  the catalogue's strings have them. PROJ reads a geographic CRS's
  `AUTHORITY` with the registered axis order, so a generated `EPSG:4326`
  reads back latitude first, as the catalogue's does.

## 0.5.3 - 2026-12-16

### Added

- `bound_persistable_reference(crs, transformation)` gives the early bound
  persistable reference of a CRS bound to a transformation, both named by
  `AUTH:CODE` or OSDU record id, the authority in any case and the code as
  proj.db stores one. It returns the catalogue's bound record
  verbatim when the OSDU catalogue publishes one for the pair. Otherwise it
  generates an `EBC`, but only for a pair that can be bound: the
  transformation must start from the CRS's geodetic CRS, one stated from the
  hub to the CRS is refused, and a concatenated transformation is collapsed
  into one step or refused. `BindingError` names both geodetic CRSs. A
  generated reference is kept per pair and database, so a repeated request
  costs under a millisecond (#78).
- `bound_persistable_reference_from_catalog(crs, transformation)` finds the
  catalogue's bound record by the CRS and transformation it binds, rather than
  by its own id or code (#78).
- A database built by `geodetic-osdudb` records the CRS and transformation
  each bound CRS record binds, in `geodetic_engine_osdu_bound_crs`. Import the
  catalogue again to look bound records up by their pair. A reference is
  generated only once the database can tell the catalogue publishes no bound
  record for the pair. One that lacks the pair of any bound record, holds a
  bound CRS of the catalogue with a bound record under no recorded OSDU id
  (including one built before ids were recorded), cannot be read, or has no
  early bound reference for the record binding the pair raises
  `CatalogDatabaseError` instead, as does a pair a bound record restating a
  recorded id binds when the build could not record it. An OSDU id whose
  bound records bind more than one pair is recorded for none of them, as one
  published for more than one object is. A build's `overrides` list the pair
  an id loses by moving or being removed, and state each moved id's objects
  as `previous_object` and `now_object` (#78).

### Changed

- `to_persistable_reference()` refuses a bound CRS whose transformation does
  not start from its base CRS's geodetic CRS, with a `BindingError` naming
  both, instead of writing a payload that cannot be read back. Reading such a
  payload names both geodetic CRSs as well (#78).

### Fixed

- A proj.db changed in place in SQLite's WAL mode is read afresh by the
  catalogue lookups, by OSDU id as well as by pair, and a bound persistable
  reference generated from the proj.db PROJ reads is generated again once it
  changes so. A change committed to its write-ahead log leaves the database
  file as it was, so an answer cached for the file before the change was
  returned. A result's `database_fingerprints` and those of
  `database.info()` are of the contents, such a change included (#78).
- Where a catalogue publishes one object both active and inactive,
  `geodetic-osdudb` writes the active record's definition, and assembles a
  bound CRS from it, even when the inactive one is listed first. A bound CRS written from the inactive record
  left the active record's id and pair unrecorded, and lookups by pair were
  refused (#78).

## 0.5.2 - 2026-12-15

### Added

- Esri readers can preserve open, ungrouped rings and defer normalization.
  Choose polygon containment and geographic edge semantics, slice and
  concatenate batches, and accumulate exact page coverage with
  `GeographicCoverage` (#79).
- Geometry transformations accept independent source, target, longitude
  and latitude step limits and a latitude-weighted midpoint error metric.
  Esri batches interpolate measures during refinement (#79).
- Operation candidates expose the datum operation and its steps separately
  from projection conversions, including registered chains (#79).
- `CONTRIBUTING.md` describes how to report a bug, propose a feature, set up
  the development environment, write tests and the changelog, and open a
  pull request.

### Changed

- Importing geodesy and geometry no longer loads pandas or Shapely.
  Array-only Esri pipelines defer geometry construction. Step-only refinement
  skips unnecessary midpoint transformations and processes growing edges in
  blocks (#79).

## 0.5.1 - 2026-12-14

### Added

- `read_esri_batch()` and `EsriBatch` read, transform and compute CRS-aware
  bounds for Esri JSON geometries in bulk (#73).
- `available_operations(extent=...)` filters operations by source extent.
  `within_area_of_use()` checks whether an operation covers the data (#73).
- `cut_antimeridian()` splits or unwraps geographic geometries. Geometry and
  batch transformations support adaptive densification with `max_error` in
  target CRS units (#73).
- `WellTrajectory.to_geographic_arrays()` gives the positions in another CRS
  as one NumPy array per value, with the values and the provenance of
  `to_geographic()` and without a Python tuple for every point. For 100 000
  points it takes a sixth of the time of
  `to_geographic().coordinates.to_numpy()` (#71).

### Changed

- Faster Esri JSON processing and lower peak memory use for large geometry
  transformations and polygons with many holes (#73).
- An Esri JSON hole must now be fully covered by its shell. A first vertex
  inside the shell no longer suffices. Strict mode raises `GeometryError`
  for an unenclosed hole; lenient mode treats it as a separate exterior
  ring. Overlapping parts can still make the result invalid (#73).
- The default well trajectory method, `AzimuthalEquidistant`, computes a
  trajectory about ten times as fast, and `interpolate()` and `resample()`
  take under a millisecond where each took as long as computing it. A well
  in WGS 84 / UTM zone 31N takes 12 ms to compute where it took 130 ms, and
  one in ETRS89 / UTM zone 32N 33 ms where it took 300 ms. The projection at
  the wellhead is no longer looked for among the CRSs the database defines,
  which it cannot be one of, and it is built on a geographic CRS that PROJ
  reads without searching the database for each member of its datum
  ensemble. Its conversion to the trajectory CRS is resolved once and kept
  for the 128 wellheads last worked at, so another survey from the same
  wellhead finds it resolved too. The positions and their provenance are
  unchanged; `local_crs.definition`, the PROJJSON the projection is built
  from, now states the ids of a datum ensemble's members (#71).
- `ENU` and `LMP` resolve the conversion from the geographic CRS to the
  trajectory CRS once for the CRS, where every trajectory, `interpolate()`
  and `resample()` resolved it again. The last two take about half a
  millisecond where they took 2 ms in WGS 84 / UTM zone 31N and 9 ms in
  ETRS89 / UTM zone 32N (#71).
- Well trajectory placement, `projection_factors()` and bin grid matching
  transform their points as arrays, without a Python tuple for every point.
  Resampling a well to 100 000 points takes 45 to 65 ms where it took 100 to
  240 ms, and the factors at as many points 70 ms where they took 125 ms
  (#71).
- `length_unit()` and `angle_unit()` read a unit once for each way it is
  written, and give the same `Unit` from then on. A trajectory whose units
  were given as OSDU persistableReferences parsed their JSON again for every
  array it converted (#71).

### Fixed

- When projecting from a geographic CRS, scalar and batch transformations
  split unwrapped lines and polygons at discontinuous projection seams,
  including when both CRSs use the Paris prime meridian. Antimeridian cuts
  preserve polygon holes and polar caps (#73).
- Esri JSON now treats legacy WKID 102113 as Web Mercator and preserves
  the original identifier on export (#73).
- The pyproj wheel build and the devcontainer image no longer fail when
  `download.osgeo.org` is down. The wheel build downloaded libtiff from it
  unchecked, so its `502 Bad Gateway` page was saved as the archive, and
  proj-data had no other source. PROJ, proj-data and libtiff are now tried
  from several mirrors in turn, and only a download with the pinned SHA-256
  is kept; a download that stalls, or trickles at under 10 kB a second for a
  minute, fails over to the next mirror. libtiff's checksum is pinned in
  `scripts/fetch_pyproj_sources.py`, which refuses a pyproj release that
  builds another libtiff until it is pinned too. The script also works
  behind a proxy that inspects TLS: it accepts a certificate without an
  Authority Key Identifier, which Python 3.13 refuses, and still verifies
  the certificate chain and the host name.

## 0.5.0 - 2026-12-09

### Added

- `geodetic_engine.database`, the one place to ask which `proj.db` answers
  and what versions are behind it. `database.info()` gives the PROJ release,
  the pinned proj-data release, every authority with its dataset version and
  date, the database's `metadata` table and the fingerprints of every
  `proj.db` on PROJ's search path. `info.versions()` gives them as a flat
  name-to-version mapping for a service's version endpoint.
  `info.to_json_dict()` names no file path unless called with `paths=True`
  (#68).
- `Listing.database`: the database that answered a catalogue listing, read
  when asked for. It raises `CatalogError` once PROJ's database has been
  switched after the listing was made (#68).

### Changed

- Catalogue listings' `to_json_dict()` no longer includes a `database` block
  with the database's paths, metadata and fingerprints. The listing schema
  `catalog-listing-v1.schema.json` is updated in place to match, at the same
  `$schema` URL, so a listing can be returned unchanged. Use
  `listing.database` or `geodetic_engine.database` instead (#68).
- `catalog.database()`, `catalog.authorities()`, `catalog.DatabaseInfo` and
  `catalog.Authority` are now the same objects as `database.info()`,
  `database.authorities()` and the classes in `geodetic_engine.database`.
  `DatabaseInfo` has new fields `proj_data_version` and `authorities`. With
  no `proj.db` on PROJ's search path, or one without a readable `metadata`
  table, these raise `geodetic_engine.database.DatabaseError` instead of
  `CatalogError`. When PROJ has no data directory at all, they raise
  `DatabaseError` instead of pyproj's `DataDirError` (#68).
- The pyproj wheel workflow runs on the default branch only: on a push that
  changes what the wheels are built from, and by hand. It no longer runs on
  pull requests. Each pull request had a native cache of its own, so it
  rebuilt the native dependencies from their upstream servers, and failed
  whenever one of those was down. The default branch's caches can be restored
  on every branch. To build a branch's wheels before merging, run the
  workflow by hand on that branch.

## 0.4.2 - 2026-12-08

### Fixed

- Catalog unit filters given the name `degree` now also match
  `EPSG:9122`, the degree most geographic CRSs state, so
  `horizontal_unit="degree"` finds `EPSG:4326`. Codes still match exactly
  (#66).
- Several CRSs given to `catalog.operations(source_crs=..., target_crs=...)`
  are echoed in `filters` by authority code, as a single one is, instead of
  as Python reprs. The listing schema states the type of these filters
  (#66).
- A paging `offset` (plus `limit`) above `sys.maxsize` raises
  `InvalidFilterError` when the listing is asked for, instead of a bare
  `ValueError` when it is first read (#66).

## 0.4.1 - 2026-12-08

### Added

- Catalog CRS filters for the registered base CRS, the hub a bound CRS is
  bound to (`hub_crs`), horizontal and vertical axis units, and WGS 84
  identity via `based_on_wgs84`. Set both `bound` and `based_on_wgs84` to
  `True` to list CRSs bound to WGS 84 or based on WGS 84 together. Catalog
  operation listings can filter for vertical-only or nonvertical
  operations (#64).
- Catalog CRS and operation code filters accept OSDU record IDs, and CRS
  unit filters accept supported OSDU UnitOfMeasure IDs. All lookups are
  local (#64).

## 0.4.0 - 2026-12-04

### Added

- `convert_bin_grid` now accepts a single `transformation=` parameter
  (mutually exclusive with `operation=` and `wgs84_operation=`) that routes
  the datum operation by datum: to the WGS 84 step when squaring in place or
  converting between map grids on one non-WGS 84 datum, to `crs -> target_crs`
  when changing datum (and also to the WGS 84 step when `crs` is on WGS 84 and
  `wgs84=True`), and raising `ValueError` when no step changes datum or when
  converting between two different non-WGS 84 datums with an unbound
  `target_crs` and `wgs84=True` (#57).
- `welltrajectory`: inverse minimum curvature.
  `MinimumCurvature.from_offsets` finds the survey whose minimum curvature
  lands on given offsets (east, north, down from the first station), leaving
  the first station vertically; fed back, the survey lands on them to
  1e-11 m. `TrajectoryInput.from_osdu_payload` reads `inputKind: "dX_dY_dZ"`
  with it: `dx` and `dy` in a projected CRS's own unit, or `unitZ` in a
  geographic one, and `dz` in `unitZ`. Offsets that do not start at the
  reference point, two stations at the same place, and a station not ahead
  of the hole's direction are refused (#59).
- `WellTrajectory.pipelines`: the PROJ pipeline of each coordinate operation
  the placement ran, in order, as `TransformationResult.pipeline` writes
  them (#59).
- `WellTrajectory.to_geographic` takes `coordinate_epoch`, for a
  time-dependent operation, and `heights` (#59).

### Changed

- `BinGridResult.applied_operations()` appends
  `at coordinate epoch <epoch>` to a conversion step whose applied operation
  reads the coordinate epoch (#57).
- `welltrajectory`: an inclination-only survey is placed below the wellhead,
  at the TVD of a hole held at one azimuth, rather than heading north, which
  put it tens of metres off in an arbitrary direction. Its azimuths are NaN,
  and the new `WellTrajectory.horizontal_uncertainty`, a
  `HorizontalUncertainty`, gives how far that hole reaches from below the
  wellhead, which no turning hole exceeds, and its length less its TVD at the
  last station, as the OSDU service's `max_horizontal_error` and
  `TVD_correction applied`. Both bound the offsets minimum curvature gives,
  before the placement method adds its own. Without azimuths, no north
  reference is refused for want of a grid (#59).
- `WellTrajectory.to_geographic` gives the operation each station's
  elevation, in metres, as its height, and returns three values per point.
  A datum shift that rotates or scales moves a station 3 km deep by
  centimetres more than one at the surface. The third value is the elevation
  as the operation leaves it, carried unchanged by a shift between 2D CRSs
  such as EPSG:1612, and no height on the target datum. `heights=False`
  restores the two-dimensional result (#59).

### Fixed

- `welltrajectory`: in a geographic CRS, `ENU` and `LMP` no longer state,
  nor run, a conversion from the CRS to itself, such as
  `converted from ED50 to ED50`. A station placed past a pole is still
  refused with `CoordinateOutOfRangeError`, and a value that is not finite
  with `TransformationFailedError`, as that conversion refused them (#59).
- `welltrajectory`: on a central meridian the provenance no longer reads
  `grid convergence -0.000000000 deg`, nor any other value rounded to zero
  as `-0` (#59).
- `TransformationResult.coordinates` of a transformation with no points keeps
  the width it was transformed at: `to_numpy()` and `to_dataframe()` give a
  height carried alongside a 2D CRS its column, as they do for one point or
  more, rather than only the target CRS's own axes (#59).
- `OGC:CRS84` to or from a bound geographic CRS, such as
  `BoundGeographic2D:EPSG::4230_EPSG::1133`, no longer raises
  `AmbiguousOperationError`, and so neither does converting plain GeoJSON to
  one. PROJ adds a null geographic offset from the base datum to itself there,
  which is no datum operation; the result is that of `EPSG:4326` and names the
  bound CRS's operation (#53).
- A geographic CRS whose axes are in radians gets radians from
  `Transformation`, and is read in radians. pyproj converted its values to
  and from degrees, so they came back in degrees and radians given as input
  were read as degrees, with no error raised: off by a factor of 180/π, and
  thousands of kilometres off once projected. This reached `transform`,
  `transform_arrays`, `transform_batches` and `transform_geometry`, and what
  is built on them, such as the `AzimuthalEquidistant` method of
  `welltrajectory`. Degrees and grads were not affected. The reported
  `pipeline` is unchanged; replaying one with a radian end through pyproj
  needs `radians=True`, or the radian end converted by hand where the other
  end is in degrees (#60).

## 0.3.4 - 2026-12-03

### Changed

- Starting with `0.3.4`, the documentation of the latest release is published
  under <https://equinor.github.io/geodetic-engine/stable/>, where the site's
  root now leads, and the README and the package's metadata link it. `dev/`
  still documents `main`.

## 0.3.3 - 2026-12-02

### Added

- `operation=` joins a horizontal and a vertical operation with `+`,
  horizontal first, as a compound CRS code joins its two CRSs:
  `"EPSG:5661+EPSG:5429"`, or `"EPSG:5661+5429"` with the authority given
  once. Everything after the first `+` is vertical, and a side may chain
  operations of its kind in brackets, as in
  `"[EPSG:1133,EPSG:1149]+EPSG:3858"`. Which side is which is checked: a
  vertical operation left of `+`, a horizontal one right of it, or one
  between a compound CRS and another on either side, is refused with a
  `ValueError` saying so. Only codes, URNs and OSDU ids are split at `+`,
  never an operation name, which PROJ joins with `" + "` itself, nor WKT, a
  PROJ string or a payload.
- `combined(horizontal, vertical)` gives a horizontal and a vertical
  operation together where they are not codes: a `CoordinateOperation`, an
  OSDU persistableReference payload, an operation name or an
  `OperationCandidate`. Either side may be a list.

### Changed

- A list given as `operation=` chains operations of one kind, as
  `["EPSG:1147", "EPSG:1146"]` does the two Helmerts of `EPSG:8047`. A list
  mixing a horizontal and a vertical operation, such as
  `["EPSG:11509", "EPSG:11879"]` documented in 0.3.2, is now refused with a
  `ValueError` that gives the `+` spelling, `"EPSG:11509+EPSG:11879"`, or
  `combined()` for operations that are not codes.
- The grids of a transformation, of a result and of a candidate from
  `available_operations` are the files PROJ reads, each once, in the order
  read and under the name PROJ reads it by. A grid an operation states
  under the name its authority published was reported under that name: a
  CRS bound by `EPSG:15851` gave `conus.las` and `conus.los` for the
  `us_noaa_conus.tif` that is read, and left out a file read beside it.
  `MissingGridError` names the file to install the same way:
  `us_nga_egm08_25.tif` for `EPSG:3858`, where it could say
  `Und_min2.5x2.5_egm2008_isw=82_WGS84_TideFree`. A grid PROJ does without
  (`@` before its name) is listed where it is installed, or where PROJ may
  fetch it and proj.db says where from, and is otherwise neither listed nor
  held against the transformation. The `nadgrids=` and `geoidgrids=` that
  any step may name are read like `grids=`, and the grids of each part of a
  deformation model are listed with its master file and required like it,
  since PROJ opens them only at a point that falls in them; a part that
  displaces nothing is skipped, as PROJ skips it. A file is found under the
  other name proj.db gives it, as PROJ finds it: `conus` is
  `us_noaa_conus.tif`.

### Fixed

- `Transformation.grids`, and the grids of a result, list the grid a
  transformation reads where PROJ applies it as one fused step: ED50 / UTM
  zone 31N + Alicante height to ETRS89 / UTM zone 31N + EVRF2000 height, by
  `EPSG:5661` and `EPSG:5429`, read `es_cat_icgc_100800401.tif` and listed
  no grid. A missing grid was refused already. So does such a candidate from
  `available_operations`, whose `usable` now takes its grid into account.
- `available_operations` lists a candidate whose grid is not installed, as
  its documentation said it did, after the others and with `usable` False.
  PROJ cannot build such a candidate, so it was left out. It has nothing to
  export, `to_json_dict()` and `to_wkt()` returning None: PROJ states a
  candidate it does not build in the axis order the CRSs declare, not in
  the xy order of this package's values. Passed as `operation=`, or asked
  for by name, it is refused with `MissingGridError` naming the file, as it
  is when asked for by code.
- A candidate PROJ reports it cannot build, though every file it reads is
  installed, is built all the same. PROJ tests the grid names an operation
  states, and a CRS bound by `EPSG:15851` states `conus.las`, where PROJ
  reads the installed `us_noaa_conus.tif`. `available_operations` lists the
  candidates through such a CRS as usable, and they are accepted as
  `operation=`, which refused them as offered by no candidate. Where the
  file is missing, two CRSs that both declare their operation are refused
  with `MissingGridError`, no longer as an ambiguous datum change.
- A usable candidate from `available_operations` is accepted as
  `operation=` where it is one fused step with no code of its own, which
  was refused as an operation that could not be built; where it is of an
  authority PROJ does not prefer for the CRSs, as ESRI's between two EPSG
  CRSs, which the listing shows by default; and where PROJ writes a
  vertical offset it applies run backwards with its sign changed, which was
  refused as not the operation named.
- A candidate with a ballpark fused into it, as in `Transformation from
  Alicante height to EVRF2000 height (ballpark vertical transformation) +
  ED50 to ETRS89 (14)`, is listed with `ballpark` True and `usable` False.
  Only a name beginning with "Ballpark" was recognised.
- A transformation reading a grid file with a space in its name is no
  longer refused for a grid that is not installed (`my grid.tif` was looked
  for as `my`), and its reported `result.pipeline` keeps the quotes so it
  replays cleanly (both standalone and in composed horizontal+vertical
  chains). A triangulation, which a `tinshift` step names with `file=`,
  and a deformation model, which a `defmodel` step names with `model=`,
  are each checked as a single literal path. A path PROJ opens as given,
  absolute or from `./` or `../`, is looked for there and nowhere else, and
  is missing where it is not there, whether or not PROJ may fetch grids.
- `Transformation` from a bound CRS to a datum PROJ offers several
  candidates for, with no operation named, raises `AmbiguousOperationError`
  and no longer `TypeError`.
- From a vertical CRS, the position given with a height is transposed for
  PROJ only where the first step to read it swaps it. A swap PROJ leaves out
  in the direction the pipeline runs was taken for that step, and a step
  holding the height for one reading the position, so a geoid could be read
  at the transposed point, or not where it should have been.

## 0.3.2 - 2026-12-01

### Added

- `geodetic_engine.catalog` lists what the active PROJ database holds (#3):
  `crs()`, `operations()`, `datums()`, `ellipsoids()`, `prime_meridians()`,
  `units()`, `methods()`, `coordinate_systems()` and `grids()`, with
  `authorities()` and `database()` for provenance. Every listing takes the
  same `authority`, `name` (substring, alias or pattern), `code`,
  `deprecated`, `limit` and `offset` filters, the located ones also
  `area_of_interest`, `contains` and `area_name`, decided exactly as PROJ's
  own CRS search decides them, and each its own: CRS kind, datum, unit and
  projection method; source and target CRS, method, accuracy, grid use, grid
  availability and supersession; ensembles, dynamic frames and members;
  ellipsoid axes; and more. A filter is checked at the call, and a reference
  that names nothing of its kind, such as a CRS code given as a datum, is an
  error. Listings are lazy, read through pyproj wherever pyproj answers and
  from `proj.db` otherwise, once per database, and export as DataFrames or
  as JSON. Each entry's `to_json_dict()` is the object's official PROJJSON;
  a listing's JSON wraps PROJJSON-shaped items, with deprecation,
  replacements, OSDU record ids and grid availability beside them, in an
  envelope described by `listing_schema()`. Deprecated operations, which PROJ
  never offers, can now be listed.
- `geodetic_engine.persistablereference` reads the legacy (v1) format of an
  OSDU persistableReference, which OSDU data still carries and the OSDU CRS
  conversion service still accepts (#40): `Type` `LBCRS`, `EBCRS`, `STRF` or
  `CTRF`, with `Name`, `EngineVersion`, `AuthorityCode` and `WKT`, and with
  `LB_CRS`, `TRF` and each of the `CartographicTransforms` URL-encoded again
  inside the URL-encoded payload. `parse_persistable_reference()`,
  `looks_like_reference()`, `CoordinateReferenceSystem.from_user_input()` and
  `from_persistable_reference()`, and `transform()` and `Transformation`, for
  a CRS and for `operation=`, take a legacy payload wherever they take a
  payload, and read it as the current-format payload stating the same thing.
  `raw` keeps the payload as received, `version` is its `EngineVersion` and
  `authority_code` its `AuthorityCode`. A legacy payload stating an unknown
  `Type`, or a nested member that does not decode, is a
  `MalformedReferenceError`. `pretty_persistable_reference()` lays a legacy
  payload out under its own member names, with its nested members decoded,
  and `geodetic-osdudb` records one a catalogue publishes. Legacy unit
  payloads, which were already read, are now tested against the service's
  own. Writing is unchanged: `to_persistable_reference()` writes the current
  format.
- Horizontal and vertical operations can be combined in one transformation
  (#42) between compound CRSs (including compound CRSs with a `BoundCRS`
  horizontal part), 3D geographic/projected CRSs, and geocentric CRSs, whether
  named, stated, deprecated, or spanning an intermediate hub datum. Chains
  compile to a single peephole-optimized PROJ pipeline executing in one C call.
- `AppliedOperation.parts` (and `operation.parts` in JSON) lists each
  constituent operation in execution order with its code, accuracy, and
  `execution_direction`.

### Changed

- Chained transformations now compile into a single peephole-optimized PROJ
  pipeline (`Transformer.from_pipeline`) rather than executing multiple
  `Transformer` instances in Python.
- Helmert transformations between compound CRSs with depth or non-metre
  vertical axes now pass the height in metres counted upwards rather than the
  raw depth/unit value.

### Fixed

- Worked around a PROJ cache mutation where identifying a PROJJSON CRS on a
  datum ensemble caused subsequent registry lookups on that ensemble to return
  a plain datum without members.
- `fully_requested` now recognizes conversion parts (map projections, height/depth
  conversions, ensemble-realisation bridges) and normalized outer bookkeeping in
  PROJ's fused compound candidates.
- `_crs_tools.compound()` now stores PROJJSON (rather than the display name) as
  `definition`, preventing cache collisions in `transform()` for compound CRSs
  that share a display name but differ in vertical unit.
- Two-dimensional positions transformed through a chained pipeline whose core
  operates on three-dimensional geocentric CRSs (such as a time-dependent
  Helmert supplied as a `pyproj.crs.CoordinateOperation`) no longer lose
  their latitude to `0.0` (#46). Multi-step pipelines now carry all three
  spatial components between steps, matching a single PROJ pipeline.
- CRS URNs and URIs read from GeoJSON 2008 `crs` and JSON-FG `coordRefSys`
  members now restrict authority, version and code tokens (with codes matching
  `[\w.-]+`), rejecting trailing text such as injected PROJ strings with
  `InvalidGeoJsonError` naming the JSON path (#46). Document CRS members in
  GeoJSON, JSON-FG and AnyCrs now resolve strictly by authority and code
  (`CoordinateReferenceSystem.from_authority`), OSDU record id or
  persistableReference rather than `from_user_input`.
- Converting an AnyCrs document that states a vertical CRS (or a compound
  source CRS) to a two-dimensional target with `output="anycrs"` now carries
  the heights in their vertical CRS instead of raising
  `AmbiguousOperationError`, writes `persistableReferenceVerticalCrs` for that
  vertical CRS and applies `target_unit_z` (#46). GeoJSON and JSON-FG outputs
  continue to require an explicit vertical operation or three-dimensional
  target.

## 0.3.1 - 2026-11-09

### Fixed

- `geodetic-projdb build` no longer fails as a whole when a register's
  concatenated operation uses an operation `proj.db` already defines, such as
  an EPSG transformation, that `proj.db` runs between other CRSs than the
  register declares for it. EPSG v13.102 restated `EPSG:10854` from ETRS89
  (`EPSG:4258`), where v12.029 ran it from ETRS89-NOR [EUREF89]
  (`EPSG:10875`), so a register on an earlier EPSG version that chains it
  defines a chain PROJ 9.9.0 cannot build, and PROJ's validation of the
  finished database refused the whole build. Such an operation now fails
  validation on its own: it is skipped, logged as a warning and listed in the
  build report with both pairs of CRSs, and the rest of the register is
  imported.
- `scripts/build_organisation_projdb.py` could not add the official OSDU
  catalogue to a register's database: it ran the OSDU build in the directory
  holding the register's `proj.db`, which pyproj, with `PROJ_DATA` unset, takes
  for its data directory, so the build found no official database to start
  from. Both builds now run in a directory of their own.

## 0.3.0 - 2026-11-09

### Added

- An installed distribution can provide the database PROJ reads in place of
  the shipped OSDU one, by naming a directory that holds a `proj.db` under the
  entry point group `geodetic_engine.proj_data`. The import's rules,
  `use_bundled_database()` and `active_database()` treat it as the bundled
  database, and the reason names the distribution. It is passed over, with a
  warning, if it was built for another PROJ release than pyproj links, if
  PROJ would refuse its database layout, judged by the `proj.db` that came
  with that PROJ rather than the one PROJ reads, if more than one
  distribution provides one, or if it cannot be loaded, its module raising
  an exception or calling `sys.exit()`; and every one is if the installed
  distributions' entry points cannot be read, so that a malformed
  `entry_points.txt` in any of them fails no import.
  `GEODETIC_ENGINE_OSDU_DB=0` keeps the import from loading any. It is found,
  its module imported and its directory made absolute, before the search
  path lock is taken.
- `scripts/build_organisation_projdb.py` builds a Georepository register once,
  as a wheel its users `pip install` from a private package index, with no
  Georepository URL, authorities or credentials of their own. It builds the
  register, the official OSDU catalogue and the grid filename patches into
  the pinned pyproj wheel's own `proj.db`, in a new environment holding the
  dependency versions `uv.lock` pins; on Windows, where the grid patch cannot
  run, it refuses to start without `--skip-grid-patch`. Every process it
  starts, `ensurepip`, uv and `git` included, gets only what it needs
  of the caller's environment to run and to reach the network, and the
  register import alone also the two credentials. It refuses a database that
  does not open read-only, carries other metadata than the wheel's
  `proj.db`, or holds nothing of an authority it imported.
  The wheel is versioned as the PROJ release and the minute of the build, so
  `<name>==<PROJ release>.*` installs the newest build for that release, and
  holds the database alone in its directory, the build reports, and a
  manifest naming the PROJ release, EPSG version and database layout it is
  for. The new page *Sharing a built database* explains why it belongs in a
  private index and not a public one, how to avoid dependency confusion with
  uv and pip, extra indexes in pip's configuration included, and gives a
  workflow that builds and uploads it.

### Changed

- `scripts/build_bundled_osdudb.py` and `scripts/check_installed_wheel.py`
  pass their processes only what they need of the caller's environment:
  `PATH`, `HOME`, the temporary directories, the locale, proxies and
  certificate bundles, and pip alone also its `PIP_` settings. They passed
  every variable but `PROJ_` and `GEODETIC_ENGINE_` ones, and `venv` passed
  every one to the `ensurepip` it runs, so a secret such as an upload token
  reached pip, the builds and the check. `ensurepip` is now run as `venv`
  runs it, with the narrower environment.

### Fixed

- `scripts/check_package_dist.py`, and with it `scripts/build_bundled_osdudb.py`
  and `scripts/check_installed_wheel.py`, could not read a database on a UNC
  path, such as one in a temporary directory on a network share:
  `Path.as_uri()` made the server the URI's authority, which SQLite refuses.
  They now open a database as `geodetic_engine` does.

## 0.2.0 - 2026-11-04

### Added

- Geometries (#23). `Transformation.transform_geometry()` and
  `transform_geometries()` transform vector geometries read from WKT, WKB and
  hex WKB, PostGIS EWKT and EWKB, GeoJSON geometry objects, Esri JSON
  geometries, Shapely geometries and anything with a `__geo_interface__`; a
  batch may be a sequence, a numpy array, a pandas Series or a GeoPandas
  GeoSeries, and its encodings come back in the same container. Every
  coordinate goes through `transform_arrays()` in one call per number of
  values per position, so the operation, grids, epoch and range checks are
  those of points, and the coordinates are bit for bit the same. A position
  that fails fails the batch, naming its geometry, part, ring and vertex. Z is
  transformed where the CRSs have a height and carried through otherwise; M
  is carried through. An SRID or Esri `spatialReference` must state the
  source CRS; `srid_authority` says which authority an SRID is a code of.
  `axis_order="crs"` reads and writes a CRS's declared order, `densify`
  inserts vertices before transforming, along straight segments in source CRS
  units or, with `segments="geodesic"`, along geodesics on the source CRS's
  ellipsoid in metres, and `orient` winds rings, which are
  otherwise kept as transformed. In a geographic target CRS, a part crossing
  the antimeridian is cut there into parts of a multipart geometry, as RFC
  7946 has it (`antimeridian="split"`; `"unwrap"` carries its longitudes on
  past ±180° instead), and a ring round a pole is closed through it. The new
  module `geodesy.geometry` has
  `read_geometry`, `write_geometry` and `round_geometry`: `decimals` rounds
  half up by each value's shortest decimal form (`2.675` is `2.68`, `-0.125`
  is `-0.13`), before encoding, so every encoding holds the same numbers, and
  reports a polygon it made invalid with `GeometryValidityWarning`;
  `grid_size` snaps to a grid instead. WKB is written ISO, EWKB extended, and
  WKT with the shortest form of each number that reads back the same.
  `geodesy.GeometryError` is raised for geometries that cannot be read or
  written. Shapely 2.2 is a new dependency; `import geodetic_engine.geodesy`
  does not load it.
- `geodetic_engine.geojson.convert_geojson` (#21) converts RFC 7946 GeoJSON,
  OGC JSON-FG 1.0 and OSDU AnyCrs GeoJSON documents, with a
  `FeatureCollection`, a `Feature` or a geometry at the root, to another CRS,
  keeping structure, `id`, `properties`, foreign members and key order, and
  computing every `bbox` again. JSON-FG `place` is read in the nearest
  `coordRefSys`, in its declared axis order and with its epoch, and an ad hoc
  compound `coordRefSys` transforms heights between vertical datums; a
  GeoJSON 2008 `crs` member is read too. Plain GeoJSON in a CRS other than WGS
  84 is written as JSON-FG (`output="auto"`), and `"geojson"`, `"anycrs"`,
  `"jsonfg"` and `"jsonfg-plus"` choose the flavour. An AnyCrs vertical CRS
  makes heights compound rather than only scaled; `target_unit_z` converts
  heights, and `persistableReferenceUnitZ` is always written for them.
  `on_error` raises naming the position's JSON path, withdraws the feature's
  geometry, or writes NaN as the OSDU service does. `decimals` and `orient`
  round and wind as for geometries, and `densify` and `segments` insert
  vertices along straight segments or geodesics as for them, which are
  converted and counted with the others. In a geographic target CRS, a line
  or polygon crossing the antimeridian is cut there as for geometries, its
  `type` renamed to the multipart one, and a ring round a pole is closed
  through it (`antimeridian="split"`; `"unwrap"` or None as for geometries);
  a `bbox` then crosses the antimeridian, its west bound east of its east
  one, as RFC 7946 (5.2) has it, where that box is the narrower and no wider
  than half a turn.
  `convert_geojson_request` takes and
  returns the OSDU service's `convertGeoJson` request and response, its
  positions never cut.

- `geodetic_engine.units`: one reader for the length and angle units the
  package takes, from a symbol or name, an OSDU `UnitOfMeasure` record id,
  URL-encoded or not, or an OSDU unit persistableReference, `USO` or a `UAD`
  that reduces to a scale. `length_unit` and `angle_unit` return a `Unit`,
  with its symbol, quantity and scale, `to_si`, `from_si`, and `reference()`,
  which gives back the payload it was read from or writes one. A unit that
  cannot be read raises `units.UnitError`, a `ValueError`. The tables of
  symbols and of the ancestries each quantity accepts now exist only here:
  `welltrajectory.length_factor` and `angle_factor` read units through it,
  and the GeoJSON groundwork no longer imports `welltrajectory` (#30).

- The PROJ, proj-data and pyproj releases, their checksums and the pyproj
  wheel index are stated in one file, `.devcontainer/pins.env`, parsed
  strictly and never sourced. `install-proj.sh`, the Dockerfile, the
  workflows, the release scripts and the tests read it, and the wheel ships a
  copy that `geodetic_engine` reads on import. `scripts/sync_pins.py` rewrites
  the copies that must stay literal text (the `pyproj` dependency, then
  `uv lock`, and the install commands in the README, the docs and the example
  notebook), and `--check`, run by the lint workflow and the tests, fails on a
  stale one. The environment checks also fail when pyproj was compiled against
  another PROJ than it links, or when the installed proj-data is not the
  release the pinned PROJ's `proj.db` names. `runbooks/upgrading-proj-and-pyproj.md`
  is the maintainers' procedure for moving the pins.
- The wheel ships the official OSDU catalogue already built into PROJ's
  database, so OSDU CRSs, record ids and persistable references resolve right
  after `pip install`, with no build step, on Linux, macOS and Windows. The
  wheel stays `py3-none-any`; the database adds 2.8 MB to it (23.2 MB on
  disk). `pypi_release.yml` builds it at release time with
  `geodetic-osdudb build --official`, in a new environment with the pinned
  pyproj wheel, whose own `proj.db` is the base, so its EPSG content is
  exactly what users install. `scripts/build_bundled_osdudb.py` builds the
  same file for developers. It is generated and gitignored, and the build
  backend includes it in both the sdist and the wheel, as
  `geodetic_engine/osdudb/_data/proj_data/proj.db`, alone in its directory.
  `scripts/check_package_dist.py` requires it, and checks that it opens
  read-only, carries the metadata of the pinned pyproj wheel's own `proj.db`
  (PROJ release, database layout, EPSG version), holds OSDU
  objects, ids and persistable references, and records the commit and SHA-256
  of the bundled catalogue; the sdist must carry the same file. Nothing in
  these scripts or workflows states a version: the pins are read from
  `.devcontainer/pins.env`, in the checkout or as the copy in the built wheel.
  CI installs
  the built wheel into a clean environment on Linux and Windows and resolves
  `OSDU:2003001` and an OSDU record id from it, also in a spawned child
  process, with no build step and no `PROJ_` variable set. The build and the
  check leave out every `PROJ_` variable of the caller's, not only
  `PROJ_DATA`: a `PROJ_AUX_DB` would be attached to the base database, and
  could answer the check in the shipped one's place.
- `import geodetic_engine` makes the shipped database the one PROJ reads
  unless another was chosen, in the precedence of the project's pyproj
  wheels. The first rule that matches decides: `GEODETIC_ENGINE_OSDU_DB=0`
  changes nothing; nor does a `pyproj.datadir.set_data_dir()` or
  `append_data_dir()` call made before the import; nor a `PROJ_DATA`, or
  `PROJ_LIB` when `PROJ_DATA` is unset, that names a directory holding a
  `proj.db`. PROJ then searches the variable's directories, the one holding
  the `proj.db` first; a value pyproj has not read, such as one set after
  pyproj was imported, is applied, with a warning, so a process reads the
  database a child started with its environment reads; but not if that
  `proj.db` records no database layout, or an older or another one than the
  `proj.db` PROJ reads, which PROJ would refuse: then nothing changes, with a
  warning. Otherwise PROJ searches the shipped database's directory first,
  then the `PROJ_DATA`/`PROJ_LIB` directories, then pyproj's own, so grids and
  `proj.ini` are still found. The outcome is logged at `INFO`, with the
  reason when the shipped database is not used, such as
  `PROJ_LIB=C:\OSGeo4W\share\proj holds a proj.db`. A later
  `set_data_dir()` still overrides it. The new
  `geodetic_engine.osdudb.active_database()` reports which `proj.db` PROJ
  reads and why, and `use_bundled_database()` switches the shipped one on or
  off. Another thread follows a switch the next time it calls
  `active_database()` or resolves anything through the package, so what is
  reported is what that thread reads. pyproj's installed `proj.db` is never
  modified, provenance names the shipped file when it answered, and a spawned
  child process applies the same rules when it imports the package; a forked
  one inherits its parent's choice, and a fork waits for a switch in progress
  to finish. `geodetic-osdudb build` and `geodetic-projdb build` still start
  from the stock database, and `geodetic-osdudb build` is still how to get a
  newer or a custom catalogue.
  The test suite runs with `GEODETIC_ENGINE_OSDU_DB=0`, against the stock
  database, and tests each rule in a fresh interpreter.

- Packaging. `pyproj-wheels.yml` builds pyproj with pyproj's own release
  tooling against the pinned PROJ, read from `.devcontainer/install-proj.sh`,
  and releases the wheels on GitHub as `pyproj 3.8.0+proj9.9.0`. The
  documentation site serves them as a package index under `simple/`.
  `pypi_release.yml`, run by hand, publishes the package to TestPyPI or PyPI,
  as chosen, with trusted publishing, and tags a PyPI release `v<version>`
  with a GitHub release carrying its changelog section. It is published as
  `pygeodetic-engine`, since PyPI refuses `geodetic-engine` as too close to
  the existing `geodeticengine`; it is still imported as `geodetic_engine`.
  `geodetic_engine.__version__` is read from the installed package's metadata,
  so it reports the version that was published.
- Installed packages reject a pyproj linked to a different PROJ. The custom
  wheels honor `PROJ_DATA` ahead of their bundled database, and the documented
  installation commands select the exact pinned wheel even when another
  pyproj is already installed. The wheel includes the official OSDU catalogue;
  `geodetic-osdudb build --official` verifies and builds it offline.
- The source-built test suite runs on CPython 3.15 as well as 3.13, and the
  pyproj wheel workflow also builds CPython 3.15 wheels, without changing the
  minimum supported Python version.
- The pyproj wheel workflow caches native dependencies and PROJ per platform;
  wheels are still rebuilt and smoke-tested on every run. A manual clean
  rebuild can bypass the caches.
- `Transformation.transform_arrays()` returns owned NumPy axis buffers with
  provenance, without allocating Python objects per output point.
  `transform_batches()` lazily processes numeric row batches without prefetch
  or retained history. Inputs are never modified; array execution uses private
  contiguous buffers in place through PROJ, vectorised validation and cached
  pipeline text. The existing tuple-based API and geodetic rules are preserved.
  `ArrayTransformationResult.metadata_json_dict()` exports provenance separately
  from coordinates for streaming adapters. An engine benchmark compares the
  numeric and legacy paths to raw pyproj and measures bounded-stream allocations.
- `geodetic_engine.geodesy.projection_factors`: grid convergence, point scale
  factor, meridional and areal scale and angular distortion at any point of a
  projected CRS, read through a bound CRS's base and a compound CRS's
  horizontal part, with the sign convention stated. Web Mercator's scales are
  given on its ellipsoid rather than PROJ's sphere.
  `ProjectionFactors.conformal` says whether the projection preserves angles,
  and the helpers that turn azimuths between grid and true north refuse one
  that does not. A CRS with no map projection raises the new
  `UnsupportedCRSError`, which the bin grid module's own `UnsupportedCRSError`
  also is. Documented in the geodesy user guide.
- `geodetic_engine.welltrajectory`: well trajectories from directional
  surveys, by minimum curvature, georeferenced in a CRS on its own datum by
  one of four methods, with dogleg severity, interpolation along the arcs and
  3D plots. A survey whose first station is not at MD 0 is tied in there, at
  the wellhead. Azimuths against grid north need a projection that preserves
  angles at the wellhead, as does `GridNorthLocal`; azimuths against true
  north are placed in any geographic or projected CRS. LMP integrates from
  the surveyed stations, so points added between them never move them, and a
  step giving more than a million points is refused. The input is a
  `TrajectoryInput`, built from arrays, rows, a pandas DataFrame, a CSV survey
  file, or an OSDU `convertTrajectory` request body read as the service reads
  it, and the result a `WellTrajectory`. The CSV reader finds the survey
  columns by their usual names or by name given as an argument, ignores other
  columns, detects the delimiter, takes the unit from a name such as
  `MD (ft)`, and reads the wellhead and the settings from a header under
  their usual names; a unit it cannot read, or one that disagrees with a
  column's own, is refused, never defaulted. It also reads a survey report as
  it is: free text above a table lined up with spaces, with a line of units,
  in UTF-8 or Latin-1, taking only the name and the north reference from the
  free text. A synthetic survey file and the survey report of Volve F-1, a
  real well, ship in `example_data`. Plotting needs the new `plot` extra,
  which the `docs` extra includes; `open_in_browser` serves a figure at an
  unguessable local address. Documented in a user guide section of its own,
  the API reference and an example notebook.
- Documentation site built with Sphinx and published to GitHub Pages: getting
  started, a user guide for every module, executed examples, a generated API
  and command-line reference, background, and a list of known issues and
  workarounds (#1).
- `AppliedOperation.bound_operations`: the operations the CRSs themselves
  declared when the route is `bound`, so a pair of bound CRSs reports both
  codes instead of none.
- `operation=` accepts a `pyproj.crs.CoordinateOperation` as the operation
  itself, applied as stated.
- A longitude beyond a full turn is refused with `CoordinateOutOfRangeError`,
  as an impossible latitude already was.
- `geodetic_engine.bingrid`: seismic bin grids. P6 bin grid to map grid
  conversion, run as PROJ's affine operation with the coefficients PROJ gives
  EPSG methods 9666 and 1049, four-corner QC and squaring, outlines, and
  conversion to another CRS through `geodesy`. The bin grid scale factor is
  PROJ's point scale factor at the grid centre.
  `geodetic_engine.bingrid.matching` assigns a legacy dataset to a stored grid.
  The defects of the OSDU Java service's bin grid computation are not
  reproduced; each has a test marked `java_defect` stating the correct
  behaviour.
- OSDU record ids, such as
  `opendes:reference-data--CoordinateReferenceSystem:BoundProjected:EPSG::23031_EPSG::1133`
  or `opendes:reference-data--CoordinateTransformation:EPSG::1612`, resolve
  wherever an authority code does: CRS inputs, `operation=`, and the new
  `CoordinateReferenceSystem.from_osdu_id`, which also takes a bare `data.ID`.
  `geodetic-osdudb build` records the id of every catalogue record against the
  object it names, including EPSG objects the base `proj.db` already defines,
  in a new `geodetic_engine_osdu_object_identifier` table keyed by scheme and
  id.
  The data partition and any version separator are ignored. Lookup is exact
  and table-only: an id is never decoded from its spelling or matched
  approximately, so a mistyped id is refused rather than resolved to a near
  miss. A bound CRS's id resolves to the bound CRS. Ids that name nothing are
  listed in the report with the reason, an id published for two objects is
  recorded for neither, an append that would move an id to another object, or
  publish an earlier id for more than one object, is refused without
  `--overwrite-rows`, which moves or removes it, and validation checks every id
  still names an object. Each id is also written as a PROJ alias (source `OSDU_ID`)
  for tools reading the database through PROJ; PROJ matches aliases
  approximately, so `--no-osdu-id-aliases` / `osdu_id_aliases = false` leaves
  them out. `inspect` counts the ids by scheme. The OSDU user guide shows how
  to instantiate CRSs, bound CRSs and operations by id, and section 8 of the
  worked examples notebook runs those examples against a small database it
  builds first, since an id resolves only once its record is in `proj.db`.
- OSDU persistable references: `geodetic-osdudb build` records the
  `PersistableReference` every catalogue record publishes, verbatim, against
  the record's id, including for EPSG objects the base `proj.db` already
  defines, in a new `geodetic_engine_osdu_persistable_reference` table. The
  table is keyed by record id with a foreign key to the identifier table, and
  a view joins each reference to its object. Each row also records the kind,
  stated name, `authCode`, version and SHA-256. A record that states no
  reference (every geocentric CRS), or one that cannot be read or states the
  wrong kind of object, never fails the build: it is not recorded, and it is
  listed in the report's new `persistable_references` section with the
  reason. A reference that disagrees with its record, such as an `authCode`
  naming another code, is recorded as published with a warning. An append that
  would change a recorded reference is refused without `--overwrite-rows`, and
  one whose catalogue no longer states a usable reference keeps the recorded
  one, with a warning, unless `--overwrite-rows` removes it.
  Validation checks every digest and kind. `--no-persistable-references` /
  `osdu_persistable_references = false` leaves the references out.
  `geodetic_engine.persistablereference` gains
  `persistable_reference_from_catalog`, `persistable_references_from_catalog`,
  `export_persistable_references_from_catalog` (JSON, JSONL or CSV),
  `missing_reference_reason`, `pretty_persistable_reference` (indented JSON,
  optionally with the ESRI WKT laid out over lines for reading),
  `CatalogPersistableReference` and `AmbiguousCatalogReferenceError`.
  `CoordinateReferenceSystem.persistable_reference_from_catalog()` and
  `AppliedOperation.persistable_reference_from_catalog()` look up the
  reference for a CRS or for the operation applied. `esriwkt.pretty` lays ESRI
  WKT out, changing whitespace only. There is a new `geodetic-osdudb
  references` command, and `inspect` counts the references by kind.
- The official OSDU catalogue is committed and installed by default in the
  devcontainer. OSDU's public `CRS_CT.json` (Apache 2.0) is committed byte for
  byte as `catalogs/osdu/CRS_CT_osdu_official_crs_catalog.json`, with the OSDU
  commit and SHA-256 it came from in `CRS_CT_osdu_official_crs_catalog.source.json`
  and an entry in `NOTICE`. The new `scripts/install-osdu-projdb.sh` builds it
  into `build/proj.db`, recording that commit as the report's
  `source_version`, and links `local/proj-data/proj.db` to it; nothing is
  downloaded. The devcontainer runs it on creation and puts `local/proj-data`
  first on `PROJ_DATA`, so OSDU CRSs, bound CRSs, transformations, record ids
  and persistable references resolve out of the box, and the documentation
  build runs it too. A committed catalogue changed by a pull is imported again
  on the next run, and `--check`, run on every start, says when it has not
  been yet. A failure never fails container creation: it prints a warning
  saying why and keeps an earlier `build/proj.db` in use, or, without one,
  says that no OSDU objects are available and links the stock database
  instead; `--strict` makes it exit non-zero. A `build/proj.db` built for
  another PROJ release or database layout, which PROJ cannot open, is never
  linked: it is moved to `build/proj.db.stale` and the official catalogue is
  built from scratch. `--update` first
  replaces the committed catalogue with the newest OSDU publishes, for the
  change to be reviewed and committed, through the new `geodetic-osdudb
  download` and `geodetic_engine.osdudb.download_official_catalog`. These read
  it through GitLab's API, at `master` or any `--ref`, and write nothing
  unless it arrived whole, matches the digest the server states and reads as a
  manifest; otherwise the new `CatalogDownloadError` is raised and the
  committed copy is left as it was. The installed `proj.db` is still never
  modified, and the tests still run against it alone in CI.
- Custom OSDU catalogues on top of the official one. Appended with
  `--overwrite-rows`, a catalogue's own CRSs and transformations are added, a
  record it states differently replaces the earlier definition, and one it
  states identically is left untouched. Every replacement is named: the build
  summary lists each replaced definition with the columns that changed, each
  OSDU id now naming another object, and each persistableReference replaced or
  removed as a `WARNING`, and the report records them under `overrides`, with
  the counts `objects_replaced`, `identifiers_moved` and
  `persistable_references_replaced`. A collision refused without
  `--overwrite-rows` now says how to let the source replace the earlier
  definition. `scripts/install-osdu-projdb.sh` builds every catalogue in
  `local/catalogs/custom/`, and each `--custom`, on top of the official one on
  every run, importing each code space it publishes records under except
  EPSG, so they stay on top when the official catalogue is imported again; one
  that cannot be built is a warning, or an error with `--strict`. The console
  names the first 25 replacements of each kind, and the log file and report
  every one.
- `TransformationFailedError.point` and `.detail`: the index of the point a
  transformation failed for, counted in the batch or stream, and what is wrong
  with it, without the `point N` its message starts with. When the failure is
  not one point's, `point` is None and `detail` is the whole message.

### Changed

- `geodesy` and `persistablereference` no longer import each other (#29).
  proj.db access, OSDU record ids, the PROJJSON inspection payloads need, the
  `xy` axis-order model, the Helmert algebra, and `GeodesyError`,
  `UnembeddableOperationError` and `NotCollapsibleError` moved to a private
  lower layer, `geodetic_engine._referencing`. Every public import path still
  works, re-exporting the same objects, so `except` clauses match as before;
  only `geodetic_engine.geodesy.utils.helmert` and `.abridged`, never
  documented, are gone, with their names still in `geodesy.utils`. A traceback
  names the three moved exceptions by their new module. Importing
  `persistablereference` no longer loads `geodesy`, and importing `geodesy`
  now loads `persistablereference` up front, about 20 ms of a 1.2 s import.
  `persistable_reference_from_catalog` and `missing_reference_reason` accept
  any `ResolvedCrs`, an object with the `definition` it was resolved from and
  its pyproj `crs`, as a `CoordinateReferenceSystem` is. `lint-imports`
  ([import-linter](https://import-linter.readthedocs.io/)) now runs in the
  lint workflow and enforces the layering, that `welltrajectory`, `bingrid`
  and `geojson` do not import each other, and that `units` imports neither
  `geodesy` nor a domain package.

- `welltrajectory.UnitError` is also a `units.UnitError`, and so a
  `ValueError`; it is still a `WellTrajectoryError`. Some of its messages for a
  unit persistableReference are worded differently, and a unit that is not a
  string is refused as one rather than read as its text. A unit payload is
  URL-decoded as `persistablereference` decodes any payload, at most twice and
  `+` as a space, so one encoded three times, or with only its quotes encoded,
  is no longer read.

- `geodetic-osdudb build` logs a bound CRS it cannot import, such as the NTF
  (Paris) ones in the official catalogue, as a warning rather than an error.
  It is still skipped and listed in the build report.
- The default base database of a build skips a database this package built,
  so a build still starts from the official `proj.db` when an enriched one is
  ahead of it on PROJ's search path. That includes the OSDU database the wheel
  ships.
- An OSDU id the active `proj.db` cannot answer, because it records no OSDU
  ids, is refused with a message that names `active_database()` and
  `use_bundled_database()`.
- PROJ 9.9.0 with EPSG v13.102 and proj-data 1.25, up from PROJ 9.8.1 with
  EPSG v12.029 and proj-data 1.24; pyproj stays at 3.8.0. PROJ 9.9.0 refuses
  a `proj.db` with database layout 1.6, so a database built on PROJ 9.8.1 must
  be rebuilt. Every workaround on the known-issues page was re-checked and is
  still needed.
- Examples, docs and tests name `EPSG:11559` instead of `EPSG:9484`, which EPSG
  v13.102 deprecated and restated from ETRS89. The test dataset follows the
  v13.102 changes to `EPSG:28991`, `EPSG:2180` and four deprecated vertical
  operations; no expected coordinate changed.
- `available_operations` can list many more candidates for a pair whose
  datums have no area of use in common: PROJ 9.9.0 no longer drops chains
  whose steps do not overlap when extents are ignored (OSGeo/PROJ#4699). Such
  a candidate has no `area_of_use`.

### Fixed

- A unit persistableReference as the OSDU unit catalogue publishes it, a `UAD`
  whose `baseMeasurement` ancestry is the Energistics dimension, `L` for a
  length or `A` for an angle, is read. It was refused as not a length or not
  an angle, so a survey or a height unit given by such a payload failed.

- A `proj.db` whose path holds `#`, `?` or `%`, as one installed under a
  directory such as `C#` does, is read as the file PROJ reads. The package's
  read-only lookups, and the Python fallback in
  `scripts/install-osdu-projdb.sh`, put the path into a SQLite `file:` URI as
  it was, which reads those characters as a fragment, a query and an escape,
  so they opened another file: OSDU record ids, bound CRSs, skip reasons, grid
  names and persistable references were not found there,
  `default_base_proj_db()` found the search path ambiguous, and builds failed.
  After a `#` or `?`, `mode=ro` was lost as well, so SQLite could create an
  empty database named after the path up to that character.
- `geodetic-osdudb build` and `geodetic-projdb build` work on Windows.
  Validation stages the database as `proj.db` in the calling process, so the
  temporary copy is removed only after the validation process, in which PROJ
  holds it open, has exited. Publication syncs the staged database through a
  writable handle and skips the directory sync Windows does not have. A
  database that cannot be replaced, most often because another process such
  as a notebook has it open through PROJ, now raises `ProjDbBuildError` with
  the cause and is left unchanged. The
  tests now also run on Windows, against the pinned pyproj wheel, with a
  build of the official OSDU catalogue.
- The pyproj wheel build installs macOS dependencies in a writable runner
  directory and builds curl with OpenSSL. Its Windows smoke test closes the
  temporary SQLite database before cleanup.
- Engineering CRSs now honour the `xy` value order. PROJ's `always_xy` never
  normalises an engineering CRS, and PROJ reads the origin of a Similarity
  transformation stated in a northing-first projected CRS in declared order
  even where the authority stated it easting-first (EPSG's own `EPSG:1035`
  does); both transposed coordinates silently. The package now adds the
  missing swap and settles the ordinate convention from the operation's area
  of use, refusing the operation when it cannot. Documented as a workaround
  in `transformation.py` and on the known-issues page.
- A grid the compiled pipeline must read is checked on disk, so a stated
  operation (OSDU payload) or a bound-CRS chain whose grid is absent raises
  `MissingGridError` at construction rather than failing at the first point
  or being reported as an unavailable operation.
- `to_dataframe()` no longer produces duplicate column labels for a CRS whose
  axes share an abbreviation (`EPSG:3388`).
- The devcontainer no longer patches the installed `proj.db` in place or links
  grids into the installed data directory; local grids are read from
  `local/grids/` through `PROJ_DATA`, and a patched database is written only
  under the repository. `tests/test_environment.py` guards this.

### Security

- certifi 2026.10.19 or later is required, and the lock file takes certifi
  2026.10.23, up from 2026.7.22. httpx, through which the Georepository client
  and the OSDU catalogue download connect, and PROJ's network access through
  pyproj verify TLS against certifi's roots unless an environment variable such
  as `SSL_CERT_FILE` names another bundle. Releases before 2026.10.18 trust
  emSign ECC Root CA - G3, under which intermediate CA keys were compromised
  (GHSA-6q48-6c7w-9gw2); 2026.10.18 also dropped emSign's unaffected roots,
  which 2026.10.19 restored.
- filelock 4.2.1 or later is required, and the lock file takes filelock 4.2.9,
  up from 3.32.6. The OSDU database writer locks its output with `FileLock`,
  which on Linux is `UnixFileLock`; before 4.2.1 that truncates and changes the
  mode of a file another user renames onto the lock path
  (GHSA-69hj-f68j-2879), and twelve further advisories cover filelock's other
  lock types.
- The lock file takes Pillow 13.0.0, up from 12.3.0, for 41 advisories in
  image decoders and encoders. Pillow comes in only through matplotlib in the
  `dev` extra; the package does not use it.

## 0.1.0

First version.
