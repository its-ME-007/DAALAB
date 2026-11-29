"""Workload 1: Monte Carlo estimation of pi.

Decomposition
-------------
The N samples of a job are laid on a fixed grid of ``block``-sized blocks
(default 1e6). Block *k* always draws from the same independent stream, so the
result of a job is **independent of how it was split**: any partition along
block boundaries merges to exactly the hits of a single full run.

* CPU: block *k* uses ``PCG64(SeedSequence(base_seed, spawn_key=(k,)))`` --
  NumPy's recommended way to create non-overlapping parallel streams.
* GPU: a counter-based SplitMix64 hash of ``(base_seed, global sample index)``
  evaluated in a CUDA kernel. It is also split-invariant, but is a different
  generator from the CPU one, so a CPU run and a GPU run of the same job agree
  statistically, not bit-for-bit.

A unit is one block; ``unit_ops`` is the block size (Monte Carlo is O(n)).
"""

from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List

import numpy as np

DEFAULT_BLOCK = 1_000_000
DEFAULT_SEED = 42
P_INSIDE = math.pi / 4.0

# Largest number of samples per CUDA launch. Keeps each kernel well below the
# Windows display-driver watchdog (TDR, ~2 s) on a laptop GPU.
_GPU_MAX_LAUNCH = 1 << 30

_CUDA_SRC = r"""
__device__ __forceinline__ unsigned long long splitmix64(unsigned long long z) {
    z += 0x9E3779B97F4A7C15ULL;
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
    return z ^ (z >> 31);
}

extern "C" __global__
void mc_hits(unsigned long long start, unsigned long long count,
             unsigned long long seed, unsigned long long* out) {
    unsigned long long local = 0;
    unsigned long long stride = (unsigned long long)blockDim.x * gridDim.x;
    for (unsigned long long i = (unsigned long long)blockIdx.x * blockDim.x + threadIdx.x;
         i < count; i += stride) {
        unsigned long long r = splitmix64(seed ^ splitmix64(start + i));
        float x = (float)(r >> 40) * (1.0f / 16777216.0f);            // top 24 bits
        float y = (float)((r >> 8) & 0xFFFFFFULL) * (1.0f / 16777216.0f);
        local += (x * x + y * y <= 1.0f) ? 1ULL : 0ULL;
    }
    for (int off = 16; off > 0; off >>= 1)
        local += __shfl_down_sync(0xffffffff, local, off);
    if ((threadIdx.x & 31) == 0) atomicAdd(out, local);
}
"""

_gpu_kernel = None


def _block_hits_cpu(base_seed: int, block_index: int, size: int) -> int:
    rng = np.random.Generator(np.random.PCG64(np.random.SeedSequence(base_seed, spawn_key=(block_index,))))
    x = rng.random(size)
    y = rng.random(size)
    return int(np.count_nonzero(x * x + y * y <= 1.0))


def _hits_gpu(base_seed: int, start: int, count: int) -> int:
    global _gpu_kernel
    from workloads import get_cupy

    cp = get_cupy()
    if cp is None:
        raise RuntimeError("GPU requested but no CUDA device / CuPy available")
    if _gpu_kernel is None:
        _gpu_kernel = cp.RawKernel(_CUDA_SRC, "mc_hits")
    seed = int(np.random.SeedSequence(base_seed).generate_state(1, dtype=np.uint64)[0])
    out = cp.zeros(1, dtype=cp.uint64)
    threads = 256
    done = 0
    while done < count:
        n = min(_GPU_MAX_LAUNCH, count - done)
        blocks = min(max((n + threads - 1) // threads, 1), 4096)
        _gpu_kernel((blocks,), (threads,), (np.uint64(start + done), np.uint64(n), np.uint64(seed), out))
        done += n
    return int(out.get()[0])


class MonteCarloPi:
    name = "monte_carlo"
    complexity = "O(n)"

    # -- planning ----------------------------------------------------------
    @staticmethod
    def _p(params: Dict[str, Any]):
        n = int(params["n"])
        if n <= 0:
            raise ValueError("n must be positive")
        return n, int(params.get("base_seed", DEFAULT_SEED)), int(params.get("block", DEFAULT_BLOCK))

    def units(self, params: Dict[str, Any]) -> int:
        n, _, block = self._p(params)
        return -(-n // block)

    def unit_ops(self, params: Dict[str, Any]) -> float:
        n, _, block = self._p(params)
        return float(min(n, block))

    def split(self, params: Dict[str, Any], sizes: List[int]) -> List[Dict[str, Any]]:
        """Contiguous block ranges of the given unit counts (zero sizes skipped)."""
        n, seed, block = self._p(params)
        if sum(sizes) != self.units(params):
            raise ValueError(f"sizes sum to {sum(sizes)}, job has {self.units(params)} units")
        chunks, start = [], 0
        for size in sizes:
            if size <= 0:
                continue
            chunks.append(self.make_chunk(params, start, size))
            start += size
        return chunks

    def make_chunk(self, params: Dict[str, Any], start_unit: int, num_units: int) -> Dict[str, Any]:
        n, seed, block = self._p(params)
        return {"n_total": n, "base_seed": seed, "block": block,
                "start_block": int(start_unit), "num_blocks": int(num_units)}

    def shared(self, params: Dict[str, Any]) -> None:
        return None  # embarrassingly parallel: nothing to ship besides chunk params

    def calibration(self, device: str, threads: int = 1):
        """Fixed calibration kernel: 1e6 samples per kernel thread on CPU, 1e8 on GPU (plan 3.1)."""
        n = 100_000_000 if device == "gpu" else DEFAULT_BLOCK * max(1, int(threads))
        block = n if device == "gpu" else DEFAULT_BLOCK
        return {"n_total": n, "base_seed": 7, "block": block, "start_block": 0, "num_blocks": n // block}, None

    # -- execution ---------------------------------------------------------
    def run_chunk(self, chunk: Dict[str, Any], device: str = "cpu", threads: int = 1,
                  shared: Any = None) -> Dict[str, Any]:
        n_total, seed, block = int(chunk["n_total"]), int(chunk["base_seed"]), int(chunk["block"])
        first, count = int(chunk["start_block"]), int(chunk["num_blocks"])
        lo = first * block
        hi = min((first + count) * block, n_total)
        if lo >= hi:
            return {"hits": 0, "n": 0, "ops": 0}

        if device == "gpu":
            hits = _hits_gpu(seed, lo, hi - lo)
        else:
            blocks = [(b, min(block, n_total - b * block)) for b in range(first, first + count)]
            threads = max(1, min(int(threads), len(blocks)))
            if threads == 1:
                hits = sum(_block_hits_cpu(seed, b, s) for b, s in blocks)
            else:
                with ThreadPoolExecutor(max_workers=threads) as pool:
                    hits = sum(pool.map(lambda bs: _block_hits_cpu(seed, *bs), blocks))
        return {"hits": int(hits), "n": hi - lo, "ops": hi - lo}

    # -- aggregation -------------------------------------------------------
    def merge(self, params: Dict[str, Any], partials: List[Dict[str, Any]]) -> Dict[str, Any]:
        n, _, _ = self._p(params)
        hits = sum(int(p["hits"]) for p in partials)
        covered = sum(int(p["n"]) for p in partials)
        pi_hat = 4.0 * hits / covered if covered else float("nan")
        sigma = 4.0 * math.sqrt(P_INSIDE * (1 - P_INSIDE) / covered) if covered else float("inf")
        z = abs(pi_hat - math.pi) / sigma if covered else float("inf")
        return {
            "pi_estimate": pi_hat,
            "hits": hits,
            "n": covered,
            "abs_error": abs(pi_hat - math.pi),
            "sigma": sigma,
            "z_score": z,
            "complete": covered == n,
            "correct": covered == n and z < 3.0,
        }


def sequential_pi(n: int, base_seed: int = DEFAULT_SEED, block: int = DEFAULT_BLOCK) -> Dict[str, Any]:
    """Baseline B0: one process, one thread, no network."""
    w = MonteCarloPi()
    params = {"n": n, "base_seed": base_seed, "block": block}
    return w.merge(params, [w.run_chunk(w.make_chunk(params, 0, w.units(params)), "cpu", 1)])
