"""Plots for heterogeneous parallel experiments (reads runs.csv / summary.csv / events.csv).

    python -m evaluation.plot_parallel results/parallel/<timestamp>
"""

from __future__ import annotations

import csv
import os
import sys
from collections import defaultdict
from typing import Dict, List

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

COLORS = {"equal": "#8c8c8c", "capacity_aware": "#1f77b4", "dynamic": "#d62728", "dynamic_gss": "#ff9f1c",
          "B0": "#2ca02c", "B1": "#9467bd"}
LABELS = {"equal": "Equal", "capacity_aware": "Capacity-aware (static)", "dynamic": "Dynamic (weighted GSS)",
          "dynamic_gss": "Dynamic (classic GSS)", "B0": "B0 sequential", "B1": "B1 single GPU"}


def _read(path: str) -> List[Dict[str, str]]:
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return float("nan")


def plot_speedup_vs_p(summary, out):
    rows = [r for r in summary if r["experiment"] == "E9"]
    if not rows:
        return
    fig, ax = plt.subplots(figsize=(6.5, 4.2))
    by = defaultdict(list)
    for r in rows:
        by[r["strategy"]].append(r)
    for st, rs in by.items():
        rs.sort(key=lambda r: int(r["P"]))
        ax.errorbar([int(r["P"]) for r in rs], [_f(r["speedup_mean"]) for r in rs],
                    yerr=[_f(r["speedup_ci95"]) for r in rs], marker="o", capsize=3,
                    color=COLORS.get(st), label=LABELS.get(st, st))
    ax.set_xlabel("Workers P (CPU, fastest first; last point adds GPU if present)")
    ax.set_ylabel("Speedup vs B0")
    ax.set_title("E9: scaling")
    if any("gpu" in r["config"] for r in rows):
        ax.set_yscale("log")
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "e9_speedup_vs_p.png"), dpi=150)
    plt.close(fig)


def plot_time_vs_n(summary, out):
    rows = [r for r in summary if r["experiment"] == "E6"]
    if not rows:
        return
    fig, ax = plt.subplots(figsize=(6.5, 4.2))
    by = defaultdict(list)
    for r in rows:
        by[r["strategy"]].append(r)
    for st, rs in by.items():
        rs.sort(key=lambda r: int(r["n"]))
        ax.errorbar([int(r["n"]) for r in rs], [_f(r["t_par_s_mean"]) for r in rs],
                    yerr=[_f(r["t_par_s_ci95"]) for r in rs], marker="o", capsize=3,
                    color=COLORS.get(st), label=LABELS.get(st, st))
    ax.set_xscale("log")
    ax.set_yscale("log")
    ax.set_xlabel("Workload size N (samples)")
    ax.set_ylabel("Execution time (s)")
    ax.set_title("E6: time vs N (crossover)")
    ax.grid(alpha=0.3, which="both")
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "e6_time_vs_n.png"), dpi=150)
    plt.close(fig)


def plot_bars(summary, out, exp, fname, title):
    rows = [r for r in summary if r["experiment"] == exp]
    if not rows:
        return
    configs = list(dict.fromkeys(r["config"] for r in rows))
    strategies = list(dict.fromkeys(r["strategy"] for r in rows))
    width = 0.8 / len(strategies)
    fig, ax = plt.subplots(figsize=(7, 4.2))
    for j, st in enumerate(strategies):
        xs, ys, es = [], [], []
        for i, cfg in enumerate(configs):
            r = next((r for r in rows if r["config"] == cfg and r["strategy"] == st), None)
            if r:
                xs.append(i + (j - (len(strategies) - 1) / 2) * width)
                ys.append(_f(r["t_par_s_mean"]))
                es.append(_f(r["t_par_s_ci95"]))
        ax.bar(xs, ys, width, yerr=es, capsize=3, color=COLORS.get(st), label=LABELS.get(st, st))
    ax.set_xticks(range(len(configs)))
    ax.set_xticklabels(configs, fontsize=8)
    ax.set_ylabel("Execution time (s)")
    ax.set_title(title)
    ax.grid(alpha=0.3, axis="y")
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(out, fname), dpi=150)
    plt.close(fig)


def plot_gantt(events, out, exp, config=None):
    evs = [e for e in events if e["experiment"] == exp and (config is None or e["config"] == config)]
    if not evs:
        return
    # One representative run per strategy: the median-duration rep-0 run.
    runs = defaultdict(list)
    for e in evs:
        runs[(e["strategy"], e["run_id"])].append(e)
    chosen = {}
    for (st, rid), es in runs.items():
        if st not in chosen:
            chosen[st] = es
    fig, axes = plt.subplots(len(chosen), 1, figsize=(8, 1.6 + 1.3 * len(chosen)), squeeze=False)
    for ax, (st, es) in zip(axes[:, 0], chosen.items()):
        workers = sorted({e["worker_id"] for e in es})
        for e in es:
            y = workers.index(e["worker_id"])
            t0, t1 = _f(e["t_dispatch"]), _f(e["t_done"])
            if t1 != t1:
                continue
            color = "#d9d9d9" if e["status"] == "failed" else COLORS.get(st, "#1f77b4")
            ax.barh(y, t1 - t0, left=t0, height=0.6, color=color, edgecolor="black", linewidth=0.4)
        ax.set_yticks(range(len(workers)))
        ax.set_yticklabels(workers, fontsize=8)
        ax.set_title(LABELS.get(st, st), fontsize=9)
        ax.grid(alpha=0.3, axis="x")
    axes[-1, 0].set_xlabel("Time since job start (s)  (grey = failed chunk)")
    tag = f"{exp}" + (f" [{config}]" if config else "")
    fig.suptitle(f"{tag}: per-chunk Gantt", fontsize=10)
    fig.tight_layout()
    safe = "".join(ch if ch.isalnum() else "_" for ch in (f"{exp}_{config}" if config else exp))
    fig.savefig(os.path.join(out, f"gantt_{safe}.png"), dpi=150)
    plt.close(fig)


def plot_prediction(runs, out):
    """Predicted vs actual execution time per run (Patch 2), log-log with the y = x line."""
    pts = [(r["workload"], r["strategy"], _f(r.get("exec_s")), _f(r.get("predicted_s"))) for r in runs
           if r.get("predicted_s") not in (None, "") and r.get("status") == "completed"]
    pts = [p for p in pts if p[2] > 0 and p[3] > 0]
    if not pts:
        return
    fig, ax = plt.subplots(figsize=(5.8, 5.2))
    markers = {"monte_carlo": "o", "matmul": "s"}
    for wl in sorted({p[0] for p in pts}):
        for st in sorted({p[1] for p in pts if p[0] == wl}):
            sel = [p for p in pts if p[0] == wl and p[1] == st]
            ax.scatter([p[2] for p in sel], [p[3] for p in sel], s=14, alpha=0.6, marker=markers.get(wl, "o"),
                       color=COLORS.get(st), label=f"{wl} / {LABELS.get(st, st)}")
    lo = min(min(p[2], p[3]) for p in pts) * 0.7
    hi = max(max(p[2], p[3]) for p in pts) * 1.4
    ax.plot([lo, hi], [lo, hi], color="black", lw=0.8)
    ax.fill_between([lo, hi], [lo * 0.75, hi * 0.75], [lo * 1.25, hi * 1.25], color="grey", alpha=0.12,
                    label="±25%")
    ax.set_xscale("log")
    ax.set_yscale("log")
    ax.set_xlim(lo, hi)
    ax.set_ylim(lo, hi)
    ax.set_xlabel("Actual execution time (s)")
    ax.set_ylabel("Predicted by cost model (s)")
    ax.set_title("Prediction accuracy (each point = one run)")
    ax.grid(alpha=0.3, which="both")
    ax.legend(fontsize=6.5, loc="upper left")
    fig.tight_layout()
    fig.savefig(os.path.join(out, "prediction_accuracy.png"), dpi=150)
    plt.close(fig)


def plot_all(out: str) -> None:
    summary = _read(os.path.join(out, "summary.csv"))
    events = _read(os.path.join(out, "events.csv"))
    plot_prediction(_read(os.path.join(out, "runs.csv")), out)
    plot_speedup_vs_p(summary, out)
    plot_time_vs_n(summary, out)
    plot_bars(summary, out, "E2-E4", "e2_e4_cpu_strategies.png", "E2-E4: heterogeneous CPU workers")
    plot_bars(summary, out, "E5", "e5_hybrid.png", "E5: hybrid GPU + CPU")
    plot_bars(summary, out, "E7", "e7_latency.png", "E7: injected latency")
    plot_bars(summary, out, "E8", "e8_faults.png", "E8: mid-run slowdown / failure")
    plot_bars(summary, out, "E11", "e11_matmul.png", "E11: matrix multiplication")
    plot_bars(summary, out, "E10", "e10_remote.png", "E10: remote workers (emulated WAN / LAN)")
    plot_bars(summary, out, "E12", "e12_two_gpus.png", "E12: two GPUs")
    for exp in ("E2-E4", "E5", "E11"):
        plot_gantt(events, out, exp)
    for cfg in dict.fromkeys(e["config"] for e in events if e["experiment"] == "E8"):
        plot_gantt(events, out, "E8", cfg)


if __name__ == "__main__":
    plot_all(sys.argv[1])
