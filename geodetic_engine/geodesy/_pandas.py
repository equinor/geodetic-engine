"""Resolve DataFrame lazily for both annotations and conversions."""

from typing import Any


def __getattr__(name: str) -> Any:
    import pandas

    globals()[name] = value = getattr(pandas, name)
    return value
