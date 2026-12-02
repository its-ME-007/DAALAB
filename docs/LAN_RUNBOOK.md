# CAPS LAN Runbook: two laptops, two GPUs

Runbook for experiments E12, E12b, E10-LAN and E8-LAN
([`CAPS_PATCH_PLAN.md`](CAPS_PATCH_PLAN.md), Patch 7). It covers two laptops
on the same network: **laptop A** (RTX 4070) and **laptop B** (RTX 5060).
Either laptop can coordinate, and the same commands work in both directions.

| Config | Coordinator | Workers |
|---|---|---|
| L1 | A | A: GPU (+ optional CPU workers); B: GPU |
| L2 | B | B: GPU (+ optional CPU workers); A: GPU |
| L3 | either | One GPU per laptop only (the two-GPU scaling test) |

All commands below are PowerShell, run from the repository root.

## 1. Prepare both laptops (once)

```powershell
git fetch; git checkout test; git pull              # same commit on both; preflight checks this
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-gpu.txt
python -c "import cupy; print(cupy.cuda.runtime.getDeviceCount())"   # must print 1
```

* Plug both laptops into mains power and use the same power plan on both.
  The harness records the power state in `meta.json`.
* Use the same Wi-Fi network, or a phone hotspot. Set the network profile to
  **Private** on both laptops: Settings → Network → Wi-Fi → (network) →
  Network profile type.
* Note each laptop's IP address:
  `(Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias Wi-Fi).IPAddress`.

## 2. Agree a token (each session)

Generate a token on one laptop and type the same value into a shell on each:

```powershell
$env:CAPS_TOKEN = -join ((48..57 + 97..122) | Get-Random -Count 32 | % {[char]$_})   # generate on one laptop
$env:CAPS_TOKEN = "<the same 32 characters>"                                         # set on the other
```

Workers refuse to bind beyond loopback without a token. With a token set, they
require it on `/execute_chunk`, `/admin/fault` and `POST /ping`. Only `/status`,
`/health` and `GET /ping` stay open, and they are read-only.

## 3. Worker laptop

Allow inbound traffic only from the coordinator's IP, for this session only.
Run this in an **administrator** PowerShell:

```powershell
New-NetFirewallRule -DisplayName "CAPS worker" -Direction Inbound -Protocol TCP `
  -LocalPort 8101-8110 -RemoteAddress <coordinator-ip> -Action Allow -Profile Private
```

Start the workers. Use a distinct `--id-prefix` on each laptop so the IDs
never collide:

```powershell
python scripts/local_cluster.py up --bind 0.0.0.0 --advertise <this-laptop-ip> --id-prefix rtx5060 --spec "gpu-0:gpu"
# optional CPU workers too:  --spec "gpu-0:gpu,cpu-4:4-7"
```

Copy the printed `WORKER_URLS=...` line to the coordinator laptop.

## 4. Coordinator laptop

Start this laptop's own workers. Loopback is fine, because the coordinator
reaches them locally:

```powershell
python scripts/local_cluster.py up --id-prefix rtx4070 --spec "gpu-0:gpu"
$env:WORKER_URLS = "http://127.0.0.1:8101,http://<worker-laptop-ip>:8101"
python scripts/lan_preflight.py --workers $env:WORKER_URLS
```

Continue only when the preflight prints **GO**. It checks, for each worker:
- it is reachable, and its token is accepted and enforced;
- its device and GPU name;
- RTT (median of 10) and bandwidth;
- the worker ID is unique;
- it runs the same CAPS commit.

Optionally watch the run live:
`python -m scheduler.scheduler_server`, then open `http://localhost:8000/parallel`.
Worker IDs from both laptops appear separately.

## 5. Experiments

```powershell
# E12 (L3): do two GPUs beat one, and from which N? Includes B1 on this laptop.
python -m evaluation.run_parallel_experiments --workers $env:WORKER_URLS `
  --experiments E12 --e12-sizes 1e9,1e10,1e11 --reps 10 --out results/parallel/e12-coord-<A|B>

# E10-LAN (L1 with CPU workers on both laptops): real Wi-Fi latency and bandwidth, Monte Carlo + matmul
python -m evaluation.run_parallel_experiments --workers $env:WORKER_URLS `
  --experiments E10 --reps 10 --out results/parallel/e10-lan-<A|B>
```

* **E12b:** repeat E12 with the roles swapped. Run steps 3 and 4 on the other
  laptop, so you have results with A coordinating and with B coordinating.
* **E8-LAN (real network failure):** start E12 at N = 10¹¹ (about 1.6 s per
  job on one GPU), then switch off the worker laptop's Wi-Fi during a job.
  The failed chunks show up in `runs.csv` (`failed_chunks`, `retried_chunks`)
  and in `events.csv`.

Each run writes `meta.json` (machine, GPU, power, Docker state, worker
throttles and versions), `runs.csv`, `summary.csv`, `prediction.csv` and plots.

## 6. Clean up (both laptops)

```powershell
python scripts/local_cluster.py down
Remove-NetFirewallRule -DisplayName "CAPS worker"     # administrator PowerShell
```

Copy both laptops' result folders into `docs/results/`, keeping both
`meta.json` files.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Preflight `unreachable` | Network profile is not Private, the firewall rule is missing, or the IP is wrong; test with `curl http://<ip>:8101/status` |
| `token rejected (HTTP 401)` | `CAPS_TOKEN` differs between the two shells |
| `duplicate worker_id` | Both laptops used the same `--id-prefix` |
| `different CAPS commit` | `git pull` on the laptop that is behind, then restart its workers |
| Bandwidth far below Wi-Fi speed | Move closer to the access point or use a hotspot; Wi-Fi is half-duplex and shared |
