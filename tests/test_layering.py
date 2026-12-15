"""Which subpackages a subpackage loads, in a fresh interpreter."""

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
# Imports argv[1] and all its modules, then prints those loaded under argv[2:].
_LOADED = """
import importlib, pkgutil, sys
package = importlib.import_module(sys.argv[1])
for module in pkgutil.walk_packages(
    getattr(package, "__path__", []), package.__name__ + "."
):
    importlib.import_module(module.name)
forbidden = sys.argv[2:]
for name in sorted(sys.modules):
    if any(name == other or name.startswith(other + ".") for other in forbidden):
        print(name)
"""


@pytest.mark.parametrize(
    ("package", "forbidden"),
    [
        ("geodetic_engine.geodesy.geometry", ["pandas", "shapely"]),
        ("geodetic_engine.geojson", ["geodetic_engine.welltrajectory", "shapely"]),
        ("geodetic_engine.persistablereference", ["geodetic_engine.geodesy"]),
        (
            "geodetic_engine.catalog",
            [
                "geodetic_engine.welltrajectory",
                "geodetic_engine.geojson",
                "geodetic_engine.bingrid",
                "geodetic_engine.projdb",
                "geodetic_engine.georepository",
                "shapely",
            ],
        ),
        (
            "geodetic_engine.units",
            [
                "geodetic_engine.geodesy",
                "geodetic_engine.welltrajectory",
                "geodetic_engine.geojson",
                "geodetic_engine.bingrid",
            ],
        ),
        (
            "geodetic_engine.database",
            [
                "geodetic_engine.geodesy",
                "geodetic_engine.catalog",
                "geodetic_engine.persistablereference",
                "geodetic_engine.osdudb",
                "geodetic_engine.projdb",
                "pandas",
                "shapely",
            ],
        ),
    ],
)
def test_a_package_does_not_load_the_domains_it_is_independent_of(
    package: str, forbidden: list[str]
) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _LOADED, package, *forbidden],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == []


def test_geodesy_loads_shapely_only_for_geometries() -> None:
    loaded = "import sys, geodetic_engine.geodesy; print('shapely' in sys.modules)"
    result = subprocess.run(
        [sys.executable, "-c", loaded],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


def test_raw_array_pipeline_does_not_import_geometry_or_dataframe_backends() -> None:
    script = """
import sys
from geodetic_engine.geodesy import Transformation
from geodetic_engine.geodesy.geometry import read_esri_batch
raw = read_esri_batch([{"paths": [[[0,0],[4,0]]]}], crs=3857, preserve=True)
assert raw.transform(Transformation(3857,4326), max_source_step=1).vertex_count == 5
assert "shapely" not in sys.modules and "pandas" not in sys.modules
from typing import get_type_hints
from geodetic_engine.geodesy import Coordinates
frame = get_type_hints(Coordinates.to_dataframe)["return"]
import pandas
assert frame is pandas.DataFrame
assert raw.normalize().to_shapely()[0].length == 4
"""
    subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT, check=True)


def test_dunder_probes_on_lazy_proxies_do_not_import_backends() -> None:
    script = """
import sys
from geodetic_engine.geodesy import _pandas, _shapely
for proxy in (_shapely, _pandas):
    assert not hasattr(proxy, "__path__")
    assert not hasattr(proxy, "__wrapped__")
assert "shapely" not in sys.modules
assert "pandas" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT, check=True)
