# Esri batch comparison with 0.5.1

The [full run](esri.json) compares `2e3d0ba` (v0.5.1) with `f4c9023`.
The [follow-up](esri-recheck.json) compares the same baseline with `0b4da9d`,
which removes the temporary list of point tuples. It repeats the three cases
with timing increases above 10%. These are local measurements, not service
latency guarantees.

## Reproduce

Run in the development container, from the candidate checkout, with the
same `PROJ_DATA` for both versions. The script only reads the other checkout.

```sh
git worktree add --detach /tmp/geodetic-79-baseline v0.5.1
export OPENBLAS_NUM_THREADS=1
uv run --no-sync python scripts/compare_esri.py /tmp/geodetic-79-baseline > benchmarks/esri.json
uv run --no-sync python - <<'PY' > benchmarks/esri-recheck.json
import json, os
from pathlib import Path
from scripts import compare_esri as bench
os.sched_setaffinity(0, {2})
bench.IMPORTS = ()
bench.CASES = ("points", "multipoint", "seams")
print(json.dumps(bench.compare(Path("/tmp/geodetic-79-baseline")), indent=2))
PY
git worktree remove /tmp/geodetic-79-baseline
```

The [runner](../scripts/compare_esri.py) alternates baseline and candidate
order over five rounds. Each workload gets a fresh interpreter on the first
allowed logical CPU (0 in the full run, 2 in the follow-up). The first call
is cold; warm times are medians of at least three further calls totaling at
least 25 ms. Data generation, imports and operation resolution are outside
these timings. Deterministic decoded objects use no randomness. Some inputs
reuse identical Python objects, so peak RSS is **not** an estimate of JSON
decoding cost. It includes the interpreter, input, outputs, provenance and
temporaries. The JSON records medians, median absolute deviations (MAD),
warm vertices/s and features/s, Git revisions, hardware, versions and
database SHA-256 digests. Both runs used the same two database fingerprints,
Python 3.13.18, PROJ 9.9.0 and pyproj 3.8.0 on an i9-13950HX under WSL2.

## Cold imports

Independent processes import concurrently and remain alive until Linux
`smaps_rollup` is sampled. Time is the median per worker; memory is the sum
across workers in MiB. RSS counts shared pages repeatedly, PSS apportions
them, and private memory sums clean and dirty private pages. Each cell is
**0.5.1 / candidate**.

| Import | Workers | ms | RSS | PSS | Private |
|---|---:|---:|---:|---:|---:|
| package | 1 | 267 / 265 | 39.9 / 39.8 | 31.9 / 31.9 | 28.2 / 28.3 |
| package | 2 | 330 / 334 | 79.7 / 79.7 | 53.0 / 53.0 | 39.1 / 39.3 |
| package | 4 | 321 / 332 | 159.5 / 159.3 | 93.0 / 92.9 | 76.7 / 76.6 |
| geodesy | 1 | 1124 / 473 | 95.8 / 59.3 | 87.6 / 51.3 | 83.8 / 47.5 |
| geodesy | 2 | 1412 / 560 | 191.6 / 118.5 | 151.3 / 86.3 | 124.2 / 67.1 |
| geodesy | 4 | 1437 / 600 | 383.0 / 236.8 | 276.4 / 154.8 | 246.5 / 133.2 |
| geometry | 1 | 1359 / 559 | 100.4 / 69.0 | 92.3 / 60.9 | 88.4 / 57.2 |
| geometry | 2 | 1231 / 556 | 200.8 / 138.0 | 157.9 / 103.7 | 129.1 / 82.3 |
| geometry | 4 | 1434 / 678 | 401.4 / 276.2 | 287.8 / 186.7 | 255.7 / 162.7 |
| read_esri_batch | 1 | 1254 / 633 | 100.5 / 71.1 | 92.3 / 63.0 | 88.5 / 59.2 |
| read_esri_batch | 2 | 1464 / 671 | 200.6 / 141.9 | 158.4 / 107.8 | 129.3 / 86.8 |
| read_esri_batch | 4 | 1432 / 691 | 401.6 / 284.1 | 287.9 / 194.9 | 255.9 / 171.0 |

Deferring pandas cut the single-worker reader import by about 50% and
four-worker private memory by 85 MiB. Geometry still loads Shapely for
predicates, overlays and exports. Raw ingestion needs no geometry per feature.

## Geometry workloads

Warm medians in milliseconds and process peak RSS in MiB, **0.5.1 / candidate**.
Point numbers are from the follow-up; all other rows are from the full run.
The timings compare default processing, not raw reads against normalized ones.

| Workload | Parse | Transform | Peak RSS |
|---|---:|---:|---:|
| 100,000 point features | 184.69 / 174.00 | 6.82 / 8.15 | 139.3 / 95.9 |
| 2M multipoint vertices | 363.40 / 396.10 | 114.27 / 109.64 | 213.2 / 196.4 |
| 100k geographic line | 20.15 / 17.32 | 5.72 / 5.35 | 122.7 / 91.3 |
| 100k ED50 line, EPSG:1613 | 22.17 / 18.14 | 25.99 / 27.14 | 124.8 / 92.7 |
| 1M Web Mercator line | 243.83 / 184.42 | 65.24 / 51.16 | 296.2 / 271.1 |
| 1,999,998 projected vertices | 419.19 / 380.37 | 103.16 / 99.19 | 486.8 / 472.0 |
| 2M polygon vertices, 100k features | 522.43 / 572.29 | 79.19 / 81.71 | 254.8 / 206.4 |
| 5,000 shells with holes | 35.27 / 31.89 | 2.03 / 2.06 | 114.5 / 82.2 |
| 1,600 holes in one shell | 3.66 / 3.08 | 0.39 / 0.36 | 105.1 / 74.8 |
| Caps, annuli, crossings and empty features | 83.06 / 78.87 | 20.70 / 20.98 | 106.2 / 79.2 |
| Overlapping and degenerate rings, lenient | 5.38 / 5.45 | 0.11 / 0.12 | 105.1 / 74.3 |

Straight source subdivision alone, from two endpoints to 1,999,998 vertices,
took 19.91 / 18.31 ms warm (MAD 0.29 / 0.85 ms), 19.80 / 20.05 ms cold.
The long-line transform processed 20.16 million vertices/s on the candidate.
Two million XY pairs need 30.5 MiB for coordinates alone. Projection
also owns separate provenance columns; refinement stores source rows, part
indices and the active edges. Set `max_vertices` to bound growth.

### Investigating differences above 10%

- Point parsing was 15.8% slower in the full run. Writing straight into the
  coordinate array instead of staging tuples brought parsing below the
  baseline, at 575k features/s, and cut peak RSS by 31%. The follow-up's
  short point transform was 19% slower. Isolating just projection on CPU 2
  with two resident interpreters, one warm-up and 11 alternating rounds of
  30 calls each gave 6.34 / 6.29 ms (MAD 0.09 / 0.07 ms). The slowdown did
  not repeat under sustained load.
- The first multipoint projection was 12.5% slower in the full run. It did
  not repeat (112.79 / 110.54 ms cold in the follow-up); warm projection was
  faster in both runs.
- Cold seam parsing consistently costs about 20 ms more (85 / 105 ms).
  Tracing imports showed Shapely's `to_ragged_array` calls `numpy.unique`,
  which loads `numpy.ma` on first use. Previously pandas loaded it at import.
  Ordinary numeric transforms avoid that import; subclasses and object arrays
  still undergo mask validation. Warm seam parsing was faster in both runs.
