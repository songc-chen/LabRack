"""Frozen C-01 lifecycle scenarios using the real store and a controlled scheduler."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest

from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.ports import AdapterError
from labrack.config import load_config
from labrack.models import RawSlurmNode
from labrack.services.leases import LeaseService
from labrack.store import OperationalStore


class Scenario:
    def __init__(self):
        self.now = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)
        self.config = load_config(Path(__file__).parents[1] / "config/fleet.example.yaml")
        self.store = OperationalStore(clock=self.clock)
        self.slurm = FakeSlurmAdapter([
            RawSlurmNode(
                node_id=n.node_id, gpus_total=n.gpu_count,
                cpus_total=n.allocatable_cpus, mem_total_gb=n.allocatable_mem_gb,
            )
            for n in self.config.nodes
        ], clock=self.clock)
        self.service = LeaseService(self.config, self.store, self.slurm, self.clock)

    def clock(self):
        return self.now

    def call(self, op, lease=None, *, actor="bob", key=None, status=200, **body):
        if op == "create":
            body = {"node_id": "node-1", "gpu_count": 1, "duration_minutes": 90, **body}
        elif op != "get":
            body["expected_version"] = lease["version"]
        code, result = self.service.execute(
            actor, actor == "alice", op, lease["lease_id"] if lease else None,
            body, None if op == "get" else (key or uuid4().hex),
        )
        assert code == status, result
        return result

    def grant(self, lease):
        self.slurm.start_job(
            lease["node_id"], lease["job_id"],
            allocated_gpu_indices=list(range(lease["gpu_count"])),
        )
        result = self.call("get", lease)
        assert result["state"] == "running"
        return result

    def decide(self, lease, **kwargs):
        return self.call(
            "decisions", lease, actor="alice", review_id=lease["review_id"],
            **{"decision": "approve", **kwargs},
        )


@pytest.fixture
def case():
    scenario = Scenario()
    yield scenario
    scenario.store.close()


@pytest.mark.parametrize("outcome", ["approve", "deny", "release"])
def test_review_closes_for_every_recipient(case, outcome):
    case.config.users[-1].is_admin = True
    request = case.call("create", duration_minutes=180, reason="Training", status=202)
    card = case.store.list_notifications("alice")[0]
    assert card.action_payload["data"]["owner_id"] == "bob"
    case.store.update_notification_status(card.message_id, status="read")
    assert case.store.list_notifications("carol")[0].status == "unread"
    if outcome == "release":
        case.call("release", request)
    elif outcome == "deny":
        case.decide(request, decision="deny", reason="Busy")
    else:
        case.decide(request, status=202)
    for user in ("alice", "carol"):
        note = case.store.list_notifications(user)[0]
        assert note.status == "acted" and note.acted_at
        assert case.service.review_history(user)[0]["outcome"] == (
            "closed" if outcome == "release" else outcome
        )
    assert not case.service.review_history("bob")


def test_delayed_delivery_and_startup_repair_preserve_new_pending_review(case, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(case.service, "deliver", lambda: None)
        first = case.call("create", duration_minutes=180, reason="Training", status=202)
        case.call("release", first)
    case.service.deliver()
    old = case.store.list_notifications("alice")[0]
    assert old.status == "acted"
    case.store.update_notification_status(old.message_id, status="unread")
    case.call("create", duration_minutes=180, reason="Retry", status=202)
    LeaseService(case.config, case.store, case.slurm, case.clock)
    assert case.store.get_notification(old.message_id).status == "acted"
    assert sum(n.status == "unread" for n in case.store.list_notifications("alice")) == 1


def test_reduced_grant_stays_priority_and_uses_actual_start(case):
    request = case.call("create", gpu_count=2, duration_minutes=240, reason="Demo", status=202)
    assert request["state"] == "awaiting_approval"
    assert not case.slurm.list_jobs("node-1")
    terms = dict(gpu_count=1, duration_minutes=90, earliest_start="2026-12-16T18:00:00+08:00")
    queued = case.decide(request, grant=terms, reason="Smaller grant", status=202)
    assert queued["qos"] == "priority" and queued["gpu_count"] == 1
    assert queued["wait_reason"] == "future_start" and queued["ends_at"] is None
    assert datetime.fromisoformat(queued["earliest_start"]) == case.now + timedelta(hours=1)
    with pytest.raises(AdapterError):
        case.slurm.start_job("node-1", queued["job_id"])
    case.now += timedelta(hours=2)
    active = case.grant(queued)
    assert datetime.fromisoformat(active["ends_at"]) == case.now + timedelta(minutes=90)
    pending = case.call("extensions", active, total_minutes=180, reason="Demo", status=202)
    assert pending["ends_at"] == active["ends_at"]
    extended = case.decide(pending, grant={"total_minutes": 150}, reason="Approved")
    assert extended["job_id"] == queued["job_id"] and extended["qos"] == "priority"
    assert datetime.fromisoformat(extended["ends_at"]) == case.now + timedelta(minutes=150)
    assert case.call("get", active)["version"] == extended["version"]


def test_cpu_only_extension_review_superseded_and_release_replay(case):
    queued = case.call("create", cpu_only=True, gpu_count=0, jupyter=False, status=202)
    assert queued["qos"] == "dev"
    active = case.grant(queued)
    direct = case.call("extensions", active, total_minutes=120)
    assert datetime.fromisoformat(direct["ends_at"]) == case.now + timedelta(minutes=120)
    assert case.call("release", active, status=409)["error_code"] == "STALE_VERSION"
    pending = case.call("extensions", direct, total_minutes=121, reason="Finishing", status=202)
    assert pending["ends_at"] == direct["ends_at"]
    assert case.decide(pending, status=422)["error_code"] == "LIMIT_EXCEEDED"
    case.now += timedelta(minutes=30)
    case.call("adjustments", pending, actor="alice", total_minutes=30, reason="Elapsed", status=422)
    adjusted = case.call("adjustments", pending, actor="alice", total_minutes=75, reason="Reduce")
    assert not adjusted.get("review_id")
    assert all(n.status == "acted" for n in case.store.list_notifications("alice")
               if n.category == "admin_request")
    assert [r["outcome"] for r in case.service.review_history("alice")] == ["closed"]
    case.decide(pending, status=409)
    for actor in ("alice", "carol"):
        assert case.call("release", adjusted, actor=actor, status=403)["error_code"] == "NOT_OWNER"
    release = case.call("release", adjusted, key="release")
    assert release["state"] == "released"
    replacement = case.call("create", status=202)
    assert case.call("release", adjusted, key="release") == release
    assert case.call("get", replacement)["state"] == "queued"


def test_contention_denial_and_expiry_close_review(case):
    active = case.grant(case.call("create", status=202))
    peer = case.call("create", actor="carol", status=202)
    pending = case.call("extensions", active, total_minutes=110, reason="More time", status=202)
    denied = case.decide(pending, decision="deny", reason="Peer waiting")
    assert denied["state"] == "running" and denied["ends_at"] == active["ends_at"]
    pending = case.call("extensions", denied, total_minutes=115, reason="Retry", status=202)
    case.now += timedelta(minutes=90)
    expired = case.call("get", pending)
    assert expired["state"] == "expired" and not expired.get("review_id")
    assert [r["outcome"] for r in case.service.review_history("alice")] == ["closed", "deny"]
    assert all(n.status == "acted" for n in case.store.list_notifications("alice")
               if n.category == "admin_request")
    case.decide(pending, status=409)
    assert case.call("get", peer, actor="carol")["state"] == "queued"


@pytest.mark.parametrize("gpu_count", [1, 2])
def test_simultaneous_creates_and_independent_nodes(case, gpu_count):
    barrier = Barrier(4)

    def request(index):
        barrier.wait()
        return case.service.execute("bob", False, "create", None, {
            "node_id": "node-1", "gpu_count": gpu_count, "duration_minutes": 120,
            "reason": "Concurrent request",
        }, str(index))

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(request, range(4)))
    assert sorted(code for code, _ in responses) == [202, 409, 409, 409]
    assert all(item["error_code"] == "LEASE_EXISTS" for code, item in responses if code == 409)
    first = next(item for code, item in responses if code == 202)
    assert len(case.slurm.list_jobs("node-1")) == int(gpu_count == 1)
    other = case.call("create", node_id="node-2", status=202)
    assert case.call("release", first)["state"] == "released"
    assert case.call("get", other)["state"] == "queued"


def test_limit_and_missing_evidence_cannot_open_the_slot(case):
    for terms in ({"duration_minutes": 0}, {"cpu_only": True, "gpu_count": 0, "duration_minutes": 1441}):
        assert case.call("create", status=422, reason="Long", **terms)["error_code"] == "LIMIT_EXCEEDED"
    review = case.call("create", duration_minutes=20160, reason="14-day project lease", status=202)
    queued = case.decide(review, status=202)
    assert queued["duration_minutes"] == 20160
    active = case.grant(queued)
    ext_req = case.call("extensions", active, total_minutes=43200, reason="Extend to 30 days", status=202)
    extended = case.decide(ext_req, reason="Approved 30d")
    assert extended["duration_minutes"] == 43200
    case.slurm.set_node_unreachable("node-1")
    assert case.call("get", extended)["stale"]
    case.call("release", extended, status=503)
    case.slurm.set_node_unreachable("node-1", False)
    assert case.call("create", status=409)["error_code"] == "LEASE_EXISTS"
    assert case.call("get", extended)["job_id"] == queued["job_id"]


def test_lost_receipt_recovery_and_recycled_job_id(case, monkeypatch):
    submit = case.slurm.lease_submit

    def lose_reply(record):
        submit(record)
        raise TimeoutError("Reply lost after scheduler acceptance")

    monkeypatch.setattr(case.slurm, "lease_submit", lose_reply)
    receipt = case.call("create", status=503, key="lost-reply")
    assert receipt["stale"]
    assert case.call("create", status=503, key="lost-reply") == receipt
    assert case.call("create", status=409)["error_code"] == "LEASE_EXISTS"
    assert len(case.slurm.list_jobs("node-1")) == 1
    restarted = LeaseService(case.config, case.store, case.slurm, case.clock)
    case.service = restarted
    queued = case.call("get", receipt)
    assert queued["state"] == "queued" and not queued["stale"]
    old_job = case.slurm.get_job("node-1", queued["job_id"])
    recycled = old_job.model_copy(update={"submitted_at": old_job.submitted_at + timedelta(seconds=1)})
    replacement = FakeSlurmAdapter(
        [case.slurm.get_node("node-1")], jobs=[recycled], clock=case.clock,
    )
    case.service = LeaseService(case.config, case.store, replacement, case.clock)
    failed = case.call("release", queued, status=503, key="recycled")
    assert case.call("release", queued, status=503, key="recycled") == failed
    assert case.call("get", queued)["stale"]
    assert replacement.get_job("node-1", queued["job_id"]).raw_state == "PENDING"


def test_private_review_replay_and_warning_deduplication(case):
    request = case.call("create", gpu_count=2, reason="Pair", key="submit", status=202)
    assert case.call("create", gpu_count=2, reason="Pair", key="submit", status=202) == request
    queued = case.decide(request, key="approve", status=202)
    active = case.grant(queued)
    assert case.decide(request, key="approve", status=202) == queued
    case.now += timedelta(minutes=75)
    case.service.tick()
    case.service.tick()
    assert len(case.slurm.list_jobs("node-1")) == 1
    assert len(case.store.list_notifications("alice")) == 1
    admin = case.store.list_notifications("alice")[0].action_payload
    assert admin["type"] == "lease.review_requested"
    assert admin["data"]["review_id"] == request["review_id"]
    assert not case.store.list_notifications("carol")
    messages = case.store.list_notifications("bob")
    assert sorted(m.action_payload["type"] for m in messages) == [
        "lease.decided", "lease.expiring", "lease.started",
    ]
    for message in messages:
        event = message.action_payload
        assert event["event_id"] and event["recipient_id"] == "bob"
        assert event["lease_id"] == active["lease_id"] and event["job_id"] == queued["job_id"]
    decisions = [a for a in case.store.list_audit_log() if a.actor_user_id == "alice"]
    assert len(decisions) == 1 and decisions[0].target_id == active["lease_id"]


def test_failed_time_update_is_private_and_does_not_move_deadline(case, monkeypatch):
    from labrack.adapters.lease import SchedulerFailure

    active = case.grant(case.call("create", status=202))
    stderr = "Invalid time limit\n"

    def fail_update(record, minutes):
        raise SchedulerFailure("scontrol update", 1, stderr, "SLURM_UPDATE_FAILED")

    monkeypatch.setattr(case.slurm, "lease_update", fail_update)
    failure = case.call("extensions", active, total_minutes=110, key="limit", status=502)
    assert failure["error_code"] == "SLURM_UPDATE_FAILED"
    assert failure["command"] == "scontrol update" and failure["exit_code"] == 1
    assert failure["raw_stderr"] == stderr
    assert case.call("extensions", active, total_minutes=110, key="limit", status=502) == failure
    assert case.call("get", active)["ends_at"] == active["ends_at"]
    assert case.call("extensions", active, actor="carol", total_minutes=110,
                     key="limit", status=403)["raw_stderr"] is None
    assert "Invalid time limit" not in str(case.store.list_audit_log())
    assert "Invalid time limit" not in str(case.store.list_notifications("bob"))


def test_cross_node_same_key_has_one_receipt(case):
    barrier = Barrier(2)

    def submit(node):
        barrier.wait()
        return case.service.execute("bob", False, "create", None, {
            "node_id": node, "gpu_count": 1, "duration_minutes": 90,
        }, "one-key")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ["node-1", "node-2"]))
    assert sorted(code for code, _ in results) == [202, 409]
    assert next(data for code, data in results if code == 409)["error_code"] == "KEY_REUSED"
    assert sum(len(case.slurm.list_jobs(n)) for n in ["node-1", "node-2"]) == 1


def test_idle_evidence_requires_continuous_samples(case):
    active = case.grant(case.call("create", status=202))

    def sample(detached=True, zero=True):
        case.service.sample_idle(
            active["lease_id"], job_id=active["job_id"], submitted_at=active["submitted_at"],
            detached=detached, zero_compute=zero,
        )
        case.now += timedelta(minutes=1)

    sample()
    case.now += timedelta(minutes=5)
    for _ in range(29):
        sample()
    sample(False)
    sample(zero=None)
    assert len(case.store.list_notifications("bob")) == 1
    for _ in range(33):
        sample()
    assert len(case.store.list_notifications("bob")) == 2
    assert case.call("get", active)["state"] == "running"


def test_legacy_history_has_no_lease_actions(case):
    case.store.append_audit_log(
        audit_id="H1", actor_user_id="alice", action="reservation_approved",
        node_id="node-1", target_id="prior",
    )
    code, result = case.service.execute(
        "alice", True, "release", "H1", {"expected_version": 42}, "legacy",
    )
    assert code == 409 and result["error_code"] == "HISTORICAL_READ_ONLY"


def test_priority_lease_is_tagged_even_without_scontrol(case):
    from labrack.adapters.slurm_route2 import Route2SlurmAdapter

    adapter = Route2SlurmAdapter(case.config)
    try:
        line = ("100|bob|main|priority|PENDING|Resources|4|4G|1:00:00|0:00|"
                "2026-12-16T09:00:00|N/A|0|5000|(null)|gpu:1|labrack:lease:L7")
        assert adapter._parse_squeue_line("node-1", line).lease_id == "L7"
    finally:
        adapter.close()


def test_racing_decisions_submit_once(case):
    lease = case.call("create", gpu_count=2, reason="Parallel", status=202)
    barrier = Barrier(2)

    def approve(key):
        barrier.wait()
        return case.service.execute("alice", True, "decisions", lease["lease_id"], {
            "decision": "approve", "review_id": lease["review_id"],
            "expected_version": lease["version"],
        }, key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(approve, ["first", "second"]))
    assert sorted(code for code, _ in results) == [202, 409]
    assert len(case.slurm.list_jobs("node-1")) == 1


def test_expiry_between_release_check_and_cancel(case, monkeypatch):
    active = case.grant(case.call("create", status=202))
    cancel = case.slurm.lease_cancel

    def delayed(record):
        case.now += timedelta(minutes=91)
        cancel(record)

    monkeypatch.setattr(case.slurm, "lease_cancel", delayed)
    result = case.call("release", active, key="race")
    assert result["state"] == "expired"
    assert case.call("release", active, key="race") == result
    assert sorted(m.action_payload["type"] for m in case.store.list_notifications("bob")) == [
        "lease.expired", "lease.started",
    ]
