"""Chunk wire format: JSON, or a binary frame that carries NumPy arrays raw.

Workloads mark arrays with ``nd(array)`` -> ``{"__ndarray__": array}``. The
transport then either

* ``pack()``  -- binary frame: ``b"CAPS1" | uint32 header length | JSON header | raw blobs``,
  arrays replaced in the header by ``{"__blob__": i, "dtype", "shape"}``; or
* ``to_jsonable()`` -- plain JSON, arrays as base64 (the fallback; 4/3 larger and
  far slower to encode, which made matmul coordinator-bound -- CAPS_PATCH_PLAN Patch 3).

``unpack()`` returns arrays as read-only ``np.frombuffer`` views (no copy).
"""

from __future__ import annotations

import base64
import json
import struct
from typing import Any, List

import numpy as np

MAGIC = b"CAPS1"
CONTENT_TYPE = "application/x-caps-chunk"
# Payload size on the wire relative to raw array bytes, per encoding.
WIRE_EXPANSION = {"binary": 1.0, "json": 4.0 / 3.0}


def nd(array: np.ndarray) -> dict:
    """Mark an array for transport."""
    return {"__ndarray__": np.ascontiguousarray(array)}


def as_array(obj: Any) -> np.ndarray:
    """Accept any representation an array may arrive in and return an ndarray."""
    if isinstance(obj, np.ndarray):
        return obj
    if isinstance(obj, dict):
        if "__ndarray__" in obj:
            return obj["__ndarray__"]
        if "data" in obj and "shape" in obj:  # base64 JSON form
            dtype = np.dtype(obj.get("dtype", "float32"))
            return np.frombuffer(base64.b64decode(obj["data"]), dtype=dtype).reshape(obj["shape"])
    raise TypeError(f"not an array representation: {type(obj).__name__}")


def _walk(obj: Any, leaf):
    if isinstance(obj, dict):
        if "__ndarray__" in obj:
            return leaf(obj["__ndarray__"])
        return {k: _walk(v, leaf) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_walk(v, leaf) for v in obj]
    if isinstance(obj, np.ndarray):
        return leaf(obj)
    if isinstance(obj, np.generic):
        return obj.item()
    return obj


def to_jsonable(obj: Any) -> Any:
    """Replace arrays with the base64 JSON form."""
    return _walk(obj, lambda a: {"shape": list(a.shape), "dtype": str(a.dtype),
                                 "data": base64.b64encode(np.ascontiguousarray(a).tobytes()).decode("ascii")})


def pack(obj: Any) -> bytes:
    blobs: List[bytes] = []

    def leaf(a: np.ndarray):
        a = np.ascontiguousarray(a)
        blobs.append(a.tobytes())
        return {"__blob__": len(blobs) - 1, "dtype": str(a.dtype), "shape": list(a.shape), "nbytes": a.nbytes}

    header = json.dumps(_walk(obj, leaf)).encode()
    return b"".join([MAGIC, struct.pack("<I", len(header)), header, *blobs])


def unpack(data: bytes) -> Any:
    if not data.startswith(MAGIC):
        raise ValueError("not a CAPS binary frame")
    (hlen,) = struct.unpack_from("<I", data, len(MAGIC))
    start = len(MAGIC) + 4
    header = json.loads(data[start:start + hlen])
    view = memoryview(data)
    sizes: dict = {}

    def collect(o):
        if isinstance(o, dict):
            if "__blob__" in o:
                sizes[o["__blob__"]] = o["nbytes"]
                return
            for v in o.values():
                collect(v)
        elif isinstance(o, list):
            for v in o:
                collect(v)

    collect(header)
    offsets, pos = {}, start + hlen
    for idx in sorted(sizes):  # blobs are concatenated in index order
        offsets[idx] = (pos, sizes[idx])
        pos += sizes[idx]
    if pos != len(data):
        raise ValueError(f"truncated or corrupt CAPS frame ({len(data)} bytes, expected {pos})")

    def restore(o):
        if isinstance(o, dict):
            if "__blob__" in o:
                off, n = offsets[o["__blob__"]]
                return np.frombuffer(view[off:off + n], dtype=np.dtype(o["dtype"])).reshape(o["shape"])
            return {k: restore(v) for k, v in o.items()}
        if isinstance(o, list):
            return [restore(v) for v in o]
        return o

    return restore(header)
