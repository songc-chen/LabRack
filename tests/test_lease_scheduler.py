"""Lease binding and private helper-to-agent transport checks."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from labrack.adapters import lease
from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.ports import AdapterError
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.config import load_config
from labrack.models import RawSlurmNode
from labrack.node_agent import create_node_agent_app


NOW = datetime(2026, 12, 16, tzinfo=timezone.utc)


def request_record():
    return dict(
        lease_id="L7", node_id="node-1", local_username="alice_w1",
        tag="labrack:lease:L7", gpu_count=2, duration_minutes=180,
        earliest_start=(NOW + timedelta(hours=1)).isoformat(), qos="priority",
    )


def test_fake_rechecks_grant_and_mutation_identity():
    now = NOW
    slurm = FakeSlurmAdapter(
        [RawSlurmNode(node_id="node-1", gpus_total=2, cpus_total=16, mem_total_gb=32)],
        clock=lambda: now,
    )
    record = request_record()
    record.update(slurm.lease_submit(record))
    job_id = record["job_id"]
    with pytest.raises(AdapterError, match="not yet eligible"):
        slurm.start_job("node-1", job_id)
    now += timedelta(hours=3)
    with pytest.raises(AdapterError, match="full GPU"):
        slurm.start_job("node-1", job_id, allocated_gpu_indices=[0])
    job = slurm.start_job("node-1", job_id, allocated_gpu_indices=[0, 1])
    assert job.lease_id == "L7" and job.priority == 5000
    for changed in [
        {"local_username": "other"}, {"job_id": "0"}, {"tag": "batch"},
        {"lease_id": "L8"}, {"submitted_at": now.isoformat()},
    ]:
        with pytest.raises(AdapterError):
            slurm.lease_cancel(record | changed)
        with pytest.raises(AdapterError):
            slurm.lease_update(record | changed, 240)
    assert slurm.lease_observe(record)["state"] == "RUNNING"
    assert slurm.lease_observe(record)["duration_minutes"] == 180
    slurm.lease_update(record, 240)
    now += timedelta(minutes=240)
    assert slurm.lease_observe(record)["state"] == "TIMEOUT"
    with pytest.raises(AdapterError):
        slurm.lease_cancel(record)


def test_agent_identity_and_diagnostic_roundtrip(monkeypatch):
    config = load_config(Path(__file__).parents[1] / "config" / "fleet.example.yaml")
    node = config.nodes[0]
    node.agent_url = "http://testserver"
    node.agent_token_env = "LABRACK_TEST_AGENT"
    monkeypatch.setenv(node.agent_token_env, "test")
    config.policy.normal_qos_max_walltime_minutes = 1440
    app = create_node_agent_app(
        config=config, node_id=node.node_id, hmac_secret="test", agent_token="test",
        username_to_uid=lambda name: 1001 if name == "alice_w1" else 0,
    )
    record = request_record()
    calls = []

    def action(name, checked, minutes):
        calls.append(name)
        assert checked["normal_max"] == 1440 and checked["partition"] == node.partition
        if name == "update":
            raise lease.SchedulerFailure("scontrol update", 1, "Invalid time limit\n")
        return False

    monkeypatch.setattr(lease, "local_action", action)
    with TestClient(app) as client:
        route = Route2SlurmAdapter(config, http_client=client)
        assert not route.lease_contested(record)
        headers = {"Authorization": "Bearer test"}
        path = "/slurm/lease/submit"
        assert client.post(path, json={"command": record}).status_code == 401
        for invalid in [{"local_username": "other"}, {"node_id": "node-2"}, {"tag": "batch"}]:
            response = client.post(path, json={"command": record | invalid}, headers=headers)
            assert response.status_code >= 400
        with pytest.raises(lease.SchedulerFailure) as failure:
            route.lease_update(record | {"job_id": "4", "submitted_at": NOW.isoformat()}, 240)
        assert failure.value.raw_stderr == "Invalid time limit\n"
        assert calls == ["contested", "update"]
