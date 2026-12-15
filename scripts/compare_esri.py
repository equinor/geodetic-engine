"""Compare two checkouts on Linux: python scripts/compare_esri.py BASELINE."""

import argparse
import json
import os
import platform
import resource
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMPORTS = (
    "import geodetic_engine",
    "import geodetic_engine.geodesy",
    "import geodetic_engine.geodesy.geometry",
    "from geodetic_engine.geodesy.geometry import read_esri_batch",
)
CASES = (
    "points",
    "multipoint",
    "geographic",
    "ed50",
    "mercator",
    "long_line",
    "polygons",
    "shells",
    "holes",
    "seams",
    "malformed",
    "densify",
)
REPEATS = 5
DISCOVERY = {
    "23031-4326-extent": (23031, 4326, (450000, 6500000, 460000, 6510000)),
    "4230-4326": (4230, 4326, None),
    "4267-4326": (4267, 4326, None),
    "4326-3857": (4326, 3857, None),
    "27573-4326": (27573, 4326, None),
}
REFINEMENT = {
    "source_step": {"max_source_step": 1.0},
    "target_step": {"max_target_step": 1e-5},
    "accepted_step": {"max_target_step": 1.0},
}


def import_workers(root, statement, count):
    # Hold all interpreters alive until the parent has sampled shared pages.
    code = (
        "import time,sys\nstart=time.perf_counter()\n"
        + statement
        + "\nprint(time.perf_counter()-start, flush=True)\nsys.stdin.readline()"
    )
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", code],
            cwd=root,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        for _ in range(count)
    ]
    try:
        times = [float(p.stdout.readline()) for p in workers]
        memory = defaultdict(int)
        for worker in workers:
            for line in (
                Path(f"/proc/{worker.pid}/smaps_rollup").read_text().splitlines()
            ):
                key, *fields = line.split()
                if key in ("Rss:", "Pss:", "Private_Clean:", "Private_Dirty:"):
                    memory[key] += int(fields[0])
        return {
            "seconds": statistics.median(times),
            "rss_kib": memory["Rss:"],
            "pss_kib": memory["Pss:"],
            "private_kib": memory["Private_Clean:"] + memory["Private_Dirty:"],
        }
    finally:
        for worker in workers:
            worker.stdin.close()
            worker.wait()


def workload(case):
    import numpy as np

    def box(x, y, size):
        return [[x, y], [x, y + size], [x + size, y + size], [x + size, y], [x, y]]

    if case == "points":
        return [{"x": i % 90, "y": 60} for i in range(100_000)], 4326
    if case == "multipoint":
        return [{"points": [[5.0, 60.0], [6.0, 61.0]] * 1_000_000}], 4326
    if case == "polygons":
        ring = np.linspace(0, -2 * np.pi, 20)
        rows = np.column_stack((np.cos(ring), np.sin(ring))).tolist()
        rows[-1] = rows[0]
        return [{"rings": [rows]}] * 100_000, 3857
    if case == "shells":
        rings = []
        for i in range(5000):
            rings.extend([box(i * 5, 0, 4), box(i * 5 + 1, 1, 1)[::-1]])
        return [{"rings": rings}], 3857
    if case == "holes":
        holes = [
            box(i * 2 + 1, j * 2 + 1, 1)[::-1] for i in range(40) for j in range(40)
        ]
        return [{"rings": [box(0, 0, 82), *holes]}], 3857
    if case == "seams":
        cap = [[0, 70], [-90, 70], [-180, 70], [90, 70], [0, 70]]
        hole = [[0, 80], [90, 80], [-180, 80], [-90, 80], [0, 80]]
        return [
            None,
            {"rings": [cap]},
            {"rings": [cap, hole]},
            {"rings": [[[170, 0], [170, 5], [-170, 5], [-170, 0], [170, 0]]]},
        ] * 100, 4326
    if case == "malformed":
        return [
            {"rings": [box(0, 0, 3), box(2, 2, 2)[::-1], [[0, 0], [1, 1], [2, 2]]]}
        ] * 100, 3857
    if case == "densify":
        return [{"paths": [[[0, 0], [1_999_997, 0]]]}], 3857
    count = {"long_line": 1_999_998, "mercator": 1_000_000}.get(case, 100_000)
    source = {"ed50": 23031, "geographic": 4326}.get(case, 3857)
    rows = np.linspace([450000, 6500000], [460000, 6510000], count)
    if source == 4326:
        rows = np.linspace([5, 60], [10, 62], count)
    return [{"paths": [rows.tolist()]}], source


def run_case(case):
    # Keep workloads on the same logical CPU on heterogeneous machines.
    os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
    import numpy as np
    import pyproj

    import geodetic_engine
    from geodetic_engine.geodesy import Transformation, available_operations
    from geodetic_engine.geodesy._segments import densify_rows
    from geodetic_engine.geodesy.geometry import EsriBatch, read_esri_batch

    assert Path(geodetic_engine.__file__).resolve().parents[1] == Path.cwd()
    metrics = {}

    def measure(name, call):
        start = time.perf_counter()
        result = call()
        metrics[f"{name}_cold_s"] = time.perf_counter() - start
        del result
        samples = []
        while True:
            start = time.perf_counter()
            result = call()
            samples.append(time.perf_counter() - start)
            if len(samples) >= 3 and sum(samples) >= 0.025:
                break
            del result
        metrics[f"{name}_warm_s"] = statistics.median(samples)
        return result

    if case == "discovery":
        for name, (source, target, extent) in DISCOVERY.items():
            candidates = measure(
                name,
                lambda s=source, t=target, e=extent: available_operations(
                    s, t, extent=e
                ),
            )
            metrics[f"{name}_candidates"] = len(candidates)
        return metrics
    if case in REFINEMENT:
        import tracemalloc

        tfm = Transformation(3857, 4326)
        n = 1_000_000
        rows = np.zeros((n, 2))
        rows[:, 0] = np.arange(n) * 2
        batch = EsriBatch(
            "polyline", rows, (np.array([0, n]), np.array([0, 1])), crs=tfm.source_crs
        )

        def refine():
            return batch.transform(tfm, max_vertices=2 * n - 1, **REFINEMENT[case])

        moved = measure("transform", refine)
        assert moved.vertex_count == (n if case == "accepted_step" else 2 * n - 1)
        if "max_target_step" in REFINEMENT[case]:
            assert (
                np.max(np.diff(moved.coordinates[:, 0]))
                <= REFINEMENT[case]["max_target_step"]
            )
        del moved
        # Trace one extra call, not the timed calls or input preparation.
        tracemalloc.start()
        moved = refine()
        live, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        metrics["live_bytes"] = live
        metrics["peak_bytes"] = peak
    else:
        items, source = workload(case)
        tfm = Transformation(
            source,
            3857 if source == 4326 else 4326,
            operation=1613 if source == 23031 else None,
        )
        mode = "lenient" if case == "malformed" else "strict"
        batch = measure("parse", lambda: read_esri_batch(items, crs=source, rings=mode))
        moved = measure("transform", lambda: batch.transform(tfm))
    if case == "densify":
        parts = np.zeros(2, dtype=np.intp)
        dense, _, _ = measure(
            "densify",
            lambda: densify_rows(batch.coordinates, parts, batch.crs, 1.0, "straight"),
        )
        assert len(dense) == 1_999_998
    metrics["peak_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {
        "metrics": metrics,
        "vertices": batch.vertex_count,
        "output_vertices": moved.vertex_count,
        "features": batch.feature_count,
        "versions": {
            "numpy": np.__version__,
            "shapely": version("shapely"),
            "pyproj": pyproj.__version__,
            "PROJ": pyproj.proj_version_str,
        },
        "databases": [digest for _, digest in moved.provenance.database_fingerprints],
    }


def summary(samples):
    result = {}
    for key in samples[0]:
        values = [s[key] for s in samples]
        center = statistics.median(values)
        result[key] = {
            "median": center,
            "mad": statistics.median(abs(v - center) for v in values),
        }
    return result


def _cpu_name() -> str:
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        name = next(
            (
                line.split(":", 1)[1].strip()
                for line in cpuinfo.read_text().splitlines()
                if line.startswith("model name")
            ),
            "",
        )
        if name:
            return name
    return platform.processor() or platform.machine()


def compare(baseline: Path | None, refinement: bool = False):
    roots = (
        {"candidate": ROOT}
        if baseline is None
        else {"baseline": baseline, "candidate": ROOT}
    )
    report = {
        "repeats": REPEATS,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpu": _cpu_name(),
        "logical_cpus": os.cpu_count(),
        "revisions": {
            name: subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=root, text=True
            ).strip()
            for name, root in roots.items()
        },
        "imports": {},
        "workloads": {},
    }

    def alternating(call):
        samples = defaultdict(list)
        for i in range(REPEATS):
            for label in reversed(roots) if i % 2 else roots:
                samples[label].append(call(roots[label]))
        return {label: summary(values) for label, values in samples.items()}

    def run(root, case):
        return json.loads(
            subprocess.check_output(
                [sys.executable, str(Path(__file__).resolve()), "--case", case],
                cwd=root,
            )
        )

    if not refinement:
        report["discovery"] = alternating(lambda root: run(root, "discovery"))
    for statement in () if refinement else IMPORTS:
        for count in (1, 2, 4):
            report["imports"][f"{statement} / {count}"] = alternating(
                lambda root, s=statement, n=count: import_workers(root, s, n)
            )
    for case in REFINEMENT if refinement else CASES:
        print(case, file=sys.stderr, flush=True)
        workload_report = {}

        def sample(root, case=case, row=workload_report):
            data = run(root, case)
            for key in ("versions", "databases"):
                assert report.setdefault(key, data[key]) == data[key]
            for key in ("vertices", "output_vertices", "features"):
                assert row.setdefault(key, data[key]) == data[key]
            return data["metrics"]

        for label, metrics in alternating(sample).items():
            for phase in ("parse", "transform", "densify"):
                key = phase + "_warm_s"
                if key in metrics:
                    seconds = metrics[key]["median"]
                    count = (
                        1_999_998 if phase == "densify" else workload_report["vertices"]
                    )
                    metrics[phase + "_vertices_s"] = round(count / seconds)
                    metrics[phase + "_features_s"] = round(
                        workload_report["features"] / seconds
                    )
            workload_report[label] = metrics
        report["workloads"][case] = workload_report
    return report


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        sys.path.insert(0, str(Path.cwd()))
        print(json.dumps(run_case(sys.argv[2])))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("baseline", nargs="?", type=Path)
        parser.add_argument(
            "--refinement",
            action="store_true",
            help="Measure public step controls, with an optional baseline checkout",
        )
        args = parser.parse_args()
        if not args.refinement and args.baseline is None:
            parser.error("baseline is required unless --refinement is set")
        baseline = None if args.baseline is None else args.baseline.resolve()
        print(json.dumps(compare(baseline, args.refinement), indent=2))
