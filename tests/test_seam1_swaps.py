"""Seam 1 black-box acceptance tests for Milestone 5 (#07 Peer Queue Swap & Voluntary Yield)."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest
from fastapi.testclient import TestClient

from labrack.adapters import (
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
)
from labrack.api import create_app
from labrack.api.routers.swaps import router as swaps_router
from labrack.config import UserIdentityConfig, load_config
from labrack.models import (
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
    RawSlurmReservation,
)
from labrack.services.fairshare import FairshareService
from labrack.services.nice_reconciler import NiceReconciler
from labrack.store import OperationalStore
from labrack.cli import main as lab_cli_main
from labrack.client import LabApiClient

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 10, 4, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    """Deterministic controllable UTC clock for Seam 1 acceptance tests."""

    def __init__(self, current: datetime = INITIAL_NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _make_assertion(
    *,
    node_id: str,
    local_username: str,
    issued_at: datetime,
    nonce: str,
    uid: int = 1001,
    mechanism: str = "so_peercred",
) -> Dict[str, Any]:
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id=node_id,
        local_username=local_username,
        nonce=nonce,
        issued_at=issued_at,
        uid=uid,
    )
    return {
        "node_id": node_id,
        "local_username": local_username,
        "uid": uid,
        "issued_at": issued_at.isoformat(),
        "nonce": nonce,
        "proof": proof,
        "mechanism": mechanism,
    }


def _make_harness(
    tmp_path: Path,
    *,
    jobs: Sequence[RawSlurmJob] = (),
    reservations: Sequence[RawSlurmReservation] = (),
    extra_users: Sequence[UserIdentityConfig] = (),
    swap_expiry_minutes: int = 30,
):
    clock = MutableClock()
    config = load_config(EXAMPLE_CONFIG_PATH)
    config.policy.swap_expiry_minutes = swap_expiry_minutes
    if extra_users:
        config.users = list(config.users) + list(extra_users)

    nodes = [
        RawSlurmNode(
            node_id="node-1",
            slurm_state="mixed",
            cpus_total=48,
            cpus_allocated=22,
            mem_total_gb=451,
            mem_allocated_gb=200,
            gpus_total=2,
            gpus_allocated=2,
        ),
        RawSlurmNode(
            node_id="node-2",
            slurm_state="idle",
            cpus_total=32,
            cpus_allocated=0,
            mem_total_gb=515,
            mem_allocated_gb=0,
            gpus_total=3,
            gpus_allocated=0,
        ),
        RawSlurmNode(
            node_id="node-3",
            slurm_state="mixed",
            cpus_total=128,
            cpus_allocated=120,
            mem_total_gb=257,
            mem_allocated_gb=232,
            gpus_total=4,
            gpus_allocated=4,
        ),
    ]

    slurm = FakeSlurmAdapter(
        nodes=nodes,
        jobs=list(jobs),
        reservations=list(reservations),
        max_submit_jobs_per_user=10,
        allow_all_paths=True,
        clock=clock,
    )

    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-1",
                sampled_at=INITIAL_NOW - timedelta(seconds=5),
                cpu_observed_pct=50.0,
                mem_observed_used_gb=180.0,
                mem_total_gb=451.0,
                gpus=[
                    RawGpuTelemetry(
                        index=idx,
                        model="RTX 4090",
                        compute_utilization_pct=85.0,
                        vram_used_gb=18.0,
                        vram_total_gb=24.0,
                        power_watts=350.0,
                        power_limit_watts=450.0,
                    )
                    for idx in range(2)
                ],
            ),
            RawNodeTelemetry(
                node_id="node-2",
                sampled_at=INITIAL_NOW - timedelta(seconds=5),
                cpu_observed_pct=5.0,
                mem_observed_used_gb=20.0,
                mem_total_gb=515.0,
                gpus=[
                    RawGpuTelemetry(
                        index=idx,
                        model="RTX 6000 Ada",
                        compute_utilization_pct=0.0,
                        vram_used_gb=0.2,
                        vram_total_gb=48.0,
                        power_watts=25.0,
                        power_limit_watts=300.0,
                    )
                    for idx in range(3)
                ],
            ),
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=INITIAL_NOW - timedelta(seconds=5),
                cpu_observed_pct=75.0,
                mem_observed_used_gb=190.0,
                mem_total_gb=257.0,
                gpus=[
                    RawGpuTelemetry(
                        index=idx,
                        model="RTX 6000D",
                        compute_utilization_pct=90.0,
                        vram_used_gb=70.0,
                        vram_total_gb=86.0,
                        power_watts=500.0,
                        power_limit_watts=600.0,
                    )
                    for idx in range(4)
                ],
            ),
        ]
    )

    notifier = InMemoryPrivateNotifier()
    store = OperationalStore(str(tmp_path / "state.db"), clock=clock)
    verifier = FakeIdentityVerifierAdapter(store=store, clock=clock)

    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        clock=clock,
        store=store,
        identity_verifier=verifier,
        static_dir=None,
    )
    app.include_router(swaps_router, prefix="/api/v1")
    app.include_router(swaps_router, prefix="/api")

    return app, clock, store, slurm, notifier, config


def _mint_web_client(
    app,
    clock: MutableClock,
    *,
    node_id: str,
    local_username: str,
    nonce: str,
) -> TestClient:
    client = TestClient(app)
    mint = client.post(
        "/api/v1/auth/pair/mint",
        json=_make_assertion(
            node_id=node_id,
            local_username=local_username,
            issued_at=clock.current,
            nonce=nonce,
        ),
    )
    assert mint.status_code == 200, mint.text
    ex = client.post(
        "/api/v1/auth/pair/exchange",
        json={"code": mint.json()["pairing_code"], "label": f"web-{local_username}"},
    )
    assert ex.status_code == 200, ex.text
    return client


def _mint_bearer_token(
    app,
    clock: MutableClock,
    *,
    node_id: str,
    local_username: str,
    scope: str,
    nonce: str,
    label: str = "test-token",
) -> str:
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/tokens",
        json={
            "scope": scope,
            "label": label,
            "assertion": _make_assertion(
                node_id=node_id,
                local_username=local_username,
                issued_at=clock.current,
                nonce=nonce,
            ),
        },
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["token"])


def _run_cli(
    app,
    argv: Sequence[str],
    *,
    token: Optional[str] = None,
) -> Tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()

    def factory(url_override: Optional[str], token_override: Optional[str]):
        resolved_token = token_override if token_override is not None else token
        return LabApiClient(
            base_url=url_override,
            token=resolved_token,
            app=app,
        )

    code = lab_cli_main(
        list(argv),
        client_factory=factory,
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


def _pending_job(
    job_id: str,
    local_username: str,
    *,
    node_id: str = "node-3",
    qos: str = "normal",
    gpu_count: int = 1,
    walltime_minutes: int = 360,
    priority: int = 1000,
    nice: int = 0,
    submitted_offset_minutes: int = 30,
    reservation_name: Optional[str] = None,
    raw_state: str = "PENDING",
    raw_reason: str = "Priority",
) -> RawSlurmJob:
    return RawSlurmJob(
        job_id=job_id,
        node_id=node_id,
        local_username=local_username,
        qos=qos,  # type: ignore[arg-type]
        raw_state=raw_state,
        raw_reason=raw_reason,
        gpu_count=gpu_count,
        cpus=30,
        mem_gb=58.0,
        walltime_limit_minutes=walltime_minutes,
        elapsed_minutes=0,
        submitted_at=INITIAL_NOW - timedelta(minutes=submitted_offset_minutes),
        priority=priority,
        nice=nice,
        reservation_name=reservation_name,
    )


def _queue_job_ids(client: TestClient, node_id: str = "node-3") -> List[str]:
    resp = client.get(f"/api/v1/nodes/{node_id}")
    assert resp.status_code == 200, resp.text
    return [j["job_id"] for j in resp.json()["queue"]]


def _queue_job_map(client: TestClient, node_id: str = "node-3") -> Dict[str, Dict[str, Any]]:
    resp = client.get(f"/api/v1/nodes/{node_id}")
    assert resp.status_code == 200, resp.text
    return {j["job_id"]: j for j in resp.json()["queue"]}


# ---------------------------------------------------------------------------
# 1. Auth & Agent-Scope Enforcement
# ---------------------------------------------------------------------------


def test_swap_and_yield_endpoints_require_auth_and_reject_agent_scope(tmp_path):
    jobs = [
        _pending_job("301", "alice", submitted_offset_minutes=40),
        _pending_job("302", "bob", submitted_offset_minutes=30),
    ]
    app, clock, store, _, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        anon = TestClient(app)
        assert anon.post("/api/v1/jobs/node-3/301/yield", json={"undo": False}).status_code == 401
        assert (
            anon.post(
                "/api/v1/swaps/preview",
                json={"node_id": "node-3", "requester_job_id": "302", "target_job_id": "301"},
            ).status_code
            == 401
        )
        assert (
            anon.post(
                "/api/v1/swaps",
                json={"node_id": "node-3", "requester_job_id": "302", "target_job_id": "301"},
            ).status_code
            == 401
        )
        assert anon.get("/api/v1/swaps").status_code == 401
        assert (
            anon.post("/api/v1/swaps/swp_missing/respond", json={"decision": "agree"}).status_code
            == 401
        )

        # Agent tokens must be rejected (403) across all yield & swap endpoints.
        agent_tok = _mint_bearer_token(
            app,
            clock,
            node_id="node-3",
            local_username="bob",
            scope="agent",
            nonce="swp-agent-1",
        )
        headers = {"Authorization": f"Bearer {agent_tok}"}
        assert (
            anon.post(
                "/api/v1/jobs/node-3/302/yield", headers=headers, json={"undo": False}
            ).status_code
            == 403
        )
        assert (
            anon.post(
                "/api/v1/swaps/preview",
                headers=headers,
                json={"node_id": "node-3", "requester_job_id": "302", "target_job_id": "301"},
            ).status_code
            == 403
        )
        assert (
            anon.post(
                "/api/v1/swaps",
                headers=headers,
                json={"node_id": "node-3", "requester_job_id": "302", "target_job_id": "301"},
            ).status_code
            == 403
        )
        assert anon.get("/api/v1/swaps", headers=headers).status_code == 403
        assert (
            anon.post(
                "/api/v1/swaps/swp_missing/respond",
                headers=headers,
                json={"decision": "agree"},
            ).status_code
            == 403
        )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Voluntary Yield & Undo While Pending
# ---------------------------------------------------------------------------


def test_voluntary_yield_and_undo_reorders_queue_with_audit_and_blocks_non_owner(tmp_path):
    jobs = [
        _pending_job("301", "alice", priority=1200, submitted_offset_minutes=40),
        _pending_job("302", "bob", priority=1150, submitted_offset_minutes=30),
        _pending_job("303", "carol_c", priority=900, submitted_offset_minutes=20),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="vy-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="vy-b")

        assert _queue_job_ids(alice, "node-3") == ["301", "302", "303"]

        # Non-owner (even admin alice on bob's job, or bob on alice's job) gets 403.
        assert bob.post("/api/v1/jobs/node-3/301/yield", json={"undo": False}).status_code == 403
        assert alice.post("/api/v1/jobs/node-3/302/yield", json={"undo": False}).status_code == 403

        # Alice unilaterally yields #301 without peer approval.
        clock.advance(minutes=1)
        resp = alice.post("/api/v1/jobs/node-3/301/yield")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["undo"] is False
        assert data["voluntary_yield_active"] is True
        assert data["yield_offset"] == 51
        assert data["applied_nice"] == 51
        assert data["new_queue_position"] == 2
        assert "thank you" in data["message"].lower()

        # Queue now places Bob (#302) ahead of Alice (#301), while Carol (#303) stays behind.
        assert _queue_job_ids(alice, "node-3") == ["302", "301", "303"]
        q_map = _queue_job_map(alice, "node-3")
        assert "Stepped back" in q_map["301"]["badges"]
        assert "stepped back voluntarily" in q_map["301"]["state_explanation"]["headline"].lower()

        raw_301 = slurm.get_job("node-3", "301")
        assert raw_301 is not None
        assert raw_301.nice == data["applied_nice"]

        # Yield override persisted in store and remains intact across NiceReconciler tick.
        override = store.get_yield_override("node-3", "301")
        assert override is not None and override.active is True
        reconciler: NiceReconciler = app.state.nice_reconciler
        reconciler.reconcile_node("node-3", now=clock.current)
        assert _queue_job_ids(alice, "node-3") == ["302", "301", "303"]

        # Undo while still pending restores Alice (#301) back to position #1.
        clock.advance(minutes=2)
        undo_resp = alice.post("/api/v1/jobs/node-3/301/yield", json={"undo": True})
        assert undo_resp.status_code == 200, undo_resp.text
        undo_data = undo_resp.json()
        assert undo_data["undo"] is True
        assert undo_data["voluntary_yield_active"] is False
        assert undo_data["yield_offset"] == 0
        assert undo_data["applied_nice"] == 0
        assert undo_data["new_queue_position"] == 1

        assert _queue_job_ids(alice, "node-3") == ["301", "302", "303"]
        q_map_after = _queue_job_map(alice, "node-3")
        assert "Stepped back" not in q_map_after["301"]["badges"]

        audits = store.list_audit_log()
        actions = [a.action for a in audits]
        assert "voluntary_yield" in actions
        assert "voluntary_yield_undo" in actions
    finally:
        store.close()


def test_voluntary_yield_rejects_non_normal_reservation_and_running_jobs(tmp_path):
    res = RawSlurmReservation(
        reservation_name="sprint-1",
        node_id="node-3",
        local_usernames=["alice"],
        gpu_count=1,
        gpu_indices=[0],
        whole_node=False,
        start_time=INITIAL_NOW - timedelta(hours=1),
        end_time=INITIAL_NOW + timedelta(hours=5),
        flags=["IGNORE_JOBS"],
        reason="Sprint",
    )
    jobs = [
        _pending_job("401", "alice", qos="dev"),
        _pending_job("402", "alice", qos="long"),
        _pending_job("403", "alice", qos="priority", priority=5000),
        _pending_job("404", "alice", qos="normal", reservation_name="sprint-1"),
        _pending_job("405", "alice", qos="normal", raw_state="RUNNING"),
    ]
    app, clock, store, _, _, _ = _make_harness(tmp_path, jobs=jobs, reservations=[res])
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="vy-g")
        # dev and Exclusive Reservation remain strictly rejected (400)
        for jid in ("401", "404"):
            r = alice.post(f"/api/v1/jobs/node-3/{jid}/yield", json={"undo": False})
            assert r.status_code == 400, f"Expected 400 for job {jid}, got {r.status_code}: {r.text}"

        # long (402) and priority (403) are eligible for Voluntary Yield (D-008 Revision 2)
        r_long = alice.post("/api/v1/jobs/node-3/402/yield", json={"undo": False})
        assert r_long.status_code == 200, r_long.text
        assert r_long.json()["voluntary_yield_active"] is True

        r_prio = alice.post("/api/v1/jobs/node-3/403/yield", json={"undo": False})
        assert r_prio.status_code == 200, r_prio.text
        assert r_prio.json()["voluntary_yield_active"] is True
        assert r_prio.json()["applied_nice"] > 0

        # Undoing priority yield restores Nice=0 without modifying QOS
        r_prio_undo = alice.post("/api/v1/jobs/node-3/403/yield", json={"undo": True})
        assert r_prio_undo.status_code == 200, r_prio_undo.text
        assert r_prio_undo.json()["voluntary_yield_active"] is False
        assert r_prio_undo.json()["applied_nice"] == 0

        r_run = alice.post("/api/v1/jobs/node-3/405/yield", json={"undo": False})
        assert r_run.status_code == 409
        assert alice.post("/api/v1/jobs/node-3/999/yield").status_code == 404
        assert alice.post("/api/v1/jobs/node-99/401/yield").status_code == 404
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Adjacent 1-to-1 Swap (Negative Nice, Trailing Isolation & Fairshare Persistence)
# ---------------------------------------------------------------------------


def test_adjacent_swap_happy_path_negative_nice_consent_tag_and_fairshare_persistence(tmp_path):
    dave = UserIdentityConfig(
        user_id="dave",
        display_name="Dave",
        aliases={"node-3": "dave"},
        is_admin=False,
    )
    # Queue: #501 Alice (prio 1200) -> #502 Bob (prio 1000) -> #503 Carol (prio 950) -> #504 Dave (prio 900)
    # Bob (#502) asks Alice (#501) to swap: Bob requires negative Nice (-250) to overtake Alice's 1200!
    # Also seed a running job for Carol on node-1 so Fairshare ticks run actively.
    jobs = [
        _pending_job("501", "alice", node_id="node-3", gpu_count=2, walltime_minutes=720, priority=1200, submitted_offset_minutes=60),
        _pending_job("502", "bob", node_id="node-3", gpu_count=1, walltime_minutes=90, priority=1000, submitted_offset_minutes=45),
        _pending_job("503", "carol_c", node_id="node-3", gpu_count=1, walltime_minutes=480, priority=950, submitted_offset_minutes=30),
        _pending_job("504", "dave", node_id="node-3", gpu_count=2, walltime_minutes=600, priority=900, submitted_offset_minutes=15),
        RawSlurmJob(
            job_id="101",
            node_id="node-1",
            local_username="carol",
            qos="normal",
            raw_state="RUNNING",
            gpu_count=1,
            allocated_gpu_indices=[0],
            cpus=22,
            mem_gb=200.0,
            walltime_limit_minutes=720,
            elapsed_minutes=30,
            submitted_at=INITIAL_NOW - timedelta(hours=1),
            started_at=INITIAL_NOW - timedelta(minutes=30),
        ),
    ]
    app, clock, store, slurm, notifier, _ = _make_harness(
        tmp_path, jobs=jobs, extra_users=[dave]
    )
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="adj-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="adj-b")
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="adj-c")

        assert _queue_job_ids(bob, "node-3") == ["501", "502", "503", "504"]

        # Step 1: Bob previews adjacent swap with Alice.
        prev = bob.post(
            "/api/v1/swaps/preview",
            json={"node_id": "node-3", "requester_job_id": "502", "target_job_id": "501"},
        )
        assert prev.status_code == 200, prev.text
        pdata = prev.json()
        assert pdata["eligible"] is True
        assert pdata["kind"] == "adjacent"
        assert pdata["consent_required_count"] == 1
        assert [o["user_id"] for o in pdata["bypassed_owners"]] == ["alice"]
        assert pdata["requester_gpu_count"] == 1
        assert pdata["target_gpu_count"] == 2
        assert pdata["gpu_count_delta"] == -1
        assert pdata["requester_walltime_minutes"] == 90
        assert pdata["target_walltime_minutes"] == 720
        assert pdata["walltime_delta_minutes"] == -630
        assert "1 GPU" in pdata["comparison_summary"]
        assert "2 GPU" in pdata["comparison_summary"]
        assert len(pdata["quick_pick_reasons"]) >= 4

        # Step 2: Bob sends the swap request with a quick-pick chip and optional 1-line note.
        create = bob.post(
            "/api/v1/swaps",
            json={
                "node_id": "node-3",
                "requester_job_id": "502",
                "target_job_id": "501",
                "reason_chip": "Short quick test",
                "note": "90m validation before meeting",
            },
        )
        assert create.status_code == 200, create.text
        cdata = create.json()
        swap_id = cdata["swap_id"]
        assert cdata["kind"] == "adjacent"
        assert cdata["status"] == "pending"
        assert cdata["consents"] == {"alice": "pending"}
        assert cdata["reason_chip"] == "Short quick test"
        assert cdata["note"] == "90m validation before meeting"

        # Verify strictly 1-to-1 notification sent ONLY to Alice with deep link & action payload.
        alice_notes = [n for n in store.list_notifications("alice") if n.category == "swap_request"]
        assert len(alice_notes) == 1
        card = alice_notes[0]
        assert card.status == "unread"
        assert card.deep_link == "/inbox"
        assert card.action_type == "swap_respond"
        assert card.action_payload["swap_id"] == swap_id
        assert card.action_payload["available_actions"] == ["agree", "not_now"]
        assert card.action_payload["requester_gpu_count"] == 1
        assert card.action_payload["target_gpu_count"] == 2
        assert card.action_payload["reason_chip"] == "Short quick test"

        assert [n for n in store.list_notifications("bob") if n.category == "swap_request"] == []
        assert [n for n in store.list_notifications("carol") if n.category == "swap_request"] == []
        assert [m.recipient_user_id for m in notifier.messages] == ["alice"]

        # Unrelated user (Carol) cannot respond -> 403.
        assert (
            carol.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"}).status_code
            == 403
        )

        # Step 3: Alice agrees -> Bob moves ahead of Alice via signed negative Nice!
        clock.advance(minutes=3)
        resp = alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"})
        assert resp.status_code == 200, resp.text
        rdata = resp.json()
        assert rdata["status"] == "applied"
        assert rdata["consents"] == {"alice": "agree"}
        assert rdata["consent_tag"] == "Swapped with Alice's consent"
        assert rdata["audit_id"] is not None

        # Queue order is now [502 (Bob), 501 (Alice), 503 (Carol), 504 (Dave)].
        assert _queue_job_ids(bob, "node-3") == ["502", "501", "503", "504"]
        raw_502 = slurm.get_job("node-3", "502")
        assert raw_502 is not None
        assert raw_502.nice < 0
        assert raw_502.priority > 1200

        # Public queue & swap list expose gentle public consent tag.
        q_map = _queue_job_map(carol, "node-3")
        assert "Swapped with Alice's consent" in q_map["502"]["badges"]
        assert q_map["502"]["queue_position"] == 1
        assert q_map["501"]["queue_position"] == 2
        assert q_map["503"]["queue_position"] == 3
        assert q_map["504"]["queue_position"] == 4

        # Alice's inbox card marked 'acted'; Bob receives 1-to-1 'swap_applied' update.
        updated_card = store.get_notification(card.message_id)
        assert updated_card is not None and updated_card.status == "acted"
        bob_updates = [n for n in store.list_notifications("bob") if n.action_type == "swap_applied"]
        assert len(bob_updates) == 1

        # Immutable audit log recorded.
        audits = [a for a in store.list_audit_log() if a.action == "peer_swap_applied"]
        assert len(audits) == 1
        assert audits[0].target_id == swap_id
        assert audits[0].details["consent_tag"] == "Swapped with Alice's consent"

        # Step 4: Subsequent FairshareService + NiceReconciler ticks MUST preserve the consented swap!
        fairshare: FairshareService = app.state.fairshare_service
        reconciler: NiceReconciler = app.state.nice_reconciler
        for _ in range(5):
            clock.advance(minutes=1)
            fairshare.record_slice(now=clock.current)
            reconciler.reconcile_all(now=clock.current)

        assert _queue_job_ids(bob, "node-3") == ["502", "501", "503", "504"]
        raw_502_after = slurm.get_job("node-3", "502")
        assert raw_502_after is not None and raw_502_after.nice < 0
    finally:
        store.close()


def test_swap_application_clears_prior_voluntary_yield_on_requester(tmp_path):
    jobs = [
        _pending_job("601", "alice", priority=1000, submitted_offset_minutes=50),
        _pending_job("602", "bob", priority=1000, submitted_offset_minutes=40),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="vy-s-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="vy-s-b")

        # Bob yields first, then later requests a swap ahead of Alice and Alice agrees.
        assert bob.post("/api/v1/jobs/node-3/602/yield").status_code == 200
        assert store.get_yield_override("node-3", "602").active is True

        swp = bob.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "602", "target_job_id": "601"},
        )
        assert swp.status_code == 200
        swap_id = swp.json()["swap_id"]

        agree = alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"})
        assert agree.status_code == 200
        assert agree.json()["status"] == "applied"
        assert _queue_job_ids(bob, "node-3") == ["602", "601"]
        assert store.get_yield_override("node-3", "602").active is False
        raw_602 = slurm.get_job("node-3", "602")
        assert raw_602 is not None and raw_602.voluntary_yield_active is False
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Multi-Hop Transparent Swaps (Unanimous Consent & Decline)
# ---------------------------------------------------------------------------


def test_multihop_swap_previews_all_bypassed_owners_and_requires_unanimous_consent(tmp_path):
    dave = UserIdentityConfig(
        user_id="dave",
        display_name="Dave",
        aliases={"node-3": "dave"},
        is_admin=False,
    )
    # Queue: #701 Alice -> #702 Bob -> #703 Alice (2nd job) -> #704 Carol -> #705 Dave
    # Carol (#704) asks to move ahead of Alice (#701), bypassing #701 (Alice), #702 (Bob), #703 (Alice).
    # Bypassed owners deduplicated to [Alice, Bob]; Dave (#705) is trailing and unaffected.
    jobs = [
        _pending_job("701", "alice", submitted_offset_minutes=60),
        _pending_job("702", "bob", submitted_offset_minutes=50),
        _pending_job("703", "alice", submitted_offset_minutes=40),
        _pending_job("704", "carol_c", submitted_offset_minutes=30),
        _pending_job("705", "dave", submitted_offset_minutes=20),
    ]
    app, clock, store, _, notifier, _ = _make_harness(
        tmp_path, jobs=jobs, extra_users=[dave]
    )
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="mh-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="mh-b")
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="mh-c")

        prev = carol.post(
            "/api/v1/swaps/preview",
            json={"node_id": "node-3", "requester_job_id": "704", "target_job_id": "701"},
        )
        assert prev.status_code == 200, prev.text
        pdata = prev.json()
        assert pdata["kind"] == "multihop"
        assert [j["job_id"] for j in pdata["bypassed_jobs"]] == ["701", "702", "703"]
        assert [o["user_id"] for o in pdata["bypassed_owners"]] == ["alice", "bob"]
        assert pdata["consent_required_count"] == 2

        create = carol.post(
            "/api/v1/swaps",
            json={
                "node_id": "node-3",
                "requester_job_id": "704",
                "target_job_id": "701",
                "reason_chip": "Deadline approaching",
            },
        )
        assert create.status_code == 200, create.text
        swap_id = create.json()["swap_id"]
        assert create.json()["consents"] == {"alice": "pending", "bob": "pending"}

        # 1-to-1 transparent cards sent to ALL bypassed owners (Alice & Bob), not Carol or Dave.
        assert {m.recipient_user_id for m in notifier.messages} == {"alice", "bob"}
        alice_card = store.list_notifications("alice")[0]
        bob_card = store.list_notifications("bob")[0]
        assert alice_card.action_payload["kind"] == "multihop"
        assert [o["user_id"] for o in alice_card.action_payload["bypassed_owners"]] == [
            "alice",
            "bob",
        ]

        # Partial consent: Alice agrees -> stays pending, Bob's card still unread, queue unchanged!
        clock.advance(minutes=2)
        part = alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"})
        assert part.status_code == 200, part.text
        assert part.json()["status"] == "pending"
        assert part.json()["consents"] == {"alice": "agree", "bob": "pending"}
        assert _queue_job_ids(carol, "node-3") == ["701", "702", "703", "704", "705"]
        assert store.get_notification(alice_card.message_id).status == "acted"
        assert store.get_notification(bob_card.message_id).status == "unread"

        outgoing = carol.get("/api/v1/swaps").json()["swaps"][0]
        assert outgoing["swap_id"] == swap_id and outgoing["status"] == "pending"
        assert outgoing["consents"] == part.json()["consents"]
        assert bob.get("/api/v1/swaps").json()["swaps"][0]["swap_id"] == swap_id
        assert alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"}).is_success
        progress = [m for m in notifier.messages if m.action_type == "swap_progress"]
        assert [m.recipient_user_id for m in progress] == ["carol"]
        assert progress[0].action_payload["agreed"] == 1
        assert progress[0].action_payload["total"] == 2
        assert "consents" not in progress[0].action_payload

        # Unanimous consent: Bob agrees -> applies immediately!
        clock.advance(minutes=2)
        final = bob.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"})
        assert final.status_code == 200, final.text
        fdata = final.json()
        assert fdata["status"] == "applied"
        assert fdata["consents"] == {"alice": "agree", "bob": "agree"}
        assert carol.get("/api/v1/swaps").json()["swaps"][0]["status"] == "applied"
        assert fdata["consent_tag"] == "Swapped with Alice & Bob's consent"
        assert _queue_job_ids(carol, "node-3") == ["704", "701", "702", "703", "705"]
        assert store.get_notification(bob_card.message_id).status == "acted"

        q_map = _queue_job_map(carol, "node-3")
        assert "Swapped with Alice & Bob's consent" in q_map["704"]["badges"]
    finally:
        store.close()


def test_multihop_swap_declined_when_any_owner_chooses_not_now(tmp_path):
    jobs = [
        _pending_job("801", "alice", submitted_offset_minutes=50),
        _pending_job("802", "bob", submitted_offset_minutes=40),
        _pending_job("803", "carol_c", submitted_offset_minutes=30),
    ]
    app, clock, store, _, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="dec-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="dec-b")
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="dec-c")

        create = carol.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "803", "target_job_id": "801"},
        )
        assert create.status_code == 200
        swap_id = create.json()["swap_id"]

        # Alice agrees first, then Bob calmly selects "not_now".
        assert alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"}).status_code == 200
        dec = bob.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "not_now"})
        assert dec.status_code == 200, dec.text
        ddata = dec.json()
        assert ddata["status"] == "declined"
        assert ddata["consents"] == {"alice": "agree", "bob": "not_now"}

        # Queue untouched; Carol notified 1-to-1; all request cards marked acted; audit logged.
        assert _queue_job_ids(carol, "node-3") == ["801", "802", "803"]
        carol_notes = [n for n in store.list_notifications("carol") if n.action_type == "swap_declined"]
        assert len(carol_notes) == 1
        assert store.list_notifications("bob")[0].status == "acted"
        assert any(a.action == "peer_swap_declined" and a.target_id == swap_id for a in store.list_audit_log())

        # Further responses rejected with 409 Conflict.
        assert (
            alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"}).status_code
            == 409
        )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 5. 30-Minute Auto-Expiry
# ---------------------------------------------------------------------------


def test_swap_auto_expires_after_configured_expiry_minutes(tmp_path):
    jobs = [
        _pending_job("901", "alice", submitted_offset_minutes=40),
        _pending_job("902", "bob", submitted_offset_minutes=30),
    ]
    app, clock, store, _, _, _ = _make_harness(
        tmp_path, jobs=jobs, swap_expiry_minutes=30
    )
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="exp-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="exp-b")

        create = bob.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "902", "target_job_id": "901"},
        )
        assert create.status_code == 200
        swap_id = create.json()["swap_id"]
        alice_card = store.list_notifications("alice")[0]

        # At 29 minutes, still pending and visible.
        clock.advance(minutes=29)
        listed = bob.get("/api/v1/swaps")
        assert listed.status_code == 200
        assert listed.json()["swaps"][0]["status"] == "pending"

        # Advance past 30-minute threshold -> respond is rejected (409) and swap transitions to expired.
        clock.advance(minutes=2)
        late = alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"})
        assert late.status_code == 409

        listed_after = bob.get("/api/v1/swaps")
        assert listed_after.status_code == 200
        assert listed_after.json()["swaps"][0]["status"] == "expired"
        assert _queue_job_ids(bob, "node-3") == ["901", "902"]
        assert store.get_notification(alice_card.message_id).status == "dismissed"

        bob_exp_notes = [n for n in store.list_notifications("bob") if n.action_type == "swap_expired"]
        assert len(bob_exp_notes) == 1
        assert any(a.action == "peer_swap_expired" and a.target_id == swap_id for a in store.list_audit_log())
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. Race-Condition Pre-Apply Re-Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mutation_kind",
    [
        "target_started_running",
        "bypassed_cancelled",
        "requester_left_queue",
        "requester_overtook_target",
        "bypassed_promoted_to_priority",
    ],
)
def test_race_condition_pre_apply_revalidation_aborts_safely(tmp_path, mutation_kind):
    jobs = [
        _pending_job("1001", "alice", priority=1000, submitted_offset_minutes=60),
        _pending_job("1002", "bob", priority=1000, submitted_offset_minutes=45),
        _pending_job("1003", "carol_c", priority=1000, submitted_offset_minutes=30),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="rc-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="rc-b")
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="rc-c")

        create = carol.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "1003", "target_job_id": "1001"},
        )
        assert create.status_code == 200
        swap_id = create.json()["swap_id"]

        # Alice consents first; Bob hasn't consented yet.
        assert alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"}).status_code == 200

        # Simulate queue state mutation before Bob's final consent!
        if mutation_kind == "target_started_running":
            for j in slurm._jobs["node-3"]:
                if j.job_id == "1001":
                    j.raw_state = "RUNNING"
        elif mutation_kind == "bypassed_cancelled":
            slurm.cancel_job("node-3", "1002")
        elif mutation_kind == "requester_left_queue":
            slurm._jobs["node-3"] = [j for j in slurm._jobs["node-3"] if j.job_id != "1003"]
        elif mutation_kind == "requester_overtook_target":
            slurm.update_job_nice("node-3", "1003", -300)
        elif mutation_kind == "bypassed_promoted_to_priority":
            slurm.update_job_qos("node-3", "1002", "priority")

        # Snapshot pre-response Nice values to prove abort leaves queue untouched.
        nice_before = {j.job_id: j.nice for j in slurm.list_jobs("node-3")}

        clock.advance(minutes=1)
        final = bob.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"})
        assert final.status_code == 200, final.text
        fdata = final.json()
        assert fdata["status"] == "aborted"
        assert fdata["audit_id"] is not None

        # Queue Nice values untouched & no swap_applied_offset stored.
        nice_after = {j.job_id: j.nice for j in slurm.list_jobs("node-3")}
        assert nice_after == nice_before
        assert store.get_swap_applied_offset("node-3", "1003") is None

        # All participants (carol, alice, bob) notified 1-to-1 with swap_aborted; audit logged.
        for uid in ("carol", "alice", "bob"):
            aborted_notes = [
                n for n in store.list_notifications(uid) if n.action_type == "swap_aborted"
            ]
            assert len(aborted_notes) == 1
        assert any(a.action == "peer_swap_aborted" and a.target_id == swap_id for a in store.list_audit_log())
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 7. Non-Transferability & Validation Guards
# ---------------------------------------------------------------------------


def test_swaps_reject_non_transferable_jobs_cross_node_and_invalid_ordering(tmp_path):
    res = RawSlurmReservation(
        reservation_name="res-node3",
        node_id="node-3",
        local_usernames=["alice"],
        gpu_count=1,
        gpu_indices=[0],
        whole_node=False,
        start_time=INITIAL_NOW - timedelta(hours=1),
        end_time=INITIAL_NOW + timedelta(hours=5),
        flags=["IGNORE_JOBS"],
        reason="Sprint",
    )
    jobs = [
        # node-3 jobs in descending priority order:
        _pending_job("1102", "alice", qos="dev", priority=2000, submitted_offset_minutes=90),
        _pending_job("1103", "alice", qos="normal", reservation_name="res-node3", priority=1500, submitted_offset_minutes=80),
        _pending_job("1101", "alice", qos="priority", priority=1400, submitted_offset_minutes=70),
        _pending_job("1104", "alice", qos="long", priority=1000, submitted_offset_minutes=60),
        _pending_job("1105", "alice", qos="normal", priority=1000, submitted_offset_minutes=50),
        _pending_job("1106", "bob", qos="normal", priority=1000, submitted_offset_minutes=40),
        _pending_job("1107", "carol_c", qos="normal", priority=1000, submitted_offset_minutes=30),
        _pending_job("1108", "alice", qos="normal", priority=1000, submitted_offset_minutes=20),
        _pending_job("1109", "bob", qos="normal", raw_state="RUNNING", priority=1000, submitted_offset_minutes=95),
        # node-1 job for cross-node check:
        _pending_job("2101", "alice_w1", node_id="node-1", qos="normal", priority=1000, submitted_offset_minutes=60),
    ]
    app, clock, store, _, _, _ = _make_harness(tmp_path, jobs=jobs, reservations=[res])
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="grd-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="grd-b")
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="grd-c")

        # 1. Target is dev / reservation -> 400; priority (1101) and long (1104) are transferable -> 200 on preview
        for bad_target in ("1102", "1103"):
            for endpoint in ("/api/v1/swaps/preview", "/api/v1/swaps"):
                r = bob.post(
                    endpoint,
                    json={"node_id": "node-3", "requester_job_id": "1106", "target_job_id": bad_target},
                )
                assert r.status_code == 400, f"{endpoint} target={bad_target} -> {r.status_code}: {r.text}"

        for transferable_target in ("1101", "1104"):
            r_ok = bob.post(
                "/api/v1/swaps/preview",
                json={"node_id": "node-3", "requester_job_id": "1106", "target_job_id": transferable_target},
            )
            assert r_ok.status_code == 200, f"target={transferable_target} -> {r_ok.status_code}: {r_ok.text}"
            assert r_ok.json()["eligible"] is True

        # 2. Target is RUNNING (#1109), but non-transferable dev (#1102) & reservation (#1103)
        # sit ahead of #1107 in the pending queue -> 400 (cannot bypass non-transferable jobs)
        assert (
            carol.post(
                "/api/v1/swaps",
                json={"node_id": "node-3", "requester_job_id": "1107", "target_job_id": "1109"},
            ).status_code
            == 400
        )

        # 3. Non-transferable dev requester (#1102) or reservation requester (#1103) -> 400
        assert (
            alice.post(
                "/api/v1/swaps",
                json={"node_id": "node-3", "requester_job_id": "1102", "target_job_id": "1106"},
            ).status_code
            == 400
        )

        # 4. Requester ahead of target -> 400
        assert (
            alice.post(
                "/api/v1/swaps",
                json={"node_id": "node-3", "requester_job_id": "1105", "target_job_id": "1106"},
            ).status_code
            == 400
        )

        # 5. Same owner / self-swap -> 400
        assert (
            alice.post(
                "/api/v1/swaps",
                json={"node_id": "node-3", "requester_job_id": "1108", "target_job_id": "1105"},
            ).status_code
            == 400
        )
        assert (
            bob.post(
                "/api/v1/swaps",
                json={"node_id": "node-3", "requester_job_id": "1106", "target_job_id": "1106"},
            ).status_code
            == 400
        )

        # 6. Cross-node swap rejected (target #2101 is on node-1, requester #1106 is on node-3) -> 404
        assert (
            bob.post(
                "/api/v1/swaps",
                json={"node_id": "node-3", "requester_job_id": "1106", "target_job_id": "2101"},
            ).status_code
            == 404
        )

        # 7. Non-owner cannot preview/create on someone else's requester_job_id -> 403
        assert (
            carol.post(
                "/api/v1/swaps",
                json={"node_id": "node-3", "requester_job_id": "1106", "target_job_id": "1105"},
            ).status_code
            == 403
        )

        # 8. Multi-hop conflicting double response (agree then not_now while still pending) -> 409
        mh = carol.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "1107", "target_job_id": "1105"},
        )
        assert mh.status_code == 200
        mh_id = mh.json()["swap_id"]
        assert alice.post(f"/api/v1/swaps/{mh_id}/respond", json={"decision": "agree"}).status_code == 200
        assert alice.post(f"/api/v1/swaps/{mh_id}/respond", json={"decision": "not_now"}).status_code == 409
    finally:
        store.close()


def test_multihop_rejects_intermediate_non_transferable_job(tmp_path):
    jobs = [
        _pending_job("1201", "alice", qos="normal", priority=1200, submitted_offset_minutes=60),
        _pending_job("1202", "bob", qos="dev", priority=1100, submitted_offset_minutes=50),
        _pending_job("1203", "carol_c", qos="normal", priority=1000, submitted_offset_minutes=40),
    ]
    app, clock, store, _, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="int-c")
        r = carol.post(
            "/api/v1/swaps/preview",
            json={"node_id": "node-3", "requester_job_id": "1203", "target_job_id": "1201"},
        )
        assert r.status_code == 400
        assert "non-transferable" in r.json()["detail"].lower()
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 8. Dual Route Parity (`/api/v1/*` and `/api/*`)
# ---------------------------------------------------------------------------


def test_dual_route_parity_across_all_yield_and_swap_endpoints(tmp_path):
    jobs = [
        _pending_job("1301", "alice", submitted_offset_minutes=50),
        _pending_job("1302", "bob", submitted_offset_minutes=40),
        _pending_job("1303", "carol_c", submitted_offset_minutes=30),
    ]
    app, clock, store, _, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="par-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="par-b")
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="par-c")

        # Yield via unversioned `/api/...` and undo via `/api/v1/...`
        y1 = carol.post("/api/jobs/node-3/1303/yield", json={"undo": False})
        assert y1.status_code == 200, y1.text
        y2 = carol.post("/api/v1/jobs/node-3/1303/yield", json={"undo": True})
        assert y2.status_code == 200, y2.text

        # Preview parity between `/api/v1/swaps/preview` and `/api/swaps/preview`
        p_v1 = bob.post(
            "/api/v1/swaps/preview",
            json={"node_id": "node-3", "requester_job_id": "1302", "target_job_id": "1301"},
        )
        p_api = bob.post(
            "/api/swaps/preview",
            json={"node_id": "node-3", "requester_job_id": "1302", "target_job_id": "1301"},
        )
        assert p_v1.status_code == 200 and p_api.status_code == 200
        assert p_v1.json() == p_api.json()

        # Create via `/api/swaps`, list via `/api/v1/swaps` and `/api/swaps`, respond via `/api/swaps/{id}/respond`
        created = bob.post(
            "/api/swaps",
            json={"node_id": "node-3", "requester_job_id": "1302", "target_job_id": "1301"},
        )
        assert created.status_code == 200, created.text
        swap_id = created.json()["swap_id"]

        l_v1 = alice.get("/api/v1/swaps")
        l_api = alice.get("/api/swaps")
        assert l_v1.status_code == 200 and l_api.status_code == 200
        assert l_v1.json()["swaps"] == l_api.json()["swaps"]

        responded = alice.post(f"/api/swaps/{swap_id}/respond", json={"decision": "agree"})
        assert responded.status_code == 200, responded.text
        assert responded.json()["status"] == "applied"
        assert _queue_job_ids(bob, "node-3") == ["1302", "1301", "1303"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 9. CLI End-to-End (`lab yield`, `lab swap`)
# ---------------------------------------------------------------------------


def test_cli_yield_and_swap_end_to_end_against_app(tmp_path):
    jobs = [
        _pending_job("1401", "alice", node_id="node-3", submitted_offset_minutes=50),
        _pending_job("1402", "bob", node_id="node-3", submitted_offset_minutes=40),
        _pending_job("1403", "carol_c", node_id="node-3", submitted_offset_minutes=30),
    ]
    app, clock, store, _, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice_tok = _mint_bearer_token(
            app, clock, node_id="node-3", local_username="alice", scope="cli", nonce="cli-a"
        )
        bob_tok = _mint_bearer_token(
            app, clock, node_id="node-3", local_username="bob", scope="cli", nonce="cli-b"
        )
        carol_tok = _mint_bearer_token(
            app, clock, node_id="node-3", local_username="carol_c", scope="cli", nonce="cli-c"
        )

        # 1. `lab yield 1401 --json` (auto-detects node-3 from queue)
        code, out, err = _run_cli(app, ["yield", "1401", "--json"], token=alice_tok)
        assert code == 0, err
        y_res = json.loads(out)
        assert y_res["node_id"] == "node-3"
        assert y_res["voluntary_yield_active"] is True
        assert y_res["yield_offset"] >= 1
        assert y_res["new_queue_position"] >= 2

        # 2. `lab yield 1401 --undo` (human-readable output)
        code, out, err = _run_cli(app, ["yield", "1401", "--undo"], token=alice_tok)
        assert code == 0, err
        assert "Undid yield on job #1401 (node-3)" in out

        # 3. `lab swap 1403 1401 --preview --json` and human-readable `--preview`
        code, out, err = _run_cli(
            app, ["swap", "1403", "1401", "--preview", "--json"], token=carol_tok
        )
        assert code == 0, err
        p_res = json.loads(out)
        assert p_res["kind"] == "multihop"
        assert [o["user_id"] for o in p_res["bypassed_owners"]] == ["alice", "bob"]

        code, out_txt, err = _run_cli(
            app, ["swap", "1403", "1401", "--preview"], token=carol_tok
        )
        assert code == 0, err
        assert "Swap Preview (multihop on node-3)" in out_txt
        assert "Alice, Bob" in out_txt

        # 4. `lab swap 1402 1401 --node node-3 --reason "Short quick test" --note "CLI test"`
        code, out, err = _run_cli(
            app,
            [
                "swap",
                "1402",
                "1401",
                "--node",
                "node-3",
                "--reason",
                "Short quick test",
                "--note",
                "CLI test",
                "--json",
            ],
            token=bob_tok,
        )
        assert code == 0, err
        s_res = json.loads(out)
        assert s_res["kind"] == "adjacent"
        assert s_res["status"] == "pending"
        assert s_res["reason_chip"] == "Short quick test"
        assert s_res["note"] == "CLI test"

        # Human-readable `lab swap` creation output
        code, out_swap, err = _run_cli(
            app,
            ["swap", "1403", "1402", "--node", "node-3", "--reason", "Deadline approaching"],
            token=carol_tok,
        )
        assert code == 0, err
        assert "Created adjacent swap request" in out_swap
        assert "Bob" in out_swap

        # 5. Missing job returns non-zero with clear error
        code, out, err = _run_cli(app, ["yield", "99999"], token=alice_tok)
        assert code != 0
        assert "99999" in err
    finally:
        store.close()


def test_swap_with_existing_fairshare_offset_and_offline_notifier_degradation(tmp_path):
    jobs = [
        _pending_job("1501", "alice", node_id="node-3", priority=1000, submitted_offset_minutes=50),
        _pending_job("1502", "bob", node_id="node-3", priority=1000, nice=0, submitted_offset_minutes=40),
    ]
    app, clock, store, slurm, notifier, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        # Seed Bob's fairshare accumulator so FairshareService gives Bob +300 Nice.
        # ref_hours=48, max_nice=2000 => 300/2000 * 48 = 7.2 GPU-hours = 432 GPU-minutes.
        store.upsert_fairshare_accumulator(
            user_id="bob",
            decayed_gpu_minutes=432.0,
            last_updated_at=clock.current,
        )
        reconciler: NiceReconciler = app.state.nice_reconciler
        reconciler.reconcile_node("node-3", now=clock.current)
        raw_1502_pre = slurm.get_job("node-3", "1502")
        assert raw_1502_pre is not None and raw_1502_pre.nice == 300 and raw_1502_pre.priority == 700

        # Simulate external notification channel outage -> API must still succeed silently!
        notifier.offline = True

        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="off-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="off-b")

        create = bob.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "1502", "target_job_id": "1501"},
        )
        assert create.status_code == 200, create.text
        swap_id = create.json()["swap_id"]

        agree = alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"})
        assert agree.status_code == 200, agree.text
        assert agree.json()["status"] == "applied"
        assert _queue_job_ids(bob, "node-3") == ["1502", "1501"]

        # Subsequent Fairshare + NiceReconciler ticks preserve Bob ahead of Alice.
        fairshare: FairshareService = app.state.fairshare_service
        for _ in range(3):
            clock.advance(minutes=1)
            fairshare.record_slice(now=clock.current)
            reconciler.reconcile_all(now=clock.current)
        assert _queue_job_ids(bob, "node-3") == ["1502", "1501"]
    finally:
        store.close()
