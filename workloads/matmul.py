"""Workload 2: row-block matrix multiplication C = A @ B.

Unlike Monte Carlo, this workload moves real data: every chunk carries its rows
of A (O(rows*n) bytes) and the full B (O(n^2) bytes) is shipped once per worker
as *shared* data and cached there. Compute is O(n^3) against O(n^2) traffic, so
communication cost is non-trivial and the latency term of the cost model
matters.

A unit is one row of C. Total work comes from the declared Big-O class (O(n^3),
constant 2) via ``BaseWorkload``, i.e. 2*n^2 flops per row.
Correctness is checked with Freivalds' algorithm (O(n^2) per trial) against the
coordinator's own copy of A and B, so even large results are verified cheaply.
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from common.wire import as_array, nd

from workloads import BaseWorkload


def encode(arr: np.ndarray) -> Dict[str, Any]:
    """Mark a float32 array for transport (binary frame, or base64 JSON fallback; common/wire.py)."""
    return nd(np.ascontiguousarray(arr, dtype=np.float32))


def decode(obj: Any) -> np.ndarray:
    """Array from any wire representation (ndarray marker, binary view or base64 JSON)."""
    return as_array(obj).astype(np.float32, copy=False)


class BlockedMatmul(BaseWorkload):
    name = "matmul"
    complexity = "O(n^3)"  # total ops = workload_ops("O(n^3)", n, 2): one multiply + one add
    constant = 2.0

    def __init__(self) -> None:
        self._mats: Dict[Tuple[int, int], Tuple[np.ndarray, np.ndarray]] = {}

    # -- data --------------------------------------------------------------
    def _matrices(self, params: Dict[str, Any]) -> Tuple[np.ndarray, np.ndarray]:
        key = (int(params["n"]), int(params.get("seed", 1)))
        if key not in self._mats:
            n, seed = key
            rng = np.random.default_rng(seed)
            a = rng.standard_normal((n, n), dtype=np.float32)
            b = rng.standard_normal((n, n), dtype=np.float32)
            self._mats = {key: (a, b)}  # keep only the latest job's matrices
        return self._mats[key]

    @staticmethod
    def shared_key(params: Dict[str, Any]) -> str:
        return hashlib.sha1(f"matmul:{int(params['n'])}:{int(params.get('seed', 1))}".encode()).hexdigest()[:16]

    def shared(self, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Data every worker needs once per job: the full B matrix."""
        _, b = self._matrices(params)
        return {"key": self.shared_key(params), "b": encode(b)}

    # -- planning ----------------------------------------------------------
    def units(self, params: Dict[str, Any]) -> int:
        return self.size(params)

    def bytes_per_unit(self, params: Dict[str, Any]) -> float:
        """Raw payload per row: one float32 row of A out + one row of C back.

        The coordinator scales this by the wire encoding (1.0 binary, 4/3 base64 JSON).
        """
        return 2.0 * self.size(params) * 4

    def shared_bytes(self, params: Dict[str, Any]) -> float:
        n = self.size(params)
        return float(n * n * 4)

    def make_chunk(self, params: Dict[str, Any], start_unit: int, num_units: int) -> Dict[str, Any]:
        a, _ = self._matrices(params)
        rows = a[start_unit:start_unit + num_units]
        return {"row_start": int(start_unit), "a_rows": encode(rows), "shared_key": self.shared_key(params)}

    def calibration(self, device: str, threads: int = 1) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        params = {"n": 2048 if device == "gpu" else 1024, "seed": 99}
        chunk, shared = self.make_chunk(params, 0, params["n"]), self.shared(params)
        self._mats = {}  # calibration matrices are not a job's; do not keep them
        return chunk, shared

    # -- execution ---------------------------------------------------------
    def run_chunk(self, chunk: Dict[str, Any], device: str = "cpu", threads: int = 1,
                  shared: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if shared is None or "b" not in shared:
            raise ValueError("matmul chunk requires shared B matrix")
        a_rows = decode(chunk["a_rows"])
        if device == "gpu":
            from workloads import get_cupy

            cp = get_cupy()
            b_dev = shared.get("_b_gpu")
            if b_dev is None:
                b_dev = shared["_b_gpu"] = cp.asarray(decode(shared["b"]))
            c_rows = cp.asnumpy(cp.asarray(a_rows) @ b_dev)
        else:
            b = shared.get("_b_cpu")
            if b is None:
                b = shared["_b_cpu"] = decode(shared["b"])
            c_rows = a_rows @ b
        n = a_rows.shape[1]
        return {"row_start": int(chunk["row_start"]), "c_rows": encode(c_rows),
                "rows": int(a_rows.shape[0]), "ops": 2 * a_rows.shape[0] * n * n}

    # -- aggregation -------------------------------------------------------
    def merge(self, params: Dict[str, Any], partials: List[Dict[str, Any]]) -> Dict[str, Any]:
        n = int(params["n"])
        a, b = self._matrices(params)
        c = np.zeros((n, n), dtype=np.float32)
        covered = np.zeros(n, dtype=bool)
        for p in partials:
            rows = decode(p["c_rows"])
            s = int(p["row_start"])
            c[s:s + rows.shape[0]] = rows
            covered[s:s + rows.shape[0]] = True
        complete = bool(covered.all())
        # Freivalds: C r == A (B r) for random r; float32 so compare with tolerance.
        rng = np.random.default_rng(12345)
        max_rel = 0.0
        for _ in range(3):
            r = rng.standard_normal(n).astype(np.float64)
            lhs = c.astype(np.float64) @ r
            rhs = a.astype(np.float64) @ (b.astype(np.float64) @ r)
            max_rel = max(max_rel, float(np.linalg.norm(lhs - rhs) / max(np.linalg.norm(rhs), 1e-30)))
        return {
            "n": n,
            "rows_covered": int(covered.sum()),
            "complete": complete,
            "freivalds_rel_error": max_rel,
            "checksum": float(np.float64(c.sum(dtype=np.float64))),
            "correct": complete and max_rel < 1e-3,
        }


def sequential_matmul(n: int, seed: int = 1) -> Dict[str, Any]:
    w = BlockedMatmul()
    params = {"n": n, "seed": seed}
    return w.merge(params, [w.run_chunk(w.make_chunk(params, 0, n), "cpu", 1, w.shared(params))])
