"""P4: GPU Monte Carlo kernel (skipped without CUDA)."""

import pytest

from workloads import get_cupy
from workloads.monte_carlo import MonteCarloPi

pytestmark = pytest.mark.skipif(get_cupy() is None, reason="no CUDA device / CuPy")
W = MonteCarloPi()


def _gpu(params, sizes):
    return W.merge(params, [W.run_chunk(c, "gpu") for c in W.split(params, sizes)])


def test_gpu_split_invariant():
    params = {"n": 50_000_000 - 7, "block": 1_000_000, "base_seed": 3}
    assert _gpu(params, [50])["hits"] == _gpu(params, [1, 20, 0, 29])["hits"]


def test_gpu_statistically_matches_cpu():
    params = {"n": 200_000_000, "block": 1_000_000, "base_seed": 11}
    gpu = _gpu(params, [200])
    cpu = W.merge(params, [W.run_chunk(W.make_chunk(params, 0, 200), "cpu", 4)])
    assert gpu["correct"] and cpu["correct"]
    # Two independent estimates: difference within 4 combined sigma.
    assert abs(gpu["pi_estimate"] - cpu["pi_estimate"]) < 4 * (2 ** 0.5) * gpu["sigma"]
    assert gpu["hits"] != cpu["hits"]  # different generators, documented
