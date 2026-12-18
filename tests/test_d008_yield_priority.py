"""Acceptance & regression tests for D-008: Yield & Re-queue + Yield-First Priority."""

from __future__ import annotations

import concurrent.futures
import io
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx
import pytest
from fastapi.testclient import TestClient

from labrack.adapters import (
    AdapterError,
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
    NodeUnreachableError,
)
from labrack.api import create_app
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
from labrack.store import JobTemplateRecord, OperationalStore
from labrack.translator import translate_job_state
from labrack.cli import main as lab_cli_main
from labrack.client import LabApiClient

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
INITIAL_NOW = datetime(2026, 12, 10, 6, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    """Deterministic UTC clock for D-008 acceptance tests."""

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
    allow_web_submit: bool = True,
    allow_all_paths: bool = True,
    slurm_cls=FakeSlurmAdapter,
):
    clock = MutableClock()
    config = load_config(EXAMPLE_CONFIG_PATH)
    config.policy.allow_web_submit = allow_web_submit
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
            cpus_allocated=60,
            mem_total_gb=257,
            mem_allocated_gb=116,
            gpus_total=4,
            gpus_allocated=2,
        ),
    ]

    slurm = slurm_cls(
        nodes=nodes,
        jobs=list(jobs),
        reservations=list(reservations),
        max_submit_jobs_per_user=10,
        allow_all_paths=allow_all_paths,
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


def _running_job(
    job_id: str,
    local_username: str,
    *,
    node_id: str = "node-3",
    qos: str = "normal",
    gpu_count: int = 2,
    walltime_minutes: int = 360,
    elapsed_minutes: int = 90,
    priority: int = 2000,
    reservation_name: Optional[str] = None,
    work_dir: Optional[str] = "/home/alice/secret_exp",
    script_path: Optional[str] = "/home/alice/secret_exp/train.sh",
    command: Optional[str] = None,
) -> RawSlurmJob:
    return RawSlurmJob(
        job_id=job_id,
        node_id=node_id,
        local_username=local_username,
        partition="main",
        qos=qos,  # type: ignore[arg-type]
        raw_state="RUNNING",
        raw_reason="None",
        gpu_count=gpu_count,
        allocated_gpu_indices=list(range(gpu_count)),
        cpus=30,
        mem_gb=58.0,
        walltime_limit_minutes=walltime_minutes,
        elapsed_minutes=elapsed_minutes,
        submitted_at=INITIAL_NOW - timedelta(minutes=elapsed_minutes + 10),
        started_at=INITIAL_NOW - timedelta(minutes=elapsed_minutes),
        priority=priority,
        nice=0,
        reservation_name=reservation_name,
        work_dir=work_dir,
        script_path=script_path,
        command=command,
    )


def _pending_job(
    job_id: str,
    local_username: str,
    *,
    node_id: str = "node-3",
    qos: str = "normal",
    gpu_count: int = 1,
    walltime_minutes: int = 360,
    priority: int = 2000,
    nice: int = 0,
    submitted_offset_minutes: int = 30,
    reservation_name: Optional[str] = None,
    raw_state: str = "PENDING",
    raw_reason: str = "Resources",
) -> RawSlurmJob:
    return RawSlurmJob(
        job_id=job_id,
        node_id=node_id,
        local_username=local_username,
        partition="main",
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
# Revision 1: Running-Job Explicit Yield & Re-queue — Pre-Flight Validations
# ---------------------------------------------------------------------------



def test_legacy_unilateral_yield_requeue_endpoints_removed_and_cli_flags_rejected(tmp_path):
    jobs = [
        _running_job("101", "alice", qos="normal", walltime_minutes=300, elapsed_minutes=60),
        _pending_job("201", "bob", priority=2000),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="leg-a")
        assert alice.post("/api/v1/jobs/node-3/101/yield-requeue/preview").status_code == 404
        assert alice.post(
            "/api/v1/jobs/node-3/101/yield-requeue",
            json={"checkpoint_confirmed": True},
        ).status_code == 404
        assert slurm.get_job("node-3", "101").raw_state == "RUNNING"

        # Old CLI flags on `lab yield` are removed and rejected by argparse
        with pytest.raises(SystemExit) as exc_info:
            lab_cli_main(["yield", "101", "--requeue", "--checkpoint-saved"])
        assert exc_info.value.code == 2
    finally:
        store.close()


@pytest.mark.parametrize("qos", ["normal", "long", "priority"])
def test_running_handover_direct_phase2_lifecycle_anti_race_and_audit(tmp_path, qos):
    jobs = [
        _running_job("101", "alice", qos=qos, walltime_minutes=300, elapsed_minutes=60),
        _pending_job("201", "bob", qos="normal", priority=2200, submitted_offset_minutes=40),
        _pending_job("202", "carol_c", qos="normal", priority=1800, submitted_offset_minutes=30),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce=f"dp2-a-{qos}")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce=f"dp2-b-{qos}")
        alice_agent_tok = _mint_bearer_token(
            app, clock, node_id="node-3", local_username="alice", scope="agent", nonce=f"dp2-ag-{qos}"
        )

        # Preview #1 -> #0 (blank reason/note allowed)
        prev = bob.post(
            "/api/v1/swaps/preview",
            json={"node_id": "node-3", "requester_job_id": "201", "target_job_id": "101"},
        )
        assert prev.status_code == 200, prev.text
        pdata = prev.json()
        assert pdata["kind"] == "running_handover"
        assert pdata["initial_stage"] == "running_owner"
        assert pdata["two_phase"] is False
        assert pdata["target_job"]["queue_position"] == 0
        assert pdata["target_remaining_minutes"] == 240

        # Create swap with blank reason_chip & note -> immediately enters Phase 2
        created = bob.post(
            "/api/v1/swaps",
            json={
                "node_id": "node-3",
                "requester_job_id": "201",
                "target_job_id": "101",
                "reason_chip": "   ",
                "note": "",
            },
        )
        assert created.status_code == 200, created.text
        sdata = created.json()
        swap_id = sdata["swap_id"]
        assert sdata["kind"] == "running_handover"
        assert sdata["stage"] == "running_owner"
        assert sdata["reason_chip"] is None
        assert sdata["note"] is None

        # Alice received Phase 2 swap_handover Inbox card
        alice_cards = [
            n for n in store.list_notifications("alice") if n.action_type == "swap_handover"
        ]
        assert len(alice_cards) == 1
        assert alice_cards[0].action_payload["swap_id"] == swap_id
        assert alice_cards[0].action_payload["available_actions"] == ["yield_requeue", "not_now"]

        # Owner-only handover-preview: Bob -> 403, Agent -> 403, Alice -> 200
        assert bob.get(f"/api/v1/swaps/{swap_id}/handover-preview").status_code == 403
        agent_client = TestClient(app)
        assert (
            agent_client.get(
                f"/api/v1/swaps/{swap_id}/handover-preview",
                headers={"Authorization": f"Bearer {alice_agent_tok}"},
            ).status_code
            == 403
        )
        hp = alice.get(f"/api/v1/swaps/{swap_id}/handover-preview")
        assert hp.status_code == 200, hp.text
        hp_data = hp.json()
        assert hp_data["eligible"] is True
        assert hp_data["recoverable"] is True
        assert hp_data["work_dir"] == "/home/alice/secret_exp"
        assert hp_data["script_path"] == "/home/alice/secret_exp/train.sh"
        assert hp_data["requester_job"]["job_id"] == "201"
        assert hp_data["remaining_walltime_minutes"] == 240

        # Invalid Phase 2 decisions rejected without cancelling #101
        assert alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"}).status_code == 400
        assert (
            alice.post(
                f"/api/v1/swaps/{swap_id}/respond",
                json={"decision": "yield_requeue", "checkpoint_confirmed": False},
            ).status_code
            == 400
        )
        assert slurm.get_job("node-3", "101").raw_state == "RUNNING"

        # Execute Phase 2 Yield & Re-queue
        resp = alice.post(
            f"/api/v1/swaps/{swap_id}/respond",
            json={"decision": "yield_requeue", "checkpoint_confirmed": True},
        )
        assert resp.status_code == 200, resp.text
        rdata = resp.json()
        assert rdata["status"] == "applied"
        assert rdata["running_owner_decision"] == "yielded_requeued"
        handover = rdata["handover_result"]
        assert handover is not None
        new_job_id = handover["new_job"]["job_id"]
        assert rdata["requeued_job_id"] == new_job_id
        assert handover["qos"] == qos
        assert handover["remaining_walltime_minutes"] == 240
        assert handover["dependency"] == "after:201"

        # #101 cancelled; #A' behind #201 while #201 pending, ahead of #202
        assert slurm.get_job("node-3", "101").raw_state == "CANCELLED"
        queue_ids = _queue_job_ids(bob, "node-3")
        assert queue_ids.index("201") < queue_ids.index(new_job_id) < queue_ids.index("202")

        # Public queue badge shows Yielded & re-queued without leaking private paths
        q_resp = TestClient(app).get("/api/v1/queue?node_id=node-3")
        assert q_resp.status_code == 200
        assert "/home/alice/secret_exp" not in q_resp.text
        new_pub = next(j for j in q_resp.json()["jobs"] if j["job_id"] == new_job_id)
        assert "Yielded & re-queued" in new_pub["badges"]

        # Once #201 starts running, #A' promotes to queue head #1
        slurm.start_job("node-3", "201")
        app.state.nice_reconciler.reconcile_node("node-3", now=clock())
        assert _queue_job_ids(bob, "node-3")[0] == new_job_id

        # Inbox card greyed out (acted), Bob notified 1-to-1, audit logged
        assert store.get_notification(alice_cards[0].message_id).status == "acted"
        assert any(
            n.action_type == "yield_requeue_handover" and n.action_payload.get("swap_id") == swap_id
            for n in store.list_notifications("bob")
        )
        assert any(
            a.action == "yield_and_requeue" and a.details.get("swap_id") == swap_id
            for a in store.list_audit_log()
        )
    finally:
        store.close()


def test_running_handover_two_phase_multihop_flow_and_phase1_decline_isolation(tmp_path):
    jobs = [
        _running_job("101", "alice", qos="normal", walltime_minutes=300, elapsed_minutes=60),
        _pending_job("201", "bob", qos="normal", priority=2200, submitted_offset_minutes=40),
        _pending_job("202", "carol_c", qos="normal", priority=1800, submitted_offset_minutes=30),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="tp-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="tp-b")
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="tp-c")

        # Subcase A: Carol (#202, pos #2) -> Alice (#101, running #0)
        prev = carol.post(
            "/api/v1/swaps/preview",
            json={"node_id": "node-3", "requester_job_id": "202", "target_job_id": "101"},
        )
        assert prev.status_code == 200
        assert prev.json()["two_phase"] is True
        assert prev.json()["initial_stage"] == "pending_peers"
        assert [o["user_id"] for o in prev.json()["phase1_bypassed_owners"]] == ["bob"]

        c1 = carol.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "202", "target_job_id": "101"},
        )
        assert c1.status_code == 200
        s1_id = c1.json()["swap_id"]
        assert c1.json()["stage"] == "pending_peers"

        # Phase 1: Bob notified, Alice NOT disturbed and cannot see swap in list_swaps
        assert len(store.list_notifications("alice")) == 0
        assert alice.get("/api/v1/swaps").json()["swaps"] == []
        bob_notes = [n for n in store.list_notifications("bob") if n.action_type == "swap_respond"]
        assert len(bob_notes) == 1
        assert bob_notes[0].action_payload["target_is_running"] is True

        # Bob declines Phase 1 -> Alice still never notified, queue unchanged
        d1 = bob.post(f"/api/v1/swaps/{s1_id}/respond", json={"decision": "not_now"})
        assert d1.status_code == 200
        assert d1.json()["status"] == "declined"
        assert len(store.list_notifications("alice")) == 0
        assert _queue_job_ids(carol, "node-3") == ["201", "202"]

        # Subcase B: Carol retries -> Bob agrees after 20m -> Phase 2 refreshes expiry (+30m)
        c2 = carol.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "202", "target_job_id": "101"},
        )
        assert c2.status_code == 200
        s2_id = c2.json()["swap_id"]
        clock.advance(minutes=20)
        p1_ok = bob.post(f"/api/v1/swaps/{s2_id}/respond", json={"decision": "agree"})
        assert p1_ok.status_code == 200
        assert p1_ok.json()["status"] == "pending"
        assert p1_ok.json()["stage"] == "running_owner"
        assert p1_ok.json()["phase2_started_at"] is not None
        progress = [
            n for uid in ("alice", "bob", "carol") for n in store.list_notifications(uid)
            if n.action_type == "swap_phase2_started"
        ]
        assert [n.recipient_user_id for n in progress] == ["carol"]
        assert progress[0].action_payload["swap_id"] == s2_id
        assert progress[0].action_payload["stage"] == "running_owner"

        # Advance 25m (45m total, 25m into Phase 2 -> NOT expired!)
        clock.advance(minutes=25)
        # Alice declines Phase 2 -> queue order completely untouched
        d2 = alice.post(f"/api/v1/swaps/{s2_id}/respond", json={"decision": "not_now"})
        assert d2.status_code == 200
        assert d2.json()["status"] == "declined"
        assert d2.json()["running_owner_decision"] == "not_now"
        assert _queue_job_ids(carol, "node-3") == ["201", "202"]
        assert slurm.get_job("node-3", "101").raw_state == "RUNNING"

        # Subcase C: Carol retries -> Bob agrees -> Alice executes Yield & Re-queue
        c3 = carol.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "202", "target_job_id": "101"},
        )
        s3_id = c3.json()["swap_id"]
        assert bob.post(f"/api/v1/swaps/{s3_id}/respond", json={"decision": "agree"}).status_code == 200
        ex = alice.post(
            f"/api/v1/swaps/{s3_id}/respond",
            json={"decision": "yield_requeue", "checkpoint_confirmed": True},
        )
        assert ex.status_code == 200, ex.text
        new_id = ex.json()["requeued_job_id"]
        # Carol (#202) moved to #1 ahead of Bob (#201), Alice's #101' right behind #202
        q_ids = _queue_job_ids(carol, "node-3")
        assert q_ids[0] == "202"
        assert q_ids.index("202") < q_ids.index(new_id) < q_ids.index("201")
        assert slurm.get_job("node-3", "101").raw_state == "CANCELLED"
    finally:
        store.close()


def test_running_handover_missing_template_allowed_at_creation_and_manual_override_in_phase2(tmp_path):
    jobs = [
        _running_job(
            "105",
            "alice",
            qos="normal",
            walltime_minutes=300,
            elapsed_minutes=30,
            work_dir=None,
            script_path=None,
            command=None,
        ),
        _pending_job("201", "bob", qos="normal", priority=2200),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs, allow_all_paths=False)
    try:
        slurm.register_path("node-3", "alice", "/home/alice/manual_exp")
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="man-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="man-b")

        # Creation & preview succeed even though #105 has no saved template!
        prev = bob.post(
            "/api/v1/swaps/preview",
            json={"node_id": "node-3", "requester_job_id": "201", "target_job_id": "105"},
        )
        assert prev.status_code == 200
        created = bob.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "201", "target_job_id": "105"},
        )
        assert created.status_code == 200
        swap_id = created.json()["swap_id"]

        # Phase 2 handover-preview reports recoverable=False to owner
        hp = alice.get(f"/api/v1/swaps/{swap_id}/handover-preview")
        assert hp.status_code == 200
        assert hp.json()["recoverable"] is False
        assert hp.json()["eligible"] is False

        # Attempting yield_requeue without filling paths fails 400 without cancelling #105
        assert (
            alice.post(
                f"/api/v1/swaps/{swap_id}/respond",
                json={"decision": "yield_requeue", "checkpoint_confirmed": True},
            ).status_code
            == 400
        )
        assert slurm.get_job("node-3", "105").raw_state == "RUNNING"

        # Attempting yield_requeue with nonexistent work_dir fails 400 without cancelling #105
        assert (
            alice.post(
                f"/api/v1/swaps/{swap_id}/respond",
                json={
                    "decision": "yield_requeue",
                    "checkpoint_confirmed": True,
                    "work_dir": "/home/alice/missing_dir",
                    "command": "python train.py --resume",
                },
            ).status_code
            == 400
        )
        assert slurm.get_job("node-3", "105").raw_state == "RUNNING"

        # Providing valid manual work_dir + command succeeds!
        ok = alice.post(
            f"/api/v1/swaps/{swap_id}/respond",
            json={
                "decision": "yield_requeue",
                "checkpoint_confirmed": True,
                "work_dir": "/home/alice/manual_exp",
                "command": "python train.py --resume",
            },
        )
        assert ok.status_code == 200, ok.text
        new_id = ok.json()["requeued_job_id"]
        assert slurm.get_job("node-3", "105").raw_state == "CANCELLED"
        requeued = slurm.get_job("node-3", new_id)
        assert requeued.work_dir == "/home/alice/manual_exp"
        assert requeued.command == "python train.py --resume"
        assert requeued.walltime_limit_minutes == 270
    finally:
        store.close()


def test_running_handover_deadlock_auto_clear_and_allow_web_submit_policy(tmp_path):
    jobs = [
        _running_job("101", "alice", qos="normal", walltime_minutes=300, elapsed_minutes=60),
        _pending_job("201", "bob", qos="normal", priority=2200),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs, allow_web_submit=False)
    try:
        alice_web = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="pol-aw")
        bob_web = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="pol-bw")
        alice_cli_tok = _mint_bearer_token(
            app, clock, node_id="node-3", local_username="alice", scope="cli", nonce="pol-ac"
        )

        created = bob_web.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "201", "target_job_id": "101"},
        )
        assert created.status_code == 200
        swap_id = created.json()["swap_id"]

        # Web preview warns & Web execution is blocked (403) without cancelling #101
        hp = alice_web.get(f"/api/v1/swaps/{swap_id}/handover-preview")
        assert hp.status_code == 200
        assert hp.json()["eligible"] is False
        assert hp.json()["blocker_message"] is not None
        assert (
            alice_web.post(
                f"/api/v1/swaps/{swap_id}/respond",
                json={"decision": "yield_requeue", "checkpoint_confirmed": True},
            ).status_code
            == 403
        )
        assert slurm.get_job("node-3", "101").raw_state == "RUNNING"

        # CLI Bearer token succeeds
        cli_client = TestClient(app)
        cli_ok = cli_client.post(
            f"/api/v1/swaps/{swap_id}/respond",
            headers={"Authorization": f"Bearer {alice_cli_tok}"},
            json={"decision": "yield_requeue", "checkpoint_confirmed": True},
        )
        assert cli_ok.status_code == 200, cli_ok.text
        new_id = cli_ok.json()["requeued_job_id"]
        assert slurm.get_job("node-3", new_id).dependency == "after:201"

        # Cancelling #201 before start auto-clears Dependency= on #A' without deadlock
        slurm.cancel_job("node-3", "201")
        app.state.nice_reconciler.reconcile_node("node-3", now=clock())
        assert slurm.get_job("node-3", new_id).dependency is None
    finally:
        store.close()


def test_cli_unified_swap_and_phase2_handover_end_to_end(tmp_path):
    jobs = [
        _running_job("101", "alice", qos="normal", walltime_minutes=300, elapsed_minutes=60),
        _pending_job("201", "bob", qos="normal", priority=2200),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice_tok = _mint_bearer_token(
            app, clock, node_id="node-3", local_username="alice", scope="cli", nonce="cli-a"
        )
        bob_tok = _mint_bearer_token(
            app, clock, node_id="node-3", local_username="bob", scope="cli", nonce="cli-b"
        )

        # Bob previews and creates swap targeting running #101 with blank reason/note
        c_prev, out_prev, _ = _run_cli(
            app, ["swap", "201", "101", "--node", "node-3", "--preview", "--json"], token=bob_tok
        )
        assert c_prev == 0
        assert json.loads(out_prev)["kind"] == "running_handover"

        c_create, out_create, _ = _run_cli(
            app, ["swap", "201", "101", "--node", "node-3", "--json"], token=bob_tok
        )
        assert c_create == 0
        swap_id = json.loads(out_create)["swap_id"]

        # Alice fails fast without --checkpoint-saved (exit code 2)
        c_bad, _, err_bad = _run_cli(
            app, ["swap", "--respond", swap_id, "--yield-requeue"], token=alice_tok
        )
        assert c_bad == 2
        assert "--checkpoint-saved" in err_bad

        # Alice previews Phase 2 handover
        c_hp, out_hp, _ = _run_cli(
            app, ["swap", "--respond", swap_id, "--preview", "--json"], token=alice_tok
        )
        assert c_hp == 0
        assert json.loads(out_hp)["requester_job"]["job_id"] == "201"

        # Alice executes Phase 2 Yield & Re-queue with manual command override
        c_exec, out_exec, _ = _run_cli(
            app,
            [
                "swap",
                "--respond",
                swap_id,
                "--yield-requeue",
                "--checkpoint-saved",
                "--work-dir",
                "/home/alice/secret_exp",
                "--command",
                "python resume.py --ckpt latest",
                "--json",
            ],
            token=alice_tok,
        )
        assert c_exec == 0, out_exec
        res = json.loads(out_exec)
        assert res["status"] == "applied"
        new_id = res["requeued_job_id"]
        assert slurm.get_job("node-3", new_id).command == "python resume.py --ckpt latest"
    finally:
        store.close()


def test_demo_app_node3_bob_3001_two_phase_handover_ready():
    from labrack.main import build_demo_app

    app = build_demo_app()
    clock = MutableClock(app.state.clock())
    alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="demo-a")
    carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="demo-c")
    bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="demo-b")

    # Alice (#3003, pos #2) requests swap targeting Bob (#3001, running #0)
    c = alice.post(
        "/api/v1/swaps",
        json={"node_id": "node-3", "requester_job_id": "3003", "target_job_id": "3001"},
    )
    assert c.status_code == 200, c.text
    swap_id = c.json()["swap_id"]
    assert c.json()["stage"] == "pending_peers"

    # Carol (#3002, pos #1) agrees in Phase 1
    p1 = carol.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"})
    assert p1.status_code == 200, p1.text
    assert p1.json()["stage"] == "running_owner"

    # Bob previews & executes Phase 2 Yield & Re-queue on #3001
    hp = bob.get(f"/api/v1/swaps/{swap_id}/handover-preview")
    assert hp.status_code == 200, hp.text
    assert hp.json()["recoverable"] is True
    assert hp.json()["eligible"] is True
    assert hp.json()["work_dir"] == "/home/bob/exp_v2"

    ex = bob.post(
        f"/api/v1/swaps/{swap_id}/respond",
        json={"decision": "yield_requeue", "checkpoint_confirmed": True},
    )
    assert ex.status_code == 200, ex.text
    assert ex.json()["status"] == "applied"
    assert ex.json()["requeued_job_id"] is not None


def test_priority_qos_never_penalized_by_fairshare_and_voluntary_yield_plus_undo(tmp_path):
    # PriorityWeightQOS=10000 scale: priority=10000, normal=2000
    jobs = [
        _pending_job("301", "alice", qos="priority", priority=10000, submitted_offset_minutes=60),
        _pending_job("302", "bob", qos="normal", priority=2000, submitted_offset_minutes=50),
        _pending_job("303", "carol_c", qos="long", priority=2000, submitted_offset_minutes=40),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        # Heavy Fairshare accumulator for Alice -> applies to normal/long, NEVER to priority!
        store.upsert_fairshare_accumulator(
            user_id="alice",
            decayed_gpu_minutes=2880.0,
            last_updated_at=clock.current,
        )
        reconciler: NiceReconciler = app.state.nice_reconciler
        reconciler.reconcile_node("node-3", now=clock.current)
        assert slurm.get_job("node-3", "301").nice == 0
        assert slurm.get_job("node-3", "301").priority == 10000

        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="py-a")
        # Alice yields #301 (priority 10000) behind #302 (normal 2000): exact B.priority - 1 -> +8001 Nice -> prio 1999
        y = alice.post("/api/v1/jobs/node-3/301/yield", json={"undo": False})
        assert y.status_code == 200, y.text
        ydata = y.json()
        assert ydata["yield_offset"] == 8001
        assert ydata["applied_nice"] == 8001
        assert _queue_job_ids(alice, "node-3") == ["302", "303", "301"]
        assert slurm.get_job("node-3", "301").qos == "priority"

        # Explanation on pending priority job reflects active voluntary step-back
        detail = alice.get("/api/v1/jobs/node-3/301").json()
        assert "voluntary step-back is active" in detail["fairshare_explanation"]

        # Undo restores Nice=0 and #1 position without altering QOS
        u = alice.post("/api/v1/jobs/node-3/301/yield", json={"undo": True})
        assert u.status_code == 200, u.text
        assert u.json()["applied_nice"] == 0
        assert _queue_job_ids(alice, "node-3") == ["301", "302", "303"]
        assert slurm.get_job("node-3", "301").nice == 0
        assert slurm.get_job("node-3", "301").qos == "priority"
    finally:
        store.close()


def test_normal_to_priority_adjacent_and_multihop_swaps_including_aged_priority_13500(tmp_path):
    dave = UserIdentityConfig(
        user_id="dave",
        display_name="Dave",
        aliases={"node-3": "dave"},
        is_admin=False,
    )
    # Part A: Default priority (10000) vs normal (2000) -> Path 1 (requester Nice = -8050)
    jobs_a = [
        _pending_job("401", "alice", qos="priority", priority=10000, submitted_offset_minutes=60),
        _pending_job("402", "bob", qos="normal", priority=2000, submitted_offset_minutes=50),
    ]
    app_a, clock_a, store_a, slurm_a, _, _ = _make_harness(tmp_path / "pa", jobs=jobs_a)
    try:
        alice_a = _mint_web_client(app_a, clock_a, node_id="node-3", local_username="alice", nonce="pa-a")
        bob_a = _mint_web_client(app_a, clock_a, node_id="node-3", local_username="bob", nonce="pa-b")

        c_a = bob_a.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "402", "target_job_id": "401"},
        )
        assert c_a.status_code == 200, c_a.text
        swp_a = c_a.json()["swap_id"]
        ag_a = alice_a.post(f"/api/v1/swaps/{swp_a}/respond", json={"decision": "agree"})
        assert ag_a.status_code == 200, ag_a.text
        assert ag_a.json()["status"] == "applied"
        assert _queue_job_ids(bob_a, "node-3") == ["402", "401"]

        j402 = slurm_a.get_job("node-3", "402")
        j401 = slurm_a.get_job("node-3", "401")
        assert j402.qos == "normal" and j402.nice == -8050 and j402.priority == 10050
        assert j401.qos == "priority" and j401.nice == 0 and j401.priority == 10000
    finally:
        store_a.close()

    # Part B: Aged priority (13500) + second priority (10000) + trailing normal (1500)
    # Dave (#504, normal 2000) swaps ahead of aged priority #501 (13500), bypassing #501 (Alice) & #502 (Bob, priority 10000).
    # Path 2 clamps Dave to Nice=-10000 (prio 12000) and pushes #501 via minimal positive swap_offset <= +10000
    # while keeping #501 > #502 > #503 (trailing normal 1500) and leaving ALL QOSes unchanged!
    jobs_b = [
        _pending_job("501", "alice", qos="priority", priority=13500, submitted_offset_minutes=90),
        _pending_job("502", "bob", qos="priority", priority=10000, submitted_offset_minutes=70),
        _pending_job("504", "dave", qos="normal", priority=2000, submitted_offset_minutes=50),
        _pending_job("503", "carol_c", qos="normal", priority=1500, submitted_offset_minutes=30),
    ]
    app_b, clock_b, store_b, slurm_b, _, _ = _make_harness(
        tmp_path / "pb", jobs=jobs_b, extra_users=[dave]
    )
    try:
        alice_b = _mint_web_client(app_b, clock_b, node_id="node-3", local_username="alice", nonce="pb-a")
        bob_b = _mint_web_client(app_b, clock_b, node_id="node-3", local_username="bob", nonce="pb-b")
        dave_b = _mint_web_client(app_b, clock_b, node_id="node-3", local_username="dave", nonce="pb-d")

        prev_b = dave_b.post(
            "/api/v1/swaps/preview",
            json={"node_id": "node-3", "requester_job_id": "504", "target_job_id": "501"},
        )
        assert prev_b.status_code == 200, prev_b.text
        assert prev_b.json()["kind"] == "multihop"
        assert [o["user_id"] for o in prev_b.json()["bypassed_owners"]] == ["alice", "bob"]

        c_b = dave_b.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "504", "target_job_id": "501"},
        )
        assert c_b.status_code == 200, c_b.text
        swp_b = c_b.json()["swap_id"]

        assert alice_b.post(f"/api/v1/swaps/{swp_b}/respond", json={"decision": "agree"}).json()["status"] == "pending"
        final_b = bob_b.post(f"/api/v1/swaps/{swp_b}/respond", json={"decision": "agree"})
        assert final_b.status_code == 200, final_b.text
        assert final_b.json()["status"] == "applied"
        assert final_b.json()["consent_tag"] == "Swapped with Alice & Bob's consent"

        # Queue order strictly [504 (Dave), 501 (Alice aged priority), 502 (Bob priority), 503 (Carol trailing)]
        assert _queue_job_ids(dave_b, "node-3") == ["504", "501", "502", "503"]

        j504 = slurm_b.get_job("node-3", "504")
        j501 = slurm_b.get_job("node-3", "501")
        j502 = slurm_b.get_job("node-3", "502")
        assert j504.qos == "normal" and j504.nice == -10000 and j504.priority == 12000
        assert j501.qos == "priority" and 0 < j501.nice <= 10000 and j501.priority < 12000
        assert j502.qos == "priority" and 0 <= j502.nice <= 10000
        assert j501.priority > j502.priority > 1500

        # Audit log captures requester/target QOS and bypassed_offsets
        audits = [a for a in store_b.list_audit_log() if a.action == "peer_swap_applied"]
        assert len(audits) == 1
        assert audits[0].details["requester_qos"] == "normal"
        assert audits[0].details["target_qos"] == "priority"
        assert "501" in audits[0].details["bypassed_offsets"]

        # Subsequent Fairshare accrual on Dave + NiceReconciler ticks preserve [504, 501, 502, 503]
        store_b.upsert_fairshare_accumulator(
            user_id="dave",
            decayed_gpu_minutes=2880.0,
            last_updated_at=clock_b.current,
        )
        app_b.state.nice_reconciler.reconcile_node("node-3", now=clock_b.current)
        assert _queue_job_ids(dave_b, "node-3") == ["504", "501", "502", "503"]
        assert slurm_b.get_job("node-3", "504").nice == -10000
    finally:
        store_b.close()


def test_path2_swap_exact_12000_tie_pushes_target_strictly_below_requester(tmp_path):
    # Exact 12000 == 12000 tie: normal (2000, Nice=0) at Nice=-10000 reaches 12000 == target priority (12000, Nice=0).
    # Path 2 MUST still push target strictly below requester (12000 > 11950, target Nice=50) without altering QOS.
    jobs = [
        _pending_job("551", "alice", qos="priority", priority=12000, nice=0, submitted_offset_minutes=60),
        _pending_job("552", "bob", qos="normal", priority=2000, nice=0, submitted_offset_minutes=50),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="tie-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="tie-b")

        create = bob.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "552", "target_job_id": "551"},
        )
        assert create.status_code == 200, create.text
        swap_id = create.json()["swap_id"]

        agree = alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"})
        assert agree.status_code == 200, agree.text
        assert agree.json()["status"] == "applied"
        assert _queue_job_ids(bob, "node-3") == ["552", "551"]

        j552 = slurm.get_job("node-3", "552")
        j551 = slurm.get_job("node-3", "551")
        assert j552 is not None and j551 is not None
        assert j552.qos == "normal" and j552.nice == -10000 and j552.priority == 12000
        assert j551.qos == "priority" and j551.nice == 50 and j551.priority == 11950
        assert j552.priority > j551.priority
    finally:
        store.close()


@pytest.mark.parametrize("escalated_role", ["target", "requester"])
def test_mid_consent_qos_escalation_aborts_safely_on_requester_and_target(
    tmp_path, escalated_role
):
    # Target #601 starts at priority=7000 (aged normal) so even if requester #602 (1800)
    # is promoted from normal -> priority (5800), #602 stays strictly behind #601 and aborts
    # specifically due to QOS snapshot mismatch.
    jobs = [
        _pending_job("601", "alice", qos="normal", priority=7000, submitted_offset_minutes=50),
        _pending_job("602", "bob", qos="normal", priority=1800, submitted_offset_minutes=40),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce=f"mq-a-{escalated_role}")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce=f"mq-b-{escalated_role}")

        c = bob.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "602", "target_job_id": "601"},
        )
        assert c.status_code == 200
        swap_id = c.json()["swap_id"]

        escalated_jid = "601" if escalated_role == "target" else "602"
        slurm.update_job_qos("node-3", escalated_jid, "priority")
        nice_before = {j.job_id: j.nice for j in slurm.list_jobs("node-3")}

        resp = alice.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "aborted"
        assert {j.job_id: j.nice for j in slurm.list_jobs("node-3")} == nice_before
        assert store.get_swap_applied_offset("node-3", "602") is None
        aborted_audits = [
            a
            for a in store.list_audit_log()
            if a.action == "peer_swap_aborted" and a.target_id == swap_id
        ]
        assert len(aborted_audits) == 1
        assert "changed qos" in (aborted_audits[0].reason or "").lower()
    finally:
        store.close()


def test_sqlite_migration_upgrades_pre_d008_database_cleanly(tmp_path):
    db_path = tmp_path / "legacy_pre_d008.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE job_templates (
            template_id TEXT PRIMARY KEY,
            owner_user_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            local_username TEXT NOT NULL,
            last_job_id TEXT,
            qos TEXT NOT NULL,
            gpu_count INTEGER NOT NULL,
            cpus INTEGER NOT NULL,
            mem_gb REAL NOT NULL,
            walltime_minutes INTEGER NOT NULL,
            work_dir TEXT NOT NULL,
            script_path TEXT,
            command TEXT,
            reservation_name TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE swap_requests (
            swap_id TEXT PRIMARY KEY,
            node_id TEXT NOT NULL,
            requester_user_id TEXT NOT NULL,
            requester_job_id TEXT NOT NULL,
            target_job_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            reason_chip TEXT,
            note TEXT,
            bypassed_jobs_json TEXT NOT NULL,
            consents_json TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            resolved_at TEXT
        );
        """
    )
    now_iso = INITIAL_NOW.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    conn.execute(
        """
        INSERT INTO job_templates VALUES (
            'tpl_legacy_1', 'alice', 'node-3', 'alice', '888',
            'normal', 1, 30, 58.0, 360, '/home/alice/exp', '/home/alice/exp/run.sh',
            NULL, NULL, ?, ?
        )
        """,
        (now_iso, now_iso),
    )
    conn.execute(
        """
        INSERT INTO swap_requests VALUES (
            'swp_legacy_1', 'node-3', 'bob', '902', '901', 'adjacent',
            'Short quick test', NULL, ?, '{"alice":"pending"}', 'pending', ?, ?, NULL
        )
        """,
        (json.dumps([{"job_id": "901", "qos": "long"}]), now_iso, now_iso),
    )
    conn.commit()
    conn.close()

    store = OperationalStore(str(db_path))
    try:
        # Verify migrated columns & table exist
        tpl = store.get_job_template_by_last_job("node-3", "888", "alice")
        assert tpl is not None
        assert tpl.template_id == "tpl_legacy_1"
        assert tpl.partition is None
        assert tpl.min_vram_gb is None

        swp = store.get_swap_request("swp_legacy_1")
        assert swp is not None
        assert swp.requester_qos == "normal"
        assert swp.target_qos == "normal"
        assert swp.bypassed_job_qoses == {"901": "long"}

        # Verify yield_resume_overrides table is functional after migration
        yr = store.upsert_yield_resume_override(
            node_id="node-3",
            job_id="889",
            original_job_id="888",
            owner_user_id="alice",
            after_job_id="901",
            yield_resume_offset=-500,
            remaining_walltime_minutes=200,
            active=True,
        )
        assert yr.job_id == "889"
        assert len(store.list_active_yield_resume_overrides("node-3")) == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# CLI (`lab yield` / `lab swap`) D-008 Tests
# ---------------------------------------------------------------------------




def test_sqlite_legacy_check_constraint_migration_atomic_and_dirty_status_recovery(tmp_path):
    """P1-1: Explicit legacy CHECK(kind IN ('adjacent','multihop')) migrates atomically,
    cleans leftover swap_requests_v2, normalizes unknown legacy status to 'expired',
    accepts running_handover inserts, and re-opens idempotently.
    """
    import sqlite3

    db_path = tmp_path / "legacy_check.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE swap_requests (
            swap_id TEXT PRIMARY KEY,
            node_id TEXT NOT NULL,
            requester_user_id TEXT NOT NULL,
            requester_job_id TEXT NOT NULL,
            target_job_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('adjacent','multihop')),
            reason_chip TEXT,
            note TEXT,
            bypassed_jobs_json TEXT NOT NULL,
            consents_json TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            resolved_at TEXT
        );
        CREATE TABLE swap_requests_v2 (dummy TEXT);
        INSERT INTO swap_requests VALUES (
            'swp_dirty', 'node-3', 'bob', '202', '201', 'adjacent',
            NULL, NULL, '[]', '{}', 'weird_legacy_status',
            '2026-12-10T00:00:00+00:00', '2026-12-10T00:30:00+00:00', NULL
        );
        """
    )
    conn.commit()
    conn.close()

    store = OperationalStore(str(db_path))
    try:
        dirty = store.get_swap_request("swp_dirty")
        assert dirty is not None
        assert dirty.status == "expired"
        assert dirty.stage == "pending_peers"

        # Insert a running_handover record (proves CHECK constraint was upgraded)
        from labrack.store import SwapRequestRecord

        rh = SwapRequestRecord(
            swap_id="swp_rh_migrated",
            node_id="node-3",
            requester_user_id="bob",
            requester_job_id="202",
            target_job_id="101",
            kind="running_handover",
            reason_chip=None,
            note=None,
            bypassed_jobs=[],
            consents={},
            status="pending",
            created_at=INITIAL_NOW,
            expires_at=INITIAL_NOW + timedelta(minutes=30),
            stage="running_owner",
            running_target_owner_user_id="alice",
            running_owner_decision="pending",
            phase2_started_at=INITIAL_NOW,
        )
        store.create_swap_request(rh)
        assert store.get_swap_request("swp_rh_migrated").kind == "running_handover"
    finally:
        store.close()

    # Re-open idempotently
    store2 = OperationalStore(str(db_path))
    try:
        assert store2.get_swap_request("swp_rh_migrated") is not None
    finally:
        store2.close()


def test_phase2_cancel_failure_rolls_back_step1_queue_order_and_aborts(tmp_path):
    """P1-2: If cancel_job fails during Phase 2 execution, Step 1 offsets/overrides
    are rolled back, queue order returns to ['201', '202'], swap becomes aborted,
    Inbox card is dismissed, and all participants receive 1-to-1 notifications.
    """
    jobs = [
        _running_job("101", "alice", qos="normal", walltime_minutes=300, elapsed_minutes=60),
        _pending_job("201", "bob", qos="normal", priority=2200, submitted_offset_minutes=40),
        _pending_job("202", "carol_c", qos="normal", priority=1800, submitted_offset_minutes=30),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="cf-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="cf-b")
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="cf-c")

        c = carol.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "202", "target_job_id": "101"},
        )
        swap_id = c.json()["swap_id"]
        assert bob.post(f"/api/v1/swaps/{swap_id}/respond", json={"decision": "agree"}).status_code == 200
        alice_card = next(
            n for n in store.list_notifications("alice") if n.action_type == "swap_handover"
        )

        # Inject cancel_job failure
        from labrack.adapters.ports import AdapterError

        def _boom_cancel(node_id: str, job_id: str) -> None:
            raise AdapterError("simulated scancel failure")

        slurm.cancel_job = _boom_cancel  # type: ignore[method-assign]

        r = alice.post(
            f"/api/v1/swaps/{swap_id}/respond",
            json={"decision": "yield_requeue", "checkpoint_confirmed": True},
        )
        assert r.status_code == 502

        # Queue order restored to ['201', '202'], offsets cleaned up, #101 still RUNNING
        assert _queue_job_ids(carol, "node-3") == ["201", "202"]
        assert store.get_swap_applied_offset("node-3", "202") is None
        assert slurm.get_job("node-3", "101").raw_state == "RUNNING"
        assert store.get_swap_request(swap_id).status == "aborted"
        assert store.get_notification(alice_card.message_id).status == "dismissed"
        for uid in ("alice", "bob", "carol"):
            assert any(
                n.action_type == "swap_aborted" and n.action_payload.get("swap_id") == swap_id
                for n in store.list_notifications(uid)
            )
    finally:
        store.close()


def test_phase2_submit_failure_preserves_manual_template_marks_aborted_and_notifies(tmp_path):
    """P1-3: If submit_job fails after cancel_job succeeds, the owner's manually
    supplied Phase 2 template is preserved in job_templates, swap transitions to
    terminal aborted, notifications accurately state #0 was cancelled, and a repeat
    respond returns 409 without claiming '#0 was not cancelled'.
    """
    jobs = [
        _running_job(
            "105",
            "alice",
            qos="normal",
            walltime_minutes=300,
            elapsed_minutes=30,
            work_dir=None,
            script_path=None,
            command=None,
        ),
        _pending_job("201", "bob", qos="normal", priority=2200),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs, allow_all_paths=True)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="sf-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="sf-b")

        c = bob.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "201", "target_job_id": "105"},
        )
        swap_id = c.json()["swap_id"]
        alice_card = next(
            n for n in store.list_notifications("alice") if n.action_type == "swap_handover"
        )

        from labrack.adapters.ports import AdapterError

        def _boom_submit(submission):
            raise AdapterError("simulated sbatch rejection")

        slurm.submit_job = _boom_submit  # type: ignore[method-assign]

        r = alice.post(
            f"/api/v1/swaps/{swap_id}/respond",
            json={
                "decision": "yield_requeue",
                "checkpoint_confirmed": True,
                "work_dir": "/home/alice/manual_saved",
                "command": "python resume_exp.py --ckpt last.pt",
            },
        )
        assert r.status_code == 502
        assert slurm.get_job("node-3", "105").raw_state == "CANCELLED"

        # Manual template was preserved BEFORE cancel!
        saved_tpl = store.get_job_template_by_last_job("node-3", "105", "alice")
        assert saved_tpl is not None
        assert saved_tpl.work_dir == "/home/alice/manual_saved"
        assert saved_tpl.command == "python resume_exp.py --ckpt last.pt"

        # Swap is terminal aborted, card dismissed, notifications state #105 was cancelled
        assert store.get_swap_request(swap_id).status == "aborted"
        assert store.get_notification(alice_card.message_id).status == "dismissed"
        for uid in ("alice", "bob"):
            abort_notes = [
                n
                for n in store.list_notifications(uid)
                if n.action_type == "swap_aborted" and n.action_payload.get("swap_id") == swap_id
            ]
            assert len(abort_notes) == 1
            assert "was cancelled" in abort_notes[0].body
            assert "was not cancelled" not in abort_notes[0].body

        # Retrying respond returns 409 cleanly
        r2 = alice.post(
            f"/api/v1/swaps/{swap_id}/respond",
            json={"decision": "yield_requeue", "checkpoint_confirmed": True},
        )
        assert r2.status_code == 409
    finally:
        store.close()


def test_p2_security_unmapped_duplicate_race_wording_expiry_and_cli_mutex(tmp_path):
    """P2: Phase 1 authz precedence (403), unmapped #0 rejection (400), single active
    running_handover per #0 (409), Phase 2 race abort wording, running_handover expiry
    wording, and CLI mutually exclusive flag exit code 2.
    """
    jobs = [
        _running_job("101", "alice", qos="normal", walltime_minutes=300, elapsed_minutes=60),
        _running_job("109", "ghost_unmapped", qos="normal", walltime_minutes=300, elapsed_minutes=60),
        _pending_job("201", "bob", qos="normal", priority=2200, submitted_offset_minutes=40),
        _pending_job("202", "carol_c", qos="normal", priority=1800, submitted_offset_minutes=30),
    ]
    app, clock, store, slurm, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        alice = _mint_web_client(app, clock, node_id="node-3", local_username="alice", nonce="p2-a")
        bob = _mint_web_client(app, clock, node_id="node-3", local_username="bob", nonce="p2-b")
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="p2-c")

        # 1. Unmapped running #109 -> 400
        assert (
            bob.post(
                "/api/v1/swaps/preview",
                json={"node_id": "node-3", "requester_job_id": "201", "target_job_id": "109"},
            ).status_code
            == 400
        )

        # 2. Carol (#202) -> Alice (#101): Phase 1 active (Bob is consenter)
        c1 = carol.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "202", "target_job_id": "101"},
        )
        assert c1.status_code == 200
        s1_id = c1.json()["swap_id"]

        # Duplicate active running_handover for the SAME running target #101 (even from Bob!) -> 409
        dup = bob.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "201", "target_job_id": "101"},
        )
        assert dup.status_code == 409

        # Authz precedence during Phase 1:
        # - Unrelated user (Bob/Carol) calling handover-preview -> 403 (not 409)
        assert bob.get(f"/api/v1/swaps/{s1_id}/handover-preview").status_code == 403
        assert carol.get(f"/api/v1/swaps/{s1_id}/handover-preview").status_code == 403
        # - #0 owner (Alice) calling respond with yield_requeue during Phase 1 -> 403 (not 400)
        assert (
            alice.post(
                f"/api/v1/swaps/{s1_id}/respond",
                json={"decision": "yield_requeue", "checkpoint_confirmed": True},
            ).status_code
            == 403
        )

        # 3. Expiry during Phase 1 uses '→' and Phase 1 wording
        clock.advance(minutes=31)
        assert bob.get("/api/v1/swaps").status_code == 200
        exp_notes = [
            n for n in store.list_notifications("carol") if n.action_type == "swap_expired"
        ]
        assert len(exp_notes) == 1
        assert "→" in exp_notes[0].body
        assert "Phase 1" in exp_notes[0].body

        # 4. Phase 2 race: #k (#201) cancels mid-Phase 2 -> abort wording says 'remains running untouched'
        c2 = bob.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "201", "target_job_id": "101"},
        )
        assert c2.status_code == 200
        s2_id = c2.json()["swap_id"]
        slurm.cancel_job("node-3", "201")
        r_race = alice.post(
            f"/api/v1/swaps/{s2_id}/respond",
            json={"decision": "yield_requeue", "checkpoint_confirmed": True},
        )
        assert r_race.status_code == 409
        alice_abort = [
            n for n in store.list_notifications("alice") if n.action_type == "swap_aborted"
        ][-1]
        assert "remains running untouched" in alice_abort.body

        # 5. CLI mutually exclusive flags -> exit code 2 without network calls
        alice_tok = _mint_bearer_token(
            app, clock, node_id="node-3", local_username="alice", scope="cli", nonce="p2-cli"
        )
        for bad_argv in (
            ["swap", "201", "101", "--respond", s2_id, "--agree"],
            ["swap", "--respond", s2_id, "--agree", "--checkpoint-saved"],
            ["swap", "--respond", s2_id, "--not-now", "--work-dir", "/tmp"],
            ["swap", "201", "101", "--agree"],
        ):
            code, _, err = _run_cli(app, bad_argv, token=alice_tok)
            assert code == 2, f"Expected exit 2 for {bad_argv}, got {code}"
            assert "Error:" in err
    finally:
        store.close()


def test_phase1_inbox_card_includes_affected_own_jobs_and_clear_body(tmp_path):
    """Note improvement 1: Phase 1 inbox cards carry per-recipient affected_own_jobs
    with current_position -> projected_position and distinguish target vs own affected jobs.
    """
    jobs = [
        _running_job("101", "alice", qos="normal", walltime_minutes=300, elapsed_minutes=60),
        _pending_job("201", "bob", qos="normal", priority=2400, submitted_offset_minutes=50),
        _pending_job("202", "bob", qos="normal", priority=2100, submitted_offset_minutes=40),
        _pending_job("203", "carol_c", qos="normal", priority=1800, submitted_offset_minutes=30),
    ]
    app, clock, store, _, _, _ = _make_harness(tmp_path, jobs=jobs)
    try:
        carol = _mint_web_client(app, clock, node_id="node-3", local_username="carol_c", nonce="aff-c")
        c = carol.post(
            "/api/v1/swaps",
            json={"node_id": "node-3", "requester_job_id": "203", "target_job_id": "101"},
        )
        assert c.status_code == 200
        bob_card = next(
            n for n in store.list_notifications("bob") if n.action_type == "swap_respond"
        )
        assert bob_card.action_payload["affected_own_jobs"] == [
            {"job_id": "201", "current_position": 1, "projected_position": 2},
            {"job_id": "202", "current_position": 2, "projected_position": 3},
        ]
        assert "running job #101" in bob_card.body
        assert "#201 (#1 → #2), #202 (#2 → #3)" in bob_card.body
    finally:
        store.close()


def test_voluntary_yield_exact_b_priority_minus_1_and_tie_group_tradeoff_a(tmp_path):
    """Note improvement 2: Voluntary Yield places A at exactly B.priority - 1 without
    a 200-pt floor, moving strictly 1 slot behind B when B > C, and cleanly behind
    the (B, C) tie group without touching B or C when B.priority == C.priority.
    """
    # Case 1: distinct priorities A(1000) > B(950) > C(900) -> A lands at 949, strictly between B and C
    jobs_distinct = [
        _pending_job("601", "alice", priority=1000, submitted_offset_minutes=40),
        _pending_job("602", "bob", priority=950, submitted_offset_minutes=30),
        _pending_job("603", "carol_c", priority=900, submitted_offset_minutes=20),
    ]
    app1, clock1, store1, slurm1, _, _ = _make_harness(tmp_path / "c1", jobs=jobs_distinct)
    try:
        alice = _mint_web_client(app1, clock1, node_id="node-3", local_username="alice", nonce="sb1-a")
        y = alice.post("/api/v1/jobs/node-3/601/yield", json={"undo": False})
        assert y.status_code == 200
        assert y.json()["yield_offset"] == 51  # 1000 - (950 - 1) = 51
        assert slurm1.get_job("node-3", "601").priority == 949
        assert _queue_job_ids(alice, "node-3") == ["602", "601", "603"]

        # Undo restores original order cleanly
        u = alice.post("/api/v1/jobs/node-3/601/yield", json={"undo": True})
        assert u.status_code == 200
        assert slurm1.get_job("node-3", "601").priority == 1000
        assert _queue_job_ids(alice, "node-3") == ["601", "602", "603"]
    finally:
        store1.close()

    # Case 2 (Trade-off A): tie group B(950) == C(950) > D(900) -> A lands at 949 behind (B, C) without touching B or C
    jobs_tie = [
        _pending_job("701", "alice", priority=1000, submitted_offset_minutes=50),
        _pending_job("702", "bob", priority=950, submitted_offset_minutes=40),
        _pending_job("703", "carol_c", priority=950, submitted_offset_minutes=30),
        _pending_job("704", "bob", priority=900, submitted_offset_minutes=20),
    ]
    app2, clock2, store2, slurm2, _, _ = _make_harness(tmp_path / "c2", jobs=jobs_tie)
    try:
        alice = _mint_web_client(app2, clock2, node_id="node-3", local_username="alice", nonce="sb2-a")
        y = alice.post("/api/v1/jobs/node-3/701/yield", json={"undo": False})
        assert y.status_code == 200
        assert y.json()["yield_offset"] == 51
        assert slurm2.get_job("node-3", "701").priority == 949
        assert slurm2.get_job("node-3", "702").nice == 0
        assert slurm2.get_job("node-3", "703").nice == 0
        assert _queue_job_ids(alice, "node-3") == ["702", "703", "701", "704"]
    finally:
        store2.close()
