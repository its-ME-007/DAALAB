"""Patch 6: docker/worker-entrypoint.sh parses NETEM (dry run, no Docker needed)."""

import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(ROOT, "docker", "worker-entrypoint.sh")
SH = shutil.which("sh") or shutil.which("bash")
pytestmark = pytest.mark.skipif(SH is None, reason="no POSIX shell")


def _run(netem):
    env = dict(os.environ, NETEM_DRY_RUN="1")
    env.pop("NETEM", None)
    if netem is not None:
        env["NETEM"] = netem
    return subprocess.run([SH, SCRIPT, "python", "-m", "worker.worker_server"], env=env,
                          capture_output=True, text=True, timeout=30)


def test_netem_applied_to_egress_and_ingress():
    r = _run("delay 75ms 10ms loss 0.5% rate 20mbit")
    assert r.returncode == 0, r.stderr
    out = r.stdout.splitlines()
    assert "tc qdisc replace dev eth0 root netem delay 75ms 10ms loss 0.5% rate 20mbit" in out
    assert "tc qdisc replace dev ifb0 root netem delay 75ms 10ms loss 0.5% rate 20mbit" in out
    assert any("mirred egress redirect dev ifb0" in line for line in out)
    assert out[-1] == "exec python -m worker.worker_server"


def test_without_netem_only_starts_worker():
    r = _run(None)
    assert r.returncode == 0 and r.stdout.strip() == "exec python -m worker.worker_server"


@pytest.mark.parametrize("bad", ["delay 10ms; rm -rf /", "delay $(id)", "rate 1mbit && reboot"])
def test_injection_rejected(bad):
    r = _run(bad)
    assert r.returncode == 2 and "invalid NETEM" in r.stderr
