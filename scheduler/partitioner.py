"""Partitioning strategies for one parallel job across heterogeneous workers.

Pure functions, no I/O. Partitioning ("split N into P pieces") has a different
shape from placement (``Scheduler.select_worker``: "pick one worker"), so it is
kept separate and the existing per-job scheduler is untouched.

Work is counted in indivisible *units* (Monte Carlo blocks, matrix rows); each
unit costs ``unit_ops`` operations. Worker *i* has measured throughput C_i
(ops/s) and round-trip latency L_i (s), so finishing n_i units takes

    T_i = L_i + n_i * unit_ops / C_i,        makespan = max_i T_i

See docs/CAPS_EVOLUTION_PLAN.md section 3.
"""

from __future__ import annotations

import heapq
import math
from typing import List, Sequence, Tuple


def equal(total_units: int, n_workers: int) -> List[int]:
    """Strategy 1 (baseline): floor(U/P) each, remainder to the first workers."""
    if n_workers <= 0:
        raise ValueError("need at least one worker")
    base, rem = divmod(int(total_units), n_workers)
    return [base + (1 if i < rem else 0) for i in range(n_workers)]


def finish_time(total_ops: float, capacities: Sequence[float], latencies: Sequence[float]) -> Tuple[float, List[bool]]:
    """Water-filling common finish time T* and the set of workers kept.

    Solves  sum_i C_i (T* - L_i) = N  over the active set; any worker with
    L_i >= T* would receive n_i <= 0, is dropped, and T* is re-solved. With all
    L_i = 0 this reduces to n_i = N C_i / sum C.
    """
    active = [c > 0 for c in capacities]
    while True:
        sum_c = sum(c for c, a in zip(capacities, active) if a)
        if sum_c <= 0:
            raise ValueError("no worker with positive capacity")
        t_star = (total_ops + sum(c * l for c, l, a in zip(capacities, latencies, active) if a)) / sum_c
        drop = [a and l >= t_star for l, a in zip(latencies, active)]
        if not any(drop):
            return t_star, active
        active = [a and not d for a, d in zip(active, drop)]


def capacity_aware(total_units: int, unit_ops: float, capacities: Sequence[float],
                   latencies: Sequence[float]) -> List[int]:
    """Strategy 2: latency-aware capacity-proportional static partition.

    Continuous optimum from ``finish_time``, rounded down to whole units (which
    can only finish earlier than T*), then the leftover units are placed one at
    a time on whichever worker would finish them earliest. Workers whose
    latency exceeds T* get zero units -- the closed-form reason adding a slow,
    distant node does not help.
    """
    if len(capacities) != len(latencies) or not capacities:
        raise ValueError("capacities and latencies must be non-empty and the same length")
    total_units = int(total_units)
    t_star, active = finish_time(total_units * unit_ops, capacities, latencies)
    sizes = [int(math.floor(c * (t_star - l) / unit_ops)) if a else 0
             for c, l, a in zip(capacities, latencies, active)]
    sizes = [max(0, min(s, total_units)) for s in sizes]
    while sum(sizes) > total_units:  # guard against float round-up
        sizes[max(range(len(sizes)), key=lambda i: sizes[i])] -= 1

    def t_after(i: int, n: int) -> float:
        return latencies[i] + n * unit_ops / capacities[i]

    heap = [(t_after(i, sizes[i] + 1), i) for i in range(len(sizes)) if capacities[i] > 0]
    heapq.heapify(heap)
    for _ in range(total_units - sum(sizes)):
        _, i = heapq.heappop(heap)
        sizes[i] += 1
        heapq.heappush(heap, (t_after(i, sizes[i] + 1), i))
    return sizes


def predicted_makespan(sizes: Sequence[int], unit_ops: float, capacities: Sequence[float],
                       latencies: Sequence[float]) -> float:
    """Cost-model makespan (s) of a static partition; idle workers contribute 0."""
    return max((l + n * unit_ops / c) for n, c, l in zip(sizes, capacities, latencies) if n > 0)


def min_chunk_units(capacity: float, latency: float, unit_ops: float, factor: float = 10.0) -> int:
    """Smallest chunk that computes for ~factor x its round-trip time (bounds overhead near 1/factor)."""
    return max(1, int(math.ceil(capacity * factor * latency / unit_ops)))


def dynamic_chunk(remaining_units: int, n_workers: int, capacity: float, latency: float,
                  unit_ops: float, total_capacity: float = 0.0, weighted: bool = True,
                  factor: float = 10.0) -> int:
    """Strategy 3: next chunk for an idle worker (guided self-scheduling).

    chunk = min(R, max(min_chunk_i, ceil(share)))   with
      share = R * C_i / (2 * sum C)   when ``weighted`` (default), or
      share = R / (2 P)               for classic GSS (``weighted=False``).

    The weighted share equals classic GSS for homogeneous workers but stops a
    slow CPU from taking a GPU-sized first chunk in hybrid clusters.
    min_chunk_i = C_i * factor * L_i keeps communication overhead near 1/factor.
    """
    r = int(remaining_units)
    if r <= 0:
        return 0
    if weighted and total_capacity > 0:
        share = r * capacity / (2.0 * total_capacity)
    else:
        share = r / (2.0 * max(1, n_workers))
    return min(r, max(min_chunk_units(capacity, latency, unit_ops, factor), int(math.ceil(share))))


def effective_capacity(capacity: float, bandwidth: float, bytes_per_op: float) -> float:
    """C' = 1 / (1/C + b/B): throughput once per-op payload transfer is charged (Patch 3).

    With b = 0 (Monte Carlo) or unknown bandwidth this is exactly C, so plans
    for compute-bound workloads are unchanged.
    """
    if capacity <= 0:
        return 0.0
    if bytes_per_op <= 0 or bandwidth <= 0 or math.isinf(bandwidth):
        return capacity
    return 1.0 / (1.0 / capacity + bytes_per_op / bandwidth)


def effective_latency(latency: float, shared_bytes: float, bandwidth: float) -> float:
    """L' = L + S/B: per-worker start-up cost including one-off shared data not yet cached."""
    if shared_bytes <= 0 or bandwidth <= 0 or math.isinf(bandwidth):
        return latency
    return latency + shared_bytes / bandwidth


def partition_finish_times(sizes: Sequence[int], unit_ops: float, capacities: Sequence[float],
                           latencies: Sequence[float]) -> List[float]:
    """Model finish time of every partition (0 for idle workers)."""
    return [(l + n * unit_ops / c) if n > 0 else 0.0 for n, c, l in zip(sizes, capacities, latencies)]
