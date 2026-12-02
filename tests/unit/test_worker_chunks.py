"""P1: worker chunk path -- fault semantics, shared cache, endpoints."""

import os
import time

import pytest

os.environ.setdefault("SKIP_CALIBRATION", "true")
os.environ.setdefault("ENABLE_CODE_EXEC", "false")
os.environ.setdefault("CAPS_DISABLE_GPU", "1")

from worker.chunk_executor import FaultState, SharedCache, _parse_cores, run_with_slowdown  # noqa: E402


def test_parse_cores():
    assert _parse_cores("0") == [0]
    assert _parse_cores("2-4,7, 3") == [2, 3, 4, 7]


def test_slowdown_scales_total_time():
    _, ms = run_with_slowdown(lambda: time.sleep(0.05), 3.0)
    assert 140 <= ms <= 260


def test_slowdown_injected_after_kernel_start_only_counts_overlap():
    t_inject = {"t": None}

    def kernel():
        time.sleep(0.05)
        t_inject["t"] = time.perf_counter()  # injected at the very end -> ~no overlap
    _, ms = run_with_slowdown(kernel, lambda: 5.0, lambda: t_inject["t"])
    assert ms < 80


def test_fault_state_fail_next_and_labels():
    f = FaultState()
    f.fail_next = 2
    assert f.take_failure() and f.take_failure() and not f.take_failure()
    f.set_slowdown(2)
    f.latency_ms = 20
    assert "slowdown x2" in f.label() and "injected latency 20ms" in f.label()
    t = time.perf_counter()
    f.set_down(5)
    assert f.crashed_during(t) and f.is_down()
    f.reset()
    assert f.label() == [] and not f.is_down()


def test_shared_cache_lru():
    c = SharedCache(capacity=2)
    for k in "abc":
        c.put({"key": k})
    assert c.get("a") is None and c.get("c") == {"key": "c"}


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient
    from worker.worker_server import app

    with TestClient(app) as c:
        yield c


def _mc_chunk(blocks=2):
    return {"job_id": "j", "chunk_id": 0, "workload": "monte_carlo",
            "params": {"n_total": 400_000, "base_seed": 1, "block": 100_000, "start_block": 0, "num_blocks": blocks}}


def test_status_has_optional_fields(client):
    s = client.get("/status").json()
    for key in ("worker_id", "queue_cost_ms", "active_jobs", "device", "kernel_threads"):
        assert key in s
    assert s["device"] in ("cpu", "gpu")  # detection is cached per process


def test_execute_chunk_returns_partial(client):
    r = client.post("/execute_chunk", json=_mc_chunk()).json()
    assert r["partial"]["n"] == 200_000 and r["compute_ms"] > 0


def test_unknown_workload_rejected(client):
    body = {**_mc_chunk(), "workload": "rm -rf"}
    assert client.post("/execute_chunk", json=body).status_code == 400


def test_matmul_needs_shared_then_uses_cache(client):
    from common import wire
    from workloads.matmul import BlockedMatmul

    w = BlockedMatmul()
    params = {"n": 16}
    chunk = w.make_chunk(params, 0, 16)
    body = wire.to_jsonable({"job_id": "m", "chunk_id": 0, "workload": "matmul", "params": chunk})
    assert client.post("/execute_chunk", json=body).status_code == 409
    with_shared = {**body, "shared": wire.to_jsonable(w.shared(params))}
    assert client.post("/execute_chunk", json=with_shared).status_code == 200
    assert client.post("/execute_chunk", json=body).status_code == 200  # served from cache


def test_binary_frame_roundtrip_through_worker(client):
    import numpy as np

    from common import wire
    from workloads.matmul import BlockedMatmul, decode

    w = BlockedMatmul()
    params = {"n": 32, "seed": 5}
    body = {"job_id": "b", "chunk_id": 0, "workload": "matmul", "params": w.make_chunk(params, 0, 32),
            "shared": w.shared(params)}
    r = client.post("/execute_chunk", content=wire.pack(body), headers={"content-type": wire.CONTENT_TYPE})
    assert r.status_code == 200 and r.headers["content-type"].startswith(wire.CONTENT_TYPE)
    res = wire.unpack(r.content)
    a, b = w._matrices(params)
    assert np.allclose(decode(res["partial"]["c_rows"]), a @ b, atol=1e-3)
    assert w.merge(params, [res["partial"]])["correct"]


def test_code_exec_disabled(client):
    r = client.post("/execute", json={"job_id": "x", "code": "print(1)", "language": "python"})
    assert r.status_code == 403


def test_fault_endpoint_and_down(client):
    assert client.post("/admin/fault", json={"fail_next": 1}).json()["throttle"]
    assert client.post("/execute_chunk", json=_mc_chunk()).status_code == 503
    assert client.post("/execute_chunk", json=_mc_chunk()).status_code == 200
    client.post("/admin/fault", json={"down_for_s": 30})
    assert client.get("/ping").status_code == 503
    client.post("/admin/fault", json={"reset": True})
    assert client.get("/ping").status_code == 200
    assert client.get("/status").json()["throttle"] is None
