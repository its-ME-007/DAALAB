"""Experiment harness for heterogeneous parallel scheduling (plan section 4.5).

Drives the real coordinator (same code as ``POST /api/parallel-jobs``) against
live workers and writes CSVs + plots:

    results/parallel/<timestamp>/
        meta.json      host, devices, worker calibration and throttles, power state
        runs.csv       one row per (experiment, config, strategy, N, rep)
        summary.csv    mean and 95% CI half-width per group (evaluation.metrics.mean_ci)
        events.csv     per-chunk events of every recorded run (Gantt source)
        *.png          speedup vs P, time vs N, per-strategy Gantt, latency, faults

Start workers first (``python scripts/local_cluster.py up`` or
``docker compose up``), then e.g.:

    python -m evaluation.run_parallel_experiments --workers http://127.0.0.1:8101,... \
        --experiments all --reps 10

Experiments: E0 sequential B0, E1 single GPU B1, E2-E4 CPU-only (equal /
capacity-aware / dynamic), E5 hybrid GPU+CPU, E6 size sweep, E7 injected
latency, E8 mid-run slowdown / failure, E9 scaling P = 1..k, E11 matmul.
E10 runs every strategy for Monte Carlo and matmul on whatever cluster is
connected (Docker WAN emulation, Patch 6, or a two-laptop LAN, Patch 7);
E12 runs GPU workers only (two-GPU scaling, Patch 7).

Model handling (``--model``, CAPS_PATCH_PLAN Patch 4): ``warm`` (default) runs
unrecorded warm-up jobs until two consecutive predicted makespans agree within
5% (at most 3), so results reflect a converged online model; ``reset`` forgets
the online model before every recorded job, so plans use calibration plus a
fresh latency probe only. Every run records the model's predicted makespan and
the prediction error; summaries report MAPE and signed bias.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import platform
import statistics
import subprocess
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx

from common.models import ParallelJobRequest, PartitionStrategy
from evaluation.metrics import bias, mape, mean_ci, parallel_efficiency, speedup
from scheduler.coordinator import Coordinator, ParallelJob
from scheduler.worker_registry import WorkerRegistry
from workloads.monte_carlo import MonteCarloPi

STRATS = [PartitionStrategy.EQUAL, PartitionStrategy.CAPACITY_AWARE, PartitionStrategy.DYNAMIC]
RUN_FIELDS = ["experiment", "config", "strategy", "workload", "n", "rep", "workers", "P", "t_par_s", "t_seq_s",
              "t_seq_source", "speedup", "efficiency", "het_efficiency", "load_imbalance", "utilisation",
              "throughput_ops_s", "scheduling_overhead_s", "communication_overhead_s", "chunks", "failed_chunks",
              "retried_chunks", "correct", "estimate", "status", "injected_latency_ms", "fault", "throttles",
              "exec_s", "predicted_s", "prediction_error", "chunk_prediction_mape", "bytes_moved", "model"]
WARMUP_TOL, WARMUP_MAX = 0.05, 3


async def converge(run_job, tol: float = WARMUP_TOL, max_jobs: int = WARMUP_MAX) -> int:
    """Run unrecorded warm-up jobs until consecutive predictions differ by < tol.

    ``run_job`` is an async callable returning a finished job. Returns the number
    of warm-up jobs run (1..max_jobs).
    """
    prev = None
    for i in range(1, max_jobs + 1):
        job = await run_job()
        pred = (job.metrics or {}).get("predicted_s")
        if prev is not None and pred and prev and abs(pred - prev) / prev < tol:
            return i
        prev = pred
    return max_jobs


class Harness:
    def __init__(self, urls: List[str], out_dir: str, reps: int, seq_max: float, model: str = "warm"):
        self.registry = WorkerRegistry(list(urls))
        self.coord = Coordinator(self.registry)
        self.out = out_dir
        self.reps = reps
        self.seq_max = seq_max
        self.rows: List[Dict[str, Any]] = []
        self.events: List[Dict[str, Any]] = []
        self.seq_rate: Optional[float] = None   # B0 samples/s
        self.gpu_rate: Optional[float] = None   # B1 samples/s (in-process, no network)
        self.workers: List[Dict[str, Any]] = []
        self._run_id = 0
        self.model = model
        os.makedirs(out_dir, exist_ok=True)

    # ---------------------------------------------------------------- setup
    async def discover(self) -> None:
        states = await self.registry.fetch_all_worker_states(use_cache=False)
        self.workers = [s.model_dump(mode="json") | {"url": self.registry.get_worker_url_by_id(s.worker_id)}
                        for s in states if s.kernel_threads is not None]
        if not self.workers:
            raise SystemExit("no chunk-capable workers reachable")
        for w in self.workers:
            print(f"  {w['worker_id']:<10} {w['device']:<4} mc={w.get('capacity_ops_s') or 0:.3g}/s  "
                  f"[{w.get('throttle') or 'no throttle'}]")

    def cpu_ids(self) -> List[str]:
        return [w["worker_id"] for w in self.workers if w["device"] == "cpu"]

    def gpu_ids(self) -> List[str]:
        return [w["worker_id"] for w in self.workers if w["device"] == "gpu"]

    def by_capacity(self, ids: List[str], descending: bool = True) -> List[str]:
        cap = {w["worker_id"]: w.get("capacity_ops_s") or 0 for w in self.workers}
        return sorted(ids, key=lambda i: cap.get(i, 0), reverse=descending)

    async def fault(self, worker_id: str, body: Dict[str, Any]) -> None:
        url = self.registry.get_worker_url_by_id(worker_id)
        r = await self.coord.client().post(f"{url}/admin/fault", json=body)
        r.raise_for_status()

    async def reset_faults(self) -> None:
        for w in self.workers:
            await self.fault(w["worker_id"], {"reset": True})

    def write_meta(self, args: argparse.Namespace) -> None:
        meta = {
            "started": datetime.now().isoformat(timespec="seconds"),
            "args": vars(args),
            "host": {"platform": platform.platform(), "processor": platform.processor(),
                     "python": platform.python_version(), "cpu_count": os.cpu_count()},
            "power": _power_state(),
            "docker": docker_state(),
            "model_mode": self.model,
            "workers": self.workers,
        }
        try:
            import numpy
            meta["host"]["numpy"] = numpy.__version__
            from workloads import get_cupy, detect_device
            cp = get_cupy()
            if cp is not None:
                meta["host"]["cupy"] = cp.__version__
                meta["host"]["gpu"] = detect_device()["device_name"]
        except Exception:
            pass
        with open(os.path.join(self.out, "meta.json"), "w") as f:
            json.dump(meta, f, indent=2, default=str)

    # ------------------------------------------------------------- baselines
    def t_seq(self, n: int) -> (float, str):
        return (n / self.seq_rate, "B0 rate") if self.seq_rate else (float("nan"), "none")

    def run_b0(self, n: int) -> float:
        w = MonteCarloPi()
        params = {"n": n}
        t = time.perf_counter()
        r = w.merge(params, [w.run_chunk(w.make_chunk(params, 0, w.units(params)), "cpu", 1)])
        dt = time.perf_counter() - t
        assert r["correct"], r
        return dt

    def run_b1(self, n: int) -> Optional[float]:
        from workloads import get_cupy
        if get_cupy() is None:
            return None
        w = MonteCarloPi()
        params = {"n": n}
        chunk = w.make_chunk(params, 0, w.units(params))
        t = time.perf_counter()
        r = w.merge(params, [w.run_chunk(chunk, "gpu")])
        dt = time.perf_counter() - t
        assert r["correct"], r
        return dt

    def record_baseline(self, exp: str, name: str, n: int, dt: float) -> None:
        t_seq, src = (dt, "measured") if name == "B0" else self.t_seq(n)
        self.rows.append({"experiment": exp, "config": name, "strategy": name, "workload": "monte_carlo", "n": n,
                          "rep": len([r for r in self.rows if r["experiment"] == exp and r["n"] == n]),
                          "workers": "local", "P": 1, "t_par_s": dt, "t_seq_s": t_seq, "t_seq_source": src,
                          "speedup": speedup(t_seq, dt), "efficiency": speedup(t_seq, dt),
                          "throughput_ops_s": n / dt, "correct": True, "status": "completed"})

    async def e0(self, n: int) -> None:
        print(f"[E0] sequential B0, N={n:.0e}")
        self.run_b0(min(n, 10_000_000))  # warm-up
        times = [self.run_b0(n) for _ in range(self.reps)]
        self.seq_rate = n / statistics.median(times)
        for dt in times:
            self.record_baseline("E0", "B0", n, dt)
        print(f"     T_seq={statistics.mean(times):.3f}s  rate={self.seq_rate:.3g} samples/s")

    async def e1(self, n: int) -> None:
        print(f"[E1] single GPU B1 (in-process, no network), N={n:.0e}")
        if self.run_b1(n) is not None:  # unrecorded full-size warm-up (JIT, memory pool, clocks)
            self.run_b1(n)
        times = [self.run_b1(n) for _ in range(self.reps)]
        if times[0] is None:
            print("     skipped: no CUDA device")
            return
        self.gpu_rate = n / statistics.median(times)
        for dt in times:
            self.record_baseline("E1", "B1", n, dt)
        print(f"     T={statistics.mean(times):.4f}s  rate={self.gpu_rate:.3g} samples/s")

    # ----------------------------------------------------------- core runner
    async def job(self, workload: str, params: Dict[str, Any], strategy: PartitionStrategy,
                  ids: List[str]) -> ParallelJob:
        return await self.coord.run_request(ParallelJobRequest(workload=workload, params=params,
                                                               strategy=strategy, worker_ids=ids))

    def record(self, exp: str, config: str, job: ParallelJob, rep: int, ids: List[str],
               latency_ms: float = 0.0, fault: str = "") -> None:
        m, res = job.metrics, job.result or {}
        n = int(job.req.params["n"])
        if job.req.workload == "monte_carlo":
            t_seq, src = self.t_seq(n)
        else:
            t_seq, src = float("nan"), "none"
        P = len(ids)
        self._run_id += 1
        self.rows.append({
            "experiment": exp, "config": config, "strategy": job.req.strategy.value, "workload": job.req.workload,
            "n": n, "rep": rep, "workers": "+".join(ids), "P": P, "t_par_s": m.get("t_par_s"),
            "t_seq_s": t_seq, "t_seq_source": src, "speedup": speedup(t_seq, m["t_par_s"]),
            "efficiency": parallel_efficiency(t_seq, m["t_par_s"], P),
            "het_efficiency": m.get("heterogeneous_efficiency"), "load_imbalance": m.get("load_imbalance"),
            "utilisation": m.get("utilisation"), "throughput_ops_s": m.get("throughput_ops_s"),
            "scheduling_overhead_s": m.get("scheduling_overhead_s"),
            "communication_overhead_s": m.get("communication_overhead_s"), "chunks": m.get("chunks"),
            "failed_chunks": m.get("failed_chunks"), "retried_chunks": m.get("retried_chunks"),
            "correct": res.get("correct"), "estimate": res.get("pi_estimate", res.get("checksum")),
            "status": job.status, "injected_latency_ms": latency_ms, "fault": fault,
            "throttles": "; ".join(f"{w.id}:{w.throttle}" for w in job.workers if w.throttle),
            "exec_s": m.get("exec_s"), "predicted_s": m.get("predicted_s"),
            "prediction_error": m.get("prediction_error"), "chunk_prediction_mape": m.get("chunk_prediction_mape"),
            "bytes_moved": m.get("bytes_moved"), "model": self.model,
        })
        for e in job.events:
            self.events.append({"run_id": self._run_id, "experiment": exp, "config": config,
                                "strategy": job.req.strategy.value, "n": n, "rep": rep,
                                **{k: e.get(k) for k in ("chunk_id", "worker_id", "device", "start_unit", "units",
                                                         "t_dispatch", "t_done", "rtt_ms", "compute_ms", "comm_ms",
                                                         "expected_ms", "prediction_error", "bytes",
                                                         "attempt", "status")}})
        if job.status != "completed":
            print(f"     !! {job.req.strategy.value} rep {rep}: {job.status} {job.error or ''}")

    async def group(self, exp: str, config: str, ids: List[str], n: int, strategies=STRATS,
                    workload: str = "monte_carlo", extra: Optional[Dict[str, Any]] = None,
                    reps: Optional[int] = None, during=None, **rec) -> None:
        params = {"n": n, **(extra or {})}
        for st in strategies:
            if self.model == "warm":
                await converge(lambda: self.job(workload, params, st, ids))
            else:
                await self.job(workload, params, st, ids)  # connection / cache warm-up only
            times = []
            for rep in range(reps or self.reps):
                if self.model == "reset":
                    self.registry.reset_perf()
                task = asyncio.create_task(during()) if during else None
                job = await self.job(workload, params, st, ids)
                if task:
                    await task
                    await self.reset_faults()
                self.record(exp, config, job, rep, ids, **rec)
                times.append(job.metrics["t_par_s"])
            mu, ci = mean_ci(times)
            print(f"     {config:<18} {st.value:<15} N={n:.0e}  T={mu:.4f}s +/- {ci:.4f}")

    # ----------------------------------------------------------- experiments
    async def e2_e4(self, n: int) -> None:
        ids = self.cpu_ids()
        print(f"[E2-E4] heterogeneous CPU workers {ids}, N={n:.0e}")
        self.registry.reset_perf()
        await self.group("E2-E4", "cpu-hetero", ids, n)

    async def e5(self, n: int) -> None:
        ids = self.cpu_ids() + self.gpu_ids()
        if not self.gpu_ids():
            print("[E5] skipped: no GPU worker")
            return
        print(f"[E5] hybrid GPU+CPU {ids}, N={n:.0e}")
        self.registry.reset_perf()
        await self.group("E5", "hybrid", ids, n, strategies=STRATS + [PartitionStrategy.DYNAMIC_GSS])

    async def e6(self, sizes: List[int]) -> None:
        ids = self.cpu_ids() + self.gpu_ids()
        print(f"[E6] size sweep {', '.join(f'{s:.0e}' for s in sizes)} on {ids}")
        self.registry.reset_perf()
        for n in sizes:
            if n <= self.seq_max:
                self.run_b0(min(n, 1_000_000))
                for _ in range(self.reps):
                    self.record_baseline("E6", "B0", n, self.run_b0(n))
            if self.gpu_ids():
                for _ in range(self.reps):
                    dt = self.run_b1(n)
                    if dt is not None:
                        self.record_baseline("E6", "B1", n, dt)
            strategies = [PartitionStrategy.CAPACITY_AWARE, PartitionStrategy.DYNAMIC]
            if n <= 1e9 or not self.gpu_ids():
                strategies = STRATS
            await self.group("E6", "hybrid" if self.gpu_ids() else "cpu-hetero", ids, n, strategies=strategies)

    async def e7(self, n: int, latencies: List[float]) -> None:
        ids = self.cpu_ids()
        print(f"[E7] injected latency {latencies} ms on all CPU workers, N={n:.0e}")
        for lat in latencies:
            self.registry.reset_perf()
            for i in ids:
                await self.fault(i, {"latency_ms": lat})
            await self.group("E7", f"latency={lat:g}ms", ids, n, latency_ms=lat,
                             strategies=STRATS + [PartitionStrategy.DYNAMIC_GSS])
        await self.reset_faults()

    async def e8(self, n: int, slowdown: float) -> None:
        ids = self.cpu_ids()
        victim = self.by_capacity(ids)[0]  # the fastest CPU worker hurts the most
        print(f"[E8] mid-run faults on {victim} (CPU-only {ids}), N={n:.0e}")
        self.registry.reset_perf()
        probe = await self.job("monte_carlo", {"n": n}, PartitionStrategy.CAPACITY_AWARE, ids)
        delay = 0.3 * probe.metrics["t_par_s"]

        def inject(body):
            async def go():
                await asyncio.sleep(delay)
                await self.fault(victim, body)
            return go

        await self.group("E8", "none", ids, n)
        self.registry.reset_perf()
        await self.group("E8", f"slowdown x{slowdown:g}", ids, n, during=inject({"slowdown": slowdown}),
                         fault=f"{victim} slowdown x{slowdown:g} at {delay:.2f}s")
        self.registry.reset_perf()
        await self.group("E8", "failure", ids, n, during=inject({"down_for_s": 3600}),
                         fault=f"{victim} down at {delay:.2f}s")
        await self.reset_faults()

    async def e9(self, n: int) -> None:
        ids = self.by_capacity(self.cpu_ids())
        print(f"[E9] scaling P=1..{len(ids)} over CPU workers (fastest first), N={n:.0e}")
        for p in range(1, len(ids) + 1):
            self.registry.reset_perf()
            await self.group("E9", f"P={p}", ids[:p], n)
        if self.gpu_ids():
            self.registry.reset_perf()
            await self.group("E9", f"P={len(ids) + 1} (+gpu)", ids + self.gpu_ids(), n)

    async def e11(self, n: int) -> None:
        ids = self.cpu_ids() + self.gpu_ids()
        print(f"[E11] matmul n={n} on {ids}")
        self.registry.reset_perf()
        await self.group("E11", "matmul", ids, n, workload="matmul")

    async def e10(self, n_mc: int, n_mm: int, docker_faults: bool) -> None:
        """Remote-worker experiment on whatever is connected (Docker WAN emulation or LAN)."""
        ids = [w["worker_id"] for w in self.workers]
        kind = "emulated-wan" if any("emulated WAN" in (w.get("throttle") or "") for w in self.workers) else "lan"
        print(f"[E10] {kind}: Monte Carlo N={n_mc:.0e} and matmul n={n_mm} on {ids}")
        self.registry.reset_perf()
        await self.group("E10", f"{kind} monte_carlo", ids, n_mc, strategies=STRATS + [PartitionStrategy.DYNAMIC_GSS])
        self.registry.reset_perf()
        await self.group("E10", f"{kind} matmul", ids, n_mm, workload="matmul")
        if docker_faults:
            victims = [w["worker_id"] for w in self.workers if "emulated WAN" in (w.get("throttle") or "")]
            if not victims:
                print("     docker faults skipped: no emulated-WAN workers")
                return
            victim = victims[-1]
            probe = await self.job("monte_carlo", {"n": n_mc}, PartitionStrategy.CAPACITY_AWARE, ids)
            delay = 0.3 * probe.metrics["t_par_s"]
            for fault in ("pause", "disconnect"):
                async def go(fault=fault):
                    await asyncio.sleep(delay)
                    docker_fault(victim, fault, on=True)
                    await asyncio.sleep(max(2.0, 2 * delay))
                    docker_fault(victim, fault, on=False)
                self.registry.reset_perf()
                await self.group("E10", f"{kind} docker {fault}", ids, n_mc, during=go,
                                 fault=f"{victim} docker {fault} at {delay:.2f}s")

    async def e12(self, sizes: List[int]) -> None:
        """Two (or more) real GPUs: does distribution beat a single GPU, and from which N?"""
        ids = self.gpu_ids()
        if len(ids) < 2:
            print(f"[E12] skipped: needs >= 2 GPU workers, found {ids}")
            return
        print(f"[E12] GPU workers {ids}, N in {', '.join(f'{s:.0e}' for s in sizes)}")
        for n in sizes:
            self.run_b1(n)  # unrecorded warm-up
            for _ in range(self.reps):
                dt = self.run_b1(n)
                if dt is not None:
                    self.record_baseline("E12", "B1", n, dt)
            self.registry.reset_perf()
            await self.group("E12", "gpus", ids, n)

    # ---------------------------------------------------------------- output
    def save(self) -> None:
        _write_csv(os.path.join(self.out, "runs.csv"), self.rows, RUN_FIELDS)
        if self.events:
            _write_csv(os.path.join(self.out, "events.csv"), self.events, list(self.events[0].keys()))
        groups: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
        for r in self.rows:
            groups[(r["experiment"], r["config"], r["strategy"], r["workload"], r["n"], r["P"])].append(r)
        summary = []
        for (exp, cfg, st, wl, n, p), rs in groups.items():
            row = {"experiment": exp, "config": cfg, "strategy": st, "workload": wl, "n": n, "P": p, "reps": len(rs),
                   "all_correct": all(r.get("correct") for r in rs)}
            for key in ("t_par_s", "speedup", "efficiency", "het_efficiency", "load_imbalance", "utilisation",
                        "communication_overhead_s", "scheduling_overhead_s", "chunks", "exec_s", "predicted_s"):
                vals = _vals(rs, key)
                mu, ci = mean_ci(vals) if vals else (float("nan"), float("nan"))
                row[f"{key}_mean"], row[f"{key}_ci95"] = mu, ci
                row[f"{key}_median"] = statistics.median(vals) if vals else float("nan")
            row.update(_prediction_stats(rs))
            summary.append(row)
        if summary:
            _write_csv(os.path.join(self.out, "summary.csv"), summary, list(summary[0].keys()))
        # Prediction accuracy per workload and strategy, across experiments (Patch 2).
        pgroups: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
        for r in self.rows:
            if r.get("predicted_s") not in (None, ""):
                pgroups[(r["workload"], r["strategy"])].append(r)
        pred = [{"workload": wl, "strategy": st, "runs": len(rs), **_prediction_stats(rs)}
                for (wl, st), rs in sorted(pgroups.items())]
        if pred:
            _write_csv(os.path.join(self.out, "prediction.csv"), pred, list(pred[0].keys()))
            print("\nPrediction accuracy (execution phase):")
            for p in pred:
                print(f"  {p['workload']:<11} {p['strategy']:<15} MAPE={p['mape']:.1%}  bias={p['bias']:+.1%}  "
                      f"chunk MAPE={p['chunk_mape']:.1%}  (n={p['runs']})")
        try:
            from evaluation.plot_parallel import plot_all
            plot_all(self.out)
        except Exception as e:  # plotting must never lose the data
            print(f"[WARN] plotting failed: {e}")
        print(f"\nResults written to {self.out}")


def _vals(rows: List[Dict[str, Any]], key: str) -> List[float]:
    return [float(r[key]) for r in rows if r.get(key) not in (None, "") and not _isnan(r[key])]


def _prediction_stats(rows: List[Dict[str, Any]]) -> Dict[str, float]:
    pairs = [(float(r["exec_s"]), float(r["predicted_s"])) for r in rows
             if r.get("exec_s") not in (None, "") and r.get("predicted_s") not in (None, "")
             and not _isnan(r["predicted_s"]) and r.get("status") == "completed"]
    chunk = _vals(rows, "chunk_prediction_mape")
    return {"mape": mape([a for a, _ in pairs], [p for _, p in pairs]) if pairs else float("nan"),
            "bias": bias([a for a, _ in pairs], [p for _, p in pairs]) if pairs else float("nan"),
            "chunk_mape": sum(chunk) / len(chunk) if chunk else float("nan")}


def docker_state() -> Dict[str, Any]:
    """Whether Docker is installed and how many containers run (they perturb host baselines)."""
    try:
        out = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, timeout=10)
        if out.returncode != 0:
            return {"installed": True, "daemon": False}
        return {"installed": True, "daemon": True, "running_containers": len(out.stdout.split())}
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {"installed": False}


def docker_fault(service: str, kind: str, on: bool) -> None:
    """Freeze (``pause``) or partition (``disconnect``) a Compose worker container, or undo it."""
    cid = subprocess.run(["docker", "compose", "ps", "-q", service], capture_output=True, text=True).stdout.strip()
    if not cid:
        print(f"     [WARN] no container for service {service}")
        return
    if kind == "pause":
        cmd = ["docker", "pause" if on else "unpause", cid]
    else:
        net = subprocess.run(["docker", "inspect", "-f", "{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}", cid],
                             capture_output=True, text=True).stdout.split()
        if not net:
            return
        cmd = ["docker", "network", "disconnect" if on else "connect", net[0], cid]
    subprocess.run(cmd, capture_output=True)


def _isnan(x: Any) -> bool:
    try:
        return math.isnan(float(x))
    except (TypeError, ValueError):
        return False


def _write_csv(path: str, rows: List[Dict[str, Any]], fields: List[str]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def _power_state() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    try:
        import psutil
        b = psutil.sensors_battery()
        if b is not None:
            out["on_mains"] = bool(b.power_plugged)
            out["battery_percent"] = b.percent
    except Exception:
        pass
    if os.name == "nt":
        try:
            out["power_plan"] = subprocess.run(["powercfg", "/getactivescheme"], capture_output=True,
                                               text=True, timeout=5).stdout.strip()
        except Exception:
            pass
    return out


async def main_async(args: argparse.Namespace) -> None:
    urls = [u.strip() for u in (args.workers or os.getenv("WORKER_URLS", "")).split(",") if u.strip()]
    if not urls:
        raise SystemExit("pass --workers or set WORKER_URLS")
    out = args.out or os.path.join("results", "parallel", datetime.now().strftime("%Y%m%d-%H%M%S"))
    h = Harness(urls, out, args.reps, args.seq_max, args.model)
    print(f"Workers:")
    await h.discover()
    h.write_meta(args)
    exps = {e.strip().upper() for e in args.experiments.split(",")}
    if "ALL" in exps:
        exps = {"E0", "E1", "E2", "E5", "E6", "E7", "E8", "E9", "E11", "E10", "E12"}
    dock = docker_state()
    if dock.get("running_containers") and not args.allow_docker:
        # Docker Desktop's VM steals host CPU: it tripled B0 in the 4070 verification run.
        raise SystemExit(f"{dock['running_containers']} Docker containers are running; host baselines (E0/E1) "
                         "would be distorted. Stop them, or pass --allow-docker (recorded in meta.json).")
    try:
        await h.e0(args.n_cpu)  # T_seq reference is always needed for speedup
        if "E1" in exps:
            await h.e1(args.n_hybrid)
        if exps & {"E2", "E3", "E4"}:
            await h.e2_e4(args.n_cpu)
        if "E5" in exps:
            await h.e5(args.n_hybrid)
        if "E6" in exps:
            await h.e6([int(float(s)) for s in args.sizes.split(",")])
        if "E7" in exps:
            await h.e7(args.n_cpu, [float(x) for x in args.latencies.split(",")])
        if "E8" in exps:
            await h.e8(args.n_cpu, args.slowdown)
        if "E9" in exps:
            await h.e9(args.n_cpu)
        if "E11" in exps:
            await h.e11(args.matmul_n)
        if "E10" in exps:
            await h.e10(args.n_hybrid, args.matmul_n, args.docker_faults)
        if "E12" in exps:
            await h.e12([int(float(x)) for x in args.e12_sizes.split(",")])
    finally:
        try:
            await h.reset_faults()
        except Exception:
            pass
        h.save()
        await h.coord.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workers", help="comma-separated worker URLs (default: $WORKER_URLS)")
    ap.add_argument("--experiments", default="all", help="e.g. E0,E2,E5 or all")
    ap.add_argument("--reps", type=int, default=10)
    ap.add_argument("--n-cpu", type=lambda s: int(float(s)), default=200_000_000, help="N for CPU-only experiments")
    ap.add_argument("--n-hybrid", type=lambda s: int(float(s)), default=2_000_000_000, help="N for GPU experiments")
    ap.add_argument("--sizes", default="1e5,1e6,1e7,1e8,1e9,1e10", help="E6 sweep")
    ap.add_argument("--seq-max", type=float, default=1e9, help="largest N measured directly for B0 in E6")
    ap.add_argument("--latencies", default="0,20,100", help="E7 injected latencies (ms)")
    ap.add_argument("--slowdown", type=float, default=4.0, help="E8 slowdown factor")
    ap.add_argument("--matmul-n", type=int, default=2048)
    ap.add_argument("--e12-sizes", default="1e9,1e10,1e11", help="E12 two-GPU sweep")
    ap.add_argument("--model", choices=["warm", "reset"], default="warm",
                    help="warm: converge the online model before recording; reset: calibration only")
    ap.add_argument("--allow-docker", action="store_true", help="run host baselines while containers run")
    ap.add_argument("--docker-faults", action="store_true", help="E10: docker pause / network disconnect faults")
    ap.add_argument("--out", help="output directory")
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
