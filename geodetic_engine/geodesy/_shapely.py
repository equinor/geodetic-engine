"""Defer Shapely until geometry work actually needs GEOS."""

from typing import Any


def __getattr__(name: str) -> Any:
    import shapely

    globals()[name] = value = getattr(shapely, name)
    return value
