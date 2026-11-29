"""P0: Monte Carlo workload -- split invariance and statistical correctness."""

import math

import pytest

from workloads import get_workload, list_workloads
from workloads.monte_carlo import MonteCarloPi, sequential_pi

W = MonteCarloPi()


def _run(params, sizes, threads=1):
    chunks = W.split(params, sizes)
    return W.merge(params, [W.run_chunk(c, "cpu", threads) for c in chunks])


def test_registry():
    assert "monte_carlo" in list_workloads()
    assert get_workload("monte_carlo").complexity == "O(n)"


def test_units_and_partial_last_block():
    params = {"n": 2_500_000, "block": 1_000_000}
    assert W.units(params) == 3
    r = _run(params, [3])
    assert r["n"] == 2_500_000 and r["complete"]


@pytest.mark.parametrize("sizes", [[10], [1, 9], [5, 5], [3, 3, 4], [1] * 10, [7, 0, 2, 1]])
def test_any_split_equals_full_run(sizes):
    params = {"n": 10 * 200_000 - 12_345, "block": 200_000, "base_seed": 42}
    full = _run(params, [10])
    split = _run(params, sizes)
    assert split["hits"] == full["hits"]
    assert split["n"] == full["n"] == params["n"]


def test_thread_count_does_not_change_result():
    params = {"n": 3_000_000, "block": 250_000}
    assert _run(params, [12], threads=1)["hits"] == _run(params, [12], threads=4)["hits"]


def test_seed_changes_result():
    a = _run({"n": 1_000_000, "base_seed": 1, "block": 100_000}, [10])
    b = _run({"n": 1_000_000, "base_seed": 2, "block": 100_000}, [10])
    assert a["hits"] != b["hits"]


def test_pi_within_3_sigma_at_1e7():
    r = sequential_pi(10_000_000)
    sigma = 4 * math.sqrt((math.pi / 4) * (1 - math.pi / 4) / 1e7)
    assert abs(r["pi_estimate"] - math.pi) < 3 * sigma
    assert r["correct"]


def test_merge_flags_missing_chunks():
    params = {"n": 1_000_000, "block": 100_000}
    chunks = W.split(params, [5, 5])
    r = W.merge(params, [W.run_chunk(chunks[0])])
    assert not r["complete"] and not r["correct"]


def test_split_rejects_wrong_total():
    with pytest.raises(ValueError):
        W.split({"n": 1_000_000, "block": 100_000}, [3, 3])
