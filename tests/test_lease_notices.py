"""Exercise lease activity and the private inbox with a controlled clock."""

from datetime import timedelta

from fastapi.testclient import TestClient
import pytest

from labrack.adapters import lease
from labrack.adapters.lease_activity import read_activity
from labrack.adapters.ports import AdapterError
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.node_agent import create_node_agent_app
from test_lease_lifecycle import case


def notices(case, kind, owner="bob"):
    return [n.action_payload for n in case.store.list_notifications(owner)
            if n.action_payload["type"] == "lease." + kind]


def start(case, duration):
    queued = case.call("create", duration_minutes=duration, reason="Test", status=202)
    if duration > 120:
        queued = case.decide(queued, status=202)
    case.slurm.start_job(queued["node_id"], queued["job_id"], allocated_gpu_indices=[0])
    case.service.tick()
    assert len(notices(case, "started")) == 1
    return queued


@pytest.mark.parametrize("duration, thresholds", [(90, [15]), (1800, [1440, 120, 30]), (180, [120, 30])])
def test_tick_warns_once_per_threshold(case, duration, thresholds):
    start(case, duration)
    started = case.now
    for count, remaining in enumerate(thresholds, 1):
        case.now = started + timedelta(minutes=duration - remaining, seconds=-1)
        case.service.tick()
        assert len(notices(case, "expiring")) == count - 1
        case.now += timedelta(seconds=1)
        case.service.tick()
        case.service.tick()
        assert len(notices(case, "expiring")) == count
    assert {n["data"]["remaining_minutes"] for n in notices(case, "expiring")} == set(thresholds)
    for kind in ("started", "expiring", "idle"):
        assert not notices(case, kind, "alice")
        assert not notices(case, kind, "carol")


@pytest.mark.parametrize("duration, idle_minutes", [(120, 30), (480, 360)])
def test_tick_idle_requires_continuous_bound_activity_evidence(case, monkeypatch, duration, idle_minutes):
    queued = start(case, duration)
    sample = dict(cpu_usec=55, cgroup="1:2", detached=False, gpu_zero=True)
    changes = {}

    def activity(record):
        if changes.get("offline"):
            raise AdapterError("Agent unreachable")
        return dict(case.slurm.lease_observe(record), activity=dict(sample)) | changes

    monkeypatch.setattr(case.slurm, "lease_activity", activity, raising=False)
    monkeypatch.setattr(case.slurm, "lease_cancel", lambda r: pytest.fail("Automatic cancellation"))
    anchor = case.now

    def tick(at):
        case.now = anchor + timedelta(minutes=at)
        case.service.tick()

    tick(0)
    tick(1)
    sample["detached"] = duration <= 120
    tick(2)
    sample["cpu_usec"] += 1
    tick(3)
    tick(4)
    changes["submitted_at"] = "2026-12-17T09:00:00Z"
    tick(5)
    changes.clear()
    tick(6)
    changes["offline"] = True
    tick(7)
    changes.clear()
    tick(8)
    tick(11)  # Sample gap exceeds the freshness limit.
    sample["cgroup"] = "1:3"
    tick(12)
    sample["gpu_zero"] = False
    tick(13)
    sample["gpu_zero"] = True
    for minute in range(14, 15 + idle_minutes):
        tick(minute)
    assert not notices(case, "idle")
    tick(15 + idle_minutes)
    tick(16 + idle_minutes)
    events = notices(case, "idle")
    assert len(events) == 1
    assert events[0]["data"] == dict(idle_minutes=idle_minutes, detached=duration <= 120,
                                    actions=["release"])
    assert events[0]["lease_id"] == queued["lease_id"]
    assert not notices(case, "idle", "alice") and not notices(case, "idle", "carol")
    assert case.call("get", queued)["state"] == "running"


def test_agent_samples_only_the_bound_job(monkeypatch):
    stamp = "2026-12-16T09:00:00+00:00"
    tag = "labrack:lease:L1"
    record = dict(node_id="node-1", local_username="owner", lease_id="L1", tag=tag,
                  job_id="9", submitted_at=stamp, gpu_count=0, node_gpu_count=4)
    reads = []
    row = f"9|owner|labrack-interactive|{stamp}|RUNNING|{stamp}|1:30:00|None|{tag}"
    monkeypatch.setattr(lease, "_run", lambda args: row)

    def read(job_id, gpus, total):
        reads.append((job_id, gpus, total))
        return dict(cpu_usec=0, cgroup="1:2", detached=True, gpu_zero=True)

    monkeypatch.setattr(lease, "read_activity", read)
    assert lease.local_action("activity", record)["activity"]["detached"]
    with pytest.raises(AdapterError):
        lease.local_action("activity", dict(record, submitted_at="2026-12-17T09:00:00Z"))
    assert lease.local_action("activity", dict(record, job_id=None)) is None
    assert reads == [("9", 0, 4)]


def test_cgroup_evidence_requires_live_batch_and_all_step_status(tmp_path):
    job = tmp_path / "slurm/job_9"
    batch = job / "step_batch"
    batch.mkdir(parents=True)
    (job / "cpu.stat").write_text("usage_usec 10\n")
    assert read_activity("9", 0, 0, tmp_path) is None
    (batch / "cgroup.events").write_text("populated 1\nfrozen 0\n")
    assert read_activity("9", 0, 0, tmp_path)["detached"]
    step = job / "step_0"
    step.mkdir()
    assert read_activity("9", 0, 0, tmp_path) is None
    (step / "cgroup.events").write_text("populated 1\n")
    assert not read_activity("9", 0, 0, tmp_path)["detached"]

def test_stale_scheduler_suppresses_expiry_notice(case):
    queued = start(case, 90)
    case.now += timedelta(minutes=75)
    case.slurm.set_node_unreachable(queued["node_id"])
    case.service.tick()
    assert not notices(case, "expiring")
    case.slurm.set_node_unreachable(queued["node_id"], False)
    case.service.tick()
    case.service.tick()
    assert len(notices(case, "expiring")) == 1


def test_route2_activity_uses_authenticated_target(case, monkeypatch):
    node = case.config.nodes[0]
    node.agent_url = "http://testserver"
    node.agent_token_env = "LABRACK_TEST_AGENT"
    monkeypatch.setenv(node.agent_token_env, "test")
    app = create_node_agent_app(config=case.config, node_id=node.node_id,
                                hmac_secret="test", agent_token="test",
                                username_to_uid=lambda name: 1001 if name == "bob" else 0)
    active = case.grant(case.call("create", status=202))
    record = case.service._load(active["lease_id"])
    ts = record["submitted_at"]
    row = (f'{record["job_id"]}|bob|labrack-interactive|{ts}|RUNNING|{ts}'
           f'|1:30:00|None|{record["tag"]}')
    monkeypatch.setattr(lease, "_run", lambda argv: row)
    monkeypatch.setattr(lease, "read_activity", lambda *args: dict(
        cpu_usec=10, cgroup="1:2", detached=True, gpu_zero=True,
    ))
    with TestClient(app) as client:
        route = Route2SlurmAdapter(case.config, http_client=client)
        assert route.lease_activity(record)["activity"]["cpu_usec"] == 10
        with pytest.raises(AdapterError):
            route.lease_activity(dict(record, local_username="wrong"))
        monkeypatch.setenv(node.agent_token_env, "incorrect")
        with pytest.raises(AdapterError):
            route.lease_activity(record)
