"""Seam 1 acceptance tests for M3 · Full Standard User MCP Parity (Bounded)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any, Dict, List, Tuple

import httpx
import pytest
from fastapi.testclient import TestClient

from labrack import mcp_server
from labrack.adapters import FakeSlurmAdapter
from labrack.client import LabApiError
from labrack.models import RawSlurmJob
from labrack.store import NotificationRecord, OperationalStore
from test_seam1_agent_mcp import (
    INITIAL_NOW,
    MutableClock,
    _make_assertion,
    _make_harness,
    _mint_bearer_token,
)

EXPECTED_AGENT_TOOLS = {
    "fleet_status",
    "explain_job",
    "submit_job",
    "cancel_job",
    "manage_lease",
    "request_approval",
    "job_history",
    "rerun_job",
    "manage_inbox",
    "notification_prefs",
    "yield_job",
    "manage_swap",
    "my_fairshare",
}

EXPECTED_ADMIN_AGENT_TOOLS = {
    "admin_overview",
    "admin_diagnostics",
    "propose_admin_action",
    "propose_config_change",
    "propose_ops_action",
}


def _mint_scoped_tokens(h: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]
    tokens: Dict[str, Dict[str, Any]] = {}
    for key, user, uid, scope in (
        ("alice_cli", "alice", 1001, "cli"),
        ("alice_agent", "alice", 1001, "agent"),
        ("alice_admin_agent", "alice", 1001, "admin_agent"),
        ("bob_cli", "bob", 1002, "cli"),
        ("bob_agent", "bob", 1002, "agent"),
        ("carol_agent", "carol_c", 1003, "agent"),
    ):
        tokens[key] = _mint_bearer_token(
            client,
            clock,
            node_id="node-3",
            local_username=user,
            scope=scope,
            label=f"m3-{key}",
            nonce=f"m3-nonce-{key}",
            uid=uid,
        )
    return tokens


# ---------------------------------------------------------------------------
# 1. MCP Tool Discovery & Separation Between `agent` and `admin_agent`
# ---------------------------------------------------------------------------


def test_real_fastmcp_discovery_registers_bounded_user_tools_and_preserves_admin_agent() -> None:
    pytest.importorskip("mcp")
    h = _make_harness()
    toks = _mint_scoped_tokens(h)
    transport = httpx.ASGITransport(app=h["app"])

    user_server = mcp_server.serve(
        base_url="http://testserver",
        token=toks["bob_agent"]["token"],
        transport=transport,
        run=False,
    )
    user_tools = asyncio.run(user_server.list_tools())
    user_tool_names = {t.name for t in user_tools}
    assert user_tool_names == EXPECTED_AGENT_TOOLS
    assert 12 <= len(user_tool_names) <= 14
    assert user_tool_names.isdisjoint(EXPECTED_ADMIN_AGENT_TOOLS)

    # Even an admin user's regular `agent` token discovers only the 13 standard user tools.
    admin_user_agent_server = mcp_server.serve(
        base_url="http://testserver",
        token=toks["alice_agent"]["token"],
        transport=transport,
        run=False,
    )
    assert {t.name for t in asyncio.run(admin_user_agent_server.list_tools())} == EXPECTED_AGENT_TOOLS

    # Dedicated `admin_agent` token still discovers ONLY the 5 M2 propose-only tools.
    ops_server = mcp_server.serve(
        base_url="http://testserver",
        token=toks["alice_admin_agent"]["token"],
        transport=transport,
        run=False,
    )
    assert {t.name for t in asyncio.run(ops_server.list_tools())} == EXPECTED_ADMIN_AGENT_TOOLS

    # Verify JSON Schema enum validation on consolidated tools.
    schemas = {t.name: t.inputSchema for t in user_tools}
    assert set(schemas["manage_lease"]["properties"]["action"]["enum"]) == {
        "list",
        "get",
        "create",
        "extend",
        "release",
    }
    assert set(schemas["manage_inbox"]["properties"]["action"]["enum"]) == {
        "list",
        "read",
        "snooze",
        "dismiss",
    }
    assert set(schemas["manage_swap"]["properties"]["action"]["enum"]) == {
        "list",
        "preview",
        "create",
        "handover_preview",
        "respond",
    }
    assert set(schemas["request_approval"]["properties"]["request_kind"]["enum"]) == {
        "priority",
        "walltime",
    }


# ---------------------------------------------------------------------------
# 2. Workflow 1: Interactive Leases (`manage_lease`)
# ---------------------------------------------------------------------------


def test_m3_workflow_interactive_leases_gates_and_owner_isolation() -> None:
    h = _make_harness()
    toks = _mint_scoped_tokens(h)
    transport = httpx.ASGITransport(app=h["app"])
    alice_tok = toks["alice_agent"]["token"]
    bob_tok = toks["bob_agent"]["token"]

    # Bob creates a self-approved 1 GPU / 60m lease on node-3.
    bob_lease = mcp_server.manage_lease(
        "create",
        node_id="node-3",
        gpu_count=1,
        duration_minutes=60,
        reason="Interactive debugging",
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    bob_lease_id = bob_lease["lease_id"]
    assert bob_lease["owner_id"] == "bob"
    assert bob_lease["node_id"] == "node-3"
    assert bob_lease["review_id"] is None

    # Quota gate: 1 active/pending lease per owner per node -> second on node-3 rejected (409).
    with pytest.raises(LabApiError) as dup_exc:
        mcp_server.manage_lease(
            "create",
            node_id="node-3",
            gpu_count=1,
            duration_minutes=30,
            base_url="http://testserver",
            token=bob_tok,
            transport=transport,
        )
    assert dup_exc.value.status_code == 409

    # Approval gate: >2h (or >1 GPU) lease on node-2 enters admin review (review_id set).
    long_lease = mcp_server.manage_lease(
        "create",
        node_id="node-2",
        gpu_count=2,
        duration_minutes=180,
        reason="Multi-GPU interactive profiling",
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert long_lease["review_id"] is not None
    assert long_lease["state"] == "awaiting_approval"

    # Owner isolation: EVEN admin Alice's `agent` token sees zero of Bob's leases on list/get/extend/release.
    alice_list = mcp_server.manage_lease(
        "list",
        base_url="http://testserver",
        token=alice_tok,
        transport=transport,
    )
    assert alice_list["leases"] == []

    for action, extra in (
        ("get", {}),
        ("extend", {"expected_version": bob_lease["version"], "total_minutes": 90}),
        ("release", {"expected_version": bob_lease["version"]}),
    ):
        with pytest.raises(LabApiError) as iso_exc:
            mcp_server.manage_lease(
                action,  # type: ignore[arg-type]
                lease_id=bob_lease_id,
                base_url="http://testserver",
                token=alice_tok,
                transport=transport,
                **extra,
            )
        assert iso_exc.value.status_code == 403

    # Bob can inspect, extend (within self-approved 2h cap), and release his own lease.
    bob_fetched = mcp_server.manage_lease(
        "get",
        lease_id=bob_lease_id,
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert bob_fetched["lease_id"] == bob_lease_id

    # Mark Bob's lease job RUNNING so extension applies cleanly.
    job = next(j for j in h["slurm"]._jobs["node-3"] if j.lease_id == bob_lease_id)
    job.raw_state = "RUNNING"
    job.started_at = h["clock"]()
    bob_running = mcp_server.manage_lease(
        "get",
        lease_id=bob_lease_id,
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    extended = mcp_server.manage_lease(
        "extend",
        lease_id=bob_lease_id,
        expected_version=bob_running["version"],
        total_minutes=90,
        reason="Need 30m more",
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert extended["total_minutes"] == 90

    released = mcp_server.manage_lease(
        "release",
        lease_id=bob_lease_id,
        expected_version=extended["version"],
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert released["state"] in {"releasing", "released"}

    # Admin-only lease actions are rejected locally by tool validation (422) AND by Hub (403).
    with pytest.raises(LabApiError) as bad_act:
        mcp_server.manage_lease(
            "decisions",  # type: ignore[arg-type]
            lease_id=long_lease["lease_id"],
            base_url="http://testserver",
            token=alice_tok,
            transport=transport,
        )
    assert bad_act.value.status_code == 422

    # allow_web_submit=False blocks agent lease creation (403).
    h["config"].policy.allow_web_submit = False
    with pytest.raises(LabApiError) as pol_exc:
        mcp_server.manage_lease(
            "create",
            node_id="node-1",
            gpu_count=1,
            duration_minutes=30,
            base_url="http://testserver",
            token=bob_tok,
            transport=transport,
        )
    assert pol_exc.value.status_code == 403


# ---------------------------------------------------------------------------
# 3. Workflow 2: Priority / Walltime Approval Requests (`request_approval`)
# ---------------------------------------------------------------------------


def test_m3_workflow_approval_requests_and_owner_isolation() -> None:
    h = _make_harness()
    toks = _mint_scoped_tokens(h)
    transport = httpx.ASGITransport(app=h["app"])
    alice_tok = toks["alice_agent"]["token"]
    bob_tok = toks["bob_agent"]["token"]

    # Alice requests priority QOS on her own pending job #302 on node-3.
    prio = mcp_server.request_approval(
        "node-3",
        "302",
        "Paper camera-ready deadline",
        request_kind="priority",
        base_url="http://testserver",
        token=alice_tok,
        transport=transport,
    )
    assert prio["kind"] == "priority"
    assert prio["status"] == "pending"
    assert prio["requested_qos"] == "priority"
    assert prio["requester_user_id"] == "alice"
    # Slurm QOS remains unchanged until out-of-band human admin approval.
    assert h["slurm"].get_job("node-3", "302").qos == "normal"

    # Bob requests walltime extension on his own running job #301 (current limit 1440m -> 2160m).
    wt = mcp_server.request_approval(
        "node-3",
        "301",
        "Final validation epoch needs +12h",
        request_kind="walltime",
        requested_walltime_minutes=2160,
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert wt["kind"] == "walltime"
    assert wt["status"] == "pending"
    assert wt["requested_qos"] is None
    assert wt["requested_walltime_minutes"] == 2160
    assert wt["requester_user_id"] == "bob"

    # Owner isolation: Alice's agent (even as admin!) cannot request on Bob's job #301; Bob cannot on #302.
    with pytest.raises(LabApiError) as a_err:
        mcp_server.request_approval(
            "node-3",
            "301",
            "Cross-user attempt",
            request_kind="walltime",
            requested_walltime_minutes=2880,
            base_url="http://testserver",
            token=alice_tok,
            transport=transport,
        )
    assert a_err.value.status_code == 403

    with pytest.raises(LabApiError) as b_err:
        mcp_server.request_approval(
            "node-3",
            "302",
            "Cross-user priority attempt",
            request_kind="priority",
            base_url="http://testserver",
            token=bob_tok,
            transport=transport,
        )
    assert b_err.value.status_code == 403

    # Validation: walltime request without requested_walltime_minutes raises 422.
    with pytest.raises(LabApiError) as val_err:
        mcp_server.request_approval(
            "node-3",
            "301",
            "Missing minutes",
            request_kind="walltime",
            base_url="http://testserver",
            token=bob_tok,
            transport=transport,
        )
    assert val_err.value.status_code == 422


# ---------------------------------------------------------------------------
# 4. Workflow 3: Job History & Rerun (`job_history`, `rerun_job`)
# ---------------------------------------------------------------------------


def test_m3_workflow_job_history_and_rerun_privacy_and_qos_gates() -> None:
    completed_alice = RawSlurmJob(
        job_id="199",
        node_id="node-3",
        local_username="alice",
        qos="normal",
        raw_state="COMPLETED",
        gpu_count=1,
        cpus=24,
        mem_gb=46.0,
        walltime_limit_minutes=60,
        elapsed_minutes=45,
        submitted_at=INITIAL_NOW - timedelta(hours=5),
        started_at=INITIAL_NOW - timedelta(hours=4),
        work_dir="/home/alice/secret_exp",
        script_path="/home/alice/secret_exp/run_private.sh",
    )
    completed_bob = RawSlurmJob(
        job_id="299",
        node_id="node-3",
        local_username="bob",
        qos="normal",
        raw_state="COMPLETED",
        gpu_count=1,
        cpus=24,
        mem_gb=46.0,
        walltime_limit_minutes=60,
        elapsed_minutes=30,
        submitted_at=INITIAL_NOW - timedelta(hours=4),
        started_at=INITIAL_NOW - timedelta(hours=3),
        work_dir="/home/bob/proj",
        command="python bob_private_run.py",
    )
    h = _make_harness(extra_jobs=[completed_alice, completed_bob])
    toks = _mint_scoped_tokens(h)
    transport = httpx.ASGITransport(app=h["app"])
    alice_tok = toks["alice_agent"]["token"]
    bob_tok = toks["bob_agent"]["token"]

    # Seed one template each for Alice and Bob via submit_job.
    alice_sub = mcp_server.submit_job(
        "node-3",
        "/home/alice/secret_exp",
        script_path="/home/alice/secret_exp/run_private.sh",
        gpu_count=1,
        walltime_minutes=45,
        base_url="http://testserver",
        token=alice_tok,
        transport=transport,
    )
    alice_tpl_id = alice_sub["template_id"]

    bob_sub = mcp_server.submit_job(
        "node-3",
        "/home/bob/proj",
        command="python bob_train.py",
        gpu_count=1,
        walltime_minutes=60,
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    bob_tpl_id = bob_sub["template_id"]

    # Strict owner isolation in job_history(): Bob never sees Alice's templates or completed jobs.
    bob_hist = mcp_server.job_history(
        base_url="http://testserver", token=bob_tok, transport=transport
    )
    assert bob_hist["owner"]["user_id"] == "bob"
    assert [t["template_id"] for t in bob_hist["templates"]] == [bob_tpl_id]
    assert {j["job_id"] for j in bob_hist["completed_jobs"]} == {"299"}
    assert "/home/alice/secret_exp" not in str(bob_hist)

    alice_hist = mcp_server.job_history(
        base_url="http://testserver", token=alice_tok, transport=transport
    )
    assert alice_hist["owner"]["user_id"] == "alice"
    assert [t["template_id"] for t in alice_hist["templates"]] == [alice_tpl_id]
    assert {j["job_id"] for j in alice_hist["completed_jobs"]} == {"199"}
    assert "bob_private_run.py" not in str(alice_hist)

    # Bob reruns his own template with walltime override.
    rerun = mcp_server.rerun_job(
        bob_tpl_id,
        walltime_minutes=90,
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert rerun["job"]["owner"]["user_id"] == "bob"
    assert rerun["job"]["walltime_limit_minutes"] == 90

    # Cross-user rerun blocked (403) for both Bob and admin Alice's agent token.
    with pytest.raises(LabApiError) as bob_steal:
        mcp_server.rerun_job(
            alice_tpl_id,
            base_url="http://testserver",
            token=bob_tok,
            transport=transport,
        )
    assert bob_steal.value.status_code == 403

    with pytest.raises(LabApiError) as alice_steal:
        mcp_server.rerun_job(
            bob_tpl_id,
            base_url="http://testserver",
            token=alice_tok,
            transport=transport,
        )
    assert alice_steal.value.status_code == 403

    # QOS gate: even admin Alice's agent token cannot escalate to priority/long via rerun_job!
    for restricted_qos in ("priority", "long"):
        with pytest.raises(LabApiError) as qos_exc:
            mcp_server.rerun_job(
                alice_tpl_id,
                qos=restricted_qos,
                base_url="http://testserver",
                token=alice_tok,
                transport=transport,
            )
        assert qos_exc.value.status_code == 403

    # Policy gate: allow_web_submit=False blocks agent rerun.
    h["config"].policy.allow_web_submit = False
    with pytest.raises(LabApiError) as policy_exc:
        mcp_server.rerun_job(
            bob_tpl_id,
            base_url="http://testserver",
            token=bob_tok,
            transport=transport,
        )
    assert policy_exc.value.status_code == 403


# ---------------------------------------------------------------------------
# 5. Workflow 4: 1-to-1 Inbox & Notification Prefs (`manage_inbox`, `notification_prefs`)
# ---------------------------------------------------------------------------


def test_m3_workflow_inbox_and_notification_prefs_isolation() -> None:
    h = _make_harness()
    store: OperationalStore = h["store"]
    toks = _mint_scoped_tokens(h)
    transport = httpx.ASGITransport(app=h["app"])
    alice_tok = toks["alice_agent"]["token"]
    bob_tok = toks["bob_agent"]["token"]

    store.create_notification(
        NotificationRecord(
            message_id="msg_bob_1",
            recipient_user_id="bob",
            channel="inbox",
            category="idle_nudge",
            title="Low GPU compute utilization",
            body="Job 301 has been idle for 30m.",
            deep_link="/jobs/node-3/301",
            action_type="snooze_idle",
            action_payload={"node_id": "node-3", "job_id": "301", "dedup_key": "idle:node-3:301"},
            status="unread",
            created_at=INITIAL_NOW,
        )
    )
    store.create_notification(
        NotificationRecord(
            message_id="msg_alice_private",
            recipient_user_id="alice",
            channel="inbox",
            category="walltime_warning",
            title="Alice private alert",
            body="Job 101 nearing walltime.",
            deep_link="/jobs/node-1/101",
            action_type=None,
            action_payload={},
            status="unread",
            created_at=INITIAL_NOW,
        )
    )

    # Bob lists only his own inbox message.
    inbox = mcp_server.manage_inbox(
        "list", base_url="http://testserver", token=bob_tok, transport=transport
    )
    assert inbox["unread_count"] == 1
    assert [m["message_id"] for m in inbox["messages"]] == ["msg_bob_1"]

    # Read -> snooze -> dismiss -> list(include_dismissed=True).
    read_res = mcp_server.manage_inbox(
        "read",
        message_id="msg_bob_1",
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert read_res["status"] == "read"

    snooze_res = mcp_server.manage_inbox(
        "snooze",
        message_id="msg_bob_1",
        snooze_minutes=45,
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert snooze_res["snoozed_until"] is not None

    dismiss_res = mcp_server.manage_inbox(
        "dismiss",
        message_id="msg_bob_1",
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert dismiss_res["status"] == "dismissed"

    after_dismiss = mcp_server.manage_inbox(
        "list", base_url="http://testserver", token=bob_tok, transport=transport
    )
    assert after_dismiss["messages"] == []

    with_dismissed = mcp_server.manage_inbox(
        "list",
        include_dismissed=True,
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert [m["message_id"] for m in with_dismissed["messages"]] == ["msg_bob_1"]

    # Cross-user inbox mutations return 403 (even for admin Alice's agent token on Bob's message).
    for act in ("read", "snooze", "dismiss"):
        with pytest.raises(LabApiError) as exc_bob:
            mcp_server.manage_inbox(
                act,  # type: ignore[arg-type]
                message_id="msg_alice_private",
                base_url="http://testserver",
                token=bob_tok,
                transport=transport,
            )
        assert exc_bob.value.status_code == 403

        with pytest.raises(LabApiError) as exc_alice:
            mcp_server.manage_inbox(
                act,  # type: ignore[arg-type]
                message_id="msg_bob_1",
                base_url="http://testserver",
                token=alice_tok,
                transport=transport,
            )
        assert exc_alice.value.status_code == 403

    # Notification preferences: get & update own prefs, reject broadcast targets.
    prefs = mcp_server.notification_prefs(
        "get", base_url="http://testserver", token=bob_tok, transport=transport
    )
    assert prefs["user_id"] == "bob"

    updated = mcp_server.notification_prefs(
        "update",
        inbox_enabled=True,
        enabled_channels=["inbox", "email"],
        email="bob@lab.example.org",
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert updated["user_id"] == "bob"
    assert updated["email"] == "bob@lab.example.org"
    assert updated["enabled_channels"] == ["inbox", "email"]

    with pytest.raises(LabApiError) as bcast_exc:
        mcp_server.notification_prefs(
            "update",
            email="@all",
            base_url="http://testserver",
            token=bob_tok,
            transport=transport,
        )
    assert bcast_exc.value.status_code == 400


# ---------------------------------------------------------------------------
# 6. Workflow 5: Peer Queue Coordination (`yield_job`, `manage_swap`)
# ---------------------------------------------------------------------------


def test_m3_workflow_yield_and_peer_swap_bilateral_consent_and_audit() -> None:
    h = _make_harness()
    store: OperationalStore = h["store"]
    toks = _mint_scoped_tokens(h)
    transport = httpx.ASGITransport(app=h["app"])
    alice_tok = toks["alice_agent"]["token"]
    bob_tok = toks["bob_agent"]["token"]
    carol_tok = toks["carol_agent"]["token"]

    # On node-3: Alice has pending #302 (priority 1200, #1), Carol has pending #303 (priority 900, #2).
    # 1. Alice voluntarily yields #302 and then undoes it.
    yielded = mcp_server.yield_job(
        "node-3",
        "302",
        undo=False,
        base_url="http://testserver",
        token=alice_tok,
        transport=transport,
    )
    assert yielded["voluntary_yield_active"] is True
    assert yielded["audit_id"].startswith("aud_")

    undone = mcp_server.yield_job(
        "node-3",
        "302",
        undo=True,
        base_url="http://testserver",
        token=alice_tok,
        transport=transport,
    )
    assert undone["voluntary_yield_active"] is False

    # Cross-user yield rejected (403).
    with pytest.raises(LabApiError) as y_exc:
        mcp_server.yield_job(
            "node-3",
            "303",
            base_url="http://testserver",
            token=alice_tok,
            transport=transport,
        )
    assert y_exc.value.status_code == 403

    # 2. Carol previews & creates an adjacent swap (#303 -> #302).
    preview = mcp_server.manage_swap(
        "preview",
        node_id="node-3",
        requester_job_id="303",
        target_job_id="302",
        base_url="http://testserver",
        token=carol_tok,
        transport=transport,
    )
    assert preview["eligible"] is True
    assert preview["kind"] == "adjacent"

    created = mcp_server.manage_swap(
        "create",
        node_id="node-3",
        requester_job_id="303",
        target_job_id="302",
        reason_chip="Short quick test",
        note="Takes 10 min",
        base_url="http://testserver",
        token=carol_tok,
        transport=transport,
    )
    swap_id = created["swap_id"]
    assert created["status"] == "pending"
    assert created["requester_user_id"] == "carol"

    # Bilateral consent enforcement: Carol cannot self-approve (403), Bob (non-participant) cannot respond (403).
    for non_approver_tok in (carol_tok, bob_tok):
        with pytest.raises(LabApiError) as resp_exc:
            mcp_server.manage_swap(
                "respond",
                swap_id=swap_id,
                decision="agree",
                base_url="http://testserver",
                token=non_approver_tok,
                transport=transport,
            )
        assert resp_exc.value.status_code == 403

    # Alice lists swaps, sees the pending swap, and agrees.
    alice_swaps = mcp_server.manage_swap(
        "list", base_url="http://testserver", token=alice_tok, transport=transport
    )
    assert any(s["swap_id"] == swap_id for s in alice_swaps["swaps"])

    bob_swaps = mcp_server.manage_swap(
        "list", base_url="http://testserver", token=bob_tok, transport=transport
    )
    assert all(s["swap_id"] != swap_id for s in bob_swaps["swaps"])

    applied = mcp_server.manage_swap(
        "respond",
        swap_id=swap_id,
        decision="agree",
        base_url="http://testserver",
        token=alice_tok,
        transport=transport,
    )
    assert applied["status"] == "applied"
    assert applied["audit_id"] is not None
    assert any(a.target_id == swap_id for a in store.list_audit_log(limit=50))


def test_m3_workflow_swap_running_handover_respects_allow_web_submit() -> None:
    h = _make_harness()
    toks = _mint_scoped_tokens(h)
    transport = httpx.ASGITransport(app=h["app"])
    alice_tok = toks["alice_agent"]["token"]
    bob_tok = toks["bob_agent"]["token"]

    # On node-3: Bob runs #301, Alice is pending #302 (#1). Alice requests running handover against Bob #301.
    created = mcp_server.manage_swap(
        "create",
        node_id="node-3",
        requester_job_id="302",
        target_job_id="301",
        reason_chip="Deadline approaching",
        base_url="http://testserver",
        token=alice_tok,
        transport=transport,
    )
    swap_id = created["swap_id"]
    assert created["kind"] == "running_handover"
    assert created["stage"] == "running_owner"

    # Handover preview is strictly running-owner-only: Alice gets 403, Bob gets 200.
    with pytest.raises(LabApiError) as a_hp:
        mcp_server.manage_swap(
            "handover_preview",
            swap_id=swap_id,
            base_url="http://testserver",
            token=alice_tok,
            transport=transport,
        )
    assert a_hp.value.status_code == 403

    bob_hp = mcp_server.manage_swap(
        "handover_preview",
        swap_id=swap_id,
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert bob_hp["swap_id"] == swap_id
    assert bob_hp["original_job_id"] == "301"

    # When allow_web_submit=False, agent-scope handover_preview reports blocker and yield_requeue returns 403.
    h["config"].policy.allow_web_submit = False
    bob_hp_blocked = mcp_server.manage_swap(
        "handover_preview",
        swap_id=swap_id,
        base_url="http://testserver",
        token=bob_tok,
        transport=transport,
    )
    assert bob_hp_blocked["eligible"] is False
    assert "allow_web_submit=False" in (bob_hp_blocked["blocker_message"] or "")

    with pytest.raises(LabApiError) as yr_blocked:
        mcp_server.manage_swap(
            "respond",
            swap_id=swap_id,
            decision="yield_requeue",
            checkpoint_confirmed=True,
            work_dir="/home/bob/proj",
            command="python resume.py",
            base_url="http://testserver",
            token=bob_tok,
            transport=transport,
        )
    assert yr_blocked.value.status_code == 403


# ---------------------------------------------------------------------------
# 7. Workflow 6: Fairshare Self-Inspection (`my_fairshare`)
# ---------------------------------------------------------------------------


def test_m3_workflow_fairshare_self_inspection() -> None:
    h = _make_harness()
    h["store"].upsert_fairshare_accumulator(
        user_id="bob",
        decayed_gpu_minutes=18.0 * 60.0,
        last_updated_at=h["clock"](),
    )
    toks = _mint_scoped_tokens(h)
    transport = httpx.ASGITransport(app=h["app"])

    fs = mcp_server.my_fairshare(
        base_url="http://testserver",
        token=toks["bob_agent"]["token"],
        transport=transport,
    )
    assert fs["user_id"] == "bob"
    assert fs["decayed_gpu_hours"] == pytest.approx(18.0, abs=0.1)
    assert fs["fairshare_nice"] > 0
    assert fs["plain_language_summary"]


# ---------------------------------------------------------------------------
# 8. Negative Privilege-Escalation Matrix (403 across /api/v1/* and /api/*)
# ---------------------------------------------------------------------------


def test_m3_fail_closed_403_privilege_escalation_matrix_both_prefixes() -> None:
    h = _make_harness()
    client: TestClient = h["client"]
    clock: MutableClock = h["clock"]
    store: OperationalStore = h["store"]
    toks = _mint_scoped_tokens(h)

    alice_cli_headers = {"Authorization": f"Bearer {toks['alice_cli']['token']}"}
    alice_agent_headers = {"Authorization": f"Bearer {toks['alice_agent']['token']}"}
    bob_agent_headers = {"Authorization": f"Bearer {toks['bob_agent']['token']}"}
    admin_agent_headers = {"Authorization": f"Bearer {toks['alice_admin_agent']['token']}"}

    # Seed a pending priority request, a pending-review lease, and an inbox card.
    req_resp = client.post(
        "/api/v1/requests/priority",
        headers=alice_cli_headers,
        json={
            "node_id": "node-3",
            "job_id": "302",
            "requested_qos": "priority",
            "reason": "Seed admin request",
        },
    )
    assert req_resp.status_code == 200, req_resp.text
    request_id = req_resp.json()["request_id"]

    lease_resp = client.post(
        "/api/v1/leases",
        headers={**alice_cli_headers, "Idempotency-Key": "seed-lease-1"},
        json={"node_id": "node-2", "gpu_count": 2, "duration_minutes": 180, "reason": "Seed"},
    )
    assert lease_resp.status_code == 202, lease_resp.text
    lease_data = lease_resp.json()
    lease_id = lease_data["lease_id"]

    store.create_notification(
        NotificationRecord(
            message_id="msg_action_seed",
            recipient_user_id="alice",
            channel="inbox",
            category="idle_nudge",
            title="Idle nudge",
            body="Seed",
            deep_link="/jobs/node-1/101",
            action_type="cancel_job",
            action_payload={"node_id": "node-1", "job_id": "101"},
            status="unread",
            created_at=INITIAL_NOW,
        )
    )

    valid_alice_assertion = _make_assertion(
        node_id="node-3",
        local_username="alice",
        issued_at=clock(),
        nonce="pair-escalate-nonce",
        uid=1001,
    )

    denied_for_agent: List[Tuple[str, str, Any]] = [
        # Auth: tokens, sessions, pairing, logout
        ("GET", "/auth/tokens", None),
        ("POST", "/auth/tokens", {"scope": "cli", "label": "escalate"}),
        (
            "POST",
            "/auth/tokens",
            {"scope": "cli", "label": "escalate-with-assertion", "assertion": valid_alice_assertion},
        ),
        ("DELETE", f"/auth/tokens/{toks['alice_cli']['token_id']}", None),
        ("GET", "/auth/sessions", None),
        ("DELETE", f"/auth/sessions/{toks['alice_cli']['token_id']}", None),
        ("POST", "/auth/pair/mint", valid_alice_assertion),
        ("POST", "/auth/pair/exchange", {"code": "ABCDEFGH", "label": "hijack"}),
        ("POST", "/auth/logout", None),
        # Admin control plane
        ("GET", "/admin/inbox", None),
        ("POST", f"/admin/requests/{request_id}/approve", {}),
        ("POST", f"/admin/requests/{request_id}/decline", {"note": "no"}),
        ("POST", "/admin/nodes/node-3/drain", {"reason": "test"}),
        ("POST", "/admin/nodes/node-3/resume", None),
        ("POST", "/admin/jobs/node-3/301/terminate", {"confirm": True, "reason": "x"}),
        ("GET", "/admin/audit", None),
        # M2 Ops proposal plane
        ("GET", "/ops/overview", None),
        ("POST", "/ops/diagnostics", {"node_id": "node-3", "target": "labrack-agent"}),
        (
            "POST",
            "/ops/proposals",
            {"node_id": "node-3", "action": "drain", "target": "node-3", "reason": "x"},
        ),
        ("GET", "/ops/proposals", None),
        (
            "POST",
            "/ops/proposals/fakeprop/review",
            {"payload_sha256": "0" * 64, "decision": "approve"},
        ),
        ("GET", "/ops/proposals/fakeprop/receipt", None),
        # WeChat ClawBot external binding
        ("POST", "/wechat/pair", {"wait": False}),
        ("GET", "/wechat/status", None),
        ("DELETE", "/wechat/binding", None),
        # Lease admin decisions & adjustments (even without Idempotency-Key -> still 403!)
        (
            "POST",
            f"/leases/{lease_id}/decisions",
            {
                "expected_version": lease_data["version"],
                "review_id": lease_data["review_id"],
                "decision": "approve",
            },
        ),
        (
            "POST",
            f"/leases/{lease_id}/adjustments",
            {
                "expected_version": lease_data["version"],
                "total_minutes": 240,
                "reason": "Escalate",
            },
        ),
        # Non-allowlisted human-only routes
        ("POST", "/inbox/msg_action_seed/action", {"confirm": True}),
        ("GET", "/my/jobs", None),
    ]

    for prefix in ("/api/v1", "/api"):
        for role_name, headers in (
            ("alice_agent (admin user)", alice_agent_headers),
            ("bob_agent (regular user)", bob_agent_headers),
        ):
            for method, suffix, body in denied_for_agent:
                resp = client.request(method, prefix + suffix, headers=headers, json=body)
                assert resp.status_code == 403, (
                    f"{role_name} expected 403 on {method} {prefix}{suffix}, "
                    f"got {resp.status_code}: {resp.text}"
                )

    # Non-regression: `admin_agent` stays locked out of all standard user M3 endpoints (403)
    # and all auth/wechat/admin routes (403), while retaining `/ops/overview` (200).
    user_routes_denied_for_admin_agent = [
        ("GET", "/leases", None),
        ("POST", "/requests/priority", {"node_id": "node-3", "job_id": "302", "reason": "x"}),
        ("GET", "/my/history", None),
        ("GET", "/inbox", None),
        ("GET", "/me/notifications", None),
        ("GET", "/swaps", None),
        ("POST", "/jobs/node-3/302/yield", {"undo": False}),
        ("GET", "/fairshare/me", None),
        ("POST", "/auth/pair/mint", valid_alice_assertion),
        ("POST", "/auth/pair/exchange", {"code": "ABCDEFGH", "label": "x"}),
        ("POST", "/auth/logout", None),
        ("GET", "/wechat/status", None),
    ]
    for prefix in ("/api/v1", "/api"):
        for method, suffix, body in user_routes_denied_for_admin_agent:
            resp = client.request(
                method, prefix + suffix, headers=admin_agent_headers, json=body
            )
            assert resp.status_code == 403, (
                f"admin_agent expected 403 on {method} {prefix}{suffix}, "
                f"got {resp.status_code}: {resp.text}"
            )
        assert client.get(prefix + "/ops/overview", headers=admin_agent_headers).status_code == 200


# ---------------------------------------------------------------------------
# 9. Real FastMCP call_tool Dispatch & Bearer-Only Identity Derivation
# ---------------------------------------------------------------------------


def test_real_fastmcp_call_tool_and_bearer_only_identity_derivation() -> None:
    pytest.importorskip("mcp")
    h = _make_harness()
    toks = _mint_scoped_tokens(h)
    transport = httpx.ASGITransport(app=h["app"])

    server = mcp_server.serve(
        base_url="http://testserver",
        token=toks["bob_agent"]["token"],
        transport=transport,
        run=False,
    )

    # Dispatch representative tools through real FastMCP.call_tool.
    fairshare_res = asyncio.run(server.call_tool("my_fairshare", {}))
    assert "bob" in str(fairshare_res)

    inbox_res = asyncio.run(server.call_tool("manage_inbox", {"action": "list"}))
    assert "unread_count" in str(inbox_res)

    prefs_res = asyncio.run(server.call_tool("notification_prefs", {"action": "get"}))
    assert "bob" in str(prefs_res)

    swaps_res = asyncio.run(server.call_tool("manage_swap", {"action": "list"}))
    assert "swaps" in str(swaps_res)

    leases_res = asyncio.run(server.call_tool("manage_lease", {"action": "list"}))
    assert "leases" in str(leases_res)

    # Acting identity is derived solely from the Bearer token, never caller-supplied fields.
    bob_headers = {"Authorization": f"Bearer {toks['bob_agent']['token']}"}
    spoof_prefs = h["client"].put(
        "/api/v1/me/notifications",
        headers=bob_headers,
        json={"user_id": "alice", "inbox_enabled": True, "enabled_channels": ["inbox"]},
    )
    assert spoof_prefs.status_code == 200
    assert spoof_prefs.json()["user_id"] == "bob"

    spoof_fairshare = h["client"].get(
        "/api/v1/fairshare/me?user_id=alice", headers=bob_headers
    )
    assert spoof_fairshare.status_code == 200
    assert spoof_fairshare.json()["user_id"] == "bob"

    spoof_req = h["client"].post(
        "/api/v1/requests/priority",
        headers=bob_headers,
        json={
            "requester_user_id": "alice",
            "node_id": "node-3",
            "job_id": "302",
            "requested_qos": "priority",
            "reason": "Spoofed requester",
        },
    )
    assert spoof_req.status_code == 403
