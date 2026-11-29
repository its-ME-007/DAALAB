"""P2: partitioning strategies."""

import pytest

from scheduler import partitioner as P


def test_equal_sums_and_remainder():
    assert P.equal(10, 3) == [4, 3, 3]
    assert sum(P.equal(1001, 7)) == 1001
    with pytest.raises(ValueError):
        P.equal(10, 0)


def test_capacity_aware_zero_latency_is_proportional():
    sizes = P.capacity_aware(700, 1.0, [1.0, 2.0, 4.0], [0.0, 0.0, 0.0])
    assert sizes == [100, 200, 400]


@pytest.mark.parametrize("units", [1, 7, 100, 9973])
def test_capacity_aware_always_sums(units):
    caps, lats = [3.0, 50.0, 1e3, 7.0], [0.01, 0.0, 0.2, 0.05]
    sizes = P.capacity_aware(units, 10.0, caps, lats)
    assert sum(sizes) == units and all(s >= 0 for s in sizes)


def test_water_filling_drops_high_latency_worker():
    # N = 10 ops. Fast local worker: C=10, L=0 -> T*=1 s alone.
    # Remote worker C=10 but L=5 s: it can never finish before T*, so it is dropped.
    t_star, active = P.finish_time(10.0, [10.0, 10.0], [0.0, 5.0])
    assert active == [True, False] and t_star == pytest.approx(1.0)
    assert P.capacity_aware(10, 1.0, [10.0, 10.0], [0.0, 5.0]) == [10, 0]


def test_water_filling_keeps_moderate_latency_worker_and_equalises_finish():
    caps, lats = [100.0, 100.0], [0.0, 0.5]
    t_star, active = P.finish_time(1000.0, caps, lats)
    assert all(active)
    assert t_star == pytest.approx((1000 + 50) / 200)  # 5.25 s
    sizes = P.capacity_aware(1000, 1.0, caps, lats)
    assert sizes == [525, 475]
    assert P.predicted_makespan(sizes, 1.0, caps, lats) == pytest.approx(5.25)


def test_capacity_aware_beats_equal_on_heterogeneous_cost_model():
    caps, lats = [1.0, 2.0, 4.0], [0.0, 0.0, 0.0]
    eq = P.predicted_makespan(P.equal(700, 3), 1.0, caps, lats)
    ca = P.predicted_makespan(P.capacity_aware(700, 1.0, caps, lats), 1.0, caps, lats)
    assert ca == pytest.approx(100.0) and eq == pytest.approx(234.0)


def test_rounding_never_exceeds_optimum_by_more_than_one_unit():
    caps, lats = [1.0, 1.0, 1000.0], [0.0, 0.0, 0.0]
    sizes = P.capacity_aware(10, 1.0, caps, lats)
    t_star, _ = P.finish_time(10.0, caps, lats)
    assert P.predicted_makespan(sizes, 1.0, caps, lats) <= t_star + 1.0
    assert sizes[2] == 10  # slow workers would take 1 s for one unit; GPU-like worker takes all


def test_dynamic_chunk_gss_and_min_chunk():
    # classic GSS: R/(2P)
    assert P.dynamic_chunk(1000, 4, capacity=1.0, latency=0.0, unit_ops=1.0, weighted=False) == 125
    # min chunk = C*10*L/unit_ops = 100*10*0.5 = 500 units
    assert P.dynamic_chunk(1000, 4, capacity=100.0, latency=0.5, unit_ops=1.0, weighted=False) == 500
    assert P.dynamic_chunk(3, 4, capacity=100.0, latency=0.5, unit_ops=1.0) == 3
    assert P.dynamic_chunk(0, 4, 1.0, 0.0, 1.0) == 0


def test_weighted_dynamic_matches_gss_when_homogeneous():
    a = P.dynamic_chunk(1000, 4, 5.0, 0.0, 1.0, total_capacity=20.0, weighted=True)
    b = P.dynamic_chunk(1000, 4, 5.0, 0.0, 1.0, weighted=False)
    assert a == b == 125


def test_weighted_dynamic_gives_slow_worker_small_share():
    # GPU 1000x a CPU core: classic GSS would give the CPU R/8 = 125 units.
    cpu = P.dynamic_chunk(1000, 4, 1.0, 0.0, 1.0, total_capacity=1003.0, weighted=True)
    assert cpu == 1
