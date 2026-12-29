"""Seam 1 black-box acceptance tests for Milestone 6 (#09 Exclusive Reservations & Admin Workspace)."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from labrack.adapters import (
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
)
from labrack.adapters.ports import AdapterError
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.api import create_app
from labrack.api.routers.admin import router as admin_router
from labrack.config import HelperConfig, UserIdentityConfig, load_config
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.services.patrol import PatrolService
from labrack.store import OperationalStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 10, 2, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    """Deterministic controllable UTC clock for reservation windows, patrol, and audits."""

    def __init__(self, current: datetime = INITIAL_NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _make_telemetry_snapshots(
    clock: MutableClock,
    *,
    busy_gpus_by_node: Optional[Dict[str, Dict[int, int]]] = None,
) -> List[RawNodeTelemetry]:
    busy_map = busy_gpus_by_node or {}
    specs = [
        ("node-1", 2, "RTX 4090", 24.0, 450.0, 451.0),
        ("node-2", 3, "RTX 6000 Ada", 48.0, 300.0, 515.0),
        ("node-3", 4, "RTX 6000D", 86.0, 600.0, 257.0),
    ]
    snapshots: List[RawNodeTelemetry] = []
    for node_id, count, model, vram, power_lim, mem_total in specs:
        node_busy = busy_map.get(node_id, {})
        gpus: List[RawGpuTelemetry] = []
        for idx in range(count):
            pid = node_busy.get(idx)
            gpus.append(
                RawGpuTelemetry(
                    index=idx,
                    model=model,
                    compute_utilization_pct=78.0 if pid is not None else 0.0,
                    memory_controller_pct=45.0 if pid is not None else 0.0,
                    vram_used_gb=16.0 if pid is not None else 0.2,
                    vram_total_gb=vram,
                    power_watts=power_lim * 0.75 if pid is not None else 25.0,
                    power_limit_watts=power_lim,
                    active_pids=[pid] if pid is not None else [],
                )
            )
        snapshots.append(
            RawNodeTelemetry(
                node_id=node_id,
                sampled_at=clock.current - timedelta(seconds=5),
                cpu_observed_pct=20.0,
                mem_observed_used_gb=40.0,
                mem_total_gb=mem_total,
                gpus=gpus,
            )
        )
    return snapshots


def _build_m6_harness(
    *,
    extra_users: Optional[List[UserIdentityConfig]] = None,
    jobs: Optional[List[RawSlurmJob]] = None,
):
    clock = MutableClock()
    config: HelperConfig = load_config(EXAMPLE_CONFIG_PATH)
    if extra_users:
        config = config.model_copy(update={"users": [*config.users, *extra_users]})

    all_jobs = list(jobs or [])
    allocated_states = {"RUNNING", "CF", "CONFIGURING", "CG", "COMPLETING", "SUSPENDED"}

    def _node_stats(node_id: str):
        running = [
            j
            for j in all_jobs
            if j.node_id == node_id
            and j.raw_state.strip().upper().split("+")[0] in allocated_states
        ]
        return (
            sum(j.gpu_count for j in running),
            sum(j.cpus for j in running),
            sum(j.mem_gb for j in running),
            {
                idx: int(j.job_id) if j.job_id.isdigit() else 999
                for j in running
                for idx in j.allocated_gpu_indices
            },
        )

    n1_gpus, n1_cpus, n1_mem, n1_busy = _node_stats("node-1")
    n2_gpus, n2_cpus, n2_mem, n2_busy = _node_stats("node-2")
    n3_gpus, n3_cpus, n3_mem, n3_busy = _node_stats("node-3")

    slurm = FakeSlurmAdapter(
        nodes=[
            RawSlurmNode(
                node_id="node-1",
                slurm_state="mixed" if n1_gpus else "idle",
                cpus_total=44,
                cpus_allocated=n1_cpus,
                mem_total_gb=400,
                mem_allocated_gb=n1_mem,
                gpus_total=2,
                gpus_allocated=n1_gpus,
            ),
            RawSlurmNode(
                node_id="node-2",
                slurm_state="mixed" if n2_gpus else "idle",
                cpus_total=30,
                cpus_allocated=n2_cpus,
                mem_total_gb=480,
                mem_allocated_gb=n2_mem,
                gpus_total=3,
                gpus_allocated=n2_gpus,
            ),
            RawSlurmNode(
                node_id="node-3",
                slurm_state="mixed" if n3_gpus else "idle",
                cpus_total=120,
                cpus_allocated=n3_cpus,
                mem_total_gb=232,
                mem_allocated_gb=n3_mem,
                gpus_total=4,
                gpus_allocated=n3_gpus,
            ),
        ],
        jobs=all_jobs,
        allow_all_paths=True,
        clock=clock,
    )

    telemetry = FakeTelemetryAdapter(
        snapshots=_make_telemetry_snapshots(
            clock,
            busy_gpus_by_node={
                "node-1": n1_busy,
                "node-2": n2_busy,
                "node-3": n3_busy,
            },
        )
    )
    notifier = InMemoryPrivateNotifier()
    store = OperationalStore(sqlite_path=None, clock=clock)

    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        store=store,
        clock=clock,
        static_dir=None,
    )
    app.include_router(admin_router, prefix="/api/v1")
    app.include_router(admin_router, prefix="/api")

    client = TestClient(app)
    return client, app, slurm, telemetry, notifier, store, clock


_NONCE_COUNTER = 0


def _mint_token(
    client: TestClient,
    clock: MutableClock,
    *,
    node_id: str,
    local_username: str,
    scope: str = "cli",
) -> str:
    global _NONCE_COUNTER
    _NONCE_COUNTER += 1
    nonce = f"m6-nonce-{_NONCE_COUNTER}"
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id=node_id,
        local_username=local_username,
        nonce=nonce,
        issued_at=clock.current,
        uid=1001,
    )
    resp = client.post(
        "/api/v1/auth/tokens",
        json={
            "scope": scope,
            "label": f"{local_username}-{scope}",
            "assertion": {
                "node_id": node_id,
                "local_username": local_username,
                "uid": 1001,
                "issued_at": clock.current.isoformat(),
                "nonce": nonce,
                "proof": proof,
                "mechanism": "so_peercred",
            },
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


def _auth(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _refresh_telemetry(
    telemetry: FakeTelemetryAdapter,
    clock: MutableClock,
    *,
    busy_gpus_by_node: Optional[Dict[str, Dict[int, int]]] = None,
) -> None:
    for snap in _make_telemetry_snapshots(clock, busy_gpus_by_node=busy_gpus_by_node):
        telemetry.put_snapshot(snap)


# ---------------------------------------------------------------------------
# 1. Exclusive Reservation Request Validation & Bounds
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 2. Strict Admin-Only & Non-Agent Authorization Gating
# ---------------------------------------------------------------------------


def test_admin_endpoints_reject_non_admins_and_admin_agent_tokens_with_403() -> None:
    client, _, _, _, _, _, clock = _build_m6_harness(
        jobs=[
            RawSlurmJob(
                job_id="101",
                node_id="node-1",
                local_username="bob",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                cpus=22,
                mem_gb=200,
                walltime_limit_minutes=720,
                elapsed_minutes=10,
                submitted_at=INITIAL_NOW - timedelta(minutes=20),
                started_at=INITIAL_NOW - timedelta(minutes=10),
            )
        ]
    )

    alice_cli = _mint_token(client, clock, node_id="node-1", local_username="alice_w1", scope="cli")
    alice_agent = _mint_token(client, clock, node_id="node-1", local_username="alice_w1", scope="agent")
    bob_cli = _mint_token(client, clock, node_id="node-1", local_username="bob", scope="cli")

    # Bob creates a pending walltime request for his running job #101
    req_resp = client.post(
        "/api/v1/requests/priority",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "job_id": "101",
            "requested_walltime_minutes": 1440,
            "reason": "Test gating",
        },
    )
    assert req_resp.status_code == 200, req_resp.text
    request_id = req_resp.json()["request_id"]

    # Admin's own agent-scoped token must ALSO be rejected on /requests/* and /admin/*
    agent_req = client.post(
        "/api/v1/requests/priority",
        headers=_auth(alice_agent),
        json={
            "node_id": "node-1",
            "job_id": "101",
            "requested_walltime_minutes": 1440,
            "reason": "Agent attempt",
        },
    )
    assert agent_req.status_code == 403

    admin_calls = [
        ("GET", "/api/v1/admin/inbox", None),
        ("POST", f"/api/v1/admin/requests/{request_id}/approve", {}),
        ("POST", f"/api/v1/admin/requests/{request_id}/decline", {"note": "nope"}),
        ("POST", "/api/v1/admin/nodes/node-1/drain", {"reason": "maint"}),
        ("POST", "/api/v1/admin/nodes/node-1/resume", None),
        ("POST", "/api/v1/admin/jobs/node-1/101/terminate", {"confirm": True, "reason": "hang"}),
        ("GET", "/api/v1/admin/audit", None),
    ]

    for method, path, body in admin_calls:
        # Unauthenticated -> 401
        r_unauth = client.request(method, path, json=body)
        assert r_unauth.status_code == 401, f"{method} {path} unauth={r_unauth.status_code}"

        # Regular user -> 403
        r_bob = client.request(method, path, headers=_auth(bob_cli), json=body)
        assert r_bob.status_code == 403, f"{method} {path} bob={r_bob.status_code}"

        # Admin's agent-scoped token -> 403
        r_agent = client.request(method, path, headers=_auth(alice_agent), json=body)
        assert r_agent.status_code == 403, f"{method} {path} alice_agent={r_agent.status_code}"

    # Real admin CLI token succeeds on GET /admin/inbox
    r_alice = client.get("/api/v1/admin/inbox", headers=_auth(alice_cli))
    assert r_alice.status_code == 200


# ---------------------------------------------------------------------------
# 3. Admin Inbox, Drain Preview & Non-Preemptive Reservation Approval
# ---------------------------------------------------------------------------


def test_admin_inbox_drain_preview_privacy_and_estimation() -> None:
    running_job = RawSlurmJob(
        job_id="301",
        node_id="node-3",
        local_username="bob",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=30,
        mem_gb=58,
        walltime_limit_minutes=300,
        elapsed_minutes=60,
        submitted_at=INITIAL_NOW - timedelta(hours=2),
        started_at=INITIAL_NOW - timedelta(hours=1),
        command="python secret_train.py --token xyz",
        work_dir="/home/bob/secret_repo",
    )
    client, _, _, _, _, _, clock = _build_m6_harness(jobs=[running_job])
    alice_cli = _mint_token(client, clock, node_id="node-3", local_username="alice")

    inbox_resp = client.get("/api/v1/admin/inbox", headers=_auth(alice_cli))
    assert inbox_resp.status_code == 200
    inbox_data = inbox_resp.json()
    n3_preview = next(p for p in inbox_data["drain_previews"] if p["node_id"] == "node-3")
    assert n3_preview["gpu_count"] == 4
    assert len(n3_preview["running_jobs"]) == 1
    assert n3_preview["running_jobs"][0]["job_id"] == "301"
    assert n3_preview["estimated_drain_minutes"] == 240
    assert "secret_train.py" not in inbox_resp.text
    assert "/home/bob/secret_repo" not in inbox_resp.text


# ---------------------------------------------------------------------------
# 4. Priority QOS, Extended Walltime (long QOS) & Decline Path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state, minutes, qos, expected_calls",
    [
        ("RUNNING", 1440, None, ["time"]),
        ("RUNNING", 10080, "long", ["time"]),
        ("PENDING", 4320, "long", ["time"]),
        ("PENDING", 4321, None, ["long", "time"]),
        ("STARTS", 5760, "long", ["time"]),
        ("STARTS", 1440, "priority", []),
    ],
)
def test_batch_walltime_uses_state_at_approval(monkeypatch, state, minutes, qos, expected_calls):
    job = RawSlurmJob(
        node_id="node-1", job_id="101", local_username="bob", qos="normal",
        raw_state="PENDING" if state == "STARTS" else state,
        gpu_count=1, cpus=8, mem_gb=32, walltime_limit_minutes=720,
        submitted_at=INITIAL_NOW,
    )
    client, _, slurm, _, _, _, clock = _build_m6_harness(jobs=[job])
    owner = _mint_token(client, clock, node_id="node-1", local_username="bob")
    admin = _mint_token(client, clock, node_id="node-1", local_username="alice_w1")
    calls = []
    update_time = slurm.update_job_walltime
    update_qos = slurm.update_job_qos

    def record_time(node, job_id, limit):
        calls.append("time")
        update_time(node, job_id, limit)

    def record_qos(node, job_id, target):
        calls.append(target)
        update_qos(node, job_id, target)

    monkeypatch.setattr(slurm, "update_job_walltime", record_time)
    monkeypatch.setattr(slurm, "update_job_qos", record_qos)
    payload = {
        "node_id": "node-1", "job_id": "101", "reason": "Finish training",
        "requested_walltime_minutes": minutes,
    }
    if qos:
        payload["requested_qos"] = qos
    response = client.post("/api/v1/requests/priority", headers=_auth(owner), json=payload)
    assert response.status_code == 200, response.text
    request = response.json()
    if qos != "priority":
        assert request["kind"] == "walltime"
        assert request["requested_qos"] is None
    if state == "STARTS":
        slurm.start_job("node-1", "101", allocated_gpu_indices=[0])
    approval = client.post(
        f"/api/v1/admin/requests/{request['request_id']}/approve",
        headers=_auth(admin), json={},
    )
    assert approval.status_code == (200 if expected_calls else 409), approval.text
    assert calls == expected_calls
    updated = slurm.get_job("node-1", "101")
    assert updated.walltime_limit_minutes == (minutes if expected_calls else 720)
    assert updated.qos == ("long" if "long" in expected_calls else "normal")


def test_legacy_walltime_record_survives_store_upgrade(tmp_path):
    path = str(tmp_path / "requests.db")
    OperationalStore(path).close()
    db = sqlite3.connect(path)
    with db:
        db.execute("ALTER TABLE admin_requests DROP COLUMN original_walltime_minutes")
        db.execute(
            """INSERT INTO admin_requests
               (request_id, kind, requester_user_id, node_id, job_id, requested_walltime_minutes,
                collaborators_json, reason, status, created_at)
               VALUES ('old', 'walltime', 'bob', 'node-1', '101', 1440, '[]', 'Keep', 'pending', ?)""",
            (INITIAL_NOW.isoformat(),),
        )
    db.close()
    for _ in range(2):
        store = OperationalStore(path)
        record = store.get_admin_request("old")
        assert record.original_walltime_minutes is None
        assert record.requested_walltime_minutes == 1440
        assert record.status == "pending"
        store.close()


@pytest.mark.parametrize("state", ["RUNNING", "PENDING"])
def test_incremental_walltime_retries_and_repeated_approval(state):
    job = RawSlurmJob(
        node_id="node-1", job_id="101", local_username="bob", qos="long",
        raw_state=state, walltime_limit_minutes=10000, submitted_at=INITIAL_NOW,
    )
    client, app, slurm, _, _, store, clock = _build_m6_harness(jobs=[job])
    owner = _mint_token(client, clock, node_id="node-1", local_username="bob")
    admin = _mint_token(client, clock, node_id="node-1", local_username="alice_w1")

    def submit(base, extra, **fields):
        return client.post(
            "/api/v1/requests/priority", headers=_auth(owner),
            json={"node_id": "node-1", "job_id": "101", "expected_walltime_minutes": base,
                  "additional_minutes": extra, **fields},
        )

    def approve(request_id):
        return client.post(
            f"/api/v1/admin/requests/{request_id}/approve", headers=_auth(admin), json={},
        )

    for invalid in (0, -1, 1.5, True, None):
        assert submit(10000, invalid).status_code == 422
    assert submit(10000, 10, requested_walltime_minutes=11000).status_code == 422
    assert submit(10000, 10, requested_qos="priority").status_code == 422
    assert submit(9999, 60).status_code == 409
    assert client.post("/api/v1/requests/priority", headers=_auth(owner), json={
        "node_id": "node-1", "job_id": "101", "requested_qos": "priority",
    }).status_code == 400
    assert store.list_admin_requests() == []
    first = submit(10000, 10080).json()
    assert first["original_walltime_minutes"] == 10000
    assert first["requested_walltime_minutes"] == 20080
    assert first["reason"] == ""
    assert submit(10000, 10080, reason="  ").json() == first
    assert len(store.list_admin_requests()) == 1
    competing = submit(10000, 11000).json()
    assert approve(first["request_id"]).status_code == 200
    assert approve(first["request_id"]).status_code == 409
    assert approve(competing["request_id"]).status_code == 409
    assert submit(10000, 10080).status_code == 409
    assert slurm.get_job("node-1", "101").walltime_limit_minutes == 20080
    second = submit(20080, 90, reason=" One more epoch ").json()
    app.state.config.policy.long_qos_max_walltime_minutes = 20100
    assert approve(second["request_id"]).status_code == 400
    assert submit(20080, 30).status_code == 400
    app.state.config.policy.long_qos_max_walltime_minutes = None
    result = approve(second["request_id"]).json()
    assert result["reason"] == "One more epoch"
    assert result["requested_walltime_minutes"] == 20170
    assert slurm.get_job("node-1", "101").walltime_limit_minutes == 20170
    assert len([a for a in store.list_audit_log() if a.action == "walltime_request_approved"]) == 2
    inbox = client.get("/api/v1/inbox", headers=_auth(owner)).json()["messages"]
    assert any("+1h30m" in msg["body"] and "14d10m" in msg["body"] for msg in inbox)


@pytest.mark.parametrize("failure", ["decline", "expired", "owner", "scheduler"])
def test_unapplied_extensions_leave_the_limit_untouched(monkeypatch, failure):
    job = RawSlurmJob(
        node_id="node-1", job_id="101", local_username="bob", qos="long",
        raw_state="RUNNING", walltime_limit_minutes=720, submitted_at=INITIAL_NOW,
    )
    client, _, slurm, _, _, store, clock = _build_m6_harness(jobs=[job])
    owner = _mint_token(client, clock, node_id="node-1", local_username="bob")
    admin = _mint_token(client, clock, node_id="node-1", local_username="alice_w1")
    payload = {"node_id": "node-1", "job_id": "101", "expected_walltime_minutes": 720,
               "additional_minutes": 90}
    request_id = client.post(
        "/api/v1/requests/priority", headers=_auth(owner), json=payload,
    ).json()["request_id"]
    if failure in {"expired", "owner"}:
        changes = {"raw_state": "TIMEOUT"} if failure == "expired" else {"local_username": "alice_w1"}
        monkeypatch.setattr(slurm, "get_job", lambda *_: job.model_copy(update=changes))

    def reject(*args):
        assert failure == "scheduler"
        raise AdapterError("Scheduler refused the time change")

    monkeypatch.setattr(slurm, "update_job_walltime", reject)
    action = "decline" if failure == "decline" else "approve"
    result = client.post(
        f"/api/v1/admin/requests/{request_id}/{action}", headers=_auth(admin), json={},
    )
    assert result.status_code == {"decline": 200, "scheduler": 400}.get(failure, 409)
    expected = "declined" if action == "decline" else "pending"
    assert store.get_admin_request(request_id).status == expected
    assert not any(a.action == "walltime_request_approved" for a in store.list_audit_log())
    assert slurm.get_job("node-1", "101").walltime_limit_minutes == 720


@pytest.mark.parametrize("limit", ["UNLIMITED", "N/A", "INVALID", ""])
def test_extension_never_uses_placeholder_limits(monkeypatch, limit):
    adapter = Route2SlurmAdapter(load_config(EXAMPLE_CONFIG_PATH), clock=lambda: INITIAL_NOW)

    def parse(value):
        detail, _ = adapter._parse_scontrol_job_line_with_presence(
            "node-1", f"JobId=101 UserId=bob(1000) JobState=RUNNING QOS=long TresPerNode=gres/gpu:1 TimeLimit={value}",
        )
        summary = adapter._parse_squeue_line(
            "node-1", f"101|bob|main|long|RUNNING|None|1|1G|{value}|01:00:00|N/A|N/A",
        )
        assert summary.walltime_limit_is_finite == detail.walltime_limit_is_finite
        return detail

    try:
        finite = parse("7-00:00:00")
        unknown = parse(limit)
    finally:
        adapter.close()
    assert finite.walltime_limit_is_finite and not unknown.walltime_limit_is_finite
    client, _, slurm, _, _, store, clock = _build_m6_harness(jobs=[finite])
    owner = _mint_token(client, clock, node_id="node-1", local_username="bob")
    admin = _mint_token(client, clock, node_id="node-1", local_username="alice_w1")
    payload = {"node_id": "node-1", "job_id": "101", "expected_walltime_minutes": 10080,
               "additional_minutes": 60}
    request = client.post("/api/v1/requests/priority", headers=_auth(owner), json=payload).json()
    assert request.get("requested_walltime_minutes") == 10140, request
    monkeypatch.setattr(slurm, "get_job", lambda *_: unknown)
    payload["expected_walltime_minutes"] = unknown.walltime_limit_minutes
    assert client.post("/api/v1/requests/priority", headers=_auth(owner), json=payload).status_code == 400
    result = client.post(
        f"/api/v1/admin/requests/{request['request_id']}/approve", headers=_auth(admin), json={},
    )
    assert result.status_code == 409
    assert store.get_admin_request(request["request_id"]).status == "pending"


@pytest.mark.parametrize("qos,legacy", [(None, False), ("priority", False), (None, True)])
def test_queued_total_cannot_overwrite_a_later_approved_increase(qos, legacy):
    job = RawSlurmJob(
        node_id="node-1", job_id="101", local_username="bob", raw_state="PENDING",
        walltime_limit_minutes=60, submitted_at=INITIAL_NOW,
    )
    client, _, slurm, _, _, store, clock = _build_m6_harness(jobs=[job])
    owner = _mint_token(client, clock, node_id="node-1", local_username="bob")
    admin = _mint_token(client, clock, node_id="node-1", local_username="alice_w1")

    def submit(**fields):
        return client.post("/api/v1/requests/priority", headers=_auth(owner), json={
            "node_id": "node-1", "job_id": "101", "reason": "Finish training", **fields,
        }).json()["request_id"]

    def approve(request_id):
        return client.post(
            f"/api/v1/admin/requests/{request_id}/approve", headers=_auth(admin), json={},
        ).status_code

    old = submit(requested_walltime_minutes=120, requested_qos=qos)
    if legacy:
        record = store.get_admin_request(old)
        old = "before-migration"
        store.create_admin_request(replace(record, request_id=old, original_walltime_minutes=None))
    assert approve(submit(expected_walltime_minutes=60, additional_minutes=120)) == 200
    assert approve(old) == 409
    updated = slurm.get_job("node-1", "101")
    assert updated.walltime_limit_minutes == 180
    assert updated.qos != "priority"


def test_running_walltime_rejects_reductions_and_reversed_approvals(monkeypatch):
    job = RawSlurmJob(
        node_id="node-1", job_id="101", local_username="bob", qos="normal",
        raw_state="RUNNING", gpu_count=1, cpus=8, mem_gb=32,
        walltime_limit_minutes=720, submitted_at=INITIAL_NOW,
    )
    client, _, slurm, _, _, store, clock = _build_m6_harness(jobs=[job])
    owner = _mint_token(client, clock, node_id="node-1", local_username="bob")
    admin = _mint_token(client, clock, node_id="node-1", local_username="alice_w1")
    updates = []
    update_time = slurm.update_job_walltime

    def record_time(node, job_id, minutes):
        updates.append(minutes)
        update_time(node, job_id, minutes)

    monkeypatch.setattr(slurm, "update_job_walltime", record_time)
    monkeypatch.setattr(slurm, "update_job_qos", lambda *_: pytest.fail("Running QOS update"))

    def submit(minutes):
        return client.post(
            "/api/v1/requests/priority", headers=_auth(owner),
            json={"node_id": "node-1", "job_id": "101", "reason": "Finish training",
                  "requested_walltime_minutes": minutes},
        )

    def approve(request_id):
        return client.post(
            f"/api/v1/admin/requests/{request_id}/approve", headers=_auth(admin), json={},
        )

    initial = submit(1440)
    assert initial.status_code == 200, initial.text
    older = initial.json()["request_id"]
    newer = submit(2880).json()["request_id"]
    assert approve(newer).status_code == 200
    stale = approve(older)
    assert updates == [2880]
    assert stale.status_code == 409
    assert "2880" in stale.json()["detail"]
    assert slurm.get_job("node-1", "101").walltime_limit_minutes == 2880
    assert store.get_admin_request(older).status == "pending"
    assert store.get_admin_request(newer).status == "approved"
    approvals = [row for row in store.list_audit_log() if row.action == "walltime_request_approved"]
    assert len(approvals) == 1
    for minutes in (1440, 2880):
        invalid = submit(minutes)
        assert invalid.status_code == 400
        assert "2880" in invalid.json()["detail"]


def test_priority_qos_and_extended_walltime_long_qos_approval_and_decline() -> None:
    jobs = [
        RawSlurmJob(
            job_id="101",
            node_id="node-1",
            local_username="bob",
            qos="normal",
            raw_state="PENDING",
            raw_reason="Priority",
            gpu_count=1,
            cpus=22,
            mem_gb=200,
            walltime_limit_minutes=720,
            submitted_at=INITIAL_NOW - timedelta(minutes=30),
            priority=1000,
        ),
        RawSlurmJob(
            job_id="102",
            node_id="node-1",
            local_username="carol",
            qos="normal",
            raw_state="PENDING",
            raw_reason="Priority",
            gpu_count=1,
            cpus=22,
            mem_gb=200,
            walltime_limit_minutes=720,
            submitted_at=INITIAL_NOW - timedelta(minutes=25),
            priority=1200,
        ),
        RawSlurmJob(
            job_id="103",
            node_id="node-1",
            local_username="bob",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=1,
            allocated_gpu_indices=[0],
            cpus=22,
            mem_gb=200,
            walltime_limit_minutes=1440,
            elapsed_minutes=120,
            submitted_at=INITIAL_NOW - timedelta(hours=3),
            started_at=INITIAL_NOW - timedelta(hours=2),
            priority=1000,
        ),
    ]
    client, _, slurm, _, _, _, clock = _build_m6_harness(jobs=jobs)

    alice_cli = _mint_token(client, clock, node_id="node-1", local_username="alice_w1")
    bob_cli = _mint_token(client, clock, node_id="node-1", local_username="bob")
    carol_cli = _mint_token(client, clock, node_id="node-1", local_username="carol")

    # Cross-user priority request rejected with 403
    cross_req = client.post(
        "/api/v1/requests/priority",
        headers=_auth(carol_cli),
        json={
            "node_id": "node-1",
            "job_id": "101",
            "requested_qos": "priority",
            "reason": "Not my job",
        },
    )
    assert cross_req.status_code == 403

    # Priority QOS request on a RUNNING job is rejected (400)
    running_prio = client.post(
        "/api/v1/requests/priority",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "job_id": "103",
            "requested_qos": "priority",
            "reason": "Already running",
        },
    )
    assert running_prio.status_code == 400

    # Walltime < 1m rejected (400), while > 7 days (e.g. 30d = 43200m) is allowed when unbounded
    invalid_zero = client.post(
        "/api/v1/requests/priority",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "job_id": "101",
            "requested_qos": "long",
            "requested_walltime_minutes": 0,
            "reason": "Zero minutes",
        },
    )
    assert invalid_zero.status_code in (400, 422)

    long_30d = client.post(
        "/api/v1/requests/priority",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "job_id": "101",
            "requested_qos": "long",
            "requested_walltime_minutes": 43200,
            "reason": "30-day long project run",
        },
    )
    assert long_30d.status_code == 200, long_30d.text
    approve_30d = client.post(
        f"/api/v1/admin/requests/{long_30d.json()['request_id']}/approve",
        headers=_auth(alice_cli),
        json={"note": "Approved 30d run"},
    )
    assert approve_30d.status_code == 200, approve_30d.text
    job_101_30d = slurm.get_job("node-1", "101")
    assert job_101_30d is not None
    assert job_101_30d.qos == "long"
    assert job_101_30d.walltime_limit_minutes == 43200

    # Optional explicit integer PolicyConfig cap is still enforced when configured
    capped_client, _, _, _, _, _, capped_clock = _build_m6_harness(jobs=jobs)
    capped_client.app.state.config.policy.long_qos_max_walltime_minutes = 10080
    capped_bob = _mint_token(capped_client, capped_clock, node_id="node-1", local_username="bob")
    capped_reject = capped_client.post(
        "/api/v1/requests/priority",
        headers=_auth(capped_bob),
        json={
            "node_id": "node-1",
            "job_id": "101",
            "requested_qos": "long",
            "requested_walltime_minutes": 10081,
            "reason": "Exceeds explicit cap",
        },
    )
    assert capped_reject.status_code == 400

    # 1) Extended Walltime (>72h = 5760m = 4 days) on pending job 101 -> promotes to 'long' QOS (Priority=1000 tier, NOT 5000!)
    long_req = client.post(
        "/api/v1/requests/priority",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "job_id": "101",
            "requested_qos": "long",
            "requested_walltime_minutes": 5760,
            "reason": "4-day pretraining run",
        },
    )
    assert long_req.status_code == 200, long_req.text
    long_req_data = long_req.json()
    assert long_req_data["kind"] == "walltime"
    long_req_id = long_req_data["request_id"]

    long_app = client.post(
        f"/api/v1/admin/requests/{long_req_id}/approve",
        headers=_auth(alice_cli),
        json={"note": "OK for 4d run"},
    )
    assert long_app.status_code == 200, long_app.text
    assert long_app.json()["status"] == "approved"

    job_101 = slurm.get_job("node-1", "101")
    assert job_101 is not None
    assert job_101.qos == "long"
    assert job_101.walltime_limit_minutes == 5760
    assert job_101.priority == 1000  # long QOS stays at 1000 tier, behind carol's 1200!

    # Verify via public job detail seam
    detail_101 = client.get("/api/v1/jobs/node-1/101").json()
    assert detail_101["job"]["qos"] == "long"
    assert detail_101["job"]["walltime_limit_minutes"] == 5760
    assert detail_101["raw_slurm"]["priority"] == 1000

    # 2) Priority QOS request on job 101 -> promotes to 'priority' (Priority=5000 tier)
    prio_req = client.post(
        "/api/v1/requests/priority",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "job_id": "101",
            "requested_qos": "priority",
            "requested_walltime_minutes": 2880,
            "reason": "Urgent demo deadline",
        },
    )
    assert prio_req.status_code == 200
    assert prio_req.json()["kind"] == "priority"

    prio_app = client.post(
        f"/api/v1/admin/requests/{prio_req.json()['request_id']}/approve",
        headers=_auth(alice_cli),
        json={"note": "Demo approved"},
    )
    assert prio_app.status_code == 200
    job_101_after = slurm.get_job("node-1", "101")
    assert job_101_after is not None
    assert job_101_after.qos == "priority"
    assert job_101_after.priority == 5000
    assert job_101_after.walltime_limit_minutes == 2880

    # Queue now orders job 101 ahead of carol's job 102
    queue_jobs = client.get("/api/v1/queue?node_id=node-1&state=pending").json()["jobs"]
    assert [j["job_id"] for j in queue_jobs] == ["101", "102"]

    # 3) Decline path for Carol's priority request notifies Carol 1-to-1 and logs audit
    carol_req = client.post(
        "/api/v1/requests/priority",
        headers=_auth(carol_cli),
        json={
            "node_id": "node-1",
            "job_id": "102",
            "requested_qos": "priority",
            "reason": "Would like faster run",
        },
    )
    assert carol_req.status_code == 200
    carol_req_id = carol_req.json()["request_id"]

    decline_resp = client.post(
        f"/api/v1/admin/requests/{carol_req_id}/decline",
        headers=_auth(alice_cli),
        json={"note": "Please use normal queue"},
    )
    assert decline_resp.status_code == 200
    assert decline_resp.json()["status"] == "declined"
    assert decline_resp.json()["review_note"] == "Please use normal queue"

    inbox = client.get("/api/v1/inbox", headers=_auth(alice_cli)).json()
    reviews = [m for m in inbox["messages"] if m["category"] == "admin_request"]
    assert {long_req_id, carol_req_id} <= {m["action_payload"]["request_id"] for m in reviews}
    assert all(m["status"] == "acted" and m["acted_at"] for m in reviews)
    assert inbox["unread_count"] == 0

    # Slurm job 102 remained normal & priority 1200
    job_102 = slurm.get_job("node-1", "102")
    assert job_102 is not None
    assert job_102.qos == "normal"
    assert job_102.priority == 1200

    # Carol receives 1-to-1 decline notification; Bob does not receive Carol's decline
    carol_inbox = client.get("/api/v1/inbox", headers=_auth(carol_cli)).json()["messages"]
    bob_inbox = client.get("/api/v1/inbox", headers=_auth(bob_cli)).json()["messages"]
    assert any(
        m["category"] == "admin_decision"
        and m["action_payload"].get("request_id") == carol_req_id
        and m["action_payload"].get("decision") == "declined"
        for m in carol_inbox
    )
    assert not any(
        m["action_payload"].get("request_id") == carol_req_id for m in bob_inbox
    )

    audit = client.get("/api/v1/admin/audit", headers=_auth(alice_cli)).json()
    actions = [e["action"] for e in audit["entries"]]
    assert "walltime_request_approved" in actions
    assert "priority_request_approved" in actions
    assert "priority_request_declined" in actions


# ---------------------------------------------------------------------------
# 5. Early Release & 6h Unused Reservation Nudge Integration
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 6. Gentle Drain / Resume & Audited Emergency Termination
# ---------------------------------------------------------------------------


def test_gentle_drain_resume_and_audited_emergency_termination() -> None:
    running_job = RawSlurmJob(
        job_id="101",
        node_id="node-1",
        local_username="bob",
        qos="normal",
        raw_state="RUNNING",
        gpu_count=1,
        allocated_gpu_indices=[0],
        cpus=22,
        mem_gb=200,
        walltime_limit_minutes=720,
        elapsed_minutes=30,
        submitted_at=INITIAL_NOW - timedelta(hours=1),
        started_at=INITIAL_NOW - timedelta(minutes=30),
    )
    client, _, slurm, _, _, _, clock = _build_m6_harness(jobs=[running_job])

    alice_cli = _mint_token(client, clock, node_id="node-1", local_username="alice_w1")
    bob_cli = _mint_token(client, clock, node_id="node-1", local_username="bob")
    carol_cli = _mint_token(client, clock, node_id="node-1", local_username="carol")

    # Drain requires non-empty reason
    bad_drain = client.post(
        "/api/v1/admin/nodes/node-1/drain",
        headers=_auth(alice_cli),
        json={"reason": "   "},
    )
    assert bad_drain.status_code in (400, 422)

    # Gentle drain transitions node-1 to draining WITHOUT killing running job 101
    drain_resp = client.post(
        "/api/v1/admin/nodes/node-1/drain",
        headers=_auth(alice_cli),
        json={"reason": "Driver upgrade scheduled"},
    )
    assert drain_resp.status_code == 200, drain_resp.text
    assert drain_resp.json()["slurm_state"] == "draining"
    assert drain_resp.json()["reason"] == "Driver upgrade scheduled"

    # Job 101 is still RUNNING, and node-1 blocks new free GPUs while remaining online
    assert slurm.get_job("node-1", "101").raw_state == "RUNNING"
    node_draining = client.get("/api/v1/nodes/node-1").json()
    assert node_draining["health"] == "online"
    assert node_draining["free_gpu_count"] == 0
    assert node_draining["busy_gpu_count"] == 1

    # Resume node-1 back to mixed and restores free GPU 1
    clock.advance(seconds=1)
    resume_resp = client.post(
        "/api/v1/admin/nodes/node-1/resume",
        headers=_auth(alice_cli),
    )
    assert resume_resp.status_code == 200, resume_resp.text
    assert resume_resp.json()["slurm_state"] == "mixed"
    node_resumed = client.get("/api/v1/nodes/node-1").json()
    assert node_resumed["free_gpu_count"] == 1

    # Emergency termination requires confirm=True AND non-empty reason
    no_confirm = client.post(
        "/api/v1/admin/jobs/node-1/101/terminate",
        headers=_auth(alice_cli),
        json={"confirm": False, "reason": "OOM hang"},
    )
    assert no_confirm.status_code == 400

    empty_reason = client.post(
        "/api/v1/admin/jobs/node-1/101/terminate",
        headers=_auth(alice_cli),
        json={"confirm": True, "reason": "   "},
    )
    assert empty_reason.status_code == 400
    assert slurm.get_job("node-1", "101").raw_state == "RUNNING"

    # Valid emergency termination cancels job, logs audit, and notifies owner 1-to-1
    clock.advance(seconds=1)
    term_resp = client.post(
        "/api/v1/admin/jobs/node-1/101/terminate",
        headers=_auth(alice_cli),
        json={"confirm": True, "reason": "NCCL deadlock wedging host PCIe bus"},
    )
    assert term_resp.status_code == 200, term_resp.text
    term_data = term_resp.json()
    assert term_data["terminated"] is True
    assert term_data["notified_user_id"] == "bob"

    assert slurm.get_job("node-1", "101").raw_state == "CANCELLED"

    bob_msgs = client.get("/api/v1/inbox", headers=_auth(bob_cli)).json()["messages"]
    carol_msgs = client.get("/api/v1/inbox", headers=_auth(carol_cli)).json()["messages"]
    term_alerts = [m for m in bob_msgs if m["category"] == "emergency_termination"]
    assert len(term_alerts) == 1
    assert "NCCL deadlock wedging host PCIe bus" in term_alerts[0]["body"]
    assert term_alerts[0]["action_payload"]["audit_id"] == term_data["audit_id"]
    assert carol_msgs == []

    # Re-terminating terminal job -> 400; missing job -> 404
    reterm = client.post(
        "/api/v1/admin/jobs/node-1/101/terminate",
        headers=_auth(alice_cli),
        json={"confirm": True, "reason": "Already dead"},
    )
    assert reterm.status_code == 400
    missing_term = client.post(
        "/api/v1/admin/jobs/node-1/9999/terminate",
        headers=_auth(alice_cli),
        json={"confirm": True, "reason": "Missing"},
    )
    assert missing_term.status_code == 404

    # Audit log captures drain, resume, and emergency_termination in newest-first order
    audit = client.get("/api/v1/admin/audit", headers=_auth(alice_cli)).json()
    assert [e["action"] for e in audit["entries"]] == [
        "emergency_termination",
        "node_resume",
        "node_drain",
    ]
    assert audit["entries"][0]["reason"] == "NCCL deadlock wedging host PCIe bus"
    assert audit["entries"][0]["details"]["job_owner"] == "bob"


# ---------------------------------------------------------------------------
# 7. Dual Route Parity (/api/v1/* vs /api/*)
# ---------------------------------------------------------------------------


def test_dual_route_parity_for_all_m6_admin_and_request_endpoints() -> None:
    jobs = [
        RawSlurmJob(
            job_id="101",
            node_id="node-1",
            local_username="bob",
            qos="normal",
            raw_state="PENDING",
            raw_reason="Resources",
            gpu_count=1,
            cpus=22,
            mem_gb=200,
            walltime_limit_minutes=720,
            submitted_at=INITIAL_NOW - timedelta(minutes=15),
        ),
        RawSlurmJob(
            job_id="102",
            node_id="node-1",
            local_username="bob",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=1,
            allocated_gpu_indices=[0],
            cpus=22,
            mem_gb=200,
            walltime_limit_minutes=720,
            elapsed_minutes=15,
            submitted_at=INITIAL_NOW - timedelta(minutes=25),
            started_at=INITIAL_NOW - timedelta(minutes=15),
        ),
    ]
    client, _, _, _, _, _, clock = _build_m6_harness(jobs=jobs)

    alice_cli = _mint_token(client, clock, node_id="node-1", local_username="alice_w1")
    bob_cli = _mint_token(client, clock, node_id="node-1", local_username="bob")

    # Submit via /api/requests/priority; retired /api/requests/reservations returns 404
    p_resp = client.post(
        "/api/requests/priority",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "job_id": "101",
            "requested_qos": "priority",
            "reason": "Alias route priority",
        },
    )
    assert p_resp.status_code == 200

    for prefix in ("/api/v1", "/api"):
        r_resp = client.post(
            f"{prefix}/requests/reservations",
            headers=_auth(bob_cli),
            json={
                "node_id": "node-3",
                "gpu_count": 1,
                "duration_hours": 4,
                "reason": "Retired route",
            },
        )
        assert r_resp.status_code == 404

    # /api/admin/inbox matches /api/v1/admin/inbox
    inbox_alias = client.get("/api/admin/inbox", headers=_auth(alice_cli))
    inbox_v1 = client.get("/api/v1/admin/inbox", headers=_auth(alice_cli))
    assert inbox_alias.status_code == 200
    assert inbox_v1.status_code == 200
    assert inbox_alias.json() == inbox_v1.json()

    prio_req_id = p_resp.json()["request_id"]
    dec_alias = client.post(
        f"/api/admin/requests/{prio_req_id}/decline",
        headers=_auth(alice_cli),
        json={"note": "Not urgent"},
    )
    assert dec_alias.status_code == 200

    # Drain, resume, emergency terminate via /api/admin/*
    assert (
        client.post(
            "/api/admin/nodes/node-1/drain",
            headers=_auth(alice_cli),
            json={"reason": "Alias drain"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/admin/nodes/node-1/resume",
            headers=_auth(alice_cli),
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/admin/jobs/node-1/102/terminate",
            headers=_auth(alice_cli),
            json={"confirm": True, "reason": "Alias terminate"},
        ).status_code
        == 200
    )

    # /api/admin/audit matches /api/v1/admin/audit
    audit_alias = client.get("/api/admin/audit", headers=_auth(alice_cli))
    audit_v1 = client.get("/api/v1/admin/audit", headers=_auth(alice_cli))
    assert audit_alias.status_code == 200
    assert audit_v1.status_code == 200
    assert audit_alias.json() == audit_v1.json()
    assert audit_alias.json()["total"] == 4
