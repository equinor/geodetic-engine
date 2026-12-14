# Esri batch and operation discovery comparison with main

The [full run](esri.json) compares `009a6e6` (main, same tree as v0.5.1)
with `2e35fab`. The [public refinement run](esri-recheck.json) compares
`c827904` (before the seam and discovery fixes) with `2e35fab`:
main did not expose source and target step controls.
These are local measurements, not service latency guarantees.

## Reproduce

Run in the development container, from the candidate checkout, with the
same `PROJ_DATA` for both versions. The script only reads the other checkout.

```sh
git worktree add --detach /tmp/geodetic-79-baseline 009a6e6
git worktree add --detach /tmp/geodetic-79-reviewed c827904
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
| 23031 to 4326 | 5 | 114.85 / 117.87 | 55.18 / 50.57 | -8.4% |
| 4230 to 4326 | 43 | 36.33 / 37.10 | 39.17 / 39.63 | +1.2% |
| 4267 to 4326 | 79 | 106.68 / 107.32 | 89.07 / 88.65 | -0.5% |
| 4326 to 3857 | 1 | 2.34 / 2.09 | 0.80 / 0.66 | -17.0% |
| 27573 to 4326 | 2 | 7.20 / 7.45 | 3.64 / 3.99 | +9.5% |

Discovery now checks the existing operation's pipeline before rebuilding
endpoint CRSs to distinguish a null operation from a coincident datum
change. The largest relative warm increase was 9.5%, or 0.35 ms, on the registered chain
(MAD 0.19 / 0.30 ms). A separate comparison with `c827904` matched the
ordered datum steps and datum operation names and codes on 314 candidates.

## Cold imports

Independent processes import concurrently and remain alive until Linux
`smaps_rollup` is sampled. Time is the median per worker; memory is the sum
across workers in MiB. RSS counts shared pages repeatedly, PSS apportions
them, and private memory sums clean and dirty private pages. Each cell is
**main / candidate**.

| Import | Workers | ms | RSS | PSS | Private |
|---|---:|---:|---:|---:|---:|
| package | 1 | 419.2 / 439.4 | 39.9 / 39.8 | 31.9 / 31.8 | 28.1 / 28.0 |
| package | 2 | 398.5 / 350.6 | 79.5 / 79.6 | 52.6 / 52.8 | 38.6 / 38.9 |
| package | 4 | 418.8 / 461.8 | 159.7 / 159.5 | 93.0 / 92.9 | 76.7 / 76.7 |
| geodesy | 1 | 1495.0 / 584.8 | 95.8 / 59.8 | 87.6 / 51.7 | 83.6 / 47.8 |
| geodesy | 2 | 1545.5 / 635.3 | 191.1 / 119.5 | 151.3 / 87.5 | 124.7 / 68.7 |
| geodesy | 4 | 1949.8 / 790.5 | 383.3 / 239.3 | 276.4 / 156.9 | 246.5 / 135.5 |
| geometry | 1 | 1491.8 / 684.4 | 100.4 / 68.3 | 92.2 / 60.2 | 88.3 / 56.3 |
| geometry | 2 | 1726.2 / 737.6 | 200.6 / 136.8 | 158.3 / 104.3 | 129.2 / 85.2 |
| geometry | 4 | 2407.8 / 1091.4 | 401.7 / 273.6 | 287.7 / 190.6 | 255.7 / 169.0 |
| read_esri_batch | 1 | 1416.3 / 622.7 | 100.3 / 68.4 | 92.2 / 60.2 | 88.3 / 56.3 |
| read_esri_batch | 2 | 1772.0 / 706.7 | 200.6 / 136.7 | 158.6 / 104.5 | 129.3 / 85.5 |
| read_esri_batch | 4 | 2135.9 / 913.5 | 401.8 / 273.3 | 287.9 / 190.5 | 255.9 / 169.0 |

Deferring pandas and Shapely reduced the single-worker reader import by
56% and four-worker private memory by 87 MiB. Array-only workloads do not
need the geometry backend. Its first use is included in cold parsing below.

## Geometry workloads

Warm medians in milliseconds and process peak RSS in MiB, **main / candidate**.
The timings compare default processing, not raw reads against normalized ones.

| Workload | Parse | Transform | Peak RSS |
|---|---:|---:|---:|
| 100,000 point features | 205.36 / 164.52 | 7.37 / 7.90 | 140.14 / 93.30 |
| 2M multipoint vertices | 437.89 / 396.50 | 131.99 / 131.72 | 213.42 / 194.22 |
| 100k geographic line | 24.26 / 23.13 | 7.76 / 7.77 | 122.71 / 87.80 |
| 100k ED50 line, EPSG:1613 | 20.78 / 23.96 | 28.27 / 29.14 | 124.75 / 89.56 |
| 1M Web Mercator line | 332.62 / 262.78 | 88.73 / 73.41 | 296.01 / 268.95 |
| 1,999,998 projected vertices | 580.16 / 495.46 | 136.90 / 145.84 | 487.83 / 469.72 |
| 2M polygon vertices, 100k features | 621.33 / 621.20 | 103.21 / 101.36 | 254.78 / 216.30 |
| 5,000 shells with holes | 39.91 / 38.69 | 2.51 / 2.34 | 114.50 / 82.38 |
| 1,600 holes in one shell | 4.05 / 3.46 | 0.43 / 0.40 | 105.49 / 74.52 |
| Caps, annuli, crossings and empty features | 106.58 / 101.65 | 24.82 / 25.57 | 106.27 / 79.27 |
| Overlapping and degenerate rings, lenient | 6.96 / 7.15 | 0.13 / 0.15 | 105.17 / 74.82 |

Straight source subdivision alone, from two endpoints to 1,999,998 vertices,
took 20.60 / 21.41 ms warm (MAD 1.54 / 0.86 ms), 21.82 / 22.93 ms cold.

## Public `EsriBatch.transform` refinement

**Pre-fix PR / candidate**. One million XY positions, two metres apart,
EPSG:3857 to EPSG:4326. The first two cases produce exactly 1,999,999
vertices, the specified budget. The third accepts all input chords.
`tracemalloc` records allocations in one extra call, excluding input creation
and outside the timed samples. This is not RSS. The first two results retain
61.1 MiB each, including independent provenance columns.

| Constraint | Warm ms | MAD ms | Peak traced MiB | Peak RSS MiB |
|---|---:|---:|---:|---:|
| `max_source_step=1` | 131.84 / 125.90 | 4.63 / 1.87 | 107.36 / 107.36 | 202.03 / 202.03 |
| `max_target_step=1e-5` | 415.23 / 431.53 | 10.20 / 1.32 | 129.54 / 129.54 | 248.85 / 249.04 |
| `max_target_step=1` | 66.84 / 71.23 | 1.92 / 4.17 | 30.78 / 30.78 | 125.46 / 125.55 |

The winding check retains the endpoint-only fast path for short Web
Mercator edges. Peak traced memory was unchanged to two decimal places.
Total memory is not constant: buffers for source and target rows,
part indices and provenance still scale with the data. Cap output with
`max_vertices` and process separate pages for a smaller working set.

### Investigating differences above 10%

- Cold parsing pays for the deferred Shapely import on the first use of
  GEOS: shells 48 / 75 ms, holes 6 / 31 ms, seams 100 / 169 ms and
  malformed rings 7 / 35 ms. Warm times exclude this one-time cost.
- A follow-up with resident interpreters on one CPU, one warm-up and nine
  alternating rounds did not reproduce the warm ED50 parsing or malformed
  transformation slowdowns (22.33 / 21.69 ms and 0.161 / 0.160 ms).
  The million- and two-million-vertex lines were slower to parse cold
  but faster warm in both runs.
- Transforming the two endpoints in the densification workload, before
  subdivision, took 0.081 / 0.090 ms in the follow-up (+10.3%). Profiling
  showed seven additional calls per transform, including policy and
  winding checks. This is fixed overhead, not the subdivision time.
