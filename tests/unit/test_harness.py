"""Patch 4: harness warm-up convergence and Docker guard."""

import asyncio
from types import SimpleNamespace

from evaluation.run_parallel_experiments import _prediction_stats, converge, docker_state


def _runner(predictions):
    it = iter(predictions)

    async def run():
        return SimpleNamespace(metrics={"predicted_s": next(it)})
    return run


def test_converge_stops_when_predictions_agree_within_5pct():
    assert asyncio.run(converge(_runner([1.0, 1.02, 9.9]))) == 2


def test_converge_caps_at_three_jobs():
    assert asyncio.run(converge(_runner([1.0, 2.0, 4.0, 8.0]))) == 3


def test_converge_handles_missing_predictions():
    assert asyncio.run(converge(_runner([None, None, None]))) == 3


def test_prediction_stats():
    rows = [{"exec_s": 1.0, "predicted_s": 0.9, "status": "completed", "chunk_prediction_mape": 0.2},
            {"exec_s": 2.0, "predicted_s": 2.2, "status": "completed", "chunk_prediction_mape": 0.1},
            {"exec_s": 5.0, "predicted_s": 1.0, "status": "failed"}]
    s = _prediction_stats(rows)
    assert abs(s["mape"] - 0.1) < 1e-9 and abs(s["bias"]) < 1e-9 and abs(s["chunk_mape"] - 0.15) < 1e-9


def test_docker_state_never_raises():
    assert "installed" in docker_state()
