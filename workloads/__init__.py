"""Registered parallel workloads for CAPS heterogeneous scheduling.

A workload is a decomposable computation. The coordinator only ever sees it
through this small interface, so adding a benchmark never touches the
coordinator (see ``docs/CAPS_EVOLUTION_PLAN.md`` section 2.2):

* ``complexity``, ``constant`` Big-O class and constant factor; total work is
  ``scheduler.cost_model.workload_ops(complexity, n, constant)`` (Patch 1)
* ``units(params)``        number of indivisible scheduling units in the job
* ``unit_ops(params)``     average operations per unit = total ops / units (derived)
* ``range_ops(params, start, count)`` exact operations of a unit range
* ``bytes_per_unit(params)``, ``shared_bytes(params)`` payload sizes for the
  bandwidth term of the cost model (Patch 3)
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


class BaseWorkload:
    """Common planning logic: operation counts come from the declared Big-O class.

    Subclasses declare ``complexity``/``constant`` and implement ``units``,
    ``make_chunk``, ``run_chunk``, ``merge`` and ``calibration``. Nothing here
    is hand-coded per workload, so a new benchmark needs only a Big-O class, a
    constant and a kernel.
    """

    name: str = ""
    complexity: str = "O(n)"
    constant: float = 1.0

    def size(self, params: Dict[str, Any]) -> int:
        n = int(params["n"])
        if n <= 0:
            raise ValueError("n must be positive")
        return n

    def total_ops(self, params: Dict[str, Any]) -> float:
        # Imported lazily: only the coordinator plans; workers never need the cost model.
        from scheduler.cost_model import workload_ops

        return workload_ops(self.complexity, self.size(params), self.constant)

    def unit_ops(self, params: Dict[str, Any]) -> float:
        return self.total_ops(params) / self.units(params)

    def range_ops(self, params: Dict[str, Any], start_unit: int, num_units: int) -> float:
        return num_units * self.unit_ops(params)

    def bytes_per_unit(self, params: Dict[str, Any]) -> float:
        """Request + response payload bytes per unit, after encoding (0 = negligible)."""
        return 0.0

    def shared_bytes(self, params: Dict[str, Any]) -> float:
        """Bytes sent once per worker per job (e.g. matrix B), after encoding."""
        return 0.0

    def split(self, params: Dict[str, Any], sizes: List[int]) -> List[Dict[str, Any]]:
        """Contiguous unit ranges of the given sizes (zero sizes skipped)."""
        if sum(sizes) != self.units(params):
            raise ValueError(f"sizes sum to {sum(sizes)}, job has {self.units(params)} units")
        chunks, start = [], 0
        for size in sizes:
            if size > 0:
                chunks.append(self.make_chunk(params, start, size))
                start += size
        return chunks

    def shared(self, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return None


class Workload(Protocol):
    name: str
    complexity: str  # Big-O class understood by scheduler.cost_model.complexity_growth

    constant: float

    def units(self, params: Dict[str, Any]) -> int: ...
    def total_ops(self, params: Dict[str, Any]) -> float: ...
    def unit_ops(self, params: Dict[str, Any]) -> float: ...
    def range_ops(self, params: Dict[str, Any], start_unit: int, num_units: int) -> float: ...
    def bytes_per_unit(self, params: Dict[str, Any]) -> float: ...
    def shared_bytes(self, params: Dict[str, Any]) -> float: ...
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
