"""CAPS patch plan, Patches 1-3: Big-O op counts, prediction metrics, bandwidth model."""

import math

import pytest

from evaluation.metrics import bias, mape
from scheduler import partitioner as P
from scheduler.cost_model import estimate_chunk_ms, workload_ops
from workloads import get_workload
from workloads.matmul import sequential_matmul
from workloads.monte_carlo import sequential_pi


# ---------------------------------------------------------------- Patch 1
@pytest.mark.parametrize("n", [1_000_000, 2_500_000, 10_000_000 - 7])
def test_monte_carlo_ops_from_big_o(n):
    w = get_workload("monte_carlo")
    params = {"n": n}
    assert w.complexity == "O(n)" and w.constant == 1.0
    assert w.unit_ops(params) * w.units(params) == pytest.approx(workload_ops("O(n)", n, 1.0))
    # range_ops is exact, including the partial last block
    assert sum(w.range_ops(params, u, 1) for u in range(w.units(params))) == n


@pytest.mark.parametrize("n", [64, 1000, 2048])
def test_matmul_ops_from_big_o(n):
    w = get_workload("matmul")
    params = {"n": n}
    assert w.complexity == "O(n^3)" and w.constant == 2.0
    assert w.unit_ops(params) * w.units(params) == pytest.approx(workload_ops("O(n^3)", n, 2.0))
    assert w.unit_ops(params) == pytest.approx(2.0 * n * n)


def test_outputs_bit_identical_to_base_commit():
    # Reference values computed by running commit 1425fd8 (before Patch 1):
    # changing how operations are counted must not change any result.
    assert sequential_pi(10_000_000, base_seed=42)["hits"] == 7_852_628
    assert sequential_matmul(96, 3)["checksum"] == 530.1432415625313
    assert sequential_matmul(512, 1)["checksum"] == -4942.609663359821


# ---------------------------------------------------------------- Patch 2
def test_mape_and_bias():
    actual, predicted = [1.0, 2.0, 4.0], [0.9, 2.2, 4.0]
    assert mape(actual, predicted) == pytest.approx((0.1 + 0.1 + 0.0) / 3)
    assert bias(actual, predicted) == pytest.approx((0.1 - 0.1 + 0.0) / 3)
    assert bias([2.0], [1.0]) == pytest.approx(0.5)  # under-prediction is positive
    assert math.isnan(mape([], []))
    assert mape([0.0, 1.0], [5.0, 0.5]) == pytest.approx(0.5)  # actual <= 0 skipped


def test_partition_finish_times_match_makespan():
    sizes, caps, lats = [10, 0, 30], [1.0, 5.0, 3.0], [0.5, 0.1, 0.0]
    f = P.partition_finish_times(sizes, 1.0, caps, lats)
    assert f == [10.5, 0.0, 10.0]
    assert max(f) == P.predicted_makespan(sizes, 1.0, caps, lats)


# ---------------------------------------------------------------- Patch 3
def test_effective_capacity_math():
    # C = 100 ops/s, B = 1000 bytes/s, b = 5 bytes/op -> per op 0.01 + 0.005 s
    assert P.effective_capacity(100.0, 1000.0, 5.0) == pytest.approx(1 / 0.015)
    assert P.effective_latency(0.1, 500.0, 1000.0) == pytest.approx(0.6)


def test_zero_bytes_leaves_plans_unchanged():
    caps, lats = [3e7, 4e7, 8e7, 6e10], [0.002, 0.001, 0.001, 0.003]
    bws = [1e8, 5e7, 2e8, 1e9]
    eff_c = [P.effective_capacity(c, b, 0.0) for c, b in zip(caps, bws)]
    eff_l = [P.effective_latency(l, 0.0, b) for l, b in zip(lats, bws)]
    assert eff_c == caps and eff_l == lats
    assert P.capacity_aware(2000, 1e6, eff_c, eff_l) == P.capacity_aware(2000, 1e6, caps, lats)
    # unknown bandwidth (0 / inf) also means "no transfer term"
    assert P.effective_capacity(5.0, 0.0, 3.0) == 5.0 and P.effective_capacity(5.0, math.inf, 3.0) == 5.0


def test_bandwidth_shifts_work_to_better_connected_worker():
    # Equal compute, but worker 1 has a 10x slower link: with payload it gets less work.
    caps, lats, b = [1e9, 1e9], [0.0, 0.0], 1.0  # 1 byte per op
    eff = [P.effective_capacity(caps[0], 1e9, b), P.effective_capacity(caps[1], 1e8, b)]
    sizes = P.capacity_aware(1000, 1e6, eff, lats)
    assert sizes[0] > 2 * sizes[1]


def test_estimate_chunk_ms_transfer_term():
    assert estimate_chunk_ms(100.0, 100.0, 0.5) == pytest.approx(1500.0)  # backwards compatible
    assert estimate_chunk_ms(100.0, 100.0, 0.5, bytes_moved=2000.0, bandwidth_bytes_s=1000.0) == pytest.approx(3500.0)
    assert estimate_chunk_ms(100.0, 100.0, 0.5, bytes_moved=2000.0) == pytest.approx(1500.0)  # B = inf


def test_payload_declarations():
    mm, mc = get_workload("matmul"), get_workload("monte_carlo")
    assert mc.bytes_per_unit({"n": 10**9}) == 0 and mc.shared_bytes({"n": 10**9}) == 0
    assert mm.shared_bytes({"n": 2048}) == pytest.approx(2048 * 2048 * 4)  # raw float32 bytes
    assert mm.bytes_per_unit({"n": 2048}) == pytest.approx(2 * 2048 * 4)
