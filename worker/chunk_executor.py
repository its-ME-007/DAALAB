"""In-process chunk execution for heterogeneous parallel jobs.

Chunks run registered kernels (``workloads/``) inside the worker process -- no
container per chunk, whose ~0.5-1 s startup would dominate chunk runtimes.

Everything that makes a worker slower than its hardware is *labelled*: CPU
pinning, Docker CPU quotas, injected latency and slowdown factors all appear in
the ``throttle`` string reported by ``/status`` and attached to every chunk
result, so no result can silently rely on a fake resource difference.

Environment variables
---------------------
CPU_AFFINITY       pin the worker to cores, e.g. "0", "2-3", "0,2,4"   (native heterogeneity)
KERNEL_THREADS     threads per kernel (default: CPUs available to the process)
INJECT_LATENCY_MS  extra latency added to every chunk/ping response
SLOWDOWN_FACTOR    multiply kernel time by this factor (>= 1)
CAPS_TOKEN         if set, /execute_chunk and /admin/fault require header X-CAPS-Token
SKIP_CALIBRATION   "true" to skip startup calibration (tests)
"""

from __future__ import annotations

import os
import statistics
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple


def _parse_cores(spec: str) -> List[int]:
    cores: List[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            cores.extend(range(int(lo), int(hi) + 1))
        else:
            cores.append(int(part))
    return sorted(set(cores))


def apply_cpu_limits() -> Tuple[int, List[str]]:
    """Apply CPU_AFFINITY, pick kernel thread count, return (threads, throttle labels).

    Must run before NumPy is imported so BLAS thread pools honour the limit.
    """
    labels: List[str] = []
    spec = os.getenv("CPU_AFFINITY", "").strip()
    if spec:
        try:
            import psutil

            cores = _parse_cores(spec)
            psutil.Process().cpu_affinity(cores)
            labels.append(f"cpu affinity={len(cores)} core{'s' if len(cores) != 1 else ''} ({spec})")
        except Exception as exc:  # pragma: no cover - platform dependent
            print(f"[WARN] CPU_AFFINITY={spec} not applied: {exc}")

    from workloads import available_cpus, cgroup_cpu_quota

    cpus = available_cpus()
    if cgroup_cpu_quota() is not None:
        labels.append(f"docker cpus={cpus:g}")

    threads = int(os.getenv("KERNEL_THREADS", "0")) or max(1, int(round(cpus)))
    for var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(var, str(threads))
    return threads, labels


class FaultState:
    """Injected latency / slowdown / downtime, all reported via ``label()``."""

    def __init__(self) -> None:
        self.base_latency_ms = float(os.getenv("INJECT_LATENCY_MS", "0") or 0)
        self.base_slowdown = max(1.0, float(os.getenv("SLOWDOWN_FACTOR", "1") or 1))
        self.reset()

    def reset(self) -> None:
        self.latency_ms = self.base_latency_ms
        self.slowdown = self.base_slowdown
        self.slowdown_since = 0.0  # perf_counter time the current slowdown took effect
        self.down_until = 0.0
        self.down_since = float("inf")
        self.fail_next = 0

    def set_slowdown(self, factor: float) -> None:
        self.slowdown = max(1.0, float(factor))
        self.slowdown_since = time.perf_counter()

    def set_down(self, seconds: float) -> None:
        self.down_until = time.time() + seconds
        self.down_since = time.perf_counter()

    def crashed_during(self, t_start: float) -> bool:
        """True if the worker went down while a chunk started at t_start was running."""
        return self.is_down() and self.down_since >= t_start

    def take_failure(self) -> bool:
        """True if this request must fail (downtime or a pending fail_next)."""
        if self.is_down():
            return True
        if self.fail_next > 0:
            self.fail_next -= 1
            return True
        return False

    def is_down(self) -> bool:
        return time.time() < self.down_until

    def label(self) -> List[str]:
        out = []
        if self.latency_ms > 0:
            out.append(f"injected latency {self.latency_ms:g}ms")
        if self.slowdown > 1.0:
            out.append(f"slowdown x{self.slowdown:g}")
        if self.is_down():
            out.append(f"down for {self.down_until - time.time():.0f}s")
        if self.fail_next > 0:
            out.append(f"failing next {self.fail_next} chunks")
        return out


class SharedCache:
    """Small LRU of per-job shared data (e.g. matrix B), keyed by shared['key']."""

    def __init__(self, capacity: int = 4) -> None:
        self.capacity = capacity
        self._data: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()

    def put(self, shared: Dict[str, Any]) -> Dict[str, Any]:
        key = str(shared.get("key", ""))
        with self._lock:
            self._data[key] = dict(shared)
            self._data.move_to_end(key)
            while len(self._data) > self.capacity:
                self._data.popitem(last=False)
            return self._data[key]

    def get(self, key: Optional[str]) -> Optional[Dict[str, Any]]:
        if key is None:
            return None
        with self._lock:
            item = self._data.get(key)
            if item is not None:
                self._data.move_to_end(key)
            return item


def run_with_slowdown(fn, slowdown, since: float = 0.0):
    """Run fn() and emulate a device ``slowdown`` x slower from time ``since`` on.

    ``slowdown`` may be a number or a zero-argument callable read when the
    kernel finishes, so a slowdown injected mid-chunk applies only to the part
    of the kernel that ran after the injection: extra = (f - 1) * overlap.
    ``since`` may likewise be a callable. Returns (result, total_ms).
    """
    t0 = time.perf_counter()
    result = fn()
    t1 = time.perf_counter()
    factor = slowdown() if callable(slowdown) else slowdown
    start = since() if callable(since) else since
    if factor > 1.0:
        overlap = t1 - max(t0, start)
        if overlap > 0:
            time.sleep(overlap * (factor - 1.0))
    return result, (time.perf_counter() - t0) * 1000.0


def calibrate(device: str, threads: int, slowdown: float = 1.0,
              min_run_s: float = 0.3, runs: int = 3) -> Dict[str, float]:
    """Measure throughput (ops/s) of every registered workload on this worker.

    Warm-up, then ``runs`` timed runs of each workload's fixed calibration
    kernel, each repeated for at least ``min_run_s`` so Docker CFS quotas
    (100 ms periods) are actually exercised. Reports the median.
    """
    from workloads import get_workload, list_workloads

    capacities: Dict[str, float] = {}
    for name in list_workloads():
        w = get_workload(name)
        try:
            chunk, shared = w.calibration(device, threads)
            w.run_chunk(chunk, device, threads, shared)  # warm-up (JIT, caches)
            samples = []
            for _ in range(runs):
                ops, elapsed_ms = 0.0, 0.0
                while elapsed_ms < min_run_s * 1000.0:
                    part, ms = run_with_slowdown(lambda: w.run_chunk(chunk, device, threads, shared), slowdown)
                    ops += float(part["ops"])
                    elapsed_ms += ms
                samples.append(ops / (elapsed_ms / 1000.0))
            capacities[name] = statistics.median(samples)
        except Exception as exc:
            print(f"[WARN] calibration of {name} on {device} failed: {exc}")
    return capacities
