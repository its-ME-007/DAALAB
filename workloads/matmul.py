"""Workload 2: row-block matrix multiplication C = A @ B.

Unlike Monte Carlo, this workload moves real data: every chunk carries its rows
of A (O(rows*n) bytes) and the full B (O(n^2) bytes) is shipped once per worker
as *shared* data and cached there. Compute is O(n^3) against O(n^2) traffic, so
communication cost is non-trivial and the latency term of the cost model
matters.

A unit is one row of C; ``unit_ops`` is 2*n^2 floating point operations.
Correctness is checked with Freivalds' algorithm (O(n^2) per trial) against the
coordinator's own copy of A and B, so even large results are verified cheaply.
"""

from __future__ import annotations

import base64
import hashlib
from typing import Any, Dict, List, Optional, Tuple

import numpy as np


def encode(arr: np.ndarray) -> Dict[str, Any]:
    arr = np.ascontiguousarray(arr, dtype=np.float32)
    return {"shape": list(arr.shape), "data": base64.b64encode(arr.tobytes()).decode("ascii")}


def decode(obj: Dict[str, Any]) -> np.ndarray:
    return np.frombuffer(base64.b64decode(obj["data"]), dtype=np.float32).reshape(obj["shape"])


class BlockedMatmul:
    name = "matmul"
    complexity = "O(n^3)"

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
        n = int(params["n"])
        if n <= 0:
            raise ValueError("n must be positive")
        return n

    def unit_ops(self, params: Dict[str, Any]) -> float:
        n = int(params["n"])
        return 2.0 * n * n

    def make_chunk(self, params: Dict[str, Any], start_unit: int, num_units: int) -> Dict[str, Any]:
        a, _ = self._matrices(params)
        rows = a[start_unit:start_unit + num_units]
        return {"row_start": int(start_unit), "a_rows": encode(rows), "shared_key": self.shared_key(params)}

    def split(self, params: Dict[str, Any], sizes: List[int]) -> List[Dict[str, Any]]:
        if sum(sizes) != self.units(params):
            raise ValueError(f"sizes sum to {sum(sizes)}, job has {self.units(params)} units")
        chunks, start = [], 0
        for size in sizes:
            if size > 0:
                chunks.append(self.make_chunk(params, start, size))
                start += size
        return chunks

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
