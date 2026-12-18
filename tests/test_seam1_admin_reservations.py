"""Seam 1 black-box acceptance tests for Milestone 6 (#09 Exclusive Reservations & Admin Workspace)."""

from __future__ import annotations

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
from labrack.api import create_app
from labrack.api.routers.admin import router as admin_router
from labrack.config import HelperConfig, UserIdentityConfig, load_config
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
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
    reservations: Optional[List[RawSlurmReservation]] = None,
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
        reservations=list(reservations or []),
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


def test_reservation_request_bounds_collaborators_and_whole_node_only() -> None:
    extra_dave = UserIdentityConfig(
        user_id="dave",
        display_name="Dave",
        aliases={"node-1": "dave_w1"},  # intentionally NOT mapped on node-3
        is_admin=False,
    )
    client, _, _, _, _, _, clock = _build_m6_harness(extra_users=[extra_dave])
    client.app.state.config.get_node("node-2").reservation_scope = "whole_node_only"

    alice_cli = _mint_token(client, clock, node_id="node-3", local_username="alice")
    bob_cli = _mint_token(client, clock, node_id="node-3", local_username="bob")

    # Unauthenticated request -> 401
    unauth = client.post(
        "/api/v1/requests/reservations",
        json={"node_id": "node-3", "gpu_count": 1, "duration_hours": 4, "reason": "Sprint"},
    )
    assert unauth.status_code == 401

    # Reject permanent / unbounded / zero / negative / >7d (>168h) requests
    for bad_payload in [
        {"node_id": "node-3", "gpu_count": 1, "permanent": True, "duration_hours": 24, "reason": "Perm"},
        {"node_id": "node-3", "gpu_count": 1, "duration_hours": None, "reason": "No duration"},
        {"node_id": "node-3", "gpu_count": 1, "duration_hours": 0, "reason": "Zero hours"},
        {"node_id": "node-3", "gpu_count": 1, "duration_hours": -4, "reason": "Negative hours"},
        {"node_id": "node-3", "gpu_count": 1, "duration_hours": 169, "reason": "Over 7 days"},
        {"node_id": "node-3", "gpu_count": 1, "duration_hours": 4, "reason": "   "},
        {
            "node_id": "node-3",
            "gpu_count": 1,
            "start_time": (INITIAL_NOW - timedelta(hours=10)).isoformat(),
            "duration_hours": 4,
            "reason": "Past end time",
        },
    ]:
        resp = client.post(
            "/api/v1/requests/reservations",
            headers=_auth(bob_cli),
            json=bad_payload,
        )
        assert resp.status_code in (400, 422), f"Expected rejection for {bad_payload}: {resp.text}"

    # Reject > 3 collaborators (requester bob + alice, carol, dave = 4)
    too_many = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "gpu_count": 1,
            "collaborators": ["alice", "carol", "dave"],
            "duration_hours": 8,
            "reason": "Four people",
        },
    )
    assert too_many.status_code == 400

    # Reject unconfigured canonical user
    unknown_collab = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-3",
            "gpu_count": 1,
            "collaborators": ["ghost_user"],
            "duration_hours": 8,
            "reason": "Unknown user",
        },
    )
    assert unknown_collab.status_code == 400

    # Reject collaborator without a mapped local account on target node (dave only on node-1)
    unmapped_on_node = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-3",
            "gpu_count": 1,
            "collaborators": ["dave"],
            "duration_hours": 8,
            "reason": "Cross-node unmapped",
        },
    )
    assert unmapped_on_node.status_code == 400

    # node-2 (Slurm 19.05 whole_node_only) rejects partial-GPU requests with priority QOS guidance
    partial_n2 = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-2",
            "gpu_count": 1,
            "whole_node": False,
            "duration_hours": 12,
            "reason": "Need 1 GPU on node-2",
        },
    )
    assert partial_n2.status_code == 400
    detail = partial_n2.json()["detail"].lower()
    assert "whole" in detail and "priority" in detail

    # node-2 allows whole_node=True and forces full node GPU count (3 GPUs)
    whole_n2 = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-2",
            "gpu_count": 1,
            "whole_node": True,
            "collaborators": ["alice", "carol"],
            "duration_hours": 168,  # exact 7-day boundary allowed
            "reason": "ICML camera-ready whole-node sprint",
        },
    )
    assert whole_n2.status_code == 200, whole_n2.text
    data_n2 = whole_n2.json()
    assert data_n2["kind"] == "reservation"
    assert data_n2["whole_node"] is True
    assert data_n2["gpu_count"] == 3
    assert data_n2["duration_hours"] == 168
    assert data_n2["collaborators"] == ["bob", "alice", "carol"]
    assert data_n2["status"] == "pending"

    # Single collaborator (requester only, deduplicated if repeated)
    single_n3 = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-3",
            "gpu_count": 2,
            "whole_node": False,
            "collaborators": ["bob"],
            "duration_hours": 24,
            "reason": "Solo ablation",
        },
    )
    assert single_n3.status_code == 200, single_n3.text
    assert single_n3.json()["collaborators"] == ["bob"]

    # Over GPU count on node-1 (2 GPUs) rejected
    over_gpu = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "gpu_count": 3,
            "whole_node": False,
            "duration_hours": 4,
            "reason": "Too many GPUs",
        },
    )
    assert over_gpu.status_code == 400

    # Admin receives 1-to-1 private inbox notification for each submitted request
    admin_inbox = client.get("/api/v1/inbox", headers=_auth(alice_cli))
    assert admin_inbox.status_code == 200
    admin_msgs = admin_inbox.json()["messages"]
    assert len([m for m in admin_msgs if m["category"] == "admin_request"]) >= 2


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

    # Bob creates a pending reservation request
    req_resp = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "gpu_count": 1,
            "duration_hours": 6,
            "reason": "Test gating",
        },
    )
    assert req_resp.status_code == 200
    request_id = req_resp.json()["request_id"]

    # Admin's own agent-scoped token must ALSO be rejected on /requests/* and /admin/*
    agent_req = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(alice_agent),
        json={
            "node_id": "node-1",
            "gpu_count": 1,
            "duration_hours": 6,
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


def test_admin_inbox_drain_preview_and_non_preemptive_partial_gpu_approval() -> None:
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
    future_res = RawSlurmReservation(
        reservation_name="scheduled-next-week",
        node_id="node-3",
        local_usernames=["alice"],
        gpu_count=1,
        gpu_indices=[3],
        whole_node=False,
        start_time=INITIAL_NOW + timedelta(days=3),
        end_time=INITIAL_NOW + timedelta(days=4),
        flags=["IGNORE_JOBS"],
        reason="Planned maintenance benchmark",
    )
    client, _, slurm, _, _, _, clock = _build_m6_harness(
        jobs=[running_job],
        reservations=[future_res],
    )

    alice_cli = _mint_token(client, clock, node_id="node-3", local_username="alice")
    bob_cli = _mint_token(client, clock, node_id="node-3", local_username="bob")
    carol_cli = _mint_token(client, clock, node_id="node-3", local_username="carol_c")

    # Bob requests 2 GPUs on node-3 with Carol as collaborator
    req1 = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-3",
            "gpu_count": 2,
            "whole_node": False,
            "collaborators": ["carol"],
            "duration_hours": 12,
            "reason": "Paper rebuttal experiments",
        },
    )
    assert req1.status_code == 200
    req1_id = req1.json()["request_id"]

    # Admin inspects inbox & live drain preview
    inbox_resp = client.get("/api/v1/admin/inbox", headers=_auth(alice_cli))
    assert inbox_resp.status_code == 200
    inbox_data = inbox_resp.json()
    assert inbox_data["pending_count"] == 1
    assert len(inbox_data["requests"]) == 1
    n3_preview = next(p for p in inbox_data["drain_previews"] if p["node_id"] == "node-3")
    assert n3_preview["gpu_count"] == 4
    assert len(n3_preview["running_jobs"]) == 1
    assert n3_preview["running_jobs"][0]["job_id"] == "301"
    # Remaining time is 240m (started 1h ago, 300m limit)
    assert n3_preview["estimated_drain_minutes"] == 240
    assert len(n3_preview["upcoming_reservations"]) == 1
    assert n3_preview["upcoming_reservations"][0]["reservation_name"] == "scheduled-next-week"
    # Privacy check: never leak private command/work_dir in drain preview
    assert "secret_train.py" not in inbox_resp.text
    assert "/home/bob/secret_repo" not in inbox_resp.text

    # Admin approves req1 -> assigns deterministic non-overlapping idle gpu_indices [1, 2]
    app1 = client.post(
        f"/api/v1/admin/requests/{req1_id}/approve",
        headers=_auth(alice_cli),
        json={"note": "Approved for rebuttal"},
    )
    assert app1.status_code == 200, app1.text
    app1_data = app1.json()
    assert app1_data["status"] == "approved"
    assert app1_data["reviewed_by"] == "alice"
    res1_name = app1_data["created_reservation_name"]
    assert res1_name

    # Native Slurm reservation has Flags=["IGNORE_JOBS"] and running job 301 is NOT preempted
    slurm_res = {r.reservation_name: r for r in slurm.list_reservations("node-3")}
    assert res1_name in slurm_res
    assert "IGNORE_JOBS" in slurm_res[res1_name].flags
    assert slurm_res[res1_name].gpu_indices == [1, 2]
    job_301 = slurm.get_job("node-3", "301")
    assert job_301 is not None
    assert job_301.raw_state == "RUNNING"

    # FleetService / GET /nodes/node-3 stays healthy (not "unknown") and reflects reserved GPUs
    node_view = client.get("/api/v1/nodes/node-3")
    assert node_view.status_code == 200
    n3_json = node_view.json()
    assert n3_json["health"] == "online"
    assert n3_json["reserved_gpu_count"] == 2
    assert n3_json["busy_gpu_count"] == 1
    assert n3_json["free_gpu_count"] == 1
    assert n3_json["unavailable_gpu_count"] == 0
    assert any(
        r["reservation_name"] == res1_name
        and r["non_preemptive"] is True
        and r["gpu_indices"] == [1, 2]
        for r in n3_json["active_reservations"]
    )

    # Re-approving same request returns 409 Conflict
    dup_approve = client.post(
        f"/api/v1/admin/requests/{req1_id}/approve",
        headers=_auth(alice_cli),
        json={},
    )
    assert dup_approve.status_code == 409

    # Bob & Carol (collaborators) both received 1-to-1 approval notifications
    bob_inbox = client.get("/api/v1/inbox", headers=_auth(bob_cli)).json()["messages"]
    carol_inbox = client.get("/api/v1/inbox", headers=_auth(carol_cli)).json()["messages"]
    assert any(
        m["category"] == "admin_decision"
        and m["action_payload"].get("reservation_name") == res1_name
        for m in bob_inbox
    )
    assert any(
        m["category"] == "admin_decision"
        and m["action_payload"].get("reservation_name") == res1_name
        for m in carol_inbox
    )

    # Second overlapping partial request for 2 GPUs fits remaining [0, 3] (non-overlapping!)
    req2 = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(alice_cli),
        json={
            "node_id": "node-3",
            "gpu_count": 2,
            "whole_node": False,
            "duration_hours": 6,
            "reason": "Second partial sprint",
        },
    )
    assert req2.status_code == 200
    app2 = client.post(
        f"/api/v1/admin/requests/{req2.json()['request_id']}/approve",
        headers=_auth(alice_cli),
        json={},
    )
    assert app2.status_code == 200, app2.text
    res2_name = app2.json()["created_reservation_name"]
    slurm_res = {r.reservation_name: r for r in slurm.list_reservations("node-3")}
    assert set(slurm_res[res2_name].gpu_indices) == {0, 3}
    # Even though reservation res2 overlaps busy GPU 0, Flags=IGNORE_JOBS keeps job 301 running!
    assert slurm.get_job("node-3", "301").raw_state == "RUNNING"

    # Third overlapping request for 1 GPU exceeds capacity (4/4 GPUs reserved) -> 409 Conflict
    req3 = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(carol_cli),
        json={
            "node_id": "node-3",
            "gpu_count": 1,
            "whole_node": False,
            "duration_hours": 4,
            "reason": "Overbooking attempt",
        },
    )
    assert req3.status_code == 200
    req3_id = req3.json()["request_id"]
    app3 = client.post(
        f"/api/v1/admin/requests/{req3_id}/approve",
        headers=_auth(alice_cli),
        json={},
    )
    assert app3.status_code == 409

    # Whole-node reservation overlapping active partial reservation also returns 409 Conflict
    req_whole = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-3",
            "whole_node": True,
            "duration_hours": 4,
            "reason": "Whole-node conflict check",
        },
    )
    assert req_whole.status_code == 200
    app_whole = client.post(
        f"/api/v1/admin/requests/{req_whole.json()['request_id']}/approve",
        headers=_auth(alice_cli),
        json={},
    )
    assert app_whole.status_code == 409

    # Audit log recorded both reservation approvals
    audit = client.get("/api/v1/admin/audit", headers=_auth(alice_cli)).json()
    actions = [e["action"] for e in audit["entries"]]
    assert actions.count("reservation_approved") == 2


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

    # Walltime > 7 days (10080m) rejected (400)
    too_long = client.post(
        "/api/v1/requests/priority",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-1",
            "job_id": "101",
            "requested_qos": "long",
            "requested_walltime_minutes": 10081,
            "reason": "8 days",
        },
    )
    assert too_long.status_code == 400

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


def test_early_release_authorization_patrol_nudge_acted_and_capacity_restored() -> None:
    extra_dave = UserIdentityConfig(
        user_id="dave",
        display_name="Dave",
        aliases={"node-3": "dave"},
        is_admin=False,
    )
    client, app, _, telemetry, _, _, clock = _build_m6_harness(extra_users=[extra_dave])

    alice_cli = _mint_token(client, clock, node_id="node-3", local_username="alice")
    bob_cli = _mint_token(client, clock, node_id="node-3", local_username="bob")
    carol_cli = _mint_token(client, clock, node_id="node-3", local_username="carol_c")
    dave_cli = _mint_token(client, clock, node_id="node-3", local_username="dave")

    # Bob & Carol get an approved 2-GPU reservation on node-3
    req = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-3",
            "gpu_count": 2,
            "collaborators": ["carol"],
            "duration_hours": 48,
            "reason": "Multi-day training sprint",
        },
    )
    assert req.status_code == 200
    app_resp = client.post(
        f"/api/v1/admin/requests/{req.json()['request_id']}/approve",
        headers=_auth(alice_cli),
        json={},
    )
    assert app_resp.status_code == 200
    res_name = app_resp.json()["created_reservation_name"]
    assert res_name

    # Before release, 2 GPUs are reserved and 2 are free
    node_before = client.get("/api/v1/nodes/node-3").json()
    assert node_before["reserved_gpu_count"] == 2
    assert node_before["free_gpu_count"] == 2

    # Trigger 6h unused reservation nudge via PatrolService
    patrol: PatrolService = app.state.patrol_service
    _refresh_telemetry(telemetry, clock)
    tick1 = patrol.run_tick()
    assert tick1.notifications_sent == 0

    clock.advance(hours=6, minutes=1)
    _refresh_telemetry(telemetry, clock)
    tick2 = patrol.run_tick()
    assert tick2.alerts_by_category.get("unused_reservation") == 2

    bob_nudge = next(
        m
        for m in client.get("/api/v1/inbox", headers=_auth(bob_cli)).json()["messages"]
        if m["category"] == "unused_reservation"
    )
    carol_nudge = next(
        m
        for m in client.get("/api/v1/inbox", headers=_auth(carol_cli)).json()["messages"]
        if m["category"] == "unused_reservation"
    )
    assert bob_nudge["status"] == "unread"
    assert carol_nudge["status"] == "unread"

    # Non-collaborator non-admin (dave) cannot release the reservation -> 403
    forbid_release = client.delete(
        f"/api/v1/reservations/node-3/{res_name}",
        headers=_auth(dave_cli),
    )
    assert forbid_release.status_code == 403

    # Collaborator (carol) releases early -> 200
    release_resp = client.delete(
        f"/api/v1/reservations/node-3/{res_name}",
        headers=_auth(carol_cli),
    )
    assert release_resp.status_code == 200, release_resp.text
    rel_data = release_resp.json()
    assert rel_data["released"] is True
    assert set(rel_data["acted_notification_ids"]) == {
        bob_nudge["message_id"],
        carol_nudge["message_id"],
    }

    # Both collaborators' unused_reservation inbox cards are marked 'acted'
    bob_msgs = client.get("/api/v1/inbox", headers=_auth(bob_cli)).json()["messages"]
    carol_msgs = client.get("/api/v1/inbox", headers=_auth(carol_cli)).json()["messages"]
    assert next(m for m in bob_msgs if m["message_id"] == bob_nudge["message_id"])["status"] == "acted"
    assert next(m for m in carol_msgs if m["message_id"] == carol_nudge["message_id"])["status"] == "acted"

    # Collaborators also receive early-release confirmation, Dave does not
    assert any("released early" in m["title"].lower() for m in bob_msgs)
    assert any("released early" in m["title"].lower() for m in carol_msgs)
    assert client.get("/api/v1/inbox", headers=_auth(dave_cli)).json()["messages"] == []

    # GPUs return immediately to shared pool (4 free GPUs)
    node_after = client.get("/api/v1/nodes/node-3").json()
    assert node_after["active_reservations"] == []
    assert node_after["reserved_gpu_count"] == 0
    assert node_after["free_gpu_count"] == 4

    # Releasing an already-deleted reservation -> 404
    missing_release = client.delete(
        f"/api/v1/reservations/node-3/{res_name}",
        headers=_auth(alice_cli),
    )
    assert missing_release.status_code == 404

    # Admin can also early-release a reservation they are not a collaborator on
    req2 = client.post(
        "/api/v1/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-3",
            "gpu_count": 1,
            "duration_hours": 8,
            "reason": "Bob only",
        },
    )
    app2 = client.post(
        f"/api/v1/admin/requests/{req2.json()['request_id']}/approve",
        headers=_auth(alice_cli),
        json={},
    )
    res2_name = app2.json()["created_reservation_name"]
    admin_release = client.delete(
        f"/api/v1/reservations/node-3/{res2_name}",
        headers=_auth(alice_cli),
    )
    assert admin_release.status_code == 200

    audit = client.get("/api/v1/admin/audit", headers=_auth(alice_cli)).json()
    release_audits = [e for e in audit["entries"] if e["action"] == "reservation_early_release"]
    assert len(release_audits) == 2
    assert {e["actor_user_id"] for e in release_audits} == {"carol", "alice"}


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

    # Submit via /api/requests/priority and /api/requests/reservations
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

    r_resp = client.post(
        "/api/requests/reservations",
        headers=_auth(bob_cli),
        json={
            "node_id": "node-3",
            "gpu_count": 1,
            "duration_hours": 4,
            "reason": "Alias route reservation",
        },
    )
    assert r_resp.status_code == 200

    # /api/admin/inbox matches /api/v1/admin/inbox
    inbox_alias = client.get("/api/admin/inbox", headers=_auth(alice_cli))
    inbox_v1 = client.get("/api/v1/admin/inbox", headers=_auth(alice_cli))
    assert inbox_alias.status_code == 200
    assert inbox_v1.status_code == 200
    assert inbox_alias.json() == inbox_v1.json()

    # Approve reservation via /api/admin/requests/{id}/approve, decline priority via /api/admin/requests/{id}/decline
    res_req_id = r_resp.json()["request_id"]
    prio_req_id = p_resp.json()["request_id"]

    app_alias = client.post(
        f"/api/admin/requests/{res_req_id}/approve",
        headers=_auth(alice_cli),
        json={},
    )
    assert app_alias.status_code == 200
    res_name = app_alias.json()["created_reservation_name"]

    dec_alias = client.post(
        f"/api/admin/requests/{prio_req_id}/decline",
        headers=_auth(alice_cli),
        json={"note": "Not urgent"},
    )
    assert dec_alias.status_code == 200

    # Early release via /api/reservations/{node}/{name}
    rel_alias = client.delete(
        f"/api/reservations/node-3/{res_name}",
        headers=_auth(bob_cli),
    )
    assert rel_alias.status_code == 200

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
    assert audit_alias.json()["total"] == 6
