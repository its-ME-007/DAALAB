# CAPS Patch Plan: Closing the Evolution

> Status: **implemented** on branch `test` (2026-12-02). Patches 1–5 and 7
> were verified on the RTX 5060 laptop. Patch 6 (Docker) and the two-GPU LAN
> runs of Patch 7 need Docker and the second laptop; see
> [`PARALLEL_SCHEDULING.md`](PARALLEL_SCHEDULING.md) and [`LAN_RUNBOOK.md`](LAN_RUNBOOK.md).
> Base commit `1425fd8`.
> Context: verification on 2026-11-29/30 (RTX 4070 laptop) showed that P0–P7 of
> [`CAPS_EVOLUTION_PLAN.md`](CAPS_EVOLUTION_PLAN.md) meet their completion
> criteria, but the evolution is not complete: the complexity estimator is not
> wired in, prediction accuracy is never measured, transfer cost is not
> modelled, and P8 (remote workers) was never run. No cloud VM is available, so
> P8 is replaced by Docker WAN emulation plus a two-laptop LAN run with two real
> GPUs.

---

## 1. Goals

1. Make the parallel path **complexity-aware** in fact, not only in name: operation counts come from the declared Big-O class through the existing cost model.
2. Make it **measurably predictive**: every run reports predicted vs actual makespan, and the evaluation reports prediction error.
3. Model **communication**, so data-heavy workloads (matmul) are predicted and partitioned correctly.
4. Replace the cloud phase with two runnable alternatives:
   - **WAN emulation** on one laptop with Docker and `tc netem` (always available);
   - **LAN distribution** across two laptops with two real GPUs (RTX 4070 and RTX 5060), with either laptop able to act as coordinator.
5. Keep everything additive: the per-job `Scheduler`, `SchedulingMode`, the simulator and existing results stay unchanged and reproducible.

## 2. Patch overview

| # | Patch | Main files | Depends on |
|---|---|---|---|
| 1 | Wire Big-O into operation counts | `workloads/__init__.py`, `workloads/monte_carlo.py`, `workloads/matmul.py` | — |
| 2 | Prediction accuracy | `scheduler/coordinator.py`, `scheduler/partitioner.py`, `evaluation/run_parallel_experiments.py`, `evaluation/metrics.py` | 1 |
| 3 | Bandwidth-aware cost model | `worker/worker_server.py`, `scheduler/worker_registry.py`, `scheduler/coordinator.py`, `scheduler/cost_model.py`, `workloads/*` | 2 |
| 4 | Harness fixes | `evaluation/run_parallel_experiments.py`, `requirements.txt` | 2 |
| 5 | Dashboard verification | `static/parallel.*` (only if bugs are found) | — |
| 6 | Docker WAN emulation (E10-emulated) | `Dockerfile.worker`, new `docker/worker-entrypoint.sh`, new `docker-compose.wan.yml`, harness | 3, 4 |
| 7 | Two-laptop LAN mode with two GPUs (E10-LAN, E12) | `scripts/local_cluster.py`, `scheduler/worker_registry.py`, `worker/worker_server.py`, new `scripts/lan_preflight.py`, new `docs/LAN_RUNBOOK.md` | 3, 4 |

Order: 1 → 2 → 3 → 4, then 6 and 7 in parallel. Patch 5 can happen any time.

---

## 3. Patches

### Patch 1 — Complexity drives operation counts

**Problem.** Workloads declare `complexity = "O(n)"` / `"O(n^3)"` and
`cost_model.workload_ops()` exists, but nothing calls it. `unit_ops` is
hand-coded (`2·n²` for matmul, the block size for Monte Carlo).

**Change.**

* Each workload declares `complexity` and a constant (Monte Carlo: `O(n)`, constant 1; matmul: `O(n^3)`, constant 2).
* The base class computes total work as `workload_ops(complexity, n, constant)` and `unit_ops = total_ops / units` (Monte Carlo keeps the exact block size for the last partial block). The hand-coded `unit_ops` methods are removed.
* Adding a workload therefore only needs a Big-O class, a constant and a kernel.

**Done when.** `unit_ops × units == workload_ops(...)` for both workloads
(unit test); π hit counts and matmul checksums are bit-identical to `1425fd8`;
all tests pass.

### Patch 2 — Prediction accuracy

**Problem.** `capacity_aware` records `predicted_makespan_s`, but nothing is
compared with the measured time. Prediction accuracy is the core claim of a
predictive scheduler.

**Change.**

* The coordinator records a predicted makespan for **every** strategy, computed with the same `T = L + ops/C` model from the actual plan: per-partition finish times for static strategies, and the water-filling bound `T*` for dynamic ones (the best any schedule could do).
* Per chunk, the existing `expected_ms` is compared with the measured RTT.
* The harness adds `predicted_s`, `prediction_error` (`(actual − predicted) / actual`) and chunk-level error to `runs.csv`. `summary.csv` reports mean absolute percentage error (MAPE) and signed bias per workload and strategy. `evaluation/metrics.py` gains `mape()` and `bias()`.

**Done when.** Every run row has a prediction. A unit test checks the MAPE
calculation. A short native run reports Monte Carlo MAPE (expected below 10%)
and matmul MAPE (expected large, about 4× under-prediction, before Patch 3).

### Patch 3 — Bandwidth-aware cost model

**Problem.** The model counts compute and per-request latency only. Matmul
moves about 16 MB of B per worker plus row blocks as base64 JSON, so it was
predicted at 0.27 s but took 1.22 s.

**Model.** Worker *i* has capacity *Cᵢ* (ops/s), latency *Lᵢ* (s) and
bandwidth *Bᵢ* (bytes/s). A workload declares `bytes_per_unit` (request plus
response payload per unit, after encoding) and `shared_bytes` (data sent once
per worker, such as B). Then

    Tᵢ = Lᵢ + Sᵢ/Bᵢ + nᵢ · (1/Cᵢ + b/Bᵢ),     b = bytes per op,  Sᵢ = shared bytes not yet cached on i

This keeps the partitioner unchanged: it receives an **effective capacity**
`C'ᵢ = 1 / (1/Cᵢ + b/Bᵢ)` and an **effective latency** `L'ᵢ = Lᵢ + Sᵢ/Bᵢ`. For
Monte Carlo, `b ≈ 0`, so plans are unchanged.

**Change.**

* Worker: `POST /ping` echoes a payload, so the coordinator measures bandwidth in the real direction of traffic (payload sent to the worker). Token-protected like the chunk endpoint.
* Coordinator: once per job, if the workload's `b > 0`, send one 1 MB probe per worker and keep an EWMA of `Bᵢ` in `worker_registry.perf`. Refine `Bᵢ` online from chunk transfer time, separately from `Cᵢ`, using worker-reported `compute_ms`.
* `cost_model.estimate_chunk_ms(ops, C, L, bytes=0, B=inf)` gains the transfer term (backwards-compatible defaults).
* Optional, in the same patch only if cheap: send matrices as raw `application/octet-stream` instead of base64 JSON (about 25% fewer bytes). Keep JSON as fallback.

**Done when.** On the native cluster, matmul MAPE falls below 25%, and plans for
Monte Carlo are unchanged (unit test with `b = 0`).

### Patch 4 — Harness fixes

* **B1 warm-up.** Add one unrecorded GPU call before B1 (the first call took 0.21 s against 0.035 s warm).
* **Model convergence.** Replace the single warm-up job with warm-up until consecutive predicted makespans differ by less than 5% (at most 3 jobs). Add `--model reset|warm` so results can be reported both from calibration only and from a converged model.
* **Report medians** next to means in `summary.csv`.
* **Record the Docker state** in `meta.json`; refuse to run host baselines (E0, E1) while Compose containers are running unless `--allow-docker` is given (Docker Desktop tripled the host B0 time).
* **Dependencies.** Relax `matplotlib==3.8.2` to `matplotlib>=3.9` in `requirements.txt` (CuPy pulls NumPy 2.x, which 3.8.2 cannot load).

**Done when.** E1 rep 0 is within 10% of the other reps; E5 capacity-aware no
longer drifts across reps; a fresh `.venv` with `requirements-gpu.txt`
installs and plots without manual fixes.

### Patch 5 — Dashboard verification

Open `/parallel` in a real browser (Playwright) with a live cluster: submit a
job under each strategy, check the per-worker Gantt updates, the worker table
shows `device`, capacity and `throttle`, and the fault buttons work. Fix only
what is broken. Capture screenshots for the report.

### Patch 6 — Docker WAN emulation (replaces cloud workers)

Verified feasible on Docker Desktop 28.3: `tc netem` raised a container's RTT
from 13.6 ms to 97.7 ms, and ingress shaping through an `ifb` device works, so
traffic can be shaped in **both** directions. This matters because matmul's
heavy traffic flows into the worker.

**Change.**

* `Dockerfile.worker`: install `iproute2`.
* New `docker/worker-entrypoint.sh`: if `NETEM` is set, apply it to egress on `eth0` and to ingress through `ifb0`, then drop to the unprivileged `caps` user (`runuser`) and start the worker. Without `NETEM` it behaves as today.
* The worker adds `emulated WAN: <netem spec>` to its `throttle` field, so results are labelled as emulated, never as real remote workers.
* New `docker-compose.wan.yml` (override file, `cap_add: NET_ADMIN`) with three profiles:

  | Worker | Profile | NETEM (each direction) | CPU quota |
  |---|---|---|---|
  | `cpu-small` | same region | `delay 10ms 2ms rate 200mbit` | 0.5 |
  | `cpu-med` | cross-region | `delay 40ms 5ms rate 50mbit` | 1 |
  | `cpu-large` | cross-continent | `delay 75ms 10ms loss 0.5% rate 20mbit` | 2 |

  Delays are per direction, so the RTT added is about twice the value.
* Harness: new experiment **E10-emulated** — Monte Carlo and matmul, all strategies, on the WAN cluster plus the native GPU worker. Also mid-run network faults with `docker pause` (worker freezes) and `docker network disconnect` (partition), which are closer to real failures than `/admin/fault`.

**Done when.** `docker compose -f docker-compose.yml -f docker-compose.wan.yml up -d`
shows the measured RTT and bandwidth per worker within 20% of the profile; E10
runs complete and correct; Patch 3's model keeps matmul MAPE below 25% under
emulated WAN.

**Limitation to state in the report.** Emulation reproduces the network, not
independent hardware: containers share the laptop's CPU, power and thermal
budget.

### Patch 7 — Two-laptop LAN mode with two real GPUs

**Why.** E6 showed that distribution only beats a single GPU when other workers
add comparable capacity. Two laptops give two real GPUs on a real network:
the RTX 4070 laptop ("laptop A") and the RTX 5060 laptop ("laptop B"), whose
Monte Carlo capacities were measured at 6.2 × 10¹⁰ and 6.0 × 10¹⁰ samples/s.

**Roles are symmetric.** Either laptop can be the coordinator; the other runs
workers only. The same commands work in both directions.

| Config | Coordinator | Workers |
|---|---|---|
| L1 | A | A: GPU (+ optional CPU workers); B: GPU |
| L2 | B | B: GPU (+ optional CPU workers); A: GPU |
| L3 | either | One GPU per laptop only — the two-GPU scaling test |
| Fallback | either | Single laptop: native GPU + Docker WAN workers (Patch 6) |

**Problems found in the current code.**

1. `scripts/local_cluster.py` hard-codes `WORKER_HOST=127.0.0.1`, so workers cannot accept LAN connections.
2. Worker IDs come from the spec (`gpu-0`), so both laptops would register `gpu-0`. `worker_registry` maps `worker_id → url` and silently overwrites the first one.
3. A worker reachable from the LAN without `CAPS_TOKEN` would accept chunk and fault requests from anyone on the network.

**Change.**

* `local_cluster.py`:
  * `--bind 0.0.0.0` (default stays `127.0.0.1`) and `--advertise <lan-ip>` so the printed `WORKER_URLS` use the LAN address;
  * `--id-prefix` (default: short host name), giving IDs like `rtx4070-gpu-0` and `rtx5060-gpu-0`;
  * refuse to start with a non-loopback `--bind` unless `CAPS_TOKEN` is set.
* `worker_registry`: reject a second URL reporting an already-registered `worker_id`, with a clear error, instead of overwriting.
* Worker: when `CAPS_TOKEN` is set, also require it on `/admin/fault` and `POST /ping` (already required on `/execute_chunk`). `/status` and `/health` stay open and read-only.
* New `scripts/lan_preflight.py`, run on the coordinator before any experiment. For each worker URL it checks: reachable; token accepted; device and GPU name; RTT (median of 10); bandwidth (Patch 3 probe); unique worker ID; same CAPS commit (from a new `version` field in `/status`). It prints a go/no-go table.
* New `docs/LAN_RUNBOOK.md` with the exact steps below.

**Runbook outline (both laptops on the same Wi-Fi or a phone hotspot).**

1. Both laptops: check out the same commit; `.venv` with `requirements.txt` and `requirements-gpu.txt`; verify `python -c "import cupy; print(cupy.cuda.runtime.getDeviceCount())"` prints 1.
2. Agree a token: `CAPS_TOKEN=<random 32 chars>` set in both shells.
3. Set the Wi-Fi network profile to **Private** on both laptops.
4. Worker laptop: allow inbound traffic only from the coordinator's IP, for the duration of the session:
   `New-NetFirewallRule -DisplayName "CAPS worker" -Direction Inbound -Protocol TCP -LocalPort 8101-8104 -RemoteAddress <coordinator-ip> -Action Allow -Profile Private`
5. Worker laptop: `python scripts/local_cluster.py up --bind 0.0.0.0 --advertise <its-lan-ip> --spec "gpu-0:gpu"` (add CPU workers if wanted).
6. Coordinator laptop: start its own local workers the same way (loopback is fine), then run `python scripts/lan_preflight.py --workers <all URLs>`; continue only on "go".
7. Run the experiments (below), then `local_cluster.py down` on both and remove the firewall rule: `Remove-NetFirewallRule -DisplayName "CAPS worker"`.

To swap roles (L1 ↔ L2), repeat steps 4–6 with the laptops exchanged.

**Experiments.**

| ID | Setup | Question |
|---|---|---|
| E12 | L3, Monte Carlo, N = 10⁹ … 10¹¹, all strategies, against B1 on each laptop | Do two GPUs beat one, and from which N? |
| E12b | L1 and L2, same N | Does the result depend on which laptop coordinates (local vs remote GPU)? |
| E10-LAN | L1 with CPU workers, Monte Carlo and matmul | Real network latency and bandwidth; matmul prediction error under real Wi-Fi |
| E8-LAN | L3, Wi-Fi of the worker laptop switched off mid-run | Recovery from a real network failure |

**Expected outcome (to be confirmed).** At N = 10¹⁰ one GPU takes about
0.165 s. Two GPUs of near-equal speed should approach 0.08 s plus Wi-Fi RTT
(5–30 ms) and about 10 ms coordination, so a speedup of about 1.4–1.6×. At
N = 10¹¹ (about 1.6 s on one GPU) the overhead is amortised and the speedup
should approach 1.9×. With near-identical GPUs, `equal` and `capacity_aware`
should be close; the difference grows when CPU workers are added (E10-LAN).
These are estimates; the experiment decides.

**Done when.** Preflight passes in both directions (L1 and L2); E12 runs
complete and correct with each laptop as coordinator; results stored under
`docs/results/` with both machines' `meta.json`; worker IDs from both laptops
appear distinctly in the dashboard.

---

## 4. Testing

| Patch | Automated tests | Live check |
|---|---|---|
| 1 | Unit: op counts from Big-O; bit-identical outputs | — |
| 2 | Unit: MAPE and bias; prediction present for every strategy | Native run, MAPE per workload |
| 3 | Unit: effective capacity math; `b = 0` leaves plans unchanged; transfer term in `estimate_chunk_ms` | Native matmul MAPE < 25% |
| 4 | Unit: warm-up loop stops at 5% or 3 jobs | E1 and E5 stable |
| 5 | — | Playwright screenshots |
| 6 | Unit: entrypoint parses `NETEM` | Measured RTT/bandwidth within 20% of profile; E10-emulated |
| 7 | Unit: duplicate worker ID rejected; non-loopback bind without token refused; token enforced on `/admin/fault` and `POST /ping` | Preflight in both directions; E12 |

All existing tests must keep passing (`pytest tests`, 114 at `1425fd8` with CuPy).

## 5. Out of scope

* Real cloud VMs (no account or time). The provisioning script `deploy/cloud_worker.sh` stays as is.
* Joint scheduling of per-job (`queue_cost`) and parallel work, and making `queue_cost` heterogeneity-aware. This would change the published algorithm; if pursued, it should be a new `SchedulingMode`, planned separately.
* Inferring operation counts for arbitrary user code with the complexity analyser. That needs splittable user code, which is a separate research step.
