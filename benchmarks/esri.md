# Esri batch comparison with 0.5.1

The [full run](esri.json) compares `2e3d0ba` (v0.5.1) with `fe543e4`.
The [public refinement run](esri-recheck.json) compares `6ebeb9c` with
`fe543e4`: v0.5.1 did not expose source and target step controls.
These are local measurements, not service latency guarantees.

## Reproduce

Run in the development container, from the candidate checkout, with the
same `PROJ_DATA` for both versions. The script only reads the other checkout.

```sh
git worktree add --detach /tmp/geodetic-79-baseline v0.5.1
git worktree add --detach /tmp/geodetic-79-reviewed 6ebeb9c
export OPENBLAS_NUM_THREADS=1
uv run --no-sync python scripts/compare_esri.py --refinement /tmp/geodetic-79-reviewed > benchmarks/esri-recheck.json
uv run --no-sync python scripts/compare_esri.py /tmp/geodetic-79-baseline > benchmarks/esri.json
git worktree remove /tmp/geodetic-79-reviewed
git worktree remove /tmp/geodetic-79-baseline
```

The [runner](../scripts/compare_esri.py) alternates baseline and candidate
order over five rounds. Each workload gets a fresh interpreter on the first
allowed logical CPU. The first call
is cold; warm times are medians of at least three further calls totaling at
least 25 ms. Data generation, initial imports and operation resolution are
outside these timings. Lazy imports triggered by a workload are included.
Deterministic decoded objects use no randomness. Some inputs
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
| package | 1 | 410.5 / 414.2 | 39.9 / 39.9 | 31.8 / 31.8 | 28.0 / 28.0 |
| package | 2 | 410.7 / 416.7 | 79.7 / 79.8 | 53.0 / 53.0 | 39.1 / 39.1 |
| package | 4 | 426.7 / 434.8 | 159.5 / 159.5 | 92.8 / 92.9 | 76.8 / 76.7 |
| geodesy | 1 | 1805.2 / 748.5 | 95.8 / 59.3 | 87.6 / 51.1 | 83.6 / 47.3 |
| geodesy | 2 | 1803.8 / 745.2 | 191.5 / 118.6 | 151.4 / 86.6 | 124.4 / 67.5 |
| geodesy | 4 | 1882.4 / 755.4 | 383.0 / 237.2 | 276.3 / 155.0 | 246.5 / 133.4 |
| geometry | 1 | 1916.5 / 825.6 | 100.4 / 68.0 | 92.2 / 59.8 | 88.2 / 55.9 |
| geometry | 2 | 1919.7 / 827.7 | 200.7 / 135.8 | 158.5 / 103.5 | 129.3 / 84.4 |
| geometry | 4 | 1951.3 / 846.2 | 401.6 / 271.7 | 287.7 / 188.8 | 255.8 / 167.1 |
| read_esri_batch | 1 | 1917.7 / 834.8 | 100.4 / 68.0 | 92.2 / 59.7 | 88.3 / 55.9 |
| read_esri_batch | 2 | 1932.4 / 830.5 | 200.9 / 135.8 | 158.5 / 103.1 | 129.1 / 83.6 |
| read_esri_batch | 4 | 1973.0 / 856.1 | 401.9 / 271.8 | 288.1 / 188.8 | 256.0 / 167.2 |

Deferring pandas and Shapely reduced the single-worker reader import by
56% and four-worker private memory by 89 MiB. Array-only workloads do not
need the geometry backend. Its first use is included in cold parsing below.

## Geometry workloads

Warm medians in milliseconds and process peak RSS in MiB, **0.5.1 / candidate**.
The timings compare default processing, not raw reads against normalized ones.

| Workload | Parse | Transform | Peak RSS |
|---|---:|---:|---:|
| 100,000 point features | 230.60 / 213.16 | 9.19 / 10.05 | 139.89 / 92.85 |
| 2M multipoint vertices | 541.72 / 524.68 | 167.94 / 166.85 | 213.45 / 193.71 |
| 100k geographic line | 30.00 / 27.84 | 9.33 / 8.65 | 122.67 / 87.46 |
| 100k ED50 line, EPSG:1613 | 29.64 / 29.32 | 38.89 / 38.57 | 124.75 / 89.54 |
| 1M Web Mercator line | 309.27 / 280.20 | 81.02 / 77.61 | 295.98 / 268.32 |
| 1,999,998 projected vertices | 614.67 / 559.65 | 161.50 / 156.65 | 487.54 / 469.38 |
| 2M polygon vertices, 100k features | 787.97 / 778.54 | 121.49 / 130.46 | 254.97 / 216.45 |
| 5,000 shells with holes | 57.68 / 51.54 | 3.48 / 3.66 | 114.44 / 82.36 |
| 1,600 holes in one shell | 5.36 / 4.86 | 0.58 / 0.60 | 105.46 / 74.03 |
| Caps, annuli, crossings and empty features | 136.73 / 141.76 | 34.66 / 36.14 | 106.44 / 79.02 |
| Overlapping and degenerate rings, lenient | 9.12 / 10.13 | 0.20 / 0.20 | 105.18 / 74.23 |

Straight source subdivision alone, from two endpoints to 1,999,998 vertices,
took 25.18 / 26.68 ms warm (MAD 0.59 / 1.17 ms), 27.41 / 27.66 ms cold.

## Public `EsriBatch.transform` refinement

**Reviewed branch / candidate**. One million XY positions, two metres apart,
EPSG:3857 to EPSG:4326. The first two cases produce exactly 1,999,999
vertices, the specified budget. The third accepts all input chords.
`tracemalloc` records allocations in one extra call, excluding input creation
and outside the timed samples. This is not RSS. The first two results retain
61.1 MiB each, including independent provenance columns.

| Constraint | Warm ms | MAD ms | Peak traced MiB | Peak RSS MiB |
|---|---:|---:|---:|---:|
| `max_source_step=1` | 159.08 / 154.33 | 0.94 / 2.53 | 130.25 / 107.36 | 226.67 / 201.16 |
| `max_target_step=1e-5` | 612.98 / 525.47 | 2.30 / 2.51 | 192.96 / 129.54 | 296.89 / 248.79 |
| `max_target_step=1` | 176.46 / 88.25 | 1.75 / 0.82 | 38.41 / 30.78 | 129.08 / 125.06 |

Checking step limits before projecting midpoints halved warm time for the
already acceptable edges. Splitting growing runs of edges into work blocks
reduced peak tracked allocation by 33% for adaptive subdivision. Fixed-step
interpolation uses contiguous scratch blocks before writing to strided
output. Total memory is not constant: buffers for source and target rows,
part indices and provenance still scale with the data. Cap output with
`max_vertices` and process separate pages for a smaller working set.

### Investigating differences above 10%

- Cold parsing costs more when the first read needs GEOS: shells 62 / 94 ms,
  holes 7 / 46 ms, seams 139 / 224 ms and malformed rings 10 / 51 ms.
  Profiling confirmed that the first seam read imports Shapely and
  `numpy.ma` (86 ms in the import machinery). The baseline paid those costs
  at module import. The costs are deferred, not eliminated for these cases.
- Warm malformed-ring parsing rose 11% in the full run. A follow-up on CPU 2
  with resident interpreters, one warm-up and nine alternating rounds of 15
  reads measured 9.48 / 9.65 ms (MAD 0.11 / 0.21 ms), a 1.7% difference.
  No other warm workload or peak RSS regressed by more than 10%.
