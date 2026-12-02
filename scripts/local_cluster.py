"""Launch a heterogeneous CAPS worker cluster natively (no Docker required).

CPU heterogeneity comes from real core pinning (CPU_AFFINITY) -- the native
counterpart of Docker ``--cpus`` limits in docker-compose.yml. A GPU worker is
added when a CUDA device is detected. Every limit shows up in the workers'
``throttle`` field.

Usage:
    python scripts/local_cluster.py up                 # default: cpu-1, cpu-2, cpu-4, gpu-0
    python scripts/local_cluster.py up --no-gpu
    python scripts/local_cluster.py up --spec "cpu-a:0,cpu-b:1-2,gpu-0:gpu"
    python scripts/local_cluster.py up --bind 0.0.0.0 --advertise 192.168.1.20 --id-prefix rtx5060
    python scripts/local_cluster.py down

LAN mode (CAPS_PATCH_PLAN Patch 7): ``--bind 0.0.0.0`` accepts connections from
other machines and ``--advertise <lan-ip>`` makes the printed WORKER_URLS use
that address. Binding beyond loopback requires CAPS_TOKEN in the environment,
so chunk, fault and probe endpoints are never open to the whole network.
Worker IDs get a ``--id-prefix`` (default: short host name) so two laptops never
both report ``gpu-0``.
    python scripts/local_cluster.py status

``up`` prints the WORKER_URLS line for the coordinator and records PIDs in
logs/cluster.json so ``down`` can stop them.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from typing import Dict, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(ROOT, "logs", "cluster.json")
BASE_PORT = 8101


def default_spec(gpu: bool) -> str:
    n = os.cpu_count() or 4
    # Disjoint core sets with capacity ratio 1:2:4 (needs 7 cores); shrink on small hosts.
    if n >= 8:
        spec = "cpu-1:1,cpu-2:2-3,cpu-4:4-7"
    elif n >= 4:
        spec = "cpu-1:0,cpu-2:1-2"
    else:
        spec = "cpu-1:0"
    return spec + (",gpu-0:gpu" if gpu else "")


def parse_spec(spec: str) -> List[Dict[str, str]]:
    out = []
    for i, item in enumerate(s for s in spec.split(",") if s.strip()):
        name, _, cores = item.strip().partition(":")
        out.append({"id": name, "cores": cores, "port": str(BASE_PORT + i)})
    return out


def _get(url: str, timeout: float = 2.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def default_prefix() -> str:
    return socket.gethostname().split(".")[0].lower()


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def check_bind(bind: str, token: str) -> None:
    """Refuse to expose workers beyond loopback without a shared token."""
    if not is_loopback(bind) and not token:
        raise SystemExit(f"Refusing --bind {bind} without CAPS_TOKEN: chunk, fault and probe endpoints would be "
                         "open to the whole network. Set CAPS_TOKEN (same value on the coordinator) and retry.")


def up(spec: str, extra_env: Dict[str, str], wait_s: float = 120.0, bind: str = "127.0.0.1",
       advertise: str = "", id_prefix: str = "") -> List[str]:
    check_bind(bind, os.environ.get("CAPS_TOKEN", ""))
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    host = advertise or ("127.0.0.1" if is_loopback(bind) or bind == "0.0.0.0" else bind)
    procs = []
    for w in parse_spec(spec):
        if id_prefix:
            w["id"] = f"{id_prefix}-{w['id']}"
        env = dict(os.environ, WORKER_ID=w["id"], WORKER_PORT=w["port"], WORKER_HOST=bind,
                   ENABLE_CODE_EXEC="false", ENABLE_RESOURCE_MONITORING="false", PYTHONUNBUFFERED="1")
        env.update(extra_env)
        if w["cores"] == "gpu":
            env.pop("CAPS_DISABLE_GPU", None)
            env.setdefault("CPU_AFFINITY", "0")  # host thread for the GPU worker
        else:
            env["CAPS_DISABLE_GPU"] = "1"
            env["CPU_AFFINITY"] = w["cores"]
        log = open(os.path.join(ROOT, "logs", f"worker-{w['id']}.log"), "w")
        p = subprocess.Popen([sys.executable, "-m", "worker.worker_server"], cwd=ROOT, env=env,
                             stdout=log, stderr=subprocess.STDOUT)
        local_url = f"http://127.0.0.1:{w['port']}"
        procs.append({**w, "pid": p.pid, "url": f"http://{host}:{w['port']}", "local_url": local_url})
    with open(STATE, "w") as f:
        json.dump(procs, f, indent=2)

    deadline = time.time() + wait_s
    pending = {p["local_url"] for p in procs}
    while pending and time.time() < deadline:
        for url in list(pending):
            try:
                if _get(f"{url}/status").get("kernel_threads") is not None:
                    pending.discard(url)
            except Exception:
                pass
        time.sleep(0.5)
    if pending:
        print(f"[WARN] not ready after {wait_s}s: {sorted(pending)} (see logs/worker-*.log)")
    status()
    urls = ",".join(p["url"] for p in procs)
    print(f"\nWORKER_URLS={urls}")
    return [p["url"] for p in procs]


def status() -> None:
    if not os.path.exists(STATE):
        print("no cluster recorded")
        return
    for p in json.load(open(STATE)):
        try:
            s = _get(f"{p.get('local_url', p['url'])}/status")
            caps = s.get("capacities") or {}
            print(f"  {s['worker_id']:<8} {s['device']:<4} {p['url']}  "
                  f"mc={caps.get('monte_carlo', 0):.3g}/s  mm={caps.get('matmul', 0):.3g} flop/s  "
                  f"threads={s.get('kernel_threads')}  [{s.get('throttle') or 'no throttle'}]")
        except Exception as e:
            print(f"  {p['id']:<8} DOWN {p['url']} ({type(e).__name__})")


def down() -> None:
    if not os.path.exists(STATE):
        return
    for p in json.load(open(STATE)):
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/PID", str(p["pid"])], capture_output=True)
            else:
                os.kill(p["pid"], 15)
        except Exception:
            pass
    os.remove(STATE)
    print("cluster stopped")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["up", "down", "status"])
    ap.add_argument("--spec", help="comma list of id:cores (cores like 0, 2-3 or 'gpu')")
    ap.add_argument("--no-gpu", action="store_true")
    ap.add_argument("--env", action="append", default=[], help="extra KEY=VALUE for every worker")
    ap.add_argument("--bind", default="127.0.0.1", help="interface to listen on (0.0.0.0 for LAN; needs CAPS_TOKEN)")
    ap.add_argument("--advertise", default="", help="address to put in WORKER_URLS (this machine's LAN IP)")
    ap.add_argument("--id-prefix", default=None, help="worker id prefix (default: short host name; '' for none)")
    a = ap.parse_args()
    if a.cmd == "up":
        down()
        gpu = not a.no_gpu
        if gpu:
            sys.path.insert(0, ROOT)
            from workloads import get_cupy
            gpu = get_cupy() is not None
        prefix = default_prefix() if a.id_prefix is None else a.id_prefix
        up(a.spec or default_spec(gpu), dict(kv.split("=", 1) for kv in a.env),
           bind=a.bind, advertise=a.advertise, id_prefix=prefix)
    elif a.cmd == "down":
        down()
    else:
        status()


if __name__ == "__main__":
    main()
