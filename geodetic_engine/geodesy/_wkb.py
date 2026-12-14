"""Replace the coordinates in ISO WKB, keeping measures.

Private to :mod:`geodetic_engine.geodesy.geometry`. Shapely reads and writes
M values, but :func:`shapely.set_coordinates` and :func:`shapely.transform`
drop them, so a geometry with M is rewritten here instead: its ISO WKB is
walked, and each position's values are overwritten in place, as many as its
own dimension has.
"""

from __future__ import annotations

import struct
from typing import Final

import numpy as np
from numpy.typing import NDArray

type FloatArray = NDArray[np.float64]

_POINT: Final = 1
_LINE_STRING: Final = 2
_POLYGON: Final = 3
_MULTI_POINT: Final = 4
_MULTI_LINE_STRING: Final = 5
_MULTI_POLYGON: Final = 6
_COLLECTIONS: Final = frozenset({4, 5, 6, 7})
# Values per position by the ISO dimension flag: XY, XYZ, XYM, XYZM.
_WIDTHS: Final = {0: 2, 1: 3, 2: 3, 3: 4}
_LITTLE_ENDIAN: Final = 1


def _dim_flag(has_z: bool, has_m: bool) -> int:
    return (1 if has_z else 0) + (2 if has_m else 0)


def _coords_bytes(coords: FloatArray) -> bytes:
    """Contiguous little-endian IEEE-754 float64 bytes of ``coords``."""
    return np.ascontiguousarray(coords, dtype="<f8").tobytes()


def empty_wkb(kind: int, *, has_z: bool, has_m: bool) -> bytes:
    """ISO little-endian WKB for an empty geometry of type ``kind``."""
    code = kind + 1000 * _dim_flag(has_z, has_m)
    if kind == _POINT:
        width = 2 + has_z + has_m
        return struct.pack(
            f"<BI{width}d", _LITTLE_ENDIAN, code, *([float("nan")] * width)
        )
    return struct.pack("<BII", _LITTLE_ENDIAN, code, 0)


def point_wkb(values: FloatArray, *, has_z: bool, has_m: bool) -> bytes:
    """ISO little-endian WKB for a non-empty point."""
    code = _POINT + 1000 * _dim_flag(has_z, has_m)
    return struct.pack("<BI", _LITTLE_ENDIAN, code) + _coords_bytes(values)


def multipoint_wkb(coords: FloatArray, *, has_z: bool, has_m: bool) -> bytes:
    """ISO little-endian WKB for a MultiPoint from an ``(N, width)`` array."""
    flag = 1000 * _dim_flag(has_z, has_m)
    count = len(coords)
    if count == 0:
        return struct.pack("<BII", _LITTLE_ENDIAN, _MULTI_POINT + flag, 0)
    pt_header = struct.pack("<BI", _LITTLE_ENDIAN, _POINT + flag)
    raw = np.ascontiguousarray(coords, dtype="<f8")
    row_bytes = raw.shape[1] * 8
    buf = bytearray(9 + count * (5 + row_bytes))
    struct.pack_into("<BII", buf, 0, _LITTLE_ENDIAN, _MULTI_POINT + flag, count)
    view = memoryview(raw.tobytes())
    offset = 9
    for idx in range(count):
        buf[offset : offset + 5] = pt_header
        offset += 5
        start = idx * row_bytes
        buf[offset : offset + row_bytes] = view[start : start + row_bytes]
        offset += row_bytes
    return bytes(buf)


def linestring_wkb(coords: FloatArray, *, has_z: bool, has_m: bool) -> bytes:
    """ISO little-endian WKB for a LineString from an ``(N, width)`` array."""
    code = _LINE_STRING + 1000 * _dim_flag(has_z, has_m)
    return struct.pack("<BII", _LITTLE_ENDIAN, code, len(coords)) + _coords_bytes(
        coords
    )


def multilinestring_wkb(
    coords: FloatArray,
    path_offsets: NDArray[np.int64],
    *,
    has_z: bool,
    has_m: bool,
) -> bytes:
    """ISO little-endian WKB for a MultiLineString from ragged coordinates."""
    flag = 1000 * _dim_flag(has_z, has_m)
    count = len(path_offsets) - 1
    if count == 0:
        return struct.pack("<BII", _LITTLE_ENDIAN, _MULTI_LINE_STRING + flag, 0)
    raw = np.ascontiguousarray(coords, dtype="<f8")
    row_bytes = raw.shape[1] * 8
    view = memoryview(raw.tobytes())
    chunks: list[bytes | memoryview] = [
        struct.pack("<BII", _LITTLE_ENDIAN, _MULTI_LINE_STRING + flag, count)
    ]
    line_code = _LINE_STRING + flag
    for idx in range(count):
        start = int(path_offsets[idx])
        end = int(path_offsets[idx + 1])
        chunks.append(struct.pack("<BII", _LITTLE_ENDIAN, line_code, end - start))
        chunks.append(view[start * row_bytes : end * row_bytes])
    return b"".join(chunks)


def polygon_wkb(
    coords: FloatArray,
    ring_offsets: NDArray[np.int64],
    *,
    has_z: bool,
    has_m: bool,
) -> bytes:
    """ISO little-endian WKB for a Polygon from ragged ring coordinates."""
    code = _POLYGON + 1000 * _dim_flag(has_z, has_m)
    rings = len(ring_offsets) - 1
    if rings == 0:
        return struct.pack("<BII", _LITTLE_ENDIAN, code, 0)
    raw = np.ascontiguousarray(coords, dtype="<f8")
    row_bytes = raw.shape[1] * 8
    view = memoryview(raw.tobytes())
    chunks: list[bytes | memoryview] = [
        struct.pack("<BII", _LITTLE_ENDIAN, code, rings)
    ]
    for idx in range(rings):
        start = int(ring_offsets[idx])
        end = int(ring_offsets[idx + 1])
        chunks.append(struct.pack("<I", end - start))
        chunks.append(view[start * row_bytes : end * row_bytes])
    return b"".join(chunks)


def multipolygon_wkb(
    coords: FloatArray,
    ring_offsets: NDArray[np.int64],
    poly_offsets: NDArray[np.int64],
    *,
    has_z: bool,
    has_m: bool,
) -> bytes:
    """ISO little-endian WKB for a MultiPolygon from ragged coordinates."""
    flag = 1000 * _dim_flag(has_z, has_m)
    polys = len(poly_offsets) - 1
    if polys == 0:
        return struct.pack("<BII", _LITTLE_ENDIAN, _MULTI_POLYGON + flag, 0)
    raw = np.ascontiguousarray(coords, dtype="<f8")
    row_bytes = raw.shape[1] * 8
    view = memoryview(raw.tobytes())
    chunks: list[bytes | memoryview] = [
        struct.pack("<BII", _LITTLE_ENDIAN, _MULTI_POLYGON + flag, polys)
    ]
    poly_code = _POLYGON + flag
    for p_idx in range(polys):
        r_start = int(poly_offsets[p_idx])
        r_end = int(poly_offsets[p_idx + 1])
        chunks.append(struct.pack("<BII", _LITTLE_ENDIAN, poly_code, r_end - r_start))
        for r_idx in range(r_start, r_end):
            v_start = int(ring_offsets[r_idx])
            v_end = int(ring_offsets[r_idx + 1])
            chunks.append(struct.pack("<I", v_end - v_start))
            chunks.append(view[v_start * row_bytes : v_end * row_bytes])
    return b"".join(chunks)


def replace_coordinates(
    wkb: bytes, rows: FloatArray, *, has_z: bool, has_m: bool
) -> bytes:
    """``wkb`` with each position's values replaced by a row of ``rows``.

    A position takes the values its own dimension has, so a member of a
    collection that has no z, say, gets only the x and y of its row.

    Args:
        wkb: ISO WKB, as :func:`shapely.to_wkb` writes with ``flavor="iso"``.
        rows: One row per position in document order, skipping empty points,
            as :func:`shapely.get_coordinates` gives them with ``include_z``
            and ``include_m`` set as ``has_z`` and ``has_m`` are.
        has_z: Whether ``rows`` has a z column, after x and y.
        has_m: Whether ``rows`` has an m column, last.

    Raises:
        ValueError: If the WKB is not ISO WKB this reads, holds another
            number of positions than ``rows``, or has a position with a z or
            m that ``rows`` lacks.
    """
    buffer = bytearray(wkb)
    writer = _Writer(buffer, rows, has_z=has_z, has_m=has_m)
    end = writer.geometry(0)
    if end != len(buffer) or writer.row != len(rows):
        raise ValueError(
            f"the WKB holds {writer.row} positions in {end} bytes, but "
            f"{len(rows)} positions in {len(buffer)} bytes were expected"
        )
    return bytes(buffer)


class _Writer:
    def __init__(
        self, buffer: bytearray, rows: FloatArray, *, has_z: bool, has_m: bool
    ) -> None:
        self._buffer = buffer
        self._rows = rows
        self._z = 2 if has_z else None
        self._m = (3 if has_z else 2) if has_m else None
        self.row = 0

    def geometry(self, offset: int) -> int:
        order = "<" if self._buffer[offset] == 1 else ">"
        (code,) = struct.unpack_from(f"{order}I", self._buffer, offset + 1)
        offset += 5
        kind, flag = code % 1000, code // 1000
        if flag not in _WIDTHS:
            raise ValueError(f"WKB geometry type {code} is not ISO WKB")
        if kind == _POINT:
            return self._positions(offset, order, flag, 1, point=True)
        if kind == _LINE_STRING:
            (count,) = struct.unpack_from(f"{order}I", self._buffer, offset)
            return self._positions(offset + 4, order, flag, count)
        if kind == _POLYGON:
            (rings,) = struct.unpack_from(f"{order}I", self._buffer, offset)
            offset += 4
            for _ in range(rings):
                (count,) = struct.unpack_from(f"{order}I", self._buffer, offset)
                offset = self._positions(offset + 4, order, flag, count)
            return offset
        if kind in _COLLECTIONS:
            (parts,) = struct.unpack_from(f"{order}I", self._buffer, offset)
            offset += 4
            for _ in range(parts):
                offset = self.geometry(offset)
            return offset
        raise ValueError(f"WKB geometry type {code} is not a linear geometry")

    def _positions(
        self, offset: int, order: str, flag: int, count: int, *, point: bool = False
    ) -> int:
        width = _WIDTHS[flag]
        fmt = f"{order}{width}d"
        size = 8 * width
        # The columns of a row this position takes: x, y, then its own z and m.
        wanted = [
            0,
            1,
            *([self._z] if flag in (1, 3) else []),
            *([self._m] if flag in (2, 3) else []),
        ]
        columns = [column for column in wanted if column is not None]
        for _ in range(count):
            values = struct.unpack_from(fmt, self._buffer, offset)
            # An empty point is written as NaN, and has no row.
            if not (point and all(np.isnan(values))):
                if len(columns) != width:
                    raise ValueError(
                        f"a position of WKB dimension {flag} has a z or m value "
                        "that the rows do not"
                    )
                row = self._rows[self.row, columns]
                struct.pack_into(fmt, self._buffer, offset, *row.tolist())
                self.row += 1
            offset += size
        return offset
