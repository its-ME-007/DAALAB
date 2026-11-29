"""Registered parallel workloads for CAPS heterogeneous scheduling.

A workload is a decomposable computation. The coordinator only ever sees it
through this small interface, so adding a benchmark never touches the
coordinator (see ``docs/CAPS_EVOLUTION_PLAN.md`` section 2.2):

* ``units(params)``        number of indivisible scheduling units in the job
* ``unit_ops(params)``     operations per unit (feeds the cost model)
* ``split(params, sizes)`` chunk parameter dicts, one per contiguous unit range
* ``make_chunk(params, start, count)`` one chunk (used by dynamic scheduling)
* ``shared(params)``       data each worker needs once per job (or None)
* ``run_chunk(chunk, device, threads, shared)`` partial result, incl. ``ops``
* ``merge(params, partials)``           final result incl. a ``correct`` flag
* ``calibration(device, threads)`` fixed ``(chunk, shared)`` used for capacity calibration

Workers execute only workloads registered here, with numeric parameters --
never user-supplied code.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Protocol, Tuple


class Workload(Protocol):
    name: str
    complexity: str  # Big-O class understood by scheduler.cost_model.complexity_growth

    def units(self, params: Dict[str, Any]) -> int: ...
    def unit_ops(self, params: Dict[str, Any]) -> float: ...
    def split(self, params: Dict[str, Any], sizes: List[int]) -> List[Dict[str, Any]]: ...
    def make_chunk(self, params: Dict[str, Any], start_unit: int, num_units: int) -> Dict[str, Any]: ...
    def shared(self, params: Dict[str, Any]) -> Optional[Dict[str, Any]]: ...
    def run_chunk(self, chunk: Dict[str, Any], device: str = "cpu", threads: int = 1,
                  shared: Optional[Dict[str, Any]] = None) -> Dict[str, Any]: ...
    def merge(self, params: Dict[str, Any], partials: List[Dict[str, Any]]) -> Dict[str, Any]: ...
    def calibration(self, device: str, threads: int = 1) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]: ...


# ----------------------------------------------------------------------------
# Device helpers (CuPy is optional; CPU workers never need CUDA)
# ----------------------------------------------------------------------------

_cupy = None
_gpu_checked = False


def get_cupy():
    """Return the cupy module if a usable CUDA device exists, else None."""
    global _cupy, _gpu_checked
    if not _gpu_checked:
        _gpu_checked = True
        if os.getenv("CAPS_DISABLE_GPU", "").lower() in ("1", "true", "yes"):
            return None
        try:
            import warnings

            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", message="CUDA path could not be detected")
                import cupy  # type: ignore

            if cupy.cuda.runtime.getDeviceCount() > 0:
                # Force a trivial kernel so a broken toolkit fails here, not mid-job.
                int(cupy.arange(4).sum())
                _cupy = cupy
        except Exception:
            _cupy = None
    return _cupy


def detect_device() -> Dict[str, Optional[str]]:
    """Detect the compute device by probing hardware -- never by configuration."""
    cp = get_cupy()
    if cp is not None:
        props = cp.cuda.runtime.getDeviceProperties(0)
        name = props["name"]
        name = name.decode() if isinstance(name, bytes) else str(name)
        return {"device": "gpu", "device_name": name}
    import platform

    return {"device": "cpu", "device_name": platform.processor() or platform.machine() or None}


def cgroup_cpu_quota() -> Optional[float]:
    """Docker --cpus limit from cgroup v2 (cpu.max) or v1 (cfs quota), else None."""
    try:
        with open("/sys/fs/cgroup/cpu.max") as f:  # v2: "50000 100000" for cpus=0.5
            quota, period = f.read().split()[:2]
            if quota != "max":
                return max(float(quota) / float(period), 0.01)
            return None
    except Exception:
        pass
    try:
        with open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us") as fq, open("/sys/fs/cgroup/cpu/cpu.cfs_period_us") as fp:
            quota, period = float(fq.read()), float(fp.read())
            if quota > 0:
                return max(quota / period, 0.01)
    except Exception:
        pass
    return None


def available_cpus() -> float:
    """CPUs actually available to this process (cgroup quota, then affinity)."""
    quota = cgroup_cpu_quota()
    if quota is not None:
        return quota
    try:
        import psutil

        return float(len(psutil.Process().cpu_affinity()))
    except Exception:
        return float(os.cpu_count() or 1)


# ----------------------------------------------------------------------------
# Registry
# ----------------------------------------------------------------------------

def _registry() -> Dict[str, Workload]:
    from workloads.monte_carlo import MonteCarloPi
    from workloads.matmul import BlockedMatmul

    return {w.name: w for w in (MonteCarloPi(), BlockedMatmul())}


_WORKLOADS: Optional[Dict[str, Workload]] = None


def get_workload(name: str) -> Workload:
    global _WORKLOADS
    if _WORKLOADS is None:
        _WORKLOADS = _registry()
    if name not in _WORKLOADS:
        raise KeyError(f"Unknown workload '{name}'. Registered: {sorted(_WORKLOADS)}")
    return _WORKLOADS[name]


def list_workloads() -> List[str]:
    global _WORKLOADS
    if _WORKLOADS is None:
        _WORKLOADS = _registry()
    return sorted(_WORKLOADS)
