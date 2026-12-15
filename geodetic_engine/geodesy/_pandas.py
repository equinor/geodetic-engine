"""Resolve DataFrame lazily for both annotations and conversions."""

from typing import Any


def __getattr__(name: str) -> Any:
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import pandas

    globals()[name] = value = getattr(pandas, name)
    return value
