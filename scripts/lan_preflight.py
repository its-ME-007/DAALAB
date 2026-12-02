"""Go/no-go checks for a multi-machine CAPS run (CAPS_PATCH_PLAN Patch 7).

Run on the coordinator before any LAN experiment:

    CAPS_TOKEN=<shared secret> python scripts/lan_preflight.py --workers http://192.168.1.20:8101,...

For every worker URL it checks: reachable; token accepted (and enforced when
the worker is reachable from another machine); device and GPU name; RTT
(median of 10); bandwidth towards the worker (same adaptive probe the
coordinator uses); unique worker ID; same CAPS commit as this checkout. It
prints a table and exits 0 on "GO", 1 on "NO-GO".
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import os
import statistics
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from scheduler.coordinator import Coordinator  # noqa: E402
from scheduler.worker_registry import WorkerRegistry  # noqa: E402


def local_version() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, timeout=5).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def is_remote(url: str) -> bool:
    host = urlparse(url).hostname or ""
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() != "localhost"


async def check(url: str, token: str, version: str, coord: Coordinator) -> Dict[str, Any]:
    row: Dict[str, Any] = {"url": url, "problems": []}
    async with httpx.AsyncClient(timeout=10.0) as anon:
        try:
            r = await anon.get(f"{url}/status")
            r.raise_for_status()
            s = r.json()
        except Exception as e:
            row["problems"].append(f"unreachable ({type(e).__name__})")
            return row
        row.update(worker_id=s.get("worker_id"), device=s.get("device"), device_name=s.get("device_name"),
                   version=s.get("version"), capacity=(s.get("capacities") or {}).get("monte_carlo"),
                   throttle=s.get("throttle"))
        if s.get("kernel_threads") is None:
            row["problems"].append("not a chunk-capable worker")
        # Token: accepted with ours; enforced (rejected without) when exposed beyond loopback.
        try:
            ok = await coord.client().post(f"{url}/ping", content=b"x")
            row["token_ok"] = ok.status_code == 200
            if not row["token_ok"]:
                row["problems"].append(f"token rejected (HTTP {ok.status_code})")
            bare = await anon.post(f"{url}/ping", content=b"x")
            row["token_enforced"] = bare.status_code == 401
            if is_remote(url) and not row["token_enforced"]:
                row["problems"].append("worker accepts requests WITHOUT a token on the network")
        except Exception as e:
            row["problems"].append(f"token check failed ({type(e).__name__})")
        # RTT: median of 10 GET /ping after one warm-up.
        rtts = []
        for i in range(11):
            t = time.perf_counter()
            try:
                (await coord.client().get(f"{url}/ping")).raise_for_status()
            except Exception:
                break
            if i:
                rtts.append(time.perf_counter() - t)
        row["rtt_ms"] = statistics.median(rtts) * 1000 if rtts else None
        if row["rtt_ms"] is None:
            row["problems"].append("ping failed")
        else:
            bw = await coord.probe_bandwidth(url, row["rtt_ms"] / 1000)
            row["bandwidth_mb_s"] = bw / 1e6 if bw else None
            if bw is None:
                row["problems"].append("bandwidth probe failed")
    if version != "unknown" and row.get("version") not in (None, version):
        row["problems"].append(f"different CAPS commit ({row.get('version')} vs local {version})")
    return row


async def main_async(urls: List[str]) -> int:
    token = os.getenv("CAPS_TOKEN", "")
    version = local_version()
    coord = Coordinator(WorkerRegistry(list(urls)))
    try:
        rows = await asyncio.gather(*(check(u, token, version, coord) for u in urls))
    finally:
        await coord.close()
    ids: Dict[str, List[str]] = {}
    for r in rows:
        if r.get("worker_id"):
            ids.setdefault(r["worker_id"], []).append(r["url"])
    for r in rows:
        if r.get("worker_id") and len(ids[r["worker_id"]]) > 1:
            r["problems"].append(f"duplicate worker_id '{r['worker_id']}' (use --id-prefix)")
    if any(is_remote(u) for u in urls) and not token:
        print("NOTE: CAPS_TOKEN is not set on the coordinator; remote workers will reject chunks.\n")

    print(f"CAPS LAN preflight (local commit {version})\n")
    hdr = f"{'worker':<22} {'device':<6} {'GPU / CPU':<36} {'RTT ms':>7} {'MB/s':>8} {'token':<8} {'commit':<9} status"
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        tok = "ok" if r.get("token_ok") else "-"
        if r.get("token_enforced"):
            tok += "+enf"
        rtt = "%.1f" % r["rtt_ms"] if r.get("rtt_ms") is not None else "-"
        bw = "%.0f" % r["bandwidth_mb_s"] if r.get("bandwidth_mb_s") else "-"
        print(f"{str(r.get('worker_id') or '?'):<22} {str(r.get('device') or '?'):<6} "
              f"{str(r.get('device_name') or '')[:36]:<36} {rtt:>7} {bw:>8} {tok:<8} "
              f"{str(r.get('version') or '?'):<9} {'GO' if not r['problems'] else 'NO-GO'}")
        for p in r["problems"]:
            print(f"    ! {p}  [{r['url']}]")
    go = all(not r["problems"] for r in rows)
    gpus = sum(1 for r in rows if r.get("device") == "gpu" and not r["problems"])
    print(f"\n{'GO' if go else 'NO-GO'}: {len(rows)} worker(s), {gpus} GPU(s) ready.")
    return 0 if go else 1


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workers", default=os.getenv("WORKER_URLS", ""), help="comma-separated worker URLs")
    a = ap.parse_args()
    urls = [u.strip().rstrip("/") for u in a.workers.split(",") if u.strip()]
    if not urls:
        raise SystemExit("pass --workers or set WORKER_URLS")
    sys.exit(asyncio.run(main_async(urls)))


if __name__ == "__main__":
    main()
