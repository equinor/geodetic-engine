# Esri batch and operation discovery comparison with main

The [full run](esri.json) compares `009a6e6` (main, same tree as v0.5.1)
with `0d65a86`. The [public refinement run](esri-recheck.json) compares
`7bec7a0` (before the final winding and closure fixes) with `0d65a86`:
main did not expose source and target step controls.
These are local measurements, not service latency guarantees.

## Reproduce

Run in the development container, from the candidate checkout, with the
same `PROJ_DATA` for both versions. The script only reads the other checkout.

```sh
git worktree add --detach /tmp/geodetic-79-baseline 009a6e6
git worktree add --detach /tmp/geodetic-79-reviewed 7bec7a0
export OPENBLAS_NUM_THREADS=1
uv run --no-sync python scripts/compare_esri.py --refinement /tmp/geodetic-79-reviewed > benchmarks/esri-recheck.json
uv run --no-sync python scripts/compare_esri.py /tmp/geodetic-79-baseline > benchmarks/esri.json
git worktree remove /tmp/geodetic-79-reviewed
git worktree remove /tmp/geodetic-79-baseline
```

The [runner](../scripts/compare_esri.py) alternates baseline and candidate
order over five rounds. Each geometry workload and the discovery suite get
a fresh interpreter on the first allowed logical CPU. The first call is
cold; warm times are medians of at least three further calls totaling at
least 25 ms. Geometry timings exclude data generation, initial imports and
operation resolution. Lazy imports triggered by a workload are included.
Deterministic decoded objects use no randomness. Some inputs
reuse identical Python objects, so peak RSS is **not** an estimate of JSON
decoding cost. It includes the interpreter, input, outputs, provenance and
temporaries. The JSON records medians, median absolute deviations (MAD),
warm vertices/s and features/s, Git revisions, hardware, versions and
database SHA-256 digests. Both runs used the same two database fingerprints,
Python 3.13.18, PROJ 9.9.0 and pyproj 3.8.0 on an i9-13950HX under WSL2.

## Operation discovery

Time in milliseconds for `available_operations`, **main / candidate**.
First calls are per route in the order below, so only the first route
starts with a fresh process. The EPSG:23031 search uses the source extent
`(450000, 6500000, 460000, 6510000)`. Median candidate counts agree on all routes.

| EPSG route | Candidates | First ms | Warm ms | Warm change |
|---|---:|---:|---:|---:|
| 23031 to 4326 | 5 | 114.32 / 108.89 | 53.46 / 45.96 | -14.0% |
| 4230 to 4326 | 43 | 34.32 / 35.20 | 47.06 / 34.90 | -25.8% |
| 4267 to 4326 | 79 | 102.13 / 104.30 | 81.00 / 79.54 | -1.8% |
| 4326 to 3857 | 1 | 2.48 / 2.04 | 0.69 / 0.65 | -5.9% |
| 27573 to 4326 | 2 | 7.43 / 6.80 | 4.63 / 3.87 | -16.4% |

Discovery now checks the existing operation's pipeline before rebuilding
endpoint CRSs to distinguish a null operation from a coincident datum
change. All five warm medians were lower in this run. A separate comparison
with main matched the ordering and shared metadata of 197 candidates and
the coordinate bytes, pipelines and database fingerprints for 11,011
input vertices on 11 routes, both with and without midpoint refinement.

## Cold imports

Independent processes import concurrently and remain alive until Linux
`smaps_rollup` is sampled. Time is the median per worker; memory is the sum
across workers in MiB. RSS counts shared pages repeatedly, PSS apportions
them, and private memory sums clean and dirty private pages. Each cell is
**main / candidate**.

| Import | Workers | ms | RSS | PSS | Private |
|---|---:|---:|---:|---:|---:|
| package | 1 | 355.9 / 336.8 | 39.9 / 39.9 | 31.8 / 31.8 | 27.8 / 27.9 |
| package | 2 | 368.2 / 382.2 | 79.9 / 79.8 | 52.8 / 52.9 | 38.9 / 39.0 |
| package | 4 | 537.9 / 491.2 | 159.5 / 159.5 | 92.8 / 92.7 | 76.7 / 76.6 |
| geodesy | 1 | 1608.5 / 617.0 | 95.8 / 59.8 | 87.5 / 51.7 | 83.5 / 47.8 |
| geodesy | 2 | 1918.1 / 679.3 | 191.5 / 119.7 | 151.2 / 87.5 | 123.9 / 68.4 |
| geodesy | 4 | 2035.8 / 934.8 | 383.3 / 239.4 | 276.2 / 157.0 | 246.5 / 135.5 |
| geometry | 1 | 1480.4 / 704.1 | 100.4 / 68.5 | 92.1 / 60.2 | 88.1 / 56.3 |
| geometry | 2 | 1882.8 / 817.7 | 200.6 / 136.9 | 158.2 / 104.4 | 129.1 / 85.1 |
| geometry | 4 | 3122.5 / 1425.3 | 401.7 / 274.1 | 287.8 / 190.9 | 255.8 / 169.3 |
| read_esri_batch | 1 | 1833.0 / 1010.2 | 100.5 / 68.5 | 92.2 / 60.2 | 88.2 / 56.3 |
| read_esri_batch | 2 | 1905.3 / 993.0 | 200.8 / 137.1 | 158.3 / 104.4 | 128.9 / 85.0 |
| read_esri_batch | 4 | 2530.3 / 1119.9 | 401.8 / 274.0 | 288.0 / 190.9 | 255.9 / 169.5 |

Deferring pandas and Shapely reduced the single-worker reader import by
45% and four-worker private memory by 86 MiB. Array-only workloads do not
need the geometry backend. Its first use is included in cold parsing below.

## Geometry workloads

Warm medians in milliseconds and process peak RSS in MiB, **main / candidate**.
The timings compare default processing, not raw reads against normalized ones.

| Workload | Parse | Transform | Peak RSS |
|---|---:|---:|---:|
| 100,000 point features | 221.86 / 222.79 | 11.38 / 9.61 | 140.21 / 93.16 |
| 2M multipoint vertices | 587.91 / 509.30 | 190.66 / 164.75 | 213.73 / 194.38 |
| 100k geographic line | 36.58 / 39.45 | 10.46 / 13.00 | 122.61 / 87.76 |
| 100k ED50 line, EPSG:1613 | 37.16 / 29.14 | 51.71 / 49.77 | 125.09 / 89.53 |
| 1M Web Mercator line | 375.10 / 333.34 | 85.39 / 94.83 | 296.05 / 269.08 |
| 1,999,998 projected vertices | 646.91 / 526.26 | 134.78 / 125.44 | 487.11 / 469.89 |
| 2M polygon vertices, 100k features | 713.92 / 646.42 | 95.65 / 113.83 | 254.79 / 217.74 |
| 5,000 shells with holes | 47.66 / 47.19 | 2.81 / 3.76 | 114.27 / 82.29 |
| 1,600 holes in one shell | 4.48 / 3.59 | 0.49 / 0.44 | 105.06 / 74.73 |
| Caps, annuli, crossings and empty features | 102.97 / 109.56 | 25.95 / 25.86 | 106.36 / 79.51 |
| Overlapping and degenerate rings, lenient | 8.74 / 8.55 | 0.16 / 0.22 | 105.00 / 74.75 |

Straight source subdivision alone, from two endpoints to 1,999,998 vertices,
took 26.78 / 31.17 ms warm (MAD 2.57 / 4.97 ms), 26.73 / 35.01 ms cold.

## Public `EsriBatch.transform` refinement

**Pre-fix PR / candidate**. One million XY positions, two metres apart,
EPSG:3857 to EPSG:4326. The first two cases produce exactly 1,999,999
vertices, the specified budget. The third accepts all input chords.
`tracemalloc` records allocations in one extra call, excluding input creation
and outside the timed samples. This is not RSS. The first two results retain
61.1 MiB each, including independent provenance columns.

| Constraint | Warm ms | MAD ms | Peak traced MiB | Peak RSS MiB |
|---|---:|---:|---:|---:|
| `max_source_step=1` | 132.92 / 130.17 | 6.35 / 4.20 | 107.36 / 107.36 | 202.18 / 202.16 |
| `max_target_step=1e-5` | 427.53 / 425.36 | 13.48 / 2.29 | 129.54 / 129.54 | 248.86 / 249.29 |
| `max_target_step=1` | 78.14 / 70.79 | 8.13 / 3.05 | 30.78 / 30.78 | 125.75 / 125.72 |

The winding check retains the endpoint-only fast path for short Web
Mercator edges. Peak traced memory was unchanged to two decimal places.
Total memory is not constant: buffers for source and target rows,
part indices and provenance still scale with the data. Cap output with
`max_vertices` and process separate pages for a smaller working set.

### Investigating differences above 10%

- Cold parsing pays for the deferred Shapely import on the first use of
  GEOS: shells 53 / 80 ms, holes 5 / 34 ms, seams 105 / 183 ms and
  malformed rings 10 / 48 ms. Warm times exclude this one-time cost.
- Several warm transform medians were higher in the full run. To separate
  process-to-process variability from steady-state costs, a follow-up kept
  both interpreters resident on the same logical CPU, discarded one warm-up
  and alternated order for nine rounds. The increases did not persist:
  geographic line 7.51 / 7.21 ms, Web Mercator 66.05 / 60.12 ms, polygons
  100.03 / 99.18 ms, shells 2.80 / 2.78 ms and malformed rings
  0.157 / 0.162 ms. These checks do not rule out first-call overhead.
- The same follow-up measured 0.119 / 0.115 ms for two-point parsing,
  0.089 / 0.090 ms for transformation and 22.63 / 22.40 ms for subdivision.
  The tables above retain the original five-round results.
