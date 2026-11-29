"""Coordinator for heterogeneous parallel jobs.

Splits one registered workload across workers (partitioner strategies), pushes
chunks to ``/execute_chunk`` over HTTP, refines each worker's capacity and
latency model online, recovers from failures, and merges partial results.

Protocol (docs/CAPS_EVOLUTION_PLAN.md 2.3): synchronous request/response per
chunk; the coordinator pushes work, so workers never connect back (works when
the coordinator is behind NAT). No clock synchronisation: communication time is
coordinator-measured RTT minus worker-reported ``compute_ms``.

Every chunk produces an event (dispatch/finish times relative to job start,
RTT, compute, communication, attempt, status) that the dashboard renders as a
Gantt chart and the experiment harness turns into metrics.
"""

from __future__ import annotations

import asyncio
import os
import statistics
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from common.models import ParallelJobRequest, PartitionStrategy, WorkerState
from evaluation.metrics import heterogeneous_efficiency, load_imbalance, utilisation
from scheduler import partitioner
from scheduler.cost_model import estimate_chunk_ms
from scheduler.worker_registry import WorkerRegistry
from workloads import get_workload

CAPS_TOKEN = os.getenv("CAPS_TOKEN", "")
MAX_JOBS_KEPT = 200
DYNAMIC_MIN_FACTOR = float(os.getenv("DYNAMIC_MIN_FACTOR", "10"))
DISCOVERY_TIMEOUT_S = float(os.getenv("DISCOVERY_TIMEOUT_S", "1.0"))
DEAD_BACKOFF_S = float(os.getenv("DEAD_BACKOFF_S", "30"))


class ChunkFailed(Exception):
    pass


class _Worker:
    """Per-job snapshot of a worker plus its live model."""

    def __init__(self, state: WorkerState, url: str, capacity: float, latency: float):
        self.id = state.worker_id
        self.url = url
        self.device = state.device
        self.device_name = state.device_name
        self.throttle = state.throttle
        self.capacity = capacity
        self.latency = latency
        self.failed = False
        self.consecutive_failures = 0
        self.shared_sent = False
        self.busy_s = 0.0
        self.last_finish = 0.0
        self.units_done = 0

    def summary(self) -> Dict[str, Any]:
        return {"worker_id": self.id, "url": self.url, "device": self.device, "device_name": self.device_name,
                "throttle": self.throttle, "capacity_ops_s": self.capacity, "latency_ms": self.latency * 1000,
                "failed": self.failed, "busy_s": self.busy_s, "finish_s": self.last_finish,
                "units": self.units_done}


class ParallelJob:
    def __init__(self, req: ParallelJobRequest):
        self.id = str(uuid.uuid4())
        self.req = req
        self.workload = get_workload(req.workload)
        self.status = "pending"
        self.error: Optional[str] = None
        self.created_at = datetime.now(timezone.utc)
        self.t0 = 0.0
        self.workers: List[_Worker] = []
        self.events: List[Dict[str, Any]] = []
        self.partials: Dict[int, Dict[str, Any]] = {}
        self.result: Optional[Dict[str, Any]] = None
        self.metrics: Dict[str, Any] = {}
        self.plan: Dict[str, Any] = {}
        self.total_units = self.workload.units(req.params)
        self.unit_ops = self.workload.unit_ops(req.params)
        self.units_done = 0
        self.sched_overhead_s = 0.0
        self._next_chunk_id = 0

    def now(self) -> float:
        return time.perf_counter() - self.t0

    def next_chunk_id(self) -> int:
        self._next_chunk_id += 1
        return self._next_chunk_id - 1

    def to_dict(self, include_events: bool = True) -> Dict[str, Any]:
        d = {
            "job_id": self.id, "status": self.status, "error": self.error,
            "workload": self.req.workload, "params": self.req.params, "strategy": self.req.strategy.value,
            "created_at": self.created_at.isoformat(),
            "elapsed_s": self.now() if self.status == "running" else self.metrics.get("t_par_s"),
            "total_units": self.total_units, "units_done": self.units_done, "unit_ops": self.unit_ops,
            "workers": [w.summary() for w in self.workers], "plan": self.plan,
            "result": self.result, "metrics": self.metrics,
        }
        if include_events:
            d["events"] = list(self.events)
        return d


class Coordinator:
    def __init__(self, registry: WorkerRegistry):
        self.registry = registry
        self.jobs: Dict[str, ParallelJob] = {}
        self._client: Optional[httpx.AsyncClient] = None
        self._dead_until: Dict[str, float] = {}  # url -> monotonic time until which it is skipped

    # ------------------------------------------------------------------ http
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=5.0),
                limits=httpx.Limits(max_connections=200, max_keepalive_connections=100),
                headers={"X-CAPS-Token": CAPS_TOKEN} if CAPS_TOKEN else None,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _ping(self, url: str, n: int = 3) -> Optional[float]:
        """Median RTT (s) of /ping; the first probe also warms the keep-alive connection."""
        rtts = []
        for _ in range(n):
            t = time.perf_counter()
            try:
                r = await self.client().get(f"{url}/ping", timeout=10.0)
                r.raise_for_status()
            except Exception:
                return None
            rtts.append(time.perf_counter() - t)
        return statistics.median(rtts[1:] if len(rtts) > 1 else rtts)

    # ------------------------------------------------------------ discovery
    async def discover(self, workload: str, worker_ids: Optional[List[str]] = None) -> List[_Worker]:
        async def fetch(url: str) -> Optional[WorkerState]:
            if time.monotonic() < self._dead_until.get(url, 0.0):
                return None  # failed recently: skip for DEAD_BACKOFF_S instead of stalling every job
            try:
                r = await self.client().get(f"{url}/status", timeout=DISCOVERY_TIMEOUT_S)
                r.raise_for_status()
                state = WorkerState(**r.json())
                self.registry._worker_id_to_url[state.worker_id] = url
                self._dead_until.pop(url, None)
                return state
            except Exception:
                self._dead_until[url] = time.monotonic() + DEAD_BACKOFF_S
                return None

        fetched = await asyncio.gather(*(fetch(u) for u in list(self.registry.worker_urls)))
        states = [s for s in fetched if s is not None]
        states = [s for s in states if s.is_healthy and (not worker_ids or s.worker_id in worker_ids)]
        states = [s for s in states if s.kernel_threads is not None]  # only chunk-capable workers
        if not states:
            return []
        urls = [self.registry.get_worker_url_by_id(s.worker_id) for s in states]
        rtts = await asyncio.gather(*(self._ping(u) for u in urls))
        known = [(s.capacities or {}).get(workload) for s in states]
        fallback = statistics.median([c for c in known if c] or [1.0])
        workers = []
        for s, url, rtt in zip(states, urls, rtts):
            if rtt is None:
                continue  # unreachable for chunks (down / injected fault)
            calibrated = (s.capacities or {}).get(workload) or fallback
            self.registry.seed_perf(s.worker_id, workload, calibrated, rtt)
            m = self.registry.get_perf(s.worker_id, workload)
            m["latency"] = rtt  # fixed per-request latency: re-measured at the start of every job
            m = self.registry.get_perf(s.worker_id, workload)
            workers.append(_Worker(s, url, m["capacity"], m["latency"]))
        return workers

    # ------------------------------------------------------------ chunk I/O
    async def _send(self, job: ParallelJob, w: _Worker, start: int, count: int, attempt: int = 1,
                    reason: str = "") -> Dict[str, Any]:
        """POST one chunk; record its event; update the model. Raises ChunkFailed."""
        chunk_id = job.next_chunk_id()
        params = job.workload.make_chunk(job.req.params, start, count)
        ops = count * job.unit_ops
        expected_s = estimate_chunk_ms(ops, w.capacity, w.latency) / 1000.0
        timeout = job.req.chunk_timeout_s or max(10.0, 5.0 * expected_s + 2.0)
        ev = {"chunk_id": chunk_id, "worker_id": w.id, "device": w.device, "start_unit": start, "units": count,
              "ops": ops, "attempt": attempt, "reason": reason, "status": "running",
              "t_dispatch": job.now(), "t_done": None, "expected_ms": expected_s * 1000.0}
        job.events.append(ev)

        body = {"job_id": job.id, "chunk_id": chunk_id, "workload": job.req.workload, "params": params}
        shared = None
        if not w.shared_sent:
            shared = job.workload.shared(job.req.params)
            if shared is not None:
                body["shared"] = shared
        t = time.perf_counter()
        try:
            r = await self.client().post(f"{w.url}/execute_chunk", json=body, timeout=timeout)
            if r.status_code == 409:  # worker evicted the shared data -> resend once with it
                body["shared"] = shared or job.workload.shared(job.req.params)
                r = await self.client().post(f"{w.url}/execute_chunk", json=body, timeout=timeout)
            r.raise_for_status()
            res = r.json()
        except Exception as e:
            rtt = time.perf_counter() - t
            ev.update(status="failed", t_done=job.now(), rtt_ms=rtt * 1000.0,
                      error=f"{type(e).__name__}: {str(e)[:160]}")
            w.busy_s += rtt
            raise ChunkFailed(ev["error"]) from e
        rtt = time.perf_counter() - t
        w.shared_sent = True
        compute_s = float(res["compute_ms"]) / 1000.0
        comm_s = max(0.0, rtt - compute_s)
        ev.update(status="done", t_done=job.now(), rtt_ms=rtt * 1000.0, compute_ms=compute_s * 1000.0,
                  comm_ms=comm_s * 1000.0, throttle=res.get("throttle"))
        w.busy_s += rtt
        w.last_finish = ev["t_done"]
        w.units_done += count
        w.consecutive_failures = 0
        job.units_done += count
        job.partials[start] = res["partial"]
        # Effective capacity: everything that scales with chunk size (kernel, (de)serialisation,
        # transfer) is charged to C; the fixed per-request latency L comes from /ping. For
        # compute-bound Monte Carlo this equals kernel throughput; for data-heavy matmul it
        # stops transfer time from being mistaken for latency (which would inflate min chunks).
        size_dependent_s = max(rtt - w.latency, compute_s, 1e-9)
        measured_c = float(res.get("ops") or ops) / size_dependent_s
        ev["effective_capacity"] = measured_c
        m = self.registry.update_perf(w.id, job.req.workload, capacity=measured_c)
        w.capacity = m["capacity"]
        return res

    # ------------------------------------------------------------ strategies
    async def _run_static(self, job: ParallelJob) -> None:
        ws = job.workers
        t = time.perf_counter()
        if job.req.strategy == PartitionStrategy.EQUAL:
            sizes = partitioner.equal(job.total_units, len(ws))
        else:
            sizes = partitioner.capacity_aware(job.total_units, job.unit_ops,
                                               [w.capacity for w in ws], [w.latency for w in ws])
        job.sched_overhead_s += time.perf_counter() - t
        job.plan = {
            "sizes": {w.id: s for w, s in zip(ws, sizes)},
            "predicted_makespan_s": partitioner.predicted_makespan(
                sizes, job.unit_ops, [w.capacity for w in ws], [w.latency for w in ws]),
        }
        if job.req.strategy == PartitionStrategy.CAPACITY_AWARE:
            t_star, active = partitioner.finish_time(job.total_units * job.unit_ops,
                                                     [w.capacity for w in ws], [w.latency for w in ws])
            job.plan.update(t_star_s=t_star, dropped=[w.id for w, a in zip(ws, active) if not a])

        ranges, start = [], 0
        for w, s in zip(ws, sizes):
            if s > 0:
                ranges.append((w, start, s))
            start += s

        async def run_one(w: _Worker, start: int, count: int) -> None:
            try:
                await self._send(job, w, start, count)
                return
            except ChunkFailed:
                w.failed = True
            # Fallback (plan 3.5): retry the whole partition on the fastest healthy worker.
            attempt = 2
            while True:
                healthy = [x for x in ws if not x.failed]
                if not healthy:
                    raise RuntimeError("all workers failed")
                target = max(healthy, key=lambda x: x.capacity)
                try:
                    await self._send(job, target, start, count, attempt=attempt, reason=f"retry of {w.id}")
                    return
                except ChunkFailed:
                    target.failed = True
                    attempt += 1

        await asyncio.gather(*(run_one(w, s, c) for w, s, c in ranges))

    async def _run_dynamic(self, job: ParallelJob) -> None:
        ws = job.workers
        weighted = job.req.strategy == PartitionStrategy.DYNAMIC
        next_unit = 0
        requeue: List[tuple] = []  # failed (start, count) ranges
        in_flight = 0
        changed = asyncio.Event()
        job.plan = {"weighted": weighted, "min_chunk_factor": DYNAMIC_MIN_FACTOR}

        def remaining() -> int:
            return job.total_units - next_unit + sum(c for _, c in requeue)

        def take(w: _Worker) -> Optional[tuple]:
            nonlocal next_unit
            if requeue:
                return requeue.pop(0) + ("requeued",)
            r = job.total_units - next_unit
            if r <= 0:
                return None
            t = time.perf_counter()
            total_c = sum(x.capacity for x in ws if not x.failed)
            size = partitioner.dynamic_chunk(r, sum(1 for x in ws if not x.failed), w.capacity, w.latency,
                                             job.unit_ops, total_c, weighted=weighted, factor=DYNAMIC_MIN_FACTOR)
            job.sched_overhead_s += time.perf_counter() - t
            start = next_unit
            next_unit += size
            return (start, size, "")

        async def loop(w: _Worker) -> None:
            nonlocal in_flight
            backoff = 0.25
            while True:
                if remaining() == 0:
                    if in_flight == 0:
                        return
                    changed.clear()
                    await changed.wait()
                    continue
                if w.failed:
                    return
                item = take(w)
                if item is None:
                    continue
                start, count, reason = item
                in_flight += 1
                try:
                    await self._send(job, w, start, count, attempt=2 if reason else 1, reason=reason)
                    backoff = 0.25
                except ChunkFailed:
                    requeue.append((start, count))
                    w.consecutive_failures += 1
                    if w.consecutive_failures >= 3:
                        w.failed = True  # give up on this worker for the rest of the job
                    else:
                        await asyncio.sleep(backoff)
                        backoff *= 2
                finally:
                    in_flight -= 1
                    changed.set()

        await asyncio.gather(*(loop(w) for w in ws))
        if remaining() > 0:
            raise RuntimeError("all workers failed before the job completed")

    # ------------------------------------------------------------ lifecycle
    def submit(self, req: ParallelJobRequest) -> ParallelJob:
        job = ParallelJob(req)  # validates workload + params
        self.jobs[job.id] = job
        while len(self.jobs) > MAX_JOBS_KEPT:
            self.jobs.pop(next(iter(self.jobs)))
        return job

    async def run(self, job: ParallelJob) -> ParallelJob:
        job.t0 = time.perf_counter()
        job.status = "running"
        try:
            t = time.perf_counter()
            job.workers = await self.discover(job.req.workload, job.req.worker_ids)
            job.probe_s = time.perf_counter() - t
            job.sched_overhead_s += job.probe_s
            if not job.workers:
                raise RuntimeError("no chunk-capable workers available")
            if job.req.strategy in (PartitionStrategy.DYNAMIC, PartitionStrategy.DYNAMIC_GSS):
                await self._run_dynamic(job)
            else:
                await self._run_static(job)
            t_compute_end = job.now()
            job.result = job.workload.merge(job.req.params, [job.partials[k] for k in sorted(job.partials)])
            job.status = "completed" if job.result.get("correct", True) else "incorrect"
            self._finalise(job, t_compute_end)
        except Exception as e:
            job.status = "failed"
            job.error = f"{type(e).__name__}: {e}"
            self._finalise(job, job.now())
        finally:
            job.partials = {}  # drop bulky partial data once merged
        return job

    def _finalise(self, job: ParallelJob, t_compute_end: float) -> None:
        t_par = job.now()
        ws = job.workers
        done = [e for e in job.events if e["status"] == "done"]
        participating = [w for w in ws if w.units_done > 0]
        total_ops = job.total_units * job.unit_ops
        job.metrics = {
            "t_par_s": t_par,
            "t_compute_end_s": t_compute_end,
            "merge_s": t_par - t_compute_end,
            "throughput_ops_s": total_ops / t_par if t_par > 0 else 0.0,
            "total_ops": total_ops,
            "workers_available": len(ws),
            "workers_used": len(participating),
            "chunks": len(done),
            "failed_chunks": sum(1 for e in job.events if e["status"] == "failed"),
            "retried_chunks": sum(1 for e in job.events if e["attempt"] > 1 and e["status"] == "done"),
            "load_imbalance": load_imbalance([w.last_finish for w in participating]),
            "utilisation": utilisation([w.busy_s for w in ws], len(ws), t_par),
            "heterogeneous_efficiency": heterogeneous_efficiency(total_ops, [w.capacity for w in ws], t_par),
            "scheduling_overhead_s": job.sched_overhead_s,
            "probe_s": getattr(job, "probe_s", 0.0),
            "communication_overhead_s": sum(e.get("comm_ms", 0.0) for e in done) / 1000.0,
            "compute_s": sum(e.get("compute_ms", 0.0) for e in done) / 1000.0,
        }

    async def run_request(self, req: ParallelJobRequest) -> ParallelJob:
        return await self.run(self.submit(req))
