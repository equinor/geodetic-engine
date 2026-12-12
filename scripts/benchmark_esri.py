"""Run `uv run python -m scripts.benchmark_esri` with the geometry extra."""

import json

from geodetic_engine.geodesy.geometry import read_esri_batch, read_geometry
from scripts.benchmark_transformations import measure


def main() -> None:
    local = {"rings": [[[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]]}
    edge = {"rings": [[[179, 0], [179, 1], [180, 1], [180, 0], [179, 0]]]}
    crossing = {"rings": [[[170, 10], [170, 20], [-170, 20], [-170, 10], [170, 10]]]}
    for case, last in (("local", local), ("edge", edge), ("crossing", crossing)):
        items = [local] * 49_999 + [last]
        batch = read_esri_batch(items, crs=4326)
        assert batch.feature_count == len(items)
        for name, call in (
            ("read", lambda items=items: read_esri_batch(items, crs=4326)),
            ("bounds", lambda batch=batch: batch.bounds),
        ):
            print(json.dumps({"case": case, "path": name, **measure(call, 5, False)}))

    rings = []
    for i in range(80):
        y = 2 * i - 80
        for a, b in ((-100, 100), (170, -170)):
            rings.append([[a, y], [a, y + 1], [b, y + 1], [b, y], [a, y]])
    raw = {"rings": rings}
    geom, _ = read_geometry(raw, crs=4326)
    assert geom is not None and len(geom.geoms) == len(rings)
    timing = measure(lambda: read_geometry(raw, crs=4326), 5, False)
    print(json.dumps({"case": "mixed", "path": "read_geometry", **timing}))


if __name__ == "__main__":
    main()
