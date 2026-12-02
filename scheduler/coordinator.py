"""Coordinator for heterogeneous parallel jobs.

Splits one registered workload across workers (partitioner strategies), pushes
chunks to ``/execute_chunk`` over HTTP, refines each worker's performance model
online, recovers from failures, and merges partial results.

Protocol (docs/CAPS_EVOLUTION_PLAN.md 2.3): synchronous request/response per
chunk; the coordinator pushes work, so workers never connect back (works when
the coordinator is behind NAT). No clock synchronisation: communication time is
coordinator-measured RTT minus worker-reported ``compute_ms``.

Cost model (docs/CAPS_PATCH_PLAN.md, Patch 3). Worker i has kernel capacity C
(ops/s), fixed request latency L (s) and payload bandwidth B (bytes/s):

    T_i = L_i + S_i/B_i + n_i * (1/C_i + b/B_i)

with b = payload bytes per op and S_i = shared bytes not yet cached on i. The
partitioner receives the effective capacity C' = 1/(1/C + b/B) and effective
latency L' = L + S/B, so its formulas are unchanged; for Monte Carlo b = 0 and
plans are identical to the compute-only model.

* L is re-measured with GET /ping at the start of every job.
* B is probed with a 1 MB POST /ping when the workload moves data, then refined
  from each chunk's transfer time (RTT - L - compute).
* C starts from worker calibration and is refined from worker-reported kernel
  time only.

Every job records a model prediction (Patch 2): per-partition finish times for
static strategies, the water-filling bound T* for dynamic ones, and an expected
time per chunk, so prediction error can be measured.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import statistics
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

from common import wire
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
BANDWIDTH_PROBE_BYTES = int(os.getenv("BANDWIDTH_PROBE_BYTES", str(1 << 20)))
# Only chunks moving at least this much payload refine the bandwidth estimate;
# below it, fixed per-request overhead dominates and the estimate is noise.
MIN_BANDWIDTH_SAMPLE_BYTES = 256 * 1024
UPLINK_REFRESH_S = float(os.getenv("UPLINK_REFRESH_S", "60"))
# Chunk encoding: "binary" (raw arrays, default) or "json" (base64 arrays, fallback).
CAPS_WIRE = os.getenv("CAPS_WIRE", "binary").lower()
if CAPS_WIRE not in wire.WIRE_EXPANSION:
    CAPS_WIRE = "binary"


class ChunkFailed(Exception):
    pass


class _Worker:
    """Per-job snapshot of a worker plus its live model."""

    def __init__(self, state: WorkerState, url: str, capacity: float, latency: float, bandwidth: float):
        self.id = state.worker_id
        self.url = url
        self.device = state.device
        self.device_name = state.device_name
        self.throttle = state.throttle
        self.version = getattr(state, "version", None)
        self.capacity = capacity        # kernel ops/s
        self.latency = latency          # s, per request
        self.bandwidth = bandwidth      # bytes/s (0 = unknown -> transfer not modelled)
        self.shared_cached = False      # this job's shared data is already on the worker
        self.failed = False
        self.consecutive_failures = 0
        self.busy_s = 0.0
        self.last_finish = 0.0
        self.units_done = 0

    def eff_capacity(self, bytes_per_op: float) -> float:
        return partitioner.effective_capacity(self.capacity, self.bandwidth, bytes_per_op)

    def eff_latency(self, shared_bytes: float) -> float:
        return partitioner.effective_latency(self.latency, 0.0 if self.shared_cached else shared_bytes,
                                             self.bandwidth)

    def summary(self) -> Dict[str, Any]:
        return {"worker_id": self.id, "url": self.url, "device": self.device, "device_name": self.device_name,
                "throttle": self.throttle, "version": self.version, "capacity_ops_s": self.capacity,
                "latency_ms": self.latency * 1000, "bandwidth_mb_s": self.bandwidth / 1e6 if self.bandwidth else None,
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
        # Patch 1: work comes from the declared Big-O class through the cost model.
        self.total_units = self.workload.units(req.params)
        self.total_ops = self.workload.total_ops(req.params)
        self.unit_ops = self.total_ops / self.total_units
        # Patch 3: payload model
        expansion = wire.WIRE_EXPANSION[CAPS_WIRE]  # workloads declare raw bytes
        self.bytes_per_unit = self.workload.bytes_per_unit(req.params) * expansion
        self.bytes_per_op = self.bytes_per_unit / self.unit_ops if self.unit_ops > 0 else 0.0
        self.shared_bytes = self.workload.shared_bytes(req.params) * expansion
        key_fn = getattr(self.workload, "shared_key", None)
        self.shared_key = key_fn(req.params) if (key_fn and self.shared_bytes > 0) else None
        self.moves_data = self.bytes_per_unit > 0 or self.shared_bytes > 0
        self.units_done = 0
        self.sched_overhead_s = 0.0
        self.probe_s = 0.0
        self._next_chunk_id = 0

    def now(self) -> float:
        return time.perf_counter() - self.t0

    def next_chunk_id(self) -> int:
        self._next_chunk_id += 1
        return self._next_chunk_id - 1

    def uplink_bound(self, workers: List[_Worker], uplink_bw: float, sizes: Optional[List[int]] = None) -> float:
        """Lower bound from the shared coordinator link: L + total payload / B_c (0 if unknown)."""
        if not self.moves_data or uplink_bw <= 0 or not workers:
            return 0.0
        used = workers if sizes is None else [w for w, n in zip(workers, sizes) if n > 0]
        shared = sum(self.shared_bytes for w in used if not w.shared_cached)
        return min(w.latency for w in workers) + (self.total_units * self.bytes_per_unit + shared) / uplink_bw

    def model(self, workers: List[_Worker]) -> Tuple[List[float], List[float]]:
        """Effective capacities and latencies the partitioner plans with."""
        return ([w.eff_capacity(self.bytes_per_op) for w in workers],
                [w.eff_latency(self.shared_bytes) for w in workers])

    def to_dict(self, include_events: bool = True) -> Dict[str, Any]:
        d = {
            "job_id": self.id, "status": self.status, "error": self.error,
            "workload": self.req.workload, "params": self.req.params, "strategy": self.req.strategy.value,
            "created_at": self.created_at.isoformat(),
            "elapsed_s": self.now() if self.status == "running" else self.metrics.get("t_par_s"),
            "total_units": self.total_units, "units_done": self.units_done, "unit_ops": self.unit_ops,
            "total_ops": self.total_ops, "complexity": self.workload.complexity,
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
        self._shared_on: Set[Tuple[str, str]] = set()  # (worker_id, shared key) known to be cached
        self._json_only: Set[str] = set()  # workers that rejected the binary frame (older version)
        # Aggregate bandwidth of the coordinator's own link, shared by all concurrent transfers.
        self.uplink: Dict[str, Any] = {"bandwidth": 0.0, "workers": frozenset(), "measured_at": 0.0}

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
        """Median RTT (s) of GET /ping; the first probe also warms the keep-alive connection."""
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

    async def probe_bandwidth(self, url: str, latency: float, size: int = BANDWIDTH_PROBE_BYTES,
                              max_size: int = 16 << 20) -> Optional[float]:
        """Bytes/s towards the worker: POST /ping with a payload, B = size / (RTT - L).

        Starts at ``size`` (1 MB) and quadruples the payload while the transfer
        time is not clearly above the fixed latency (< 50% of the RTT), so a fast
        link (loopback, LAN) is not divided by noise and a slow one (WAN) is not
        flooded. Returns None if no reliable sample was obtained.
        """
        while size <= max_size:
            payload = bytes(size)
            try:
                t = time.perf_counter()
                r = await self.client().post(f"{url}/ping", content=payload, timeout=60.0,
                                             headers={"content-type": "application/octet-stream"})
                r.raise_for_status()
                rtt = time.perf_counter() - t
            except Exception:
                return None
            transfer = rtt - latency
            if transfer >= 0.5 * rtt:
                return size / transfer
            size *= 4
        return None

    async def probe_uplink(self, workers: List["_Worker"], size: int = 4 << 20,
                           max_size: int = 32 << 20) -> Optional[float]:
        """Aggregate bytes/s when every worker receives a payload at once.

        All chunk payloads pass through the coordinator (its NIC, or its event
        loop on loopback), so concurrent transfers share this rate. Adaptive size
        as in ``probe_bandwidth``.
        """
        lat = statistics.median([w.latency for w in workers])
        while size <= max_size:
            t = time.perf_counter()
            res = await asyncio.gather(*(self.client().post(
                f"{w.url}/ping", content=bytes(size), timeout=120.0,
                headers={"content-type": "application/octet-stream"}) for w in workers), return_exceptions=True)
            wall = time.perf_counter() - t
            if any(isinstance(r, Exception) or r.status_code != 200 for r in res):
                return None
            if wall - lat >= 0.5 * wall:
                return len(workers) * size / (wall - lat)
            size *= 4
        return None

    # ------------------------------------------------------------ discovery
    async def discover(self, job_or_workload, worker_ids: Optional[List[str]] = None) -> List[_Worker]:
        job = job_or_workload if isinstance(job_or_workload, ParallelJob) else None
        workload = job.req.workload if job else job_or_workload

        async def fetch(url: str) -> Optional[WorkerState]:
            if time.monotonic() < self._dead_until.get(url, 0.0):
                return None  # failed recently: skip for DEAD_BACKOFF_S instead of stalling every job
            try:
                r = await self.client().get(f"{url}/status", timeout=DISCOVERY_TIMEOUT_S)
                r.raise_for_status()
                state = WorkerState(**r.json())
                self._dead_until.pop(url, None)
                if not self.registry.bind_worker_id(state.worker_id, url):
                    return None  # duplicate worker id (Patch 7)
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
            workers.append(_Worker(s, url, m["capacity"], m["latency"], m.get("bandwidth", 0.0)))

        if job is not None and job.moves_data and workers:
            # Probe only workers without an estimate; chunk transfers keep it current afterwards.
            unknown = [w for w in workers if not w.bandwidth]
            probes = await asyncio.gather(*(self.probe_bandwidth(w.url, w.latency) for w in unknown))
            for w, bw in zip(unknown, probes):
                if bw:
                    m = self.registry.update_perf(w.id, workload, bandwidth=bw, count_sample=False)
                    w.bandwidth = m["bandwidth"]
        if job is not None and job.moves_data and len(workers) > 1:
            ids = frozenset(w.id for w in workers)
            stale = time.monotonic() - self.uplink["measured_at"] > UPLINK_REFRESH_S
            if ids != self.uplink["workers"] or stale or not self.uplink["bandwidth"]:
                bw = await self.probe_uplink(workers)
                if bw:
                    self.uplink = {"bandwidth": bw, "workers": ids, "measured_at": time.monotonic()}
        if job is not None and job.shared_key:
            for w in workers:
                w.shared_cached = (w.id, job.shared_key) in self._shared_on
        return workers

    # ------------------------------------------------------------ chunk I/O
    def expected_s(self, job: ParallelJob, w: _Worker, ops: float, count: int, with_shared: bool) -> float:
        payload = count * job.bytes_per_unit + (job.shared_bytes if with_shared else 0.0)
        return estimate_chunk_ms(ops, w.capacity, w.latency, payload, w.bandwidth or float("inf")) / 1000.0

    async def _send(self, job: ParallelJob, w: _Worker, start: int, count: int, attempt: int = 1,
                    reason: str = "") -> Dict[str, Any]:
        """POST one chunk; record its event; update the model. Raises ChunkFailed."""
        chunk_id = job.next_chunk_id()
        params = job.workload.make_chunk(job.req.params, start, count)
        ops = job.workload.range_ops(job.req.params, start, count)
        send_shared = job.shared_bytes > 0 and not w.shared_cached
        expected = self.expected_s(job, w, ops, count, send_shared)
        timeout = job.req.chunk_timeout_s or max(10.0, 5.0 * expected + 2.0)
        ev = {"chunk_id": chunk_id, "worker_id": w.id, "device": w.device, "start_unit": start, "units": count,
              "ops": ops, "attempt": attempt, "reason": reason, "status": "running",
              "t_dispatch": job.now(), "t_done": None, "expected_ms": expected * 1000.0}
        job.events.append(ev)

        body = {"job_id": job.id, "chunk_id": chunk_id, "workload": job.req.workload, "params": params}
        if send_shared:
            shared = job.workload.shared(job.req.params)
            if shared is not None:
                body["shared"] = shared
        t = time.perf_counter()
        try:
            r, content = await self._post_chunk(w, body, timeout)
            if r.status_code == 409:  # worker evicted the shared data -> resend once with it
                self._shared_on.discard((w.id, job.shared_key))
                body["shared"] = job.workload.shared(job.req.params)
                r, content = await self._post_chunk(w, body, timeout)
            r.raise_for_status()
            if r.headers.get("content-type", "").startswith(wire.CONTENT_TYPE):
                res = wire.unpack(r.content)
            else:
                res = r.json()
        except Exception as e:
            rtt = time.perf_counter() - t
            ev.update(status="failed", t_done=job.now(), rtt_ms=rtt * 1000.0,
                      error=f"{type(e).__name__}: {str(e)[:160]}")
            w.busy_s += rtt
            raise ChunkFailed(ev["error"]) from e
        rtt = time.perf_counter() - t
        if job.shared_key:
            w.shared_cached = True
            self._shared_on.add((w.id, job.shared_key))
        compute_s = float(res["compute_ms"]) / 1000.0
        comm_s = max(0.0, rtt - compute_s)
        moved = len(content) + len(r.content)
        ev.update(status="done", t_done=job.now(), rtt_ms=rtt * 1000.0, compute_ms=compute_s * 1000.0,
                  comm_ms=comm_s * 1000.0, bytes=moved, throttle=res.get("throttle"),
                  prediction_error=(rtt - expected) / rtt if rtt > 0 else 0.0)
        w.busy_s += rtt
        w.last_finish = ev["t_done"]
        w.units_done += count
        w.consecutive_failures = 0
        job.units_done += count
        job.partials[start] = res["partial"]

        # Online refinement: C from kernel time only, B from transfer time only.
        measured_c = float(res.get("ops") or ops) / compute_s if compute_s > 0 else None
        transfer_s = rtt - w.latency - compute_s
        # A transfer time that is tiny next to the RTT is measurement noise (latency jitter,
        # timer granularity) and would explode B; skip it, and clamp single-sample jumps.
        measured_b = None
        if moved >= MIN_BANDWIDTH_SAMPLE_BYTES and transfer_s >= max(2e-3, 0.1 * rtt):
            measured_b = moved / transfer_s
            if w.bandwidth > 0:
                measured_b = min(measured_b, 3.0 * w.bandwidth)
        m = self.registry.update_perf(w.id, job.req.workload, capacity=measured_c, bandwidth=measured_b)
        w.capacity, w.bandwidth = m["capacity"], m.get("bandwidth", w.bandwidth)
        return res

    async def _post_chunk(self, w: _Worker, body: Dict[str, Any], timeout: float):
        """POST a chunk in the configured encoding; fall back to JSON for older workers."""
        binary = CAPS_WIRE == "binary" and w.id not in self._json_only
        if binary:
            content = wire.pack(body)
            r = await self.client().post(f"{w.url}/execute_chunk", content=content, timeout=timeout,
                                         headers={"content-type": wire.CONTENT_TYPE})
            if r.status_code not in (415, 422):
                return r, content
            self._json_only.add(w.id)  # pre-binary worker: remember and resend as JSON
        content = json.dumps(wire.to_jsonable(body)).encode()
        r = await self.client().post(f"{w.url}/execute_chunk", content=content, timeout=timeout,
                                     headers={"content-type": "application/json"})
        return r, content

    # ------------------------------------------------------------ strategies
    async def _run_static(self, job: ParallelJob) -> None:
        ws = job.workers
        caps, lats = job.model(ws)
        t = time.perf_counter()
        if job.req.strategy == PartitionStrategy.EQUAL:
            sizes = partitioner.equal(job.total_units, len(ws))
        else:
            sizes = partitioner.capacity_aware(job.total_units, job.unit_ops, caps, lats)
        job.sched_overhead_s += time.perf_counter() - t
        finish = partitioner.partition_finish_times(sizes, job.unit_ops, caps, lats)
        bound = job.uplink_bound(ws, self.uplink["bandwidth"], sizes)
        job.plan = {
            "sizes": {w.id: s for w, s in zip(ws, sizes)},
            "predicted_finish_s": {w.id: f for w, f in zip(ws, finish)},
            "uplink_bound_s": bound,
            "uplink_mb_s": self.uplink["bandwidth"] / 1e6 if job.moves_data else None,
            "predicted_makespan_s": max(max(finish), bound),
            "prediction_basis": "max(per-partition finish T = L' + n/C', shared-uplink bound)",
        }
        if job.req.strategy == PartitionStrategy.CAPACITY_AWARE:
            t_star, active = partitioner.finish_time(job.total_ops, caps, lats)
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
                target = max(healthy, key=lambda x: x.eff_capacity(job.bytes_per_op))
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
        caps, lats = job.model(ws)
        t_star, _ = partitioner.finish_time(job.total_ops, caps, lats)
        bound = job.uplink_bound(ws, self.uplink["bandwidth"])
        job.plan = {"weighted": weighted, "min_chunk_factor": DYNAMIC_MIN_FACTOR,
                    "predicted_makespan_s": max(t_star, bound), "t_star_s": t_star, "uplink_bound_s": bound,
                    "uplink_mb_s": self.uplink["bandwidth"] / 1e6 if job.moves_data else None,
                    "prediction_basis": "max(water-filling bound T*, shared-uplink bound)"}
        next_unit = 0
        requeue: List[tuple] = []  # failed (start, count) ranges
        in_flight = 0
        changed = asyncio.Event()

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
            alive = [x for x in ws if not x.failed]
            total_c = sum(x.eff_capacity(job.bytes_per_op) for x in alive)
            size = partitioner.dynamic_chunk(r, len(alive), w.eff_capacity(job.bytes_per_op), w.latency,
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
            job.workers = await self.discover(job, job.req.worker_ids)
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
        total_ops = job.total_ops
        # Execution phase the model predicts: first dispatch -> last chunk done
        # (excludes probing and merging, which the cost model does not cover).
        exec_s = (max(e["t_done"] for e in done) - min(e["t_dispatch"] for e in job.events)) if done else 0.0
        predicted = job.plan.get("predicted_makespan_s")
        chunk_errs = [abs(e["prediction_error"]) for e in done if "prediction_error" in e]
        # Capacity each worker delivered in THIS job (ops / kernel time); the online model
        # lags behind it, which made E_h exceed 100%. Workers without chunks use the model.
        delivered = []
        for w in ws:
            ops_w = sum(e["ops"] for e in done if e["worker_id"] == w.id)
            comp_w = sum(e.get("compute_ms", 0.0) for e in done if e["worker_id"] == w.id) / 1000.0
            delivered.append(ops_w / comp_w if comp_w > 0 else w.capacity)
        job.metrics = {
            "t_par_s": t_par,
            "t_compute_end_s": t_compute_end,
            "merge_s": t_par - t_compute_end,
            "exec_s": exec_s,
            "predicted_s": predicted,
            "prediction_error": ((exec_s - predicted) / exec_s) if (predicted is not None and exec_s > 0) else None,
            "chunk_prediction_mape": (sum(chunk_errs) / len(chunk_errs)) if chunk_errs else None,
            "throughput_ops_s": total_ops / t_par if t_par > 0 else 0.0,
            "total_ops": total_ops,
            "bytes_moved": sum(e.get("bytes", 0) for e in done),
            "workers_available": len(ws),
            "workers_used": len(participating),
            "chunks": len(done),
            "failed_chunks": sum(1 for e in job.events if e["status"] == "failed"),
            "retried_chunks": sum(1 for e in job.events if e["attempt"] > 1 and e["status"] == "done"),
            "load_imbalance": load_imbalance([w.last_finish for w in participating]),
            "utilisation": utilisation([w.busy_s for w in ws], len(ws), t_par),
            "heterogeneous_efficiency": heterogeneous_efficiency(total_ops, delivered, t_par),
            "scheduling_overhead_s": job.sched_overhead_s,
            "probe_s": job.probe_s,
            "communication_overhead_s": sum(e.get("comm_ms", 0.0) for e in done) / 1000.0,
            "compute_s": sum(e.get("compute_ms", 0.0) for e in done) / 1000.0,
        }
        if job.metrics["prediction_error"] is not None and math.isnan(job.metrics["prediction_error"]):
            job.metrics["prediction_error"] = None

    async def run_request(self, req: ParallelJobRequest) -> ParallelJob:
        return await self.run(self.submit(req))
