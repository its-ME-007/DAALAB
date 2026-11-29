"""End-to-end: real worker processes + in-process coordinator.

Starts two CPU workers (pinned to different cores where possible) on ports
8191-8192, then drives every strategy through the real HTTP protocol.
Run with:  pytest tests/integration -q
"""

import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request

import pytest

from common.models import ParallelJobRequest, PartitionStrategy
from scheduler.coordinator import Coordinator
from scheduler.worker_registry import WorkerRegistry

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PORTS = [8191, 8192]
URLS = [f"http://127.0.0.1:{p}" for p in PORTS]
STRATEGIES = list(PartitionStrategy)


def _ready(url):
    try:
        with urllib.request.urlopen(f"{url}/status", timeout=1) as r:
            return json.loads(r.read()).get("kernel_threads") is not None
    except Exception:
        return False


@pytest.fixture(scope="module")
def workers():
    cpus = os.cpu_count() or 2
    affinity = ["0", "1-2"] if cpus >= 3 else ["", ""]
    procs = []
    for i, port in enumerate(PORTS):
        env = dict(os.environ, WORKER_ID=f"it-{i}", WORKER_PORT=str(port), WORKER_HOST="127.0.0.1",
                   ENABLE_CODE_EXEC="false", ENABLE_RESOURCE_MONITORING="false", CAPS_DISABLE_GPU="1",
                   CPU_AFFINITY=affinity[i], SKIP_CALIBRATION="false")
        procs.append(subprocess.Popen([sys.executable, "-m", "worker.worker_server"], cwd=ROOT, env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    deadline = time.time() + 90
    while time.time() < deadline and not all(_ready(u) for u in URLS):
        time.sleep(0.3)
    if not all(_ready(u) for u in URLS):
        for p in procs:
            p.kill()
        pytest.skip("workers did not start")
    yield URLS
    for p in procs:
        p.kill()


def _run(urls, **kw):
    async def go():
        coord = Coordinator(WorkerRegistry(list(urls)))
        try:
            return await coord.run_request(ParallelJobRequest(**kw)), coord
        finally:
            await coord.close()
    return asyncio.run(go())


def _fault(url, body):
    req = urllib.request.Request(f"{url}/admin/fault", data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


def test_status_reports_device_and_capacity(workers):
    with urllib.request.urlopen(f"{workers[0]}/status") as r:
        s = json.loads(r.read())
    assert s["device"] == "cpu" and s["capacity_ops_s"] > 0 and "matmul" in s["capacities"]


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_monte_carlo_all_strategies_identical_hits(workers, strategy):
    params = {"n": 40_000_000, "base_seed": 5}
    job, _ = _run(workers, workload="monte_carlo", params=params, strategy=strategy)
    assert job.status == "completed", job.error
    assert job.units_done == job.total_units == 40
    covered = sorted((e["start_unit"], e["units"]) for e in job.events if e["status"] == "done")
    assert sum(c for _, c in covered) == 40
    # Schedule-independent result: identical to a single sequential run on CPU.
    from workloads.monte_carlo import sequential_pi
    assert job.result["hits"] == sequential_pi(40_000_000, base_seed=5)["hits"]


@pytest.mark.parametrize("strategy", [PartitionStrategy.CAPACITY_AWARE, PartitionStrategy.DYNAMIC])
def test_matmul_correct(workers, strategy):
    job, _ = _run(workers, workload="matmul", params={"n": 512}, strategy=strategy)
    assert job.status == "completed", job.error
    assert job.result["correct"] and job.result["rows_covered"] == 512


def test_static_failure_retried_on_fastest_healthy_worker(workers):
    _fault(workers[0], {"fail_next": 1})
    try:
        job, _ = _run(workers, workload="monte_carlo", params={"n": 20_000_000}, strategy="equal")
    finally:
        _fault(workers[0], {"reset": True})
    assert job.status == "completed", job.error
    assert job.metrics["failed_chunks"] == 1 and job.metrics["retried_chunks"] == 1
    retry = next(e for e in job.events if e["attempt"] > 1)
    assert retry["worker_id"] == "it-1" and retry["status"] == "done"


def test_dynamic_requeues_failed_chunks(workers):
    _fault(workers[1], {"fail_next": 2})
    try:
        job, _ = _run(workers, workload="monte_carlo", params={"n": 30_000_000}, strategy="dynamic")
    finally:
        _fault(workers[1], {"reset": True})
    assert job.status == "completed", job.error
    assert job.metrics["failed_chunks"] == 2
    assert job.units_done == job.total_units


def test_injected_latency_is_measured_and_labelled(workers):
    _fault(workers[1], {"latency_ms": 80})
    try:
        job, _ = _run(workers, workload="monte_carlo", params={"n": 10_000_000}, strategy="capacity_aware")
    finally:
        _fault(workers[1], {"reset": True})
    w1 = next(w for w in job.workers if w.id == "it-1")
    assert w1.latency >= 0.075
    assert "injected latency 80ms" in (w1.throttle or "")
    assert job.status == "completed"
