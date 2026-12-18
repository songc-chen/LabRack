"""Owner readiness through the real lease service and authenticated agent."""

import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from labrack import lease_readiness, session_runtime
from labrack.adapters import lease
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.node_agent import create_node_agent_app
from test_lease_lifecycle import case


@pytest.mark.parametrize("initial", ["ready", "unavailable", "disabled"])
def test_live_owner_view_and_single_start(case, monkeypatch, initial):
    queued = case.call("create", status=202, jupyter=initial != "disabled")
    node = case.config.nodes[0]
    node.agent_url = "http://testserver"
    node.agent_token_env = "LABRACK_TEST_AGENT"
    monkeypatch.setenv(node.agent_token_env, "test")
    app = create_node_agent_app(
        config=case.config, node_id=node.node_id, hmac_secret="test", agent_token="test",
        username_to_uid=lambda name: 1001 if name == "bob" else 0,
    )
    jid, lid = queued["job_id"], queued["lease_id"]
    submitted = queued["submitted_at"]
    probes = []
    port = 21001 if initial == "ready" else None

    def run(args):
        assert args[0] == "squeue" and "--user=bob" in args
        return (f"{jid}|bob|labrack-interactive|{submitted}|RUNNING|{case.now.isoformat()}"
                f"|1:30:00|None|labrack:lease:{lid}")

    def probe(uid, lease_id, job_id):
        assert (uid, lease_id, job_id) == (1001, lid, jid)
        probes.append(uid)
        if port is None:
            raise TimeoutError()
        return port

    monkeypatch.setattr(lease, "_run", run)
    monkeypatch.setattr(lease, "_account", lambda record: SimpleNamespace(pw_uid=1001))
    monkeypatch.setattr(lease, "ready_port", probe)
    with TestClient(app) as client:
        case.service.slurm = Route2SlurmAdapter(case.config, http_client=client)
        admin = case.call("get", queued, actor="alice")
        assert "jupyter_url" not in admin and "jupyter_status" not in admin
        first = case.call("get", queued)
        assert first["state"] == "running" and not first["stale"]
        assert first["jupyter_status"] == initial
        assert not case.store.list_notifications("alice")
        start, = case.store.list_notifications("bob")
        assert start.action_payload["type"] == "lease.started"
        url = "http://localhost:21001"
        assert start.action_payload["data"]["jupyter_url"] == (url if initial == "ready" else None)
        assert start.action_payload["data"]["jupyter_status"] == initial
        port = 21001
        latest = case.call("get", queued)
        assert latest["version"] == first["version"]
        assert latest["jupyter_url"] == (None if initial == "disabled" else url)
        assert bool(probes) == (initial != "disabled")
        assert "_ready_port" not in case.service._load(lid)
        port = "21001/?token=invalid"
        assert case.call("get", queued)["jupyter_url"] is None
        port = None
        lost = case.call("get", queued)
        assert lost["jupyter_url"] is None and not lost["stale"]
        count = len(probes)
        port = 21001
        submitted = "2026-12-17T00:00:00+00:00"
        recycled = case.call("get", queued)
        assert recycled["stale"] and recycled["jupyter_url"] is None
        assert len(probes) == count
        assert len(case.store.list_notifications("bob")) == 1


def test_replayed_extension_drops_link_when_node_goes_offline(case, monkeypatch):
    running = case.grant(case.call("create", status=202, jupyter=True))
    observe = case.slurm.lease_observe

    def online(record):
        return dict(observe(record), jupyter_port=21001)

    def offline(record):
        raise ConnectionError("Agent unreachable")

    monkeypatch.setattr(case.slurm, "lease_observe", online)
    terms = dict(key="extend", total_minutes=120)
    extended = case.call("extensions", running, **terms)
    assert extended["jupyter_url"] == "http://localhost:21001"
    monkeypatch.setattr(case.slurm, "lease_observe", offline)
    replay = case.call("extensions", running, **terms)
    assert replay["jupyter_url"] is None and replay["ssh"] is None
    assert replay["version"] == extended["version"]
    stale = case.call("get", running)
    assert stale["stale"] and stale["jupyter_url"] is None


@pytest.mark.skipif(sys.platform != "linux" or os.getuid() == 0, reason="Linux owner allocation")
def test_batch_bridge_reads_owner_status_and_exits_with_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SLURM_JOB_ID", "71")
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    uid, lid = os.getuid(), uuid4().hex
    port = session_runtime._port()
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen()
        proc = subprocess.Popen([
            sys.executable, "-m", "labrack.lease_readiness", str(uid), "--lease-id", lid,
        ])
        try:
            deadline = time.monotonic() + 5
            while not (session_runtime._directory() / "session.json").exists():
                assert proc.poll() is None and time.monotonic() < deadline
                time.sleep(0.02)
            while True:
                try:
                    assert lease_readiness.ready_port(uid, lid, "71") is None
                    break
                except ConnectionRefusedError:
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
            # Use a real loopback listener and process ticks without requiring a kernel.
            state = dict(lease_id=lid, job_id="71", pid=os.getpid(),
                         ticks=session_runtime._start_ticks(os.getpid()))
            session_runtime._publish(state)
            assert lease_readiness.ready_port(uid, lid, "71") == port
            session_runtime._publish(dict(state, job_id="72"))
            assert lease_readiness.ready_port(uid, lid, "71") is None
            session_runtime._publish(state)
            monkeypatch.setattr(lease_readiness, "_peer_uid", lambda conn: uid + 1)
            assert lease_readiness.ready_port(uid, lid, "71") is None
        finally:
            proc.terminate()
            proc.wait(timeout=5)
        with pytest.raises(OSError):
            lease_readiness.ready_port(uid, lid, "71")
