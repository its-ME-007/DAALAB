"""Patch 7: LAN mode safety -- unique worker ids, token on exposed endpoints, safe binding."""

import importlib.util
import os

import pytest

from scheduler.worker_registry import WorkerRegistry

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _local_cluster():
    spec = importlib.util.spec_from_file_location("local_cluster", os.path.join(ROOT, "scripts", "local_cluster.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_duplicate_worker_id_rejected():
    reg = WorkerRegistry(["http://10.0.0.1:8101", "http://10.0.0.2:8101"])
    assert reg.bind_worker_id("gpu-0", "http://10.0.0.1:8101")
    assert not reg.bind_worker_id("gpu-0", "http://10.0.0.2:8101")
    assert reg.get_worker_url_by_id("gpu-0") == "http://10.0.0.1:8101"  # first one kept, not overwritten
    assert reg.bind_worker_id("gpu-0", "http://10.0.0.1:8101")  # same URL re-binding is fine


def test_id_freed_when_owner_unregistered():
    reg = WorkerRegistry(["http://a:1", "http://b:1"])
    reg.bind_worker_id("w", "http://a:1")
    reg.unregister_worker("http://a:1")
    assert reg.bind_worker_id("w", "http://b:1")


def test_non_loopback_bind_requires_token():
    lc = _local_cluster()
    with pytest.raises(SystemExit):
        lc.check_bind("0.0.0.0", "")
    with pytest.raises(SystemExit):
        lc.check_bind("192.168.1.20", "")
    lc.check_bind("0.0.0.0", "secret")
    lc.check_bind("127.0.0.1", "")
    lc.check_bind("localhost", "")


def test_spec_ids_get_prefix():
    lc = _local_cluster()
    assert [w["id"] for w in lc.parse_spec("gpu-0:gpu,cpu-1:1")] == ["gpu-0", "cpu-1"]
    assert lc.default_prefix()


@pytest.fixture()
def token_client(monkeypatch):
    os.environ.setdefault("SKIP_CALIBRATION", "true")
    os.environ.setdefault("ENABLE_CODE_EXEC", "false")
    from fastapi.testclient import TestClient
    import worker.worker_server as ws

    monkeypatch.setattr(ws, "CAPS_TOKEN", "s3cret")
    with TestClient(ws.app) as c:
        yield c


def test_token_enforced_on_fault_ping_and_chunks(token_client):
    c = token_client
    good = {"X-CAPS-Token": "s3cret"}
    assert c.post("/admin/fault", json={"reset": True}).status_code == 401
    assert c.post("/admin/fault", json={"reset": True}, headers=good).status_code == 200
    assert c.post("/ping", content=b"abc").status_code == 401
    r = c.post("/ping", content=b"abc", headers=good)
    assert r.status_code == 200 and r.json()["bytes"] == 3
    assert c.post("/execute_chunk", json={}).status_code == 401
    # read-only endpoints stay open
    assert c.get("/status").status_code == 200 and c.get("/health").status_code == 200
    assert "version" in c.get("/status").json()
