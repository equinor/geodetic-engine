"""Defer Shapely until geometry work actually needs GEOS."""

from typing import Any


def __getattr__(name: str) -> Any:
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import shapely

    globals()[name] = value = getattr(shapely, name)
    return value
