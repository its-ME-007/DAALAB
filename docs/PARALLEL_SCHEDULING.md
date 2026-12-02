# CAPS Heterogeneous Parallel Scheduling

This document describes the implementation of
[`CAPS_EVOLUTION_PLAN.md`](CAPS_EVOLUTION_PLAN.md): one computational job is
partitioned across heterogeneous CPU and GPU workers, the partial results are
merged, and three partitioning strategies are compared experimentally. The
existing per-job scheduler (`Scheduler.select_worker`, `SchedulingMode`, the
simulator and the published evaluation) is unchanged.

## Quick start

```bash
pip install -r requirements.txt                  # coordinator + existing app
pip install -r requirements-gpu.txt              # optional, GPU host only (CuPy)

python scripts/local_cluster.py up               # CPU workers pinned to 1/2/4 cores + GPU worker
# prints WORKER_URLS=http://127.0.0.1:8101,...

WORKER_URLS=<printed list> python -m scheduler.scheduler_server
# dashboard: http://localhost:8000/parallel
```

On Windows, `scripts/start_parallel_demo.ps1` does all three steps and opens
the dashboard. Docker users can run `docker compose up -d --build` instead of
the CPU part of `local_cluster.py` (see [Deployment](#deployment)).

Submit a job from the command line:

```bash
curl -X POST "localhost:8000/api/parallel-jobs?wait=true" -H 'content-type: application/json' \
     -d '{"workload":"monte_carlo","params":{"n":2000000000},"strategy":"capacity_aware"}'
```

Run the evaluation (E0 to E11, 10 repetitions, 95% CIs, plots):

```bash
python -m evaluation.run_parallel_experiments --workers <WORKER_URLS> --experiments all --reps 10
python -m evaluation.plot_parallel results/parallel/<timestamp>     # re-plot only
```

Tests: `pytest tests/unit` (no workers needed; GPU tests skip without CUDA) and
`pytest tests/integration` (starts two real workers on ports 8191-8192).

## What was built

| Phase | Deliverable | Files |
|---|---|---|
| P0 | Monte Carlo workload; DAALAB to CAPS rename | `workloads/__init__.py`, `workloads/monte_carlo.py`, `tests/unit/test_monte_carlo.py` |
| P1 | Worker chunk path, calibration, device detection, fault injection | `worker/worker_server.py`, `worker/chunk_executor.py` (new), `worker/worker_state.py`, `common/models.py` |
| P2 | Partitioner, async coordinator, endpoints, online model | `scheduler/partitioner.py`, `scheduler/coordinator.py`, `scheduler/scheduler_server.py`, `scheduler/worker_registry.py`, `scheduler/cost_model.py` |
| P3 | Worker image and Compose file with CPU limits; native core-pinning cluster | `Dockerfile.worker`, `docker-compose.yml`, `requirements-worker.txt`, `scripts/local_cluster.py` |
| P4 | CUDA kernel via CuPy (optional import) | `workloads/monte_carlo.py`, `requirements-gpu.txt`, `tests/unit/test_gpu_kernel.py` |
| P5 | Experiment harness, metrics, CSV, plots | `evaluation/run_parallel_experiments.py`, `evaluation/plot_parallel.py`, `evaluation/metrics.py` |
| P6 | Dashboard with live chunk Gantt and fault buttons | `static/parallel.html`, `static/parallel.js` |
| P7 | Row-block matrix multiplication through the same coordinator | `workloads/matmul.py`, `tests/unit/test_matmul.py` |
| P8 | Cloud worker deployment | `deploy/cloud_worker.sh`, this document |

## Patches after review (docs/CAPS_PATCH_PLAN.md)

| Patch | What changed | Verified here |
|---|---|---|
| 1 Big-O op counts | `BaseWorkload`: ops from `workload_ops(complexity, n, constant)`; exact `range_ops` | Unit tests; π hits and matmul checksums identical to `1425fd8` |
| 2 Prediction accuracy | Predicted makespan for every strategy, per-chunk expected time, `mape()`/`bias()`, `prediction.csv`, prediction plot | Native runs (below) |
| 3 Bandwidth model | `POST /ping` probe, *Bᵢ* online, shared-uplink bound, shared-data cache tracking, binary wire format | Matmul MAPE below 25% (it was 40–68%) |
| 4 Harness fixes | Converged warm-up (5%, ≤ 3 jobs), `--model warm/reset`, B1 warm-up, medians, Docker guard, `matplotlib>=3.9` | Unit tests; full run |
| 5 Dashboard | Fixed a polling race that could freeze a job on "running"; prediction and bandwidth shown; `scripts/verify_dashboard.py` (Playwright) | 26/26 browser checks pass |
| 6 Docker WAN emulation | `docker/worker-entrypoint.sh` (netem in both directions via `ifb`), `docker-compose.wan.yml`, harness E10 with `docker pause`/`disconnect` faults | Entrypoint unit-tested; **not run: no Docker on this machine** |
| 7 Two-laptop LAN | `--bind/--advertise/--id-prefix`, token required for non-loopback binds, duplicate-ID rejection, `version` in `/status`, `scripts/lan_preflight.py`, [`LAN_RUNBOOK.md`](LAN_RUNBOOK.md), harness E12 | Preflight GO/NO-GO and token enforcement tested on this laptop's Wi-Fi address; **two-GPU run needs the second laptop** |

## Architecture

```
 Dashboard /parallel ──► scheduler_server.py
                          POST /api/parallel-jobs[?wait=true]   GET /api/parallel-jobs[/{id}]
                          POST /api/workers/register            GET /api/parallel/workers
                          POST /api/parallel/workers/{id}/fault POST /api/parallel/models/reset
                          └─ coordinator.py ── partitioner.py (pure functions)
                               │  per-(worker, workload) model in worker_registry.perf
                               │  HTTP push, one chunk in flight per worker
        ┌──────────────────────┼──────────────────────┬──────────────────────┐
   cpu worker (1 core)    cpu worker (4 cores)    gpu worker (CuPy)     cloud worker (token)
   POST /execute_chunk   GET /ping   GET /status (+device, capacities, throttle)   POST /admin/fault
        └── workloads/: monte_carlo.py, matmul.py (units / split / run_chunk / merge / calibration)
```

### Workload interface

A workload declares its work in indivisible **units** (Monte Carlo: blocks of
10⁶ samples; matmul: rows of C) of `unit_ops` operations each, and provides
`split`, `make_chunk`, `run_chunk`, `merge`, `shared` (data sent once per worker,
such as matrix B) and `calibration`. The coordinator only uses this interface.
Adding matmul (P7) required no coordinator change.

### Correctness by construction

* **Monte Carlo is schedule-independent.** Block *k* always draws from
  `PCG64(SeedSequence(seed, spawn_key=(k,)))` on CPU, so any split along block
  boundaries returns exactly the hits of a single sequential run. The
  integration test asserts this for every strategy. The GPU kernel uses a
  counter-based SplitMix64 hash of the global sample index. It is also
  split-invariant, but it is a different generator, so CPU and GPU agree
  statistically, not bit for bit. `merge` reports `z = |π̂ − π| / σ` and
  `correct` means the job was complete and z < 3.
* **Matmul** is verified with Freivalds' algorithm against the coordinator's
  own copy of A and B, in O(n²) per trial.

### Honest heterogeneity

* `device` comes from probing CUDA (`cupy.cuda.runtime.getDeviceCount()`), and
  `device_name` is the name the hardware reports. It is never configured.
* CPU differences come from real limits: Docker `cpus:` quotas (detected from
  cgroup v1/v2) or `CPU_AFFINITY` core pinning. The kernel thread pool is sized
  to the limit.
* Capacity is **measured**. At startup each worker runs every workload's fixed
  kernel (warm-up, then 3 runs of at least 0.3 s each, so CFS quotas are
  exercised) and reports the median.
* Every limit or injected fault appears in the `throttle` field of `/status`,
  in each chunk result, in the dashboard and in `runs.csv`.

## Scheduling

Worker *i* has effective capacity *Cᵢ* (ops/s) and fixed round-trip latency
*Lᵢ* (s). Finishing *nᵢ* ops takes `Tᵢ = Lᵢ + nᵢ/Cᵢ`.

| Strategy | Rule |
|---|---|
| `equal` | ⌊U/P⌋ units each, remainder to the first workers |
| `capacity_aware` | Water-filling common finish time `T* = (N + Σ CᵢLᵢ)/Σ Cᵢ`, `nᵢ = Cᵢ(T* − Lᵢ)`. Workers with `Lᵢ ≥ T*` are dropped and T* is re-solved. Allocations are rounded down to whole units, then leftover units go one at a time to whichever worker would finish earliest. |
| `dynamic` | When a worker is idle it takes `min(R, max(⌈Cᵢ·10·Lᵢ/unit_ops⌉, ⌈R·Cᵢ/(2ΣC)⌉))`. Failed or timed-out chunks are re-queued, and a worker is abandoned after 3 consecutive failures. |
| `dynamic_gss` | Ablation: the same with the classic GSS share `⌈R/(2P)⌉` |

Static failures (plan 3.5) retry the whole partition on the fastest healthy
worker. Per-chunk timeouts default to `max(10 s, 5 × expected + 2 s)`.

### Cost model and online refinement (after CAPS_PATCH_PLAN Patches 1–3)

* **Work from Big-O (Patch 1).** Each workload declares a complexity class and
  a constant (Monte Carlo `O(n)`, 1; matmul `O(n^3)`, 2). Total operations come
  from `cost_model.workload_ops()`, and `unit_ops = total / units`.
* **Model per worker.** Kernel capacity *Cᵢ* (ops/s), fixed request latency
  *Lᵢ* and payload bandwidth *Bᵢ*:
  `Tᵢ = Lᵢ + Sᵢ/Bᵢ + nᵢ(1/Cᵢ + b/Bᵢ)`, where *b* is payload bytes per op and
  *Sᵢ* is shared data (such as matrix B) not yet cached on the worker. The
  partitioner receives `C'ᵢ = 1/(1/Cᵢ + b/Bᵢ)` and `L'ᵢ = Lᵢ + Sᵢ/Bᵢ`, so for
  Monte Carlo (*b* = 0) plans are unchanged.
* **Shared coordinator link.** All payload passes through the coordinator, so
  concurrent transfers share one aggregate bandwidth *B꜀*. It is measured by
  probing all workers at once (refreshed every 60 s, or when the worker set
  changes), and every prediction is `max(per-worker model, L + total bytes / B꜀)`.
  On a LAN, *B꜀* is the coordinator's Wi-Fi link.
* **Measurement.**
  * *Lᵢ*: `GET /ping` at the start of every job.
  * *Bᵢ*: an adaptive `POST /ping` probe (1 → 4 → 16 MB until transfer
    clearly dominates), then online from each chunk's transfer time
    `RTT − Lᵢ − compute`. Noise is guarded against: tiny transfer times are
    skipped and single-sample jumps are clamped.
  * *Cᵢ*: worker calibration, then online from worker-reported kernel time only.
  * All estimates use EWMA, α = 0.3.
* **Predictions (Patch 2).** Every job records a predicted makespan:
  per-partition finish times for static strategies, and the water-filling
  bound T\* for dynamic ones. Every chunk records its expected time.
  `runs.csv` holds `predicted_s`, `exec_s` and `prediction_error`;
  `prediction.csv` holds MAPE and bias per workload and strategy.
* **Wire format.** Chunks travel as a binary frame (`common/wire.py`: a JSON
  header plus raw array blobs) instead of base64 JSON. Older workers fall back
  to JSON automatically. `CAPS_WIRE=json` forces JSON.
* `POST /api/parallel/models/reset` restores calibration values.

### Deviations from the plan (and why)

1. **Dynamic share is capacity-weighted.** Classic GSS gives each idle worker
   `R/(2P)`. With a GPU about 1000× faster than a CPU core, a CPU's first chunk
   would then take far longer than the whole job takes on the GPU. The weighted
   share `R·Cᵢ/(2ΣC)` equals classic GSS when workers are homogeneous. Classic
   GSS is kept as `dynamic_gss` so the experiments show the difference.
2. *(Superseded by Patch 3, kept for history.)* **Latency is not learned from `RTT − compute`.** For data-heavy chunks
   (matmul), `RTT − compute` is mostly transfer time, which grows with chunk
   size. Treating it as latency inflated `Lᵢ` to about 0.5 s, and the dynamic
   minimum chunk then swallowed the entire job. `Lᵢ` is therefore pure
   per-request latency (`/ping`), and everything that scales with chunk size
   (kernel, serialisation, transfer) is charged to an *effective* capacity. For
   compute-bound Monte Carlo the two definitions coincide.
3. **`fail_next` fault** (reject the next N chunks) was added alongside
   `slowdown`, `latency_ms` and `down_for_s`, so the retry paths can be tested
   deterministically.
4. **Mid-run faults affect in-flight chunks.** A slowdown applies from the
   instant it is injected (extra time = (f − 1) × the part of the kernel after
   injection). `down` fails the in-flight chunk within about 20 ms, as a crash
   would, and its work is lost. Without this, a static partition that has
   already been dispatched would be immune to faults.
5. **Native core pinning** (`CPU_AFFINITY`) is the default way to create CPU
   heterogeneity locally, because Docker is not available on the development
   machine. The Compose file implements the plan's 0.5/1/2-CPU configuration
   for hosts that have Docker.
6. The development GPU is an **RTX 5060 Laptop GPU** (8 GB), not the RTX 4070
   assumed in the plan. CuPy 14.2 with the CUDA 12.9 wheels supports it
   (Blackwell, sm_120).

## Deployment

### Local Docker Compose (P3)

```bash
docker compose up -d --build        # cpu-small (0.5 CPU) :8101, cpu-med (1) :8102, cpu-large (2) :8103
curl localhost:8101/status          # throttle: "docker cpus=0.5", capacity_ops_s measured
```

The image is `python:3.13-slim` with only `requirements-worker.txt`. It runs
as a non-root user with `ENABLE_CODE_EXEC=false` and needs no Docker socket.
Run the GPU worker natively next to it:
`WORKER_ID=gpu-0 WORKER_PORT=8104 ENABLE_CODE_EXEC=false python -m worker.worker_server`.

> Not verified on the development machine (Docker is not installed there). The
> worker code path inside the image is the same one exercised by the native
> cluster and the integration tests.

### Native cluster

`python scripts/local_cluster.py up [--spec "a:0,b:1-2,gpu-0:gpu"] [--no-gpu] [--env KEY=VALUE]`
starts pinned workers on ports 8101 and up, waits for calibration, prints their
capacities and throttles, and records PIDs. `status` and `down` do what they
say.

### Remote / cloud workers (P8)

`deploy/cloud_worker.sh` installs a systemd worker on an Ubuntu/Debian VM
(x86_64 or arm64, such as Oracle Always Free Ampere or GCP e2-micro):

```bash
CAPS_TOKEN=<secret> COORDINATOR_IP=<your public IP> WORKER_ID=cloud-1 bash deploy/cloud_worker.sh
# on the coordinator (same CAPS_TOKEN in its environment):
curl -X POST localhost:8000/api/workers/register -H 'content-type: application/json' \
     -d '{"url":"http://<vm-ip>:8001"}'
```

Security requirements, all enforced by the script:

* `/execute` (arbitrary user code) is disabled with `ENABLE_CODE_EXEC=false`.
  The worker also disables it automatically when Docker is unavailable.
* `/execute_chunk` and `/admin/fault` require the `X-CAPS-Token` header when
  `CAPS_TOKEN` is set.
* The worker port is firewalled to the coordinator's IP. Also restrict it in
  the provider's security list.

The coordinator pushes chunks to the workers, so the laptop can stay behind
NAT. Free VMs are small and burstable, so their capacity drifts; report the
variance. Measured WAN latency appears per worker in the dashboard and in
`runs.csv`. Experiment E10 (remote workers) was **not run**: it needs a cloud
account.

### WAN emulation (Patch 6)

```bash
docker compose -f docker-compose.yml -f docker-compose.wan.yml up -d --build
python -m evaluation.run_parallel_experiments --workers <cpu-small,cpu-med,cpu-large,gpu URLs>     --experiments E10 --docker-faults --allow-docker
```

The workers shape traffic in both directions with `tc netem`. The profiles
are: same region, `delay 10ms 2ms rate 200mbit`; cross-region, `delay 40ms 5ms
rate 50mbit`; and cross-continent, `delay 75ms 10ms loss 0.5% rate 20mbit`.
Each worker reports `emulated WAN: <spec>` as a throttle. Emulation reproduces
the network, not independent hardware.

### Two laptops on a LAN (Patch 7)

See [`LAN_RUNBOOK.md`](LAN_RUNBOOK.md): token, firewall rule,
`local_cluster.py up --bind 0.0.0.0 --advertise <ip> --id-prefix <name>`,
`scripts/lan_preflight.py`, then experiments E12 and E10.

### Environment variables

| Variable | Where | Meaning |
|---|---|---|
| `WORKER_URLS` | coordinator | comma-separated worker URLs |
| `CAPS_TOKEN` | both | shared secret for chunk and fault endpoints |
| `DYNAMIC_MIN_FACTOR` | coordinator | min chunk = C·factor·L (default 10) |
| `CAPS_WIRE` | coordinator | `binary` (default) or `json` chunk encoding |
| `UPLINK_REFRESH_S`, `BANDWIDTH_PROBE_BYTES` | coordinator | shared-link probe interval (60 s), first probe size (1 MB) |
| `NETEM` | worker (Docker) | netem spec applied by the entrypoint, labelled as emulated WAN |
| `CAPS_VERSION` | worker | overrides the git commit reported in `/status` |
| `ENABLE_CODE_EXEC` | worker | `false` refuses `/execute` |
| `CPU_AFFINITY` | worker | pin to cores, e.g. `0`, `2-3`, `0,2,4` |
| `KERNEL_THREADS` | worker | kernel threads (default: CPUs available) |
| `INJECT_LATENCY_MS`, `SLOWDOWN_FACTOR` | worker | static fault injection (labelled) |
| `CAPS_DISABLE_GPU` | worker | ignore CUDA even if present |
| `SKIP_CALIBRATION` | worker | tests only |

## Experiments

### Results after the patches (2026-12-02)

Native cluster on the RTX 5060 laptop, on mains power, with Docker not
installed:
- workers `cpu-1`, `cpu-2` and `cpu-4`, pinned to 1, 2 and 4 cores, plus `gpu-0`;
- 10 repetitions per cell, after a converged warm-up;
- **840 recorded runs, all correct.**

Data and plots:
- [`results/parallel-2026-12-02-warm/`](results/parallel-2026-12-02-warm/) (converged model)
- [`results/parallel-2026-12-02-reset/`](results/parallel-2026-12-02-reset/) (calibration only)

Reproduce with:

```bash
python -m evaluation.run_parallel_experiments --experiments E0,E1,E2,E5,E6,E7,E8,E9,E11 --reps 10
```

**Prediction accuracy (Patch 2 and 3).** Error is measured on the execution
phase, from first dispatch to last chunk, and excludes the runs with injected
faults, which the model cannot foresee.

![prediction](results/parallel-2026-12-02-warm/prediction_accuracy.png)

| Workload | Strategy | MAPE | Bias |
|---|---|---|---|
| Monte Carlo | equal | 8.9% | −3.8% |
| Monte Carlo | capacity_aware | 16.3% (8.9% for jobs > 0.5 s) | +1.4% |
| Monte Carlo | dynamic | 34.1% (10.1% for jobs > 0.5 s) | +31.0% |
| matmul n=2048 | equal | 15.5% | +8.1% |
| matmul n=2048 | capacity_aware | 17.3% | +17.3% |
| matmul n=2048 | dynamic | 24.4% | +24.4% |

* **Matmul now meets the plan's target of under 25%**, down from 40–68% before
  Patch 3. Getting there took two further fixes that the plan did not
  anticipate:
  1. The binary wire format. Base64 JSON made the coordinator's single event
     loop the bottleneck: chunks were dispatched 25 ms apart and responses
     queued.
  2. The shared-uplink bound. Concurrent transfers share the coordinator's
     link, which independent per-worker bandwidths cannot express.
* **Dynamic is under-predicted on short jobs by construction.** Its prediction
  is the ideal water-filling bound T\*, which ignores the per-chunk round
  trips that dominate millisecond-scale GPU jobs. For jobs over 0.5 s, the
  error is 10%.
* **The calibration-only model is much worse for matmul.** With `--model reset`,
  Monte Carlo capacity-aware stays accurate (5.8%), but matmul reaches 38–43%,
  because link bandwidth is only learned from traffic. This is why the harness
  converges the model before recording.

**Performance.** All values are mean ± 95% CI.

| Experiment | equal | capacity_aware | dynamic |
|---|---|---|---|
| E2–E4: CPU workers, N = 2e8 | 1.393 ± 0.058 s | 1.189 ± 0.057 s | **1.070 ± 0.017 s** |
| E5: GPU + CPUs, N = 2e9 | 9.59 ± 0.21 s | **0.046 ± 0.003 s** | 0.072 ± 0.012 s |
| E8: failure of the fastest CPU worker | 1.643 ± 0.086 s | 1.822 ± 0.085 s | **1.437 ± 0.063 s** |
| E8: slowdown ×4 | 1.660 ± 0.149 s | 1.630 ± 0.234 s | **1.326 ± 0.070 s** |
| E11: matmul n=2048 | 0.246 ± 0.030 s | **0.221 ± 0.018 s** | 0.222 ± 0.014 s |

* **Matmul is about 4× faster than before the patches** (0.91 s → 0.22 s).
  The gains come from the binary transport and from not resending matrix B
  to workers that already cache it.
* **E1 warm-up is fixed.** The first B1 repetition is within 2% of the rest.
  E5 capacity-aware shows no drift across reps (40–53 ms).
* **All earlier conclusions still hold:**
  * capacity-aware beats equal;
  * dynamic is most robust to slowdowns and failures;
  * classic GSS is badly hurt by GPU heterogeneity (5.24 s, against 0.072 s
    for the weighted share);
  * the single GPU alone (B1, 32 ms) remains faster than the distributed hybrid
    on one machine.
* The two-GPU experiment (E12) tests whether distribution beats a single GPU
  once a second comparable GPU is available. It needs the second laptop; see
  [`LAN_RUNBOOK.md`](LAN_RUNBOOK.md).

**Not run here:**
* E10-emulated, which needs Docker;
* E10-LAN, E12 and E8-LAN, which need the second laptop.

The code, Compose files, entrypoint, preflight and runbook for all of them are
in place and unit-tested.


### Baseline results at commit 1425fd8 (before the patches)

The sections below are the original 2026-11-29 run, kept for comparison.

Full run on 2026-11-29: 10 repetitions per cell, each preceded by one
unrecorded warm-up job; values are mean ± 95% CI half-width; **730 recorded
runs, all correct**. Data and plots: [`results/parallel-2026-11-29/`](results/parallel-2026-11-29/)
(`summary.csv`, `meta.json`, PNGs). Reproduce with
`python -m evaluation.run_parallel_experiments --experiments all --reps 10`.

**Setup.** Laptop with Intel Core (Family 6 Model 198, 20 cores), RTX 5060
Laptop GPU (8 GB), Windows 11, on mains power, Python 3.14, NumPy 2.4, CuPy
14.2. Workers were native processes pinned with `CPU_AFFINITY`:
`cpu-1` (1 core), `cpu-2` (2 cores), `cpu-4` (4 cores) and `gpu-0`. Their
capacities were calibrated while all workers started at once, at **3.1, 3.8
and 7.8 × 10⁷ samples/s, and 6.0 × 10¹⁰ samples/s for the GPU**. The CPU
ratio is about 1 : 1.2 : 2.5, not 1 : 2 : 4, because the cores share the
laptop's power and turbo budget. B0 (sequential, one unpinned thread) runs at
6.9 × 10⁷ samples/s. Speedup S is T_seq / T_par, where T_seq = N / B0 rate.
Monte Carlo was used unless stated otherwise. CPU experiments used N = 2 × 10⁸
samples and GPU experiments used N = 2 × 10⁹.

### E2–E4: heterogeneous CPU workers (N = 2e8)

| Strategy | T (s) | S | Imbalance λ | Utilisation | E_h |
|---|---|---|---|---|---|
| equal | 1.472 ± 0.016 | 2.0 | 1.30 | 0.76 | 0.74 |
| capacity_aware | 1.393 ± 0.138 | 2.1 | 1.06 | 0.93 | 0.87 |
| dynamic | 1.353 ± 0.074 | 2.1 | **1.00** | **0.99** | **0.96** |

Capacity-aware partitioning removes most of the imbalance that equal
partitioning causes, and dynamic removes the rest (21 chunks). The time gain is
modest because the three CPU workers differ by only 2.5×. Later experiments,
run on a warmed-up model, show the same ordering more sharply: in E7 at 0 ms,
equal takes 1.20 s against 0.93 s for both capacity-aware and dynamic.

### E5: hybrid GPU + CPU (N = 2e9)

| Strategy | T (s) | S vs B0 | λ |
|---|---|---|---|
| equal | 10.19 ± 0.74 | 2.9 | 1.78 |
| dynamic_gss (classic) | 4.29 ± 0.01 | 6.7 | 1.92 |
| dynamic (weighted) | 0.062 ± 0.007 | 477 | 1.16 |
| capacity_aware | **0.041 ± 0.002** | **717** | 1.11 |
| *B1: GPU alone, in-process* | *0.031* | *920* | — |

Equal partitioning is bounded by the 1-core worker. Capacity-aware
partitioning gives the GPU 99.8% of the work. Classic GSS hands the CPUs
R/(2P)-sized first chunks, which take 100× longer than the whole job on the GPU.
The capacity-weighted share (deviation 1) fixes this. **A finding, not a
defect:** the GPU alone (B1) beats every distributed configuration. With a GPU
about 410× faster than the whole CPU pool, the CPUs can absorb only about 0.25%
of the work, while HTTP dispatch, probing and merging cost about 10 ms.

### E6: size sweep and crossover

![E6](results/parallel-2026-11-29/e6_time_vs_n.png)

* Distributed capacity-aware execution overtakes B0 at N ≈ 10⁶ (9.8 ms against
  11.9 ms). Below that, the ~10 ms coordination floor dominates.
* Equal partitioning beats B0 from 10⁷ upwards, but only by the CPU-pool factor
  (about 2.7×).
* Against the single GPU the gap closes as N grows, from 50× at 10⁵ to 1.2× at
  10¹⁰ (0.169 s against 0.142 s), but never crosses on one machine.
  Distribution only pays against a single GPU when other workers add comparable
  capacity, such as a second GPU.

### E7: injected latency on all CPU workers (N = 2e8)

| Latency | equal | capacity_aware | dynamic | dynamic_gss |
|---|---|---|---|---|
| 0 ms | 1.201 ± 0.058 | 0.931 ± 0.006 | **0.925 ± 0.003** | 0.933 ± 0.008 |
| 20 ms | 1.267 ± 0.029 | **1.044 ± 0.005** | 1.083 ± 0.020 | 1.269 ± 0.236 |
| 100 ms | 1.679 ± 0.044 | **1.451 ± 0.008** | 1.485 ± 0.013 | 1.490 ± 0.006 |

With no latency, dynamic and static are tied. Once latency appears, static
capacity-aware partitioning wins, because each dynamic chunk pays a round
trip. The minimum-chunk rule (C·10·L) limits the damage: at 100 ms, dynamic
falls back to 3 chunks, so it behaves almost statically. Classic GSS is the
most variable.

### E8: mid-run fault on the fastest CPU worker (N = 2e8, injected at 30% of runtime)

| Condition | equal | capacity_aware | dynamic |
|---|---|---|---|
| none | 1.225 ± 0.010 | **1.019 ± 0.006** | 1.038 ± 0.010 |
| slowdown ×4 | 1.505 ± 0.020 | 1.159 ± 0.088 | **1.099 ± 0.028** |
| failure (work lost) | 1.404 ± 0.010 | 1.601 ± 0.010 | **1.247 ± 0.023** |

Dynamic scheduling is the most robust. Under failure, capacity-aware
partitioning suffers most, because the failed worker held the largest
partition, which must be redone in full on one survivor. The Gantt charts
(`gantt_E8_*.png`) show the retry, and in the dynamic case the re-queued small
chunk.

### E9: scaling (CPU workers added fastest-first, N = 2e8)

| P | equal | capacity_aware | dynamic |
|---|---|---|---|
| 1 (4 cores) | 1.071 | 1.071 | 1.111 |
| 2 (+2 cores) | 1.106 | 1.060 | 1.075 |
| 3 (+1 core) | 1.216 | 1.026 | 1.039 |
| 4 (+GPU) | 0.955 | **0.015** | 0.045 |

Adding CPU workers on this laptop barely helps: 4 → 7 busy cores gains about 4%,
because all-core load lowers clocks under the shared power limit (plan 5.4).
Equal partitioning gets *slower* as weaker workers join (1.07 → 1.22 s), which
shows that a naive partitioner can be hurt by extra nodes. Capacity-aware and
dynamic never get worse. Homogeneous scaling should be measured on a desktop or
across machines.

### E11: matrix multiplication, n = 2048 (P7)

| Strategy | T (s) | Σ communication (s) |
|---|---|---|
| equal | 0.910 ± 0.017 | 1.64 |
| capacity_aware | 0.931 ± 0.020 | 1.59 |
| dynamic | **0.879 ± 0.013** | 1.60 |

All strategies produce verified results through the unchanged coordinator.
The run is **communication-bound**: the summed transfer and serialisation time
(base64 JSON of a 16 MB B per worker, plus row blocks) exceeds the makespan, so
partitioning strategy matters little. A binary transport would be the next
optimisation.

### Summary against the plan's hypotheses (3.6)

| Hypothesis | Outcome |
|---|---|
| Capacity-aware static beats equal under stable heterogeneity | **Confirmed**: E2–E5, E7, E9 |
| Dynamic beats static under worker slowdown or failure | **Confirmed**: E8 (1.10 against 1.16 s for slowdown, 1.25 against 1.60 s for failure) |
| Static beats dynamic under high latency | **Confirmed, small effect**: E7 (1.044 against 1.083 s at 20 ms, 1.451 against 1.485 s at 100 ms) |
| Adding nodes can increase execution time | Shown for equal partitioning (E9). Water-filling drops nodes whose latency exceeds T* (unit test) |

### Limitations

* Single laptop. CPU workers share one power and thermal budget, so the
  measured heterogeneity is 1 : 1.2 : 2.5 rather than 1 : 2 : 4, and CPU
  scaling is weak (E9). The power plan and mains state are recorded in
  `meta.json`.
* Docker Compose (P3) and cloud workers (P8, E10) are implemented but were not
  run: no Docker or cloud account on the development machine.
* The matmul transport is JSON/base64.
* The online model persists across jobs within an experiment, with a warm-up
  job before each cell. Static strategies therefore benefit from refined
  capacities; resetting the model gives purely calibration-based plans.

