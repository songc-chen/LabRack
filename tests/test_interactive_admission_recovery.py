"""Acceptance scenarios for interactive admission, refusal handling, audited recovery, and dev/priority coexistence."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from labrack import cli, commands_dev, mcp_server, session_runtime
from labrack.adapters import FakeIdentityVerifierAdapter, lease as lease_adapter
from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.lease import SchedulerFailure, parse_submission_refusal, submission_rejected
from labrack.adapters.ports import AdapterError
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.client import LabApiClient, LabApiError
from labrack.main import build_demo_app
from labrack.models import RawJobSubmission, RawSlurmJob, RawSlurmNode
from labrack.node_agent import create_node_agent_app, detect_interactive_coexistence
from labrack.services.leases import (
    LeaseService,
    downgrade_lease_slot_constraint,
    migrate_lease_schema,
)
from labrack.store import OperationalStore
from test_lease_lifecycle import Scenario

TWO_LINE_DEV_CONFLICT = (
    "labrack-allocate: error: [LabRack] You already have an active or pending "
    "interactive allocation (Job 123, QOS dev). Release it or rejoin with `lab dev`.\n"
    "labrack-allocate: error: Unspecified error\n"
)
TWO_LINE_PRIO_CONFLICT = (
    "labrack-allocate: error: [LabRack] Your priority interactive allocation "
    "(Job 456, QOS priority) is already running. Reconnect with `lab dev` or release "
    "it before starting a new dev allocation.\n"
    "labrack-allocate: error: Unspecified error\n"
)
TWO_LINE_SBATCH_CONFLICT = (
    "sbatch: error: [LabRack] You already have an active or pending priority "
    "interactive allocation (Job 789, QOS priority). Release it or rejoin with `lab dev`.\n"
    "sbatch: error: Batch job submission failed: Unspecified error\n"
)


def _auth_headers(client: TestClient, username: str = "bob", scope: str = "cli") -> dict[str, str]:
    now = client.app.state.clock()
    assertion = {
        "node_id": "node-1",
        "local_username": username,
        "uid": 1001,
        "nonce": uuid4().hex,
        "issued_at": now,
    }
    assertion["proof"] = FakeIdentityVerifierAdapter.make_proof(**assertion)
    assertion["issued_at"] = now.isoformat()
    assertion["mechanism"] = "so_peercred"
    resp = client.post(
        "/api/v1/auth/tokens",
        json={"scope": scope, "label": f"test-{username}-{scope}", "assertion": assertion},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


# ---------------------------------------------------------------------------
# Ticket 02 · Refusal classification, provenance, and incident 01 regression
# ---------------------------------------------------------------------------


def test_refusal_parser_provenance_and_negative_guards():
    # Proven two-line controller conflicts (dev, priority, sbatch)
    dev_parsed = parse_submission_refusal(SchedulerFailure("labrack-allocate", 1, TWO_LINE_DEV_CONFLICT))
    assert dev_parsed is not None
    assert dev_parsed["conflict_job_id"] == "123"
    assert dev_parsed["conflict_qos"] == "dev"
    assert "lab dev" in dev_parsed["next_step"]

    prio_parsed = parse_submission_refusal(SchedulerFailure("labrack-allocate", 1, TWO_LINE_PRIO_CONFLICT))
    assert prio_parsed is not None
    assert prio_parsed["conflict_job_id"] == "456"
    assert prio_parsed["conflict_qos"] == "priority"
    assert prio_parsed["kind"] == "priority_running"

    sbatch_parsed = parse_submission_refusal(SchedulerFailure("sbatch", 1, TWO_LINE_SBATCH_CONFLICT))
    assert sbatch_parsed is not None
    assert sbatch_parsed["conflict_job_id"] == "789"
    assert sbatch_parsed["conflict_qos"] == "priority"

    # Negative guards: NEVER treat generic trailing errors, timeouts, partial lines,
    # wrong exit codes, wrong commands, or mismatched trailing lines as proven refusals.
    for cmd, rc, stderr in (
        ("labrack-allocate", 1, "labrack-allocate: error: Unspecified error\n"),
        ("sbatch", 1, "sbatch: error: Batch job submission failed: Unspecified error\n"),
        ("labrack-allocate", 1, "labrack-allocate: error: Socket timed out on send/recv operation\n"),
        ("labrack-allocate", 1, "labrack-allocate: error: [LabRack] You already have an active or pending interactive allocation\n"),
        ("labrack-allocate", 2, TWO_LINE_DEV_CONFLICT),
        ("scontrol", 1, TWO_LINE_DEV_CONFLICT),
        ("squeue", 1, TWO_LINE_DEV_CONFLICT),
        ("labrack-allocate", 1, ""),
        ("labrack-allocate", 1, TWO_LINE_DEV_CONFLICT + "extra trailing line\n"),
        # Strict command provenance: stderr prefix must match the executed command family.
        ("sbatch", 1, TWO_LINE_DEV_CONFLICT),
        ("labrack-allocate", 1, TWO_LINE_SBATCH_CONFLICT),
        (
            "labrack-allocate",
            1,
            "labrack-allocate: error: [LabRack] You already have an active or pending interactive allocation "
            "(Job 123, QOS dev). Release it or rejoin with `lab dev`.\n"
            "sbatch: error: Batch job submission failed: Unspecified error\n",
        ),
    ):
        assert not submission_rejected(SchedulerFailure(cmd, rc, stderr)), (cmd, rc, stderr)


def test_incident_01_replay_on_old_controller_frees_slot_and_preserves_dev(monkeypatch):
    """Replay observed 2026-12-29 incident: 2-GPU 72h approval refused by old controller."""
    case = Scenario()
    try:
        # 1. Researcher submits 2-GPU, 72-hour (4320m) reviewed interactive request.
        reviewed = case.call(
            "create", gpu_count=2, duration_minutes=4320, reason="72h training", key="req-1", status=202
        )
        # 2. Dev job enters queue while review is open.
        dev = case.call("create", gpu_count=1, duration_minutes=120, key="dev-1", status=202)
        assert dev["state"] == "queued"

        # 3. Simulate old controller returning the exact two-line conflict on approval.
        orig_submit = case.slurm.lease_submit

        def old_controller_refuse(record):
            if record["lease_id"] == reviewed["lease_id"]:
                raise SchedulerFailure("labrack-allocate", 1, TWO_LINE_DEV_CONFLICT)
            return orig_submit(record)

        monkeypatch.setattr(case.slurm, "lease_submit", old_controller_refuse)

        # Approval fails with 502, frees the priority slot, preserves dev untouched, and notifies owner once.
        failed = case.decide(reviewed, key="approve-1", status=502)
        assert failed["conflict_job_id"] == "123"
        assert failed["conflict_qos"] == "dev"
        assert "lab dev" in failed["next_step"]
        assert failed["raw_stderr"] == TWO_LINE_DEV_CONFLICT

        # Idempotent replay returns the exact same failure without duplicating notices.
        assert case.decide(reviewed, key="approve-1", status=502) == failed

        # No training job exists in Slurm; only the dev job remains untouched.
        jobs = case.slurm.list_jobs("node-1")
        assert len(jobs) == 1 and jobs[0].job_id == dev["job_id"]
        assert case.call("get", dev)["state"] == "queued"

        # Failed record is terminal and preserves history.
        refreshed = case.call("get", reviewed)
        assert refreshed["state"] == "failed" and not refreshed["stale"]
        assert refreshed["conflict_job_id"] == "123" and refreshed["conflict_qos"] == "dev"

        # Exactly one private failure explanation delivered to owner (no raw stderr leak in audit).
        failed_notices = [
            n.action_payload for n in case.store.list_notifications("bob")
            if n.action_payload["type"] == "lease.failed"
        ]
        assert len(failed_notices) == 1
        assert failed_notices[0]["data"]["conflict_job_id"] == "123"
        assert failed_notices[0]["data"]["conflict_qos"] == "dev"
        assert failed_notices[0]["data"]["next_step"]

        # Fresh eligible priority request with a fresh key succeeds immediately.
        monkeypatch.setattr(case.slurm, "lease_submit", orig_submit)
        fresh = case.call(
            "create", gpu_count=2, duration_minutes=4320, reason="Retry training", key="req-2", status=202
        )
        assert fresh["state"] == "awaiting_approval" and fresh["lease_id"] != reviewed["lease_id"]
    finally:
        case.store.close()


# ---------------------------------------------------------------------------
# Ticket 03 · Audited recovery for stalled submissions (rebind / terminal / reopen)
# ---------------------------------------------------------------------------


def _seed_stalled_approval(
    case: Scenario, *, raw_stderr: str | None = None, create_slurm_job: bool = False, terminal: str | None = None
) -> dict:
    """Create a priority lease whose approval stalled in state='submitting', stale=True."""
    reviewed = case.call(
        "create", gpu_count=2, duration_minutes=4320, reason="Stalled training", key=f"req-{uuid4().hex}", status=202
    )
    orig_submit = case.slurm.lease_submit

    def stall_submit(record):
        if create_slurm_job:
            snap = orig_submit(record)
            if terminal:
                stored = next(j for j in case.slurm._jobs[record["node_id"]] if j.job_id == snap["job_id"])
                stored.raw_state = terminal
                case.slurm._jobs[record["node_id"]].remove(stored)
                case.slurm._completed_jobs.setdefault(record["node_id"], []).append(stored)
        if raw_stderr is not None:
            raise SchedulerFailure("labrack-allocate", 1, raw_stderr)
        raise TimeoutError("Lost acknowledgement after submit")

    orig = case.slurm.lease_submit
    case.slurm.lease_submit = stall_submit
    try:
        resp = case.decide(reviewed, key=f"app-{uuid4().hex}", status=503)
        assert resp["error_code"] == "UNCERTAIN_OUTCOME" and resp["stale"] is True
    finally:
        case.slurm.lease_submit = orig
    return case.service._load(reviewed["lease_id"])


def test_recovery_rebinds_unique_live_and_terminal_allocations():
    case = Scenario()
    try:
        # 1. Live job hidden initially, then reconciled via admin recover -> rebinds once.
        stalled = _seed_stalled_approval(case, create_slurm_job=True)
        # Simulate delayed visibility by clearing job_id and re-saving stalled state.
        raw = case.service._load(stalled["lease_id"])
        raw["state"] = "submitting"
        raw["stale"] = True
        raw["job_id"] = None
        raw["submitted_at"] = None
        case.service._save(raw)
        # Recover via admin
        rec_key = "recover-live-1"
        code, recovered = case.service.execute(
            "alice", True, "recover", raw["lease_id"],
            {"expected_version": raw["version"], "reason": "Verified unique job in squeue"},
            rec_key,
        )
        assert code == 202 and recovered["state"] == "queued" and not recovered["stale"]
        assert recovered["job_id"] is not None
        assert recovered["last_recovery"]["resolution"] == "rebound"
        # Idempotent replay returns identical result with no extra job.
        assert case.service.execute(
            "alice", True, "recover", raw["lease_id"],
            {"expected_version": raw["version"], "reason": "Verified unique job in squeue"},
            rec_key,
        ) == (code, recovered)
        assert len(case.slurm.list_jobs("node-1")) == 1

        # Clean up first lease, then test terminal match in sacct with job_id=None!
        case.call("release", recovered)
        stalled_term = _seed_stalled_approval(case, create_slurm_job=True, terminal="CANCELLED")
        assert stalled_term["state"] == "submitting" and stalled_term["stale"] and stalled_term["job_id"] is None
        code2, rec_term = case.service.execute(
            "alice", True, "recover", stalled_term["lease_id"],
            {"expected_version": stalled_term["version"], "reason": "Found terminal accounting match"},
            "recover-term-1",
        )
        assert code2 == 200 and rec_term["state"] == "released" and not rec_term["stale"]
        assert rec_term["job_id"] is not None
        assert rec_term["last_recovery"]["resolution"] == "rebound_terminal"
    finally:
        case.store.close()


def test_recovery_reopens_proven_refusal_and_blocks_unproven_ambiguous_offline_and_concurrent():
    app = build_demo_app()
    try:
        with TestClient(app) as client:
            owner = _auth_headers(client, "bob", "cli")
            peer = _auth_headers(client, "carol", "cli")
            admin = _auth_headers(client, "alice_w1", "cli")
            agent = _auth_headers(client, "alice_w1", "agent")
            svc: LeaseService = app.state.lease_service

            # Seed a legacy pre-fix stalled record whose approval receipt has TWO_LINE_DEV_CONFLICT
            created = client.post(
                "/api/v1/leases",
                headers={**owner, "Idempotency-Key": "create-stalled"},
                json={"node_id": "node-1", "gpu_count": 2, "duration_minutes": 4320, "reason": "Training"},
            ).json()
            lid = created["lease_id"]
            rec = svc._load(lid)
            rec["state"] = "submitting"
            rec["stale"] = True
            rec["review_id"] = None
            rec["review_kind"] = None
            rec["version"] = 2
            rec["stalled_since"] = "2026-12-29T03:00:00Z"
            with svc.store._lock, svc.db:
                svc._save(rec)
                # Store receipt with the proven refusal (simulating pre-fix 503 receipt!)
                svc.db.execute(
                    "INSERT INTO lease_receipts VALUES(?,?,?)",
                    (
                        "legacy-approval-receipt",
                        "fp",
                        json.dumps([
                            503,
                            {
                                "status": 503,
                                "error_code": "UNCERTAIN_OUTCOME",
                                "lease_id": lid,
                                "stale": True,
                                "command": "labrack-allocate",
                                "exit_code": 1,
                                "raw_stderr": TWO_LINE_DEV_CONFLICT,
                            },
                        ]),
                    ),
                )

            # 1. Admin inbox surfaces stalled lease with refusal evidence; owner sees verification_pending.
            admin_inbox = client.get("/api/v1/admin/inbox", headers=admin).json()
            assert len(admin_inbox["stalled_leases"]) == 1
            stalled_view = admin_inbox["stalled_leases"][0]
            assert stalled_view["lease_id"] == lid
            assert "recover" in stalled_view["actions"]
            assert stalled_view["refusal_evidence"]["conflict_job_id"] == "123"
            owner_view = client.get(f"/api/v1/leases/{lid}", headers=owner).json()
            assert owner_view["verification_pending"] is True
            assert "recover" not in owner_view["actions"]

            # 2. Access control: owner, peer, and admin's agent token are forbidden (403).
            for caller in (owner, peer, agent):
                r = client.post(
                    f"/api/v1/leases/{lid}/recover",
                    headers={**caller, "Idempotency-Key": f"denied-{uuid4().hex}"},
                    json={"expected_version": 2, "reason": "Unauthorized"},
                )
                assert r.status_code == 403

            # 3. Offline scheduler -> 503 EVIDENCE_UNAVAILABLE, state stays protected.
            app.state.slurm.set_node_unreachable("node-1", True)
            offline = client.post(
                f"/api/v1/leases/{lid}/recover",
                headers={**admin, "Idempotency-Key": "rec-offline"},
                json={"expected_version": 2, "reason": "Node offline check"},
            )
            assert offline.status_code == 503 and offline.json()["error_code"] == "EVIDENCE_UNAVAILABLE"
            app.state.slurm.set_node_unreachable("node-1", False)

            # 4. Multiple matching jobs in Slurm -> 409 AMBIGUOUS_EVIDENCE, protected.
            now = app.state.clock()
            dup1 = RawSlurmJob(
                job_id="901", node_id="node-1", local_username="bob", qos="priority",
                raw_state="PENDING", gpu_count=2, walltime_limit_minutes=4320,
                submitted_at=now, lease_id=lid,
            )
            dup2 = dup1.model_copy(update={"job_id": "902"})
            app.state.slurm._jobs.setdefault("node-1", []).extend([dup1, dup2])
            amb = client.post(
                f"/api/v1/leases/{lid}/recover",
                headers={**admin, "Idempotency-Key": "rec-ambiguous"},
                json={"expected_version": 2, "reason": "Ambiguous check"},
            )
            assert amb.status_code == 409 and amb.json()["error_code"] == "AMBIGUOUS_EVIDENCE"
            app.state.slurm._jobs["node-1"] = [
                j for j in app.state.slurm._jobs["node-1"] if j.job_id not in {"901", "902"}
            ]

            # 5. Concurrent admin recovery race: exactly one reopens, the other gets 409 STALE_VERSION.
            gate = Barrier(2)

            def race_recover(idx: int):
                gate.wait()
                return svc.execute(
                    "alice", True, "recover", lid,
                    {"expected_version": 2, "reason": f"Reopen after proven refusal #{idx}"},
                    f"race-rec-{idx}",
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(race_recover, [1, 2]))
            assert sorted(code for code, _ in outcomes) == [202, 409]
            winner = next(body for code, body in outcomes if code == 202)
            assert winner["state"] == "awaiting_approval" and not winner["stale"]
            assert winner["review_id"] is not None
            assert winner["last_recovery"]["resolution"] == "reopened"
            # Reopening NEVER submits a Slurm job.
            assert not any(j.lease_id == lid for j in app.state.slurm.list_jobs("node-1"))

            # 6. Normal approval after reopening creates at most ONE Slurm job.
            approved = client.post(
                f"/api/v1/leases/{lid}/decisions",
                headers={**admin, "Idempotency-Key": "reapprove-1"},
                json={
                    "expected_version": winner["version"],
                    "review_id": winner["review_id"],
                    "decision": "approve",
                    "reason": "Re-approved after recovery",
                },
            )
            assert approved.status_code == 202, approved.text
            assert len([j for j in app.state.slurm.list_jobs("node-1") if j.lease_id == lid]) == 1

            # 7. Unproven refusal (timeout with no refusal receipt) CANNOT reopen (409 REFUSAL_NOT_PROVEN).
            stalled_unproven = client.post(
                "/api/v1/leases",
                headers={**peer, "Idempotency-Key": "carol-stalled"},
                json={"node_id": "node-1", "gpu_count": 2, "duration_minutes": 4320, "reason": "Timeout case"},
            ).json()
            c_rec = svc._load(stalled_unproven["lease_id"])
            c_rec.update(state="submitting", stale=True, review_id=None, review_kind=None, version=2)
            with svc.store._lock, svc.db:
                svc._save(c_rec)
            no_proof = client.post(
                f"/api/v1/leases/{stalled_unproven['lease_id']}/recover",
                headers={**admin, "Idempotency-Key": "rec-unproven"},
                json={"expected_version": 2, "reason": "Attempt reopen without proof"},
            )
            assert no_proof.status_code == 409 and no_proof.json()["error_code"] == "REFUSAL_NOT_PROVEN"
            assert svc._load(stalled_unproven["lease_id"])["state"] == "submitting"
    finally:
        app.state.store.close()


# ---------------------------------------------------------------------------
# Ticket 04 · Dev & Priority Coexistence, Start Orders, Races & Migration
# ---------------------------------------------------------------------------


def test_both_submission_orders_and_3gpu_dev_starts_first():
    """Verify dev before review, dev during review, dev while priority queued, and 3-GPU overlap."""
    case = Scenario()
    try:
        # Configure node-1 with 3 GPUs for the 3-GPU pilot scenario.
        case.config.nodes[0].gpu_count = 3
        case.slurm._nodes["node-1"].gpus_total = 3

        # Order A: dev created & running FIRST (1 GPU), then priority requested & approved (2 GPUs).
        dev = case.grant(case.call("create", gpu_count=1, duration_minutes=90, status=202))
        assert dev["lease_class"] == "dev" and dev["state"] == "running"

        # Same-class duplicate dev rejected.
        dup_dev = case.call("create", gpu_count=1, duration_minutes=60, status=409)
        assert dup_dev["error_code"] == "LEASE_EXISTS" and dup_dev["conflict_class"] == "dev"

        # Priority requested while dev is running -> awaiting_approval.
        prio_req = case.call(
            "create", gpu_count=2, duration_minutes=4320, reason="2-GPU training", status=202
        )
        assert prio_req["lease_class"] == "priority" and prio_req["state"] == "awaiting_approval"

        # Same-class duplicate priority rejected.
        dup_prio = case.call(
            "create", gpu_count=2, duration_minutes=240, reason="Second priority", status=409
        )
        assert dup_prio["error_code"] == "LEASE_EXISTS" and dup_prio["conflict_class"] == "priority"

        # Admin approves priority while dev is running -> enters Slurm immediately.
        prio_q = case.decide(prio_req, status=202)
        assert prio_q["state"] == "queued" and prio_q["job_id"] != dev["job_id"]

        # With only 1 GPU free (peer carol occupies GPU 1), 2-GPU priority cannot start on 1 GPU and stays queued; dev untouched.
        carol_job = case.slurm.submit_job(
            RawJobSubmission(
                node_id="node-1", local_username="carol", qos="normal",
                partition="main", gpu_count=1, walltime_limit_minutes=120,
                work_dir="/home/carol", command="python busy.py",
            )
        )
        case.slurm.start_job("node-1", carol_job.job_id, allocated_gpu_indices=[1])
        with pytest.raises(AdapterError, match="full GPU"):
            case.slurm.start_job("node-1", prio_q["job_id"], allocated_gpu_indices=[2])
        assert case.call("get", prio_q)["state"] == "queued"
        assert case.call("get", dev)["state"] == "running"

        # Once carol's GPU frees up (2 GPUs free), priority starts alongside dev!
        case.slurm.cancel_job("node-1", carol_job.job_id)
        case.slurm.start_job("node-1", prio_q["job_id"], allocated_gpu_indices=[1, 2])
        case.now += timedelta(minutes=20)
        prio_run = case.call("get", prio_q)
        dev_run = case.call("get", dev)
        assert prio_run["state"] == "running" and dev_run["state"] == "running"
        assert prio_run["lease_id"] != dev_run["lease_id"]

        # Disjoint GPU sets and independent walltime clocks!
        dev_job = case.slurm.get_job("node-1", dev_run["job_id"])
        prio_job = case.slurm.get_job("node-1", prio_run["job_id"])
        assert set(dev_job.allocated_gpu_indices).isdisjoint(set(prio_job.allocated_gpu_indices))
        assert dev_run["ends_at"] != prio_run["ends_at"]

        # Releasing dev leaves running priority completely intact.
        assert case.call("release", dev_run)["state"] == "released"
        assert case.call("get", prio_run)["state"] == "running"

        # Now no dev slot is occupied, but priority IS RUNNING -> fresh dev MUST BE REFUSED!
        blocked = case.call("create", gpu_count=1, duration_minutes=60, status=409)
        assert blocked["error_code"] == "LEASE_EXISTS"
        assert blocked["conflict_reason"] == "priority_running"
        assert blocked["conflict_job_id"] == prio_run["job_id"]
        assert blocked["next_step"] == "reconnect"

        # CPU-only dev is ALSO refused while priority is running (same rule for CPU-only and GPU dev).
        blocked_cpu = case.call("create", gpu_count=0, cpu_only=True, duration_minutes=60, status=409)
        assert blocked_cpu["conflict_reason"] == "priority_running"

        # Unrelated workstation (node-2) and other owner (carol on node-1) remain unaffected!
        other_node_dev = case.call("create", node_id="node-2", gpu_count=1, duration_minutes=60, status=202)
        other_owner_dev = case.call("create", actor="carol", gpu_count=1, duration_minutes=60, status=202)
        assert other_node_dev["state"] == "queued" and other_owner_dev["state"] == "queued"

        # Release priority -> dev eligibility returns immediately!
        assert case.call("release", prio_run)["state"] == "released"
        dev_after = case.call("create", gpu_count=1, duration_minutes=60, status=202)
        assert dev_after["state"] == "queued"
        case.call("release", dev_after)

        # Order B: priority awaiting approval -> dev admitted; OR priority approved & queued (future start) -> dev admitted!
        future_start = (case.now + timedelta(hours=3)).isoformat()
        prio2 = case.call(
            "create", gpu_count=2, duration_minutes=240, earliest_start=future_start, reason="Future", status=202
        )
        prio2_q = case.decide(prio2, status=202)
        assert prio2_q["state"] == "queued" and prio2_q["wait_reason"] == "future_start"
        dev2 = case.call("create", gpu_count=0, cpu_only=True, duration_minutes=120, status=202)
        assert dev2["state"] == "queued" and dev2["lease_class"] == "dev"

        # Priority starts FIRST while dev2 is already queued -> dev2 keeps eligibility and starts when resources fit!
        case.now += timedelta(hours=4)
        case.slurm.start_job("node-1", prio2_q["job_id"], allocated_gpu_indices=[0, 1])
        assert case.call("get", prio2_q)["state"] == "running"
        assert case.call("get", dev2)["state"] == "queued"
        case.slurm.start_job("node-1", dev2["job_id"], allocated_gpu_indices=[])
        assert case.call("get", dev2)["state"] == "running"
    finally:
        case.store.close()


def test_priority_batch_independence_missing_evidence_and_simultaneous_cross_class():
    case = Scenario()
    try:
        # Priority BATCH job (lease_id=None) must NOT block interactive dev!
        batch = case.slurm.submit_job(
            RawJobSubmission(
                node_id="node-1", local_username="bob", qos="priority",
                partition="main", gpu_count=1, walltime_limit_minutes=360,
                work_dir="/home/bob", command="python train.py",
            )
        )
        case.slurm.start_job("node-1", batch.job_id, allocated_gpu_indices=[0])
        dev = case.call("create", gpu_count=1, duration_minutes=120, status=202)
        assert dev["state"] == "queued"
        case.call("release", dev)

        # Simultaneous cross-class creates (dev + priority) both succeed!
        gate = Barrier(2)

        def submit_class(kind: str):
            gate.wait()
            if kind == "dev":
                return case.service.execute(
                    "bob", False, "create", None,
                    {"node_id": "node-1", "gpu_count": 1, "duration_minutes": 120},
                    "sim-dev",
                )
            return case.service.execute(
                "bob", False, "create", None,
                {"node_id": "node-1", "gpu_count": 1, "duration_minutes": 121, "reason": "Over 2h"},
                "sim-prio",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            res_dev, res_prio = list(pool.map(submit_class, ["dev", "priority"]))
        assert res_dev[0] == 202 and res_prio[0] == 202
        assert res_dev[1]["lease_class"] == "dev" and res_prio[1]["lease_class"] == "priority"

        # Clean dev, approve priority, make node unreachable (missing evidence) -> blocks new dev (503).
        case.call("release", res_dev[1])
        prio_q = case.decide(res_prio[1], status=202)
        case.slurm.set_node_unreachable("node-1", True)
        missing = case.call("create", gpu_count=1, duration_minutes=60, status=503)
        assert missing["error_code"] == "EVIDENCE_UNAVAILABLE"
        # Priority record is preserved!
        case.slurm.set_node_unreachable("node-1", False)
        assert case.call("get", prio_q)["state"] == "queued"
    finally:
        case.store.close()


def test_mixed_version_gate_and_reversible_schema_migration(tmp_path: Path):
    # 1. Mixed-version gate: node controller without coexistence blocks cross-class overlap.
    case = Scenario()
    try:
        case.slurm.set_interactive_coexistence("node-1", False)
        prio = case.call("create", gpu_count=2, duration_minutes=240, reason="Old node", status=202)
        blocked = case.call("create", gpu_count=1, duration_minutes=60, status=409)
        assert blocked["error_code"] == "LEASE_EXISTS"
        assert blocked["conflict_reason"] == "coexistence_disabled"
        # Once node controller enables coexistence, dev is admitted alongside awaiting priority.
        case.slurm.set_interactive_coexistence("node-1", True)
        dev = case.call("create", gpu_count=1, duration_minutes=60, status=202)
        assert dev["state"] == "queued" and prio["state"] == "awaiting_approval"
    finally:
        case.store.close()

    # 2. Agent Lua capability detection fails closed on legacy job_submit.lua and passes on coexist-v1.
    cfg_node = Scenario().config.nodes[0]
    old_lua = tmp_path / "old_job_submit.lua"
    old_lua.write_text("-- old single-slot plugin\nreturn slurm.SUCCESS\n", encoding="utf-8")
    assert detect_interactive_coexistence(cfg_node, lua_path=old_lua) is False
    new_lua = Path(__file__).resolve().parents[1] / "config" / "slurm" / "job_submit.lua.example"
    assert detect_interactive_coexistence(cfg_node, lua_path=new_lua) is True

    # 3. Migration from legacy single-slot DB preserves records and blocks unsafe downgrade.
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE lease_requests (
            id TEXT PRIMARY KEY, owner TEXT, node TEXT, active INTEGER, payload TEXT NOT NULL
        );
        CREATE UNIQUE INDEX lease_slot ON lease_requests(owner,node) WHERE active=1;
        CREATE TABLE lease_receipts (key_hash TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, response TEXT NOT NULL);
        CREATE TABLE lease_events (id TEXT PRIMARY KEY, payload TEXT NOT NULL, delivered INTEGER DEFAULT 0);
        """
    )
    conn.execute(
        "INSERT INTO lease_requests VALUES(?,?,?,?,?)",
        ("L-prio", "bob", "node-1", 1, json.dumps({"lease_id": "L-prio", "owner_id": "bob", "node_id": "node-1", "qos": "priority", "state": "queued"})),
    )
    conn.execute("INSERT INTO lease_receipts VALUES('k1','fp1','[202, {}]')")
    conn.commit()

    migrate_lease_schema(conn)
    row = conn.execute("SELECT lease_class FROM lease_requests WHERE id='L-prio'").fetchone()
    assert row == ("priority",)
    assert conn.execute("SELECT COUNT(*) FROM lease_receipts").fetchone() == (1,)

    # Insert coexisting dev lease -> succeeds under per-class index!
    conn.execute(
        "INSERT INTO lease_requests(id,owner,node,active,payload,lease_class) VALUES(?,?,?,?,?,?)",
        ("L-dev", "bob", "node-1", 1, json.dumps({"lease_id": "L-dev", "qos": "dev", "state": "running"}), "dev"),
    )
    conn.commit()

    # Attempting to restore legacy single-slot index while overlap exists MUST fail!
    with pytest.raises(RuntimeError, match="overlapping active leases"):
        downgrade_lease_slot_constraint(conn)

    # Once overlap is resolved, downgrade succeeds cleanly.
    conn.execute("UPDATE lease_requests SET active=0 WHERE id='L-dev'")
    conn.commit()
    downgrade_lease_slot_constraint(conn)
    conn.close()


# ---------------------------------------------------------------------------
# Client Behavior · CLI explicit selection, per-lease Jupyter, MCP, and Lua
# ---------------------------------------------------------------------------


def test_cli_explicit_selection_when_two_leases_coexist(monkeypatch, tmp_path):
    for name in ("SLURM_CLUSTERS", "SLURM_JOB_ID", "SLURM_JOBID", "LABRACK_DEV_ATTACHED", "SSH_ORIGINAL_COMMAND", "LABRACK_NO_AUTO_ATTACH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LABRACK_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(commands_dev.socket, "gethostname", lambda: "worker.example.test")
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    monkeypatch.setattr(os, "getuid", lambda: 1001, raising=False)

    dev_run = dict(
        lease_id="L-dev", lease_class="dev", qos="dev", owner_id="owner-A", job_id="101",
        state="running", node_id="worker", version=2, gpu_count=1, duration_minutes=90,
        submitted_at="2026-12-29T00:00:00Z",
    )
    prio_run = dict(
        lease_id="L-prio", lease_class="priority", qos="priority", owner_id="owner-A", job_id="202",
        state="running", node_id="worker", version=3, gpu_count=2, duration_minutes=4320,
        submitted_at="2026-12-29T00:05:00Z",
    )
    state = SimpleNamespace(rows=[dev_run, prio_run], steps=[], writes=[])

    def transport_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/api/v1/fleet":
            return httpx.Response(200, json={"nodes": [{"node_id": "worker"}]})
        if path == "/api/v1/auth/me":
            return httpx.Response(200, json={"authenticated": True, "user": {"user_id": "owner-A"}})
        if req.method == "GET" and path == "/api/v1/leases":
            return httpx.Response(200, json={"leases": state.rows})
        if req.method == "POST" and path.endswith("/release"):
            state.writes.append((path, json.loads(req.content)))
            lid = path.split("/")[-2]
            return httpx.Response(200, json={"lease_id": lid, "state": "released"})
        raise AssertionError(f"Unexpected {req.method} {path}")

    def probe(argv, **kwargs):
        job_flag = next(a for a in argv if a.startswith("--jobs="))
        jid = job_flag.split("=", 1)[1]
        row = next(r for r in state.rows if r["job_id"] == jid)
        line = f"{jid}|1001|RUNNING|labrack-interactive|labrack:lease:{row['lease_id']}|{row['submitted_at']}"
        return subprocess.CompletedProcess(argv, 0, stdout=line, stderr="")

    monkeypatch.setattr(commands_dev.subprocess, "run", probe)

    def invoke(*args):
        out, err = io.StringIO(), io.StringIO()
        rc = cli.main(
            ["dev", *args], stdout=out, stderr=err,
            client_factory=lambda u, t: LabApiClient(token="tok", transport=httpx.MockTransport(transport_handler)),
            subprocess_runner=lambda argv: state.steps.append(argv) or 0,
        )
        return rc, out.getvalue(), err.getvalue()

    # 1. `lab dev list` displays both leases with class and ID.
    rc, out, _ = invoke("list")
    assert rc == 0 and "L-dev [dev]" in out and "L-prio [priority]" in out

    # 2. Ambiguous `lab dev` with 2 running leases refuses rather than picking the first implicitly!
    rc, _, err = invoke()
    assert rc == 1 and "--lease" in err and "L-dev" in err and "L-prio" in err and not state.steps

    # 3. `auto-attach` stays quiet when 2 running leases exist.
    assert invoke("auto-attach") == (0, "", "") and not state.steps

    # 4. Explicit `--lease L-prio` attaches to Job 202; `--class dev` attaches to Job 101.
    assert invoke("--lease", "L-prio")[0] == 0
    assert "--jobid=202" in state.steps[-1]
    assert invoke("--class", "dev")[0] == 0
    assert "--jobid=101" in state.steps[-1]

    # 5. Ambiguous `lab dev release` refuses; explicit post-action `--lease L-dev` releases ONLY L-dev.
    rc, _, err = invoke("release")
    assert rc == 1 and not state.writes
    assert invoke("release", "--lease", "L-dev")[0] == 0
    assert state.writes == [("/api/v1/leases/L-dev/release", {"expected_version": 2})]

    # 5b. Post-action selectors also work for `lab dev exec --lease L-prio -- <cmd>` without leaking `--lease` to srun!
    assert invoke("exec", "--lease", "L-prio", "--", "python", "-c", "print('ok')", "--class", "user-arg")[0] == 0
    assert "--jobid=202" in state.steps[-1]
    assert state.steps[-1][-6:] == ["--", "python", "-c", "print('ok')", "--class", "user-arg"]
    assert "--lease" not in state.steps[-1]

    # 5c. Post-action selector works for `lab dev jupyter --lease L-prio status`.
    monkeypatch.setattr(
        session_runtime,
        "read_status",
        lambda lid, jid: {"jupyter_status": "ready", "jupyter_url": "http://localhost:26001"}
        if lid == "L-prio" and jid == "202"
        else {"jupyter_status": "unavailable", "jupyter_url": None},
    )
    rc, jout, jerr = invoke("jupyter", "--lease", "L-prio", "status")
    assert rc == 0, jerr
    assert "http://localhost:26001" in jout

    # 6. With 1 running dev + 1 awaiting_approval priority, `auto-attach` and `lab dev` attach to the single running target!
    state.rows = [dev_run, dict(prio_run, state="awaiting_approval", job_id=None)]
    state.steps.clear()
    assert invoke("auto-attach") == (0, "", "")
    assert len(state.steps) == 1 and "--jobid=101" in state.steps[0]


def test_per_lease_jupyter_ports_and_state_isolation(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(os, "getuid", lambda: 1001, raising=False)
    dev_port = session_runtime._port("dev")
    prio_port = session_runtime._port("priority")
    assert 20000 <= dev_port < 30000 and 20000 <= prio_port < 30000
    assert dev_port != prio_port

    # Separate state files for dev and priority leases never overwrite each other.
    session_runtime._publish({
        "lease_id": "L-dev", "job_id": "101", "lease_class": "dev",
        "port": dev_port, "disabled": True,
    })
    session_runtime._publish({
        "lease_id": "L-prio", "job_id": "202", "lease_class": "priority",
        "port": prio_port, "disabled": False, "collision": True,
    })
    assert session_runtime.read_status("L-dev", "101")["jupyter_status"] == "disabled"
    prio_status = session_runtime.read_status("L-prio", "202")
    assert prio_status["jupyter_status"] == "unavailable" and str(prio_port) in prio_status["reason"]

    # Stopping priority Jupyter leaves dev state intact.
    session_runtime.stop_jupyter("L-prio", "202")
    assert session_runtime.read_status("L-prio", "202")["jupyter_status"] == "disabled"
    assert session_runtime.read_status("L-dev", "101")["jupyter_status"] == "disabled"
    assert "--lease-class" in session_runtime.jupyter_step_command("L-prio", "202", lease_class="priority")
    assert "--lease-class" not in session_runtime.jupyter_step_command("L-dev", "101", lease_class="dev")


def test_mcp_coexistence_explicit_selection_and_running_priority_refusal():
    app = build_demo_app()
    try:
        with TestClient(app) as client:
            bob = _auth_headers(client, "bob", "agent")
            alice_cli = _auth_headers(client, "alice_w1", "cli")
            carol = _auth_headers(client, "carol", "agent")
            transport = httpx.ASGITransport(app=app)
            bob_tok = bob["Authorization"].removeprefix("Bearer ")
            carol_tok = carol["Authorization"].removeprefix("Bearer ")

            # Bob submits priority lease + dev lease via MCP on node-1.
            prio = mcp_server.manage_lease(
                "create", node_id="node-1", gpu_count=2, duration_minutes=240,
                reason="MCP training", base_url="http://testserver", token=bob_tok, transport=transport,
            )
            dev = mcp_server.manage_lease(
                "create", node_id="node-1", gpu_count=1, duration_minutes=60,
                base_url="http://testserver", token=bob_tok, transport=transport,
            )
            listed = mcp_server.manage_lease(
                "list", base_url="http://testserver", token=bob_tok, transport=transport,
            )["leases"]
            assert {item["lease_id"] for item in listed} == {prio["lease_id"], dev["lease_id"]}
            # Carol sees none of Bob's leases.
            assert mcp_server.manage_lease(
                "list", base_url="http://testserver", token=carol_tok, transport=transport,
            )["leases"] == []

            # Release dev by explicit ID -> priority remains untouched.
            rel_dev = mcp_server.manage_lease(
                "release", lease_id=dev["lease_id"], expected_version=dev["version"],
                base_url="http://testserver", token=bob_tok, transport=transport,
            )
            assert rel_dev["state"] == "released"
            assert mcp_server.manage_lease(
                "get", lease_id=prio["lease_id"], base_url="http://testserver", token=bob_tok, transport=transport,
            )["state"] == "awaiting_approval"

            # Admin approves & starts priority -> MCP cannot bypass running-priority dev refusal!
            approved = client.post(
                f"/api/v1/leases/{prio['lease_id']}/decisions",
                headers={**alice_cli, "Idempotency-Key": "mcp-approve"},
                json={"expected_version": prio["version"], "review_id": prio["review_id"], "decision": "approve"},
            )
            assert approved.status_code == 202
            app.state.slurm.start_job("node-1", approved.json()["job_id"], allocated_gpu_indices=[0, 1])

            with pytest.raises(LabApiError) as blocked:
                mcp_server.manage_lease(
                    "create", node_id="node-1", gpu_count=1, duration_minutes=30,
                    base_url="http://testserver", token=bob_tok, transport=transport,
                )
            assert blocked.value.status_code == 409
    finally:
        app.state.store.close()


def test_job_submit_lua_coexistence_contract():
    lua = (
        Path(__file__).resolve().parents[1] / "config" / "slurm" / "job_submit.lua.example"
    ).read_text(encoding="utf-8")
    assert 'local INTERACTIVE_POLICY = "coexist-v1"' in lua
    assert "j.batch_flag == 0" in lua
    assert "tostring(jid) ~= skip_key" in lua
    assert "not is_batch" in lua
    assert 'tostring(owner_uid) .. ":" .. incoming_class' in lua
    assert "function slurm_job_modify" in lua
    assert "Your priority interactive allocation (Job " in lua
    assert "You already have an active or pending " in lua
    # Verify refusal messages emitted by job_submit.lua match parse_submission_refusal!
    for sample in (
        "labrack-allocate: error: [LabRack] You already have an active or pending dev interactive allocation (Job 55, QOS dev). Release it or rejoin with `lab dev`.\nlabrack-allocate: error: Unspecified error\n",
        "labrack-allocate: error: [LabRack] You already have an active or pending priority interactive allocation (Job 56, QOS priority). Release it or rejoin with `lab dev`.\nlabrack-allocate: error: Unspecified error\n",
        "labrack-allocate: error: [LabRack] Your priority interactive allocation (Job 56, QOS priority) is already running. Reconnect with `lab dev` or release it before starting a new dev allocation.\nlabrack-allocate: error: Unspecified error\n",
    ):
        assert parse_submission_refusal(SchedulerFailure("labrack-allocate", 1, sample)) is not None


def test_cross_attempt_refusal_cannot_poison_later_timeout_after_restart(tmp_path: Path):
    """Attempt #1 proven refusal -> reopen -> attempt #2 timeout must NOT reuse attempt #1's refusal."""
    db_path = tmp_path / "helper.db"
    case = Scenario()
    case.store.close()
    case.store = OperationalStore(str(db_path), clock=case.clock)
    case.service = LeaseService(case.config, case.store, case.slurm, case.clock)
    try:
        # Attempt #1: legacy pre-fix stalled record with a proven refusal receipt.
        reviewed = case.call(
            "create", gpu_count=2, duration_minutes=4320, reason="Poisoning check", key="req-p1", status=202
        )
        lid = reviewed["lease_id"]
        rec = case.service._load(lid)
        rec.update(state="submitting", stale=True, review_id=None, review_kind=None, version=2)
        with case.store._lock, case.service.db:
            case.service._save(rec)
            case.service.db.execute(
                "INSERT INTO lease_receipts VALUES(?,?,?)",
                (
                    "attempt-1-receipt",
                    "fp1",
                    json.dumps([
                        503,
                        {
                            "status": 503,
                            "error_code": "UNCERTAIN_OUTCOME",
                            "lease_id": lid,
                            "stale": True,
                            "command": "labrack-allocate",
                            "exit_code": 1,
                            "raw_stderr": TWO_LINE_DEV_CONFLICT,
                        },
                    ]),
                ),
            )

        # Admin reopens attempt #1 safely.
        code, reopened = case.service.execute(
            "alice", True, "recover", lid,
            {"expected_version": 2, "reason": "Reopen attempt 1"},
            "recover-1",
        )
        assert code == 202 and reopened["state"] == "awaiting_approval"

        # Attempt #2: approval times out (no refusal proof) while Slurm accepted the job (delayed visibility).
        orig_submit = case.slurm.lease_submit

        def timeout_after_accept(record):
            orig_submit(record)
            raise SchedulerFailure(
                "labrack-allocate", 1,
                "labrack-allocate: error: Socket timed out on send/recv operation\n",
            )

        case.slurm.lease_submit = timeout_after_accept
        stalled2 = case.decide(reopened, key="approve-2", status=503)
        assert stalled2["error_code"] == "UNCERTAIN_OUTCOME"
        case.slurm.lease_submit = orig_submit

        # Simulate Hub restart from disk AND hide job temporarily (delayed visibility).
        case.store.close()
        case.store = OperationalStore(str(db_path), clock=case.clock)
        case.service = LeaseService(case.config, case.store, case.slurm, case.clock)
        hidden = list(case.slurm._jobs["node-1"])
        case.slurm._jobs["node-1"] = []

        # Attempt #2 has NO refusal proof -> reopen MUST be refused (409 REFUSAL_NOT_PROVEN)!
        stalled_view = case.service._load(lid)
        c2, b2 = case.service.execute(
            "alice", True, "recover", lid,
            {"expected_version": stalled_view["version"], "reason": "Unsafe second reopen"},
            "recover-2",
        )
        assert c2 == 409 and b2["error_code"] == "REFUSAL_NOT_PROVEN"
        assert case.service._load(lid)["state"] == "submitting"

        # Once job becomes visible again, recovery rebinds the original single job cleanly.
        case.slurm._jobs["node-1"] = hidden
        c3, b3 = case.service.execute(
            "alice", True, "recover", lid,
            {"expected_version": stalled_view["version"], "reason": "Bind delayed job"},
            "recover-3",
        )
        assert c3 == 202 and b3["state"] == "queued" and b3["job_id"] == hidden[0].job_id
        assert len(case.slurm.list_jobs("node-1")) == 1
    finally:
        case.store.close()


def test_direct_dev_refusal_and_cli_inbox_shows_conflict_and_next_step():
    app = build_demo_app()
    try:
        with TestClient(app) as client:
            bob_headers = _auth_headers(client, "bob", "cli")
            bob_tok = bob_headers["Authorization"].removeprefix("Bearer ")
            orig_submit = app.state.slurm.lease_submit

            def refuse_direct_dev(record):
                raise SchedulerFailure("labrack-allocate", 1, TWO_LINE_PRIO_CONFLICT)

            app.state.slurm.lease_submit = refuse_direct_dev
            resp = client.post(
                "/api/v1/leases",
                headers={**bob_headers, "Idempotency-Key": "direct-dev-refused"},
                json={"node_id": "node-1", "gpu_count": 1, "duration_minutes": 60},
            )
            app.state.slurm.lease_submit = orig_submit
            assert resp.status_code == 502
            body = resp.json()
            assert body["conflict_job_id"] == "456"
            assert body["conflict_qos"] == "priority"

            # Verify CLI `lab inbox` prints the conflicting job, QOS, and next step!
            out, err = io.StringIO(), io.StringIO()
            rc = cli.main(
                ["inbox"],
                stdout=out,
                stderr=err,
                client_factory=lambda u, t: LabApiClient(token=bob_tok, app=app),
            )
            assert rc == 0, err.getvalue()
            inbox_text = out.getvalue()
            assert "#456" in inbox_text and "priority" in inbox_text and "Next:" in inbox_text

            # Failed direct dev freed its slot so a fresh eligible request succeeds.
            fresh = client.post(
                "/api/v1/leases",
                headers={**bob_headers, "Idempotency-Key": "direct-dev-fresh"},
                json={"node_id": "node-1", "gpu_count": 1, "duration_minutes": 60},
            )
            assert fresh.status_code == 202
    finally:
        app.state.store.close()


def test_recovery_conflicting_evidence_and_held_promotion_blocks_new_dev():
    case = Scenario()
    try:
        # 1. Conflicting evidence (wrong local_username/tag) in lease_reconcile keeps slot protected.
        stalled = _seed_stalled_approval(case, create_slurm_job=False)
        case.slurm.lease_reconcile = lambda rec: [{
            "node_id": "node-1", "lease_id": rec["lease_id"], "tag": "labrack:lease:wrong",
            "job_id": "777", "local_username": "other", "submitted_at": case.now.isoformat(),
            "state": "PENDING", "wait_reason": "None", "started_at": None, "duration_minutes": 4320,
        }]
        code, resp = case.service.execute(
            "alice", True, "recover", stalled["lease_id"],
            {"expected_version": stalled["version"], "reason": "Check conflicting evidence"},
            "rec-conflict",
        )
        assert code == 409 and resp["error_code"] == "CONFLICTING_EVIDENCE"
        assert case.service._load(stalled["lease_id"])["state"] == "submitting"

        # 2. While a priority lease is held during promotion (stale=True), a new dev submission
        # receives 503 EVIDENCE_UNAVAILABLE (reconcile before deciding) and preserves priority.
        dev_blocked = case.call("create", gpu_count=1, duration_minutes=60, status=503)
        assert dev_blocked["error_code"] == "EVIDENCE_UNAVAILABLE"
        assert case.service._load(stalled["lease_id"])["state"] == "submitting"
    finally:
        case.store.close()

