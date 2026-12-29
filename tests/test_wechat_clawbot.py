"""Seam 1 tests for WeChat ClawBot (iLink HTTPS long-polling, Option A)."""

from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from labrack.adapters.fake_identity import FakeIdentityVerifierAdapter
from labrack.adapters.fake_notifier import InMemoryPrivateNotifier
from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.fake_telemetry import FakeTelemetryAdapter
from labrack.adapters.ilink_clawbot import (
    FakeILinkClawBotTransport,
    ILinkInboundMessage,
    redact_secrets,
)
from labrack.adapters.ports import AdapterError
from labrack.api.app import create_app
from labrack.cli import main as cli_main
from labrack.client import LabApiClient
from labrack.config import (
    HelperConfig,
    NodeConfig,
    PolicyConfig,
    UserIdentityConfig,
    WeChatClawBotConfig,
)
from labrack.models import (
    EnforceableResourceLimit,
    RawGpuTelemetry,
    RawNodeTelemetry,
    RawSlurmJob,
    RawSlurmNode,
)
from labrack.schemas.admin import PriorityRequestCreate
from labrack.schemas.swaps import SwapCreateRequest
from labrack.store import OperationalStore, WeChatBindingRecord

INITIAL_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    def __init__(self, start: datetime = INITIAL_NOW) -> None:
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _build_harness(
    tmp_path: Path, *, enabled: bool = True, context_window_seconds: int = 1800
) -> dict:
    clock = MutableClock()
    config = HelperConfig(
        topology="route2",
        policy=PolicyConfig(),
        wechat_clawbot=WeChatClawBotConfig(
            enabled=enabled,
            base_url="https://ilinkai.weixin.qq.com",
            poll_timeout_seconds=10,
            context_window_seconds=context_window_seconds,
        ),
        nodes=[
            NodeConfig(
                node_id="node-3",
                display_name="Node 3",
                gpu_model="RTX 6000D",
                gpu_count=4,
                gpu_vram_gb=86,
                gpu_tdp_watts=600,
                allocatable_cpus=120,
                allocatable_mem_gb=232,
                total_cpus=128,
                total_mem_gb=257,
            )
        ],
        users=[
            UserIdentityConfig(
                user_id="alice",
                display_name="Alice",
                aliases={"node-3": "alice"},
                is_admin=True,
            ),
            UserIdentityConfig(
                user_id="bob",
                display_name="Bob",
                aliases={"node-3": "bob"},
                is_admin=False,
            ),
            UserIdentityConfig(
                user_id="carol",
                display_name="Carol",
                aliases={"node-3": "carol"},
                is_admin=False,
            ),
        ],
    )
    slurm = FakeSlurmAdapter(
        allow_all_paths=True,
        nodes=[
            RawSlurmNode(
                node_id="node-3",
                slurm_state="mixed",
                cpus_total=120,
                cpus_allocated=60,
                mem_total_gb=232,
                mem_allocated_gb=116,
                gpus_total=4,
                gpus_allocated=2,
            )
        ],
        jobs=[
            RawSlurmJob(
                job_id="301",
                node_id="node-3",
                local_username="alice",
                partition="main",
                qos="normal",
                raw_state="RUNNING",
                gpu_count=1,
                allocated_gpu_indices=[0],
                enforced_limit=EnforceableResourceLimit(gpu_count=1, cpus=24, mem_gb=46),
                cpus=24,
                mem_gb=46,
                walltime_limit_minutes=720,
                elapsed_minutes=60,
                submitted_at=clock.current - timedelta(hours=2),
                started_at=clock.current - timedelta(hours=1),
                command="python train_secret.py --secret-flag=NEVER_LEAK",
                work_dir="/home/alice/private_dir",
                stdout_path="/home/alice/private_dir/slurm-301.out",
            ),
            RawSlurmJob(
                job_id="302",
                node_id="node-3",
                local_username="bob",
                partition="main",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=24,
                mem_gb=46,
                walltime_limit_minutes=360,
                submitted_at=clock.current - timedelta(minutes=30),
                priority=1200,
            ),
            RawSlurmJob(
                job_id="303",
                node_id="node-3",
                local_username="carol",
                partition="main",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Priority",
                gpu_count=1,
                cpus=24,
                mem_gb=46,
                walltime_limit_minutes=360,
                submitted_at=clock.current - timedelta(minutes=20),
                priority=1100,
            ),
        ],
    )
    telemetry = FakeTelemetryAdapter(
        snapshots=[
            RawNodeTelemetry(
                node_id="node-3",
                sampled_at=clock.current - timedelta(seconds=5),
                cpu_observed_pct=35.0,
                mem_observed_used_gb=80.0,
                mem_total_gb=257.0,
                gpus=[
                    RawGpuTelemetry(
                        index=i,
                        model="RTX 6000D",
                        compute_utilization_pct=80.0 if i == 0 else 0.0,
                        memory_controller_pct=50.0 if i == 0 else 0.0,
                        vram_used_gb=40.0 if i == 0 else 0.2,
                        vram_total_gb=86.0,
                        power_watts=350.0 if i == 0 else 35.0,
                        power_limit_watts=600.0,
                        temperature_c=65 if i == 0 else 34,
                    )
                    for i in range(4)
                ],
            )
        ]
    )
    store = OperationalStore(str(tmp_path / "wechat.db"), clock=clock)
    notifier = InMemoryPrivateNotifier()
    verifier = FakeIdentityVerifierAdapter(store=store, clock=clock)
    transport = FakeILinkClawBotTransport()
    app = create_app(
        config=config,
        slurm=slurm,
        telemetry=telemetry,
        notifier=notifier,
        clock=clock,
        store=store,
        identity_verifier=verifier,
        wechat_transport=transport,
        static_dir=None,
    )
    client = TestClient(app)
    return {
        "app": app,
        "client": client,
        "clock": clock,
        "config": config,
        "slurm": slurm,
        "store": store,
        "notifier": notifier,
        "transport": transport,
        "wechat": app.state.wechat_clawbot_service,
        "notifications": app.state.notification_service,
        "leases": app.state.lease_service,
        "swaps": app.state.swap_service,
        "admin": app.state.admin_service,
    }


def _mint_token(
    client: TestClient,
    clock: MutableClock,
    *,
    local_username: str,
    nonce: str,
    scope: str = "cli",
) -> str:
    proof = FakeIdentityVerifierAdapter.make_proof(
        node_id="node-3",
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
                "node_id": "node-3",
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


def _pair_user(
    h: dict,
    *,
    token: str,
    bot_token: str,
    ilink_user_id: str,
) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    pair = h["client"].post("/api/v1/wechat/pair", headers=headers)
    assert pair.status_code == 200, pair.text
    pair_body = pair.json()
    assert isinstance(pair_body.get("qrcode_matrix"), list) and len(pair_body["qrcode_matrix"]) >= 21
    qrcode = pair_body["qrcode"]
    h["transport"].confirm_qr(
        qrcode, bot_token=bot_token, ilink_user_id=ilink_user_id
    )
    status = h["client"].get("/api/v1/wechat/status", headers=headers)
    assert status.status_code == 200, status.text
    body = status.json()
    assert body["bound"] is True
    assert bot_token not in str(body)
    return body


def test_pairing_uniqueness_zero_inbound_routes_and_revocation(tmp_path: Path) -> None:
    h = _build_harness(tmp_path)
    try:
        # Zero inbound callback / webhook routes exist (D-013 Option A).
        paths = set(h["app"].openapi()["paths"].keys())
        assert not any("webhook" in p or "callback" in p for p in paths)
        assert "/api/v1/wechat/pair" in paths
        assert "/api/wechat/pair" in paths
        assert "/api/v1/wechat/status" in paths
        assert "/api/wechat/status" in paths
        assert "/api/v1/wechat/binding" in paths
        assert "/api/wechat/binding" in paths

        # Unauthenticated & agent-scoped tokens rejected.
        assert h["client"].get("/api/v1/wechat/status").status_code == 401
        agent_tok = _mint_token(
            h["client"], h["clock"], local_username="alice", nonce="n-agent", scope="agent"
        )
        assert (
            h["client"]
            .post(
                "/api/v1/wechat/pair",
                headers={"Authorization": f"Bearer {agent_tok}"},
            )
            .status_code
            == 403
        )

        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-a")
        bob_tok = _mint_token(h["client"], h["clock"], local_username="bob", nonce="n-b")

        # Pair Alice 1-to-1.
        _pair_user(
            h,
            token=alice_tok,
            bot_token="bot_tok_alice_secret",
            ilink_user_id="wx_alice_001",
        )

        # Duplicate active binding for Alice rejected (409).
        dup = h["client"].post(
            "/api/v1/wechat/pair", headers={"Authorization": f"Bearer {alice_tok}"}
        )
        assert dup.status_code == 409

        # Cross-user binding conflict: Bob cannot bind Alice's ilink_user_id (409).
        bob_pair = h["client"].post(
            "/api/v1/wechat/pair", headers={"Authorization": f"Bearer {bob_tok}"}
        )
        assert bob_pair.status_code == 200
        h["transport"].confirm_qr(
            bob_pair.json()["qrcode"],
            bot_token="bot_tok_bob_secret",
            ilink_user_id="wx_alice_001",
        )
        bob_status = h["client"].get(
            "/api/v1/wechat/status", headers={"Authorization": f"Bearer {bob_tok}"}
        )
        assert bob_status.status_code == 409

        # Non-admin Bob cannot revoke Alice's binding (403).
        forbid = h["client"].delete(
            "/api/v1/wechat/binding",
            params={"user_id": "alice"},
            headers={"Authorization": f"Bearer {bob_tok}"},
        )
        assert forbid.status_code == 403

        # Alice unbinds self via /api alias -> audit recorded, bot_token never logged.
        unbind = h["client"].delete(
            "/api/wechat/binding", headers={"Authorization": f"Bearer {alice_tok}"}
        )
        assert unbind.status_code == 200
        assert unbind.json()["bound"] is False

        audits = h["store"].list_audit_log()
        actions = [a.action for a in audits]
        assert "wechat_bind" in actions
        assert "wechat_unbind" in actions
        assert all("bot_tok_alice_secret" not in str(a.details) for a in audits)
    finally:
        h["store"].close()


def test_unmapped_and_revoked_senders_rejected_with_zero_data(tmp_path: Path) -> None:
    h = _build_harness(tmp_path)
    try:
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-a")
        _pair_user(
            h,
            token=alice_tok,
            bot_token="bot_tok_alice_1",
            ilink_user_id="wx_alice_001",
        )

        # Unmapped / spoofed sender on Alice's poll gets zero data even for read-only `status`.
        h["transport"].push_inbound(
            "bot_tok_alice_1",
            ILinkInboundMessage(
                message_id="msg_unmapped_1",
                from_user_id="wx_intruder_999",
                text="status",
                context_token="ctx_intruder",
            ),
        )
        processed = asyncio.run(h["wechat"].poll_once())
        assert processed == 0
        assert h["transport"].sent_messages == []

        # Revoke Alice's binding -> subsequent inbound message with old token is ignored.
        binding_before = h["store"].get_active_wechat_binding("alice")
        assert binding_before is not None
        h["wechat"].unbind("alice")
        handled = asyncio.run(
            h["wechat"].handle_inbound_message(
                binding_before,
                ILinkInboundMessage(
                    message_id="msg_after_revoke",
                    from_user_id="wx_alice_001",
                    text="status",
                    context_token="ctx_old",
                ),
            )
        )
        assert handled is False
        assert h["transport"].sent_messages == []
    finally:
        h["store"].close()


def test_bilingual_read_only_queries_return_caller_visible_fields_only(
    tmp_path: Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        bob_tok = _mint_token(h["client"], h["clock"], local_username="bob", nonce="n-b")
        _pair_user(
            h,
            token=bob_tok,
            bot_token="bot_tok_bob_q",
            ilink_user_id="wx_bob_002",
        )

        for idx, text in enumerate(("status", "状态", "node-3", "节点 node-3", "my", "我的"), start=1):
            h["transport"].push_inbound(
                "bot_tok_bob_q",
                ILinkInboundMessage(
                    message_id=f"msg_q_{idx}",
                    from_user_id="wx_bob_002",
                    text=text,
                    context_token=f"ctx_q_{idx}",
                ),
            )

        processed = asyncio.run(h["wechat"].poll_once())
        assert processed == 6
        replies = [m.text for m in h["transport"].sent_messages]
        assert "Fleet Status:" in replies[0]
        assert "集群概况：" in replies[1]
        assert "node-3" in replies[2] and "GPU:" in replies[2]
        assert "node-3" in replies[3] and "排队" in replies[3]
        assert "#302" in replies[4] and "#301" not in replies[4]
        assert "#302" in replies[5] and "#301" not in replies[5]

        # Private command/work_dir/log paths from Alice's job #301 must never leak.
        combined = "\n".join(replies)
        assert "NEVER_LEAK" not in combined
        assert "/home/alice/private_dir" not in combined
    finally:
        h["store"].close()


def test_audited_actions_idempotency_rbac_and_raw_errors(tmp_path: Path) -> None:
    h = _build_harness(tmp_path)
    try:
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-a")
        bob_tok = _mint_token(h["client"], h["clock"], local_username="bob", nonce="n-b")
        _pair_user(
            h, token=alice_tok, bot_token="bot_tok_alice_act", ilink_user_id="wx_alice_001"
        )
        _pair_user(
            h, token=bob_tok, bot_token="bot_tok_bob_act", ilink_user_id="wx_bob_002"
        )

        # 1. Create an interactive lease for Bob and release it via Chinese command.
        st, created_lease = h["leases"].execute(
            "bob",
            False,
            "create",
            None,
            {"node_id": "node-3", "gpu_count": 1, "duration_minutes": 60},
            key="lease-create-bob",
            channel="cli",
        )
        assert st in (200, 202), created_lease
        bob_lease_id = created_lease["lease_id"]

        h["transport"].push_inbound(
            "bot_tok_bob_act",
            ILinkInboundMessage(
                message_id="msg_release_dup",
                from_user_id="wx_bob_002",
                text=f"释放 {bob_lease_id}",
                context_token="ctx_bob_1",
            ),
        )
        # Duplicate redelivery of exact same message_id must have zero side effects.
        h["transport"].push_inbound(
            "bot_tok_bob_act",
            ILinkInboundMessage(
                message_id="msg_release_dup",
                from_user_id="wx_bob_002",
                text=f"释放 {bob_lease_id}",
                context_token="ctx_bob_1",
            ),
        )
        processed = asyncio.run(h["wechat"].poll_once())
        assert processed == 1
        assert len(h["transport"].sent_messages) == 1
        assert "已释放租约" in h["transport"].sent_messages[-1].text

        # 2. Peer swap consent: Carol requests swap with Bob (#302), Bob agrees via WeChat.
        swap = h["swaps"].create_swap(
            "carol",
            SwapCreateRequest(
                node_id="node-3",
                requester_job_id="303",
                target_job_id="302",
                reason_chip="Deadline approaching",
            ),
        )
        h["transport"].push_inbound(
            "bot_tok_bob_act",
            ILinkInboundMessage(
                message_id="msg_swap_agree",
                from_user_id="wx_bob_002",
                text=f"同意换位 {swap.swap_id}",
                context_token="ctx_bob_2",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        assert "applied" in h["transport"].sent_messages[-1].text

        # 3. Admin-gated approvals: Bob submits priority request, Bob tries to self-approve -> 403, Alice approves.
        req = h["admin"].submit_priority_request(
            "bob",
            PriorityRequestCreate(
                node_id="node-3",
                job_id="302",
                requested_qos="priority",
                reason="Urgent camera-ready run",
            ),
        )
        h["transport"].push_inbound(
            "bot_tok_bob_act",
            ILinkInboundMessage(
                message_id="msg_bob_forbid_approve",
                from_user_id="wx_bob_002",
                text=f"approve {req.request_id}",
                context_token="ctx_bob_3",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        assert "HTTP 403 ADMIN_REQUIRED" in h["transport"].sent_messages[-1].text
        assert h["store"].get_admin_request(req.request_id).status == "pending"

        h["transport"].push_inbound(
            "bot_tok_alice_act",
            ILinkInboundMessage(
                message_id="msg_alice_approve_req",
                from_user_id="wx_alice_001",
                text=f"批准 {req.request_id} 同意优先运行",
                context_token="ctx_alice_1",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        assert "已批准申请" in h["transport"].sent_messages[-1].text
        assert h["store"].get_admin_request(req.request_id).status == "approved"

        # 4. Raw error transparency (D-012): Slurm failure surfaces raw error verbatim.
        orig_cancel = h["slurm"].cancel_job

        def _failing_cancel(node_id: str, job_id: str) -> None:
            raise AdapterError("scancel exited 1: slurm_kill_job_msg: Invalid job id specified")

        h["slurm"].cancel_job = _failing_cancel  # type: ignore[method-assign]
        try:
            h["transport"].push_inbound(
                "bot_tok_alice_act",
                ILinkInboundMessage(
                    message_id="msg_raw_err",
                    from_user_id="wx_alice_001",
                    text="release node-3 301",
                    context_token="ctx_alice_2",
                ),
            )
            assert asyncio.run(h["wechat"].poll_once()) == 1
            err_reply = h["transport"].sent_messages[-1].text
            assert "HTTP 400 VALIDATION_ERROR" in err_reply
            assert "slurm_kill_job_msg: Invalid job id specified" in err_reply
        finally:
            h["slurm"].cancel_job = orig_cancel  # type: ignore[method-assign]
    finally:
        h["store"].close()


def test_active_window_push_vs_expired_window_inbox_fallback_and_redacted_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    h = _build_harness(tmp_path, context_window_seconds=600)
    try:
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-a")
        _pair_user(
            h,
            token=alice_tok,
            bot_token="bot_tok_super_secret_999",
            ilink_user_id="wx_alice_001",
        )

        # Before any inbound message (no context_token): Inbox persisted, zero ClawBot push.
        h["notifications"].send_private_notification(
            recipient_user_id="alice",
            category="walltime_warning",
            title="No active window yet",
            body="Inbox should still hold this.",
        )
        assert len(h["store"].list_notifications("alice")) == 1
        assert len(h["transport"].sent_messages) == 0

        # Inbound message opens active context_token window.
        h["transport"].push_inbound(
            "bot_tok_super_secret_999",
            ILinkInboundMessage(
                message_id="msg_open_window",
                from_user_id="wx_alice_001",
                text="status",
                context_token="ctx_secret_token_888",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        before_count = len(h["transport"].sent_messages)

        # Inside active window -> persisted to Inbox AND pushed 1-to-1 to ClawBot.
        h["notifications"].send_private_notification(
            recipient_user_id="alice",
            category="walltime_warning",
            title="Job #301 ending soon",
            body="15 minutes remaining on node-3.",
        )
        assert len(h["store"].list_notifications("alice")) == 2
        assert len(h["transport"].sent_messages) == before_count + 1
        assert "Job #301 ending soon" in h["transport"].sent_messages[-1].text

        # Simulate transport error containing secret tokens -> warning must be redacted.
        h["transport"].fail_next_send(
            "HTTP 500 Authorization: Bearer bot_tok_super_secret_999 "
            "?token=ctx_secret_token_888"
        )
        with caplog.at_level(logging.WARNING):
            h["notifications"].send_private_notification(
                recipient_user_id="alice",
                category="idle_nudge",
                title="Idle GPU check",
                body="Low compute observed.",
            )
        assert len(h["store"].list_notifications("alice")) == 3
        log_text = caplog.text
        assert "[REDACTED]" in log_text
        assert "bot_tok_super_secret_999" not in log_text
        assert "ctx_secret_token_888" not in log_text

        # Advance clock past context_window_seconds -> cleanly falls back to Inbox only.
        h["clock"].advance(seconds=601)
        count_before_expired = len(h["transport"].sent_messages)
        h["notifications"].send_private_notification(
            recipient_user_id="alice",
            category="walltime_warning",
            title="Expired window alert",
            body="Should stay on Inbox only.",
        )
        assert len(h["store"].list_notifications("alice")) == 4
        assert len(h["transport"].sent_messages) == count_before_expired
    finally:
        h["store"].close()


def test_cli_wechat_pair_status_unbind(tmp_path: Path) -> None:
    h = _build_harness(tmp_path)
    try:
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-cli")

        def _forward_to_testclient(req: httpx.Request) -> httpx.Response:
            resp = h["client"].request(
                req.method,
                str(req.url.raw_path, "ascii"),
                headers=dict(req.headers),
                content=req.content,
            )
            return httpx.Response(
                status_code=resp.status_code,
                headers=resp.headers,
                content=resp.content,
                request=req,
            )

        def _client_factory(_url, tok):
            return LabApiClient(
                base_url="http://testserver",
                token=tok or alice_tok,
                transport=httpx.MockTransport(_forward_to_testclient),
            )

        out = io.StringIO()
        err = io.StringIO()
        rc = cli_main(
            ["wechat", "pair"],
            client_factory=_client_factory,
            stdout=out,
            stderr=err,
        )
        assert rc == 0, err.getvalue()
        assert "qr/fake_qr_1" in out.getvalue()

        h["transport"].confirm_qr(
            "fake_qr_1", bot_token="bot_cli_tok", ilink_user_id="wx_cli_alice"
        )

        out2 = io.StringIO()
        rc2 = cli_main(
            ["wechat", "status"],
            client_factory=_client_factory,
            stdout=out2,
            stderr=err,
        )
        assert rc2 == 0, err.getvalue()
        assert "bound" in out2.getvalue()
        assert "bot_cli_tok" not in out2.getvalue()

        out3 = io.StringIO()
        rc3 = cli_main(
            ["wechat", "unbind"],
            client_factory=_client_factory,
            stdout=out3,
            stderr=err,
        )
        assert rc3 == 0, err.getvalue()
        assert "Revoked" in out3.getvalue()
    finally:
        h["store"].close()


def test_redact_secrets_helper() -> None:
    raw = (
        "GET https://qyapi.weixin.qq.com/cgi-bin/gettoken?corpid=ww123&corpsecret=my_secret_1 "
        "Authorization: Bearer tok_abc_999 access_token=acc_777"
    )
    redacted = redact_secrets(raw, ["my_secret_1", "tok_abc_999"])
    assert "my_secret_1" not in redacted
    assert "tok_abc_999" not in redacted
    assert "acc_777" not in redacted
    assert "[REDACTED]" in redacted


def test_disabled_wechat_clawbot_rejects_pairing_and_skips_outbound_push(
    tmp_path: Path,
) -> None:
    h = _build_harness(tmp_path, enabled=False)
    try:
        alice_tok = _mint_token(
            h["client"], h["clock"], local_username="alice", nonce="n-dis"
        )
        headers = {"Authorization": f"Bearer {alice_tok}"}

        # 1. Disabled config rejects pairing with HTTP 503 and makes zero transport calls.
        r_pair = h["client"].post("/api/v1/wechat/pair", headers=headers, json={})
        assert r_pair.status_code == 503, r_pair.text
        assert "disabled" in r_pair.json()["detail"].lower()

        # 2. Status returns enabled=False and skips poll_pending even if a pending QR existed.
        r_status = h["client"].get("/api/v1/wechat/status", headers=headers)
        assert r_status.status_code == 200, r_status.text
        assert r_status.json()["enabled"] is False
        assert r_status.json()["bound"] is False

        # 3. Even if an active binding & active context window exist in SQLite,
        #    disabled config must never push outbound (falls back to Inbox only).
        now = h["clock"]()
        h["store"].create_wechat_binding(
            WeChatBindingRecord(
                owner_user_id="alice",
                ilink_user_id="wx_alice_disabled",
                bot_token="bot_tok_disabled",
                bot_id="bot_disabled",
                base_url="https://ilinkai.weixin.qq.com",
                context_token="ctx_active_disabled",
                context_updated_at=now,
                get_updates_buf="",
                created_at=now,
                updated_at=now,
                revoked_at=None,
            )
        )
        assert (
            h["wechat"].push_active_window_sync(
                "alice", title="Test", body="Should not send"
            )
            is False
        )
        h["notifications"].send_private_notification(
            recipient_user_id="alice",
            category="walltime_warning",
            title="Disabled push alert",
            body="Must stay in Inbox only.",
        )
        assert len(h["store"].list_notifications("alice")) == 1
        assert len(h["transport"].sent_messages) == 0
    finally:
        h["store"].close()


def test_v2_my_tasks_card_shows_owner_command_vitals_and_lease_job_id(
    tmp_path: Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-a-v2")
        bob_tok = _mint_token(h["client"], h["clock"], local_username="bob", nonce="n-b-v2")
        _pair_user(h, token=alice_tok, bot_token="bot_alice_v2", ilink_user_id="wx_alice_v2")
        _pair_user(h, token=bob_tok, bot_token="bot_bob_v2", ilink_user_id="wx_bob_v2")

        # Create an active interactive lease for Alice so we verify lease cards include Slurm job ID.
        st, lease = h["leases"].execute(
            "alice",
            True,
            "create",
            None,
            {"node_id": "node-3", "gpu_count": 1, "duration_minutes": 90},
            key="lease-alice-v2",
            channel="cli",
        )
        assert st in (200, 202), lease
        lease_job_id = str(lease["job_id"])

        h["transport"].push_inbound(
            "bot_alice_v2",
            ILinkInboundMessage(
                message_id="msg_v2_alice_my",
                from_user_id="wx_alice_v2",
                text="我",
                context_token="ctx_alice_v2",
            ),
        )
        h["transport"].push_inbound(
            "bot_bob_v2",
            ILinkInboundMessage(
                message_id="msg_v2_bob_my",
                from_user_id="wx_bob_v2",
                text="我",
                context_token="ctx_bob_v2",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 2

        alice_reply = next(m.text for m in h["transport"].sent_messages if m.to_user_id == "wx_alice_v2")
        bob_reply = next(m.text for m in h["transport"].sent_messages if m.to_user_id == "wx_bob_v2")

        # Alice's Web /me parity card: live VRAM/compute, owner command, short cwd, remaining time, lease job ID.
        assert "#301" in alice_reply
        assert "显存 40.0/86 GB · 算力 80%" in alice_reply
        assert "❯ python train_secret.py --secret-flag=NEVER_LEAK" in alice_reply
        assert "~/private_dir" in alice_reply
        assert "剩 11h" in alice_reply
        assert f"#{lease_job_id}" in alice_reply
        assert "交互租约" in alice_reply

        # Bob never sees Alice's private command or job.
        assert "#302" in bob_reply
        assert "#301" not in bob_reply
        assert "NEVER_LEAK" not in bob_reply
        assert "private_dir" not in bob_reply
    finally:
        h["store"].close()


def test_v2_fuzzy_cancel_two_step_confirmation_and_explicit_hash_release(
    tmp_path: Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-a-c")
        bob_tok = _mint_token(h["client"], h["clock"], local_username="bob", nonce="n-b-c")
        _pair_user(h, token=alice_tok, bot_token="bot_alice_c", ilink_user_id="wx_alice_c")
        _pair_user(h, token=bob_tok, bot_token="bot_bob_c", ilink_user_id="wx_bob_c")

        # 1. Fuzzy cancel `停` -> must ask confirmation, job stays running.
        h["transport"].push_inbound(
            "bot_alice_c",
            ILinkInboundMessage(
                message_id="msg_fuzzy_1",
                from_user_id="wx_alice_c",
                text="停",
                context_token="ctx_a_1",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        assert "确认取消作业 #301" in h["transport"].sent_messages[-1].text
        assert h["slurm"].get_job("node-3", "301") is not None

        # 2. Abort confirmation `算了` -> explicit feedback, job stays running.
        h["transport"].push_inbound(
            "bot_alice_c",
            ILinkInboundMessage(
                message_id="msg_fuzzy_abort",
                from_user_id="wx_alice_c",
                text="算了",
                context_token="ctx_a_2",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        assert "保持运行" in h["transport"].sent_messages[-1].text
        assert h["slurm"].get_job("node-3", "301") is not None

        # 3. Fuzzy cancel `停` -> `确认` -> cancels #301 with explicit confirmation.
        h["transport"].push_inbound(
            "bot_alice_c",
            ILinkInboundMessage(
                message_id="msg_fuzzy_2",
                from_user_id="wx_alice_c",
                text="停",
                context_token="ctx_a_3",
            ),
        )
        h["transport"].push_inbound(
            "bot_alice_c",
            ILinkInboundMessage(
                message_id="msg_fuzzy_confirm",
                from_user_id="wx_alice_c",
                text="确认",
                context_token="ctx_a_4",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 2
        assert "已取消作业 #301" in h["transport"].sent_messages[-1].text
        assert h["slurm"].get_job("node-3", "301").raw_state == "CANCELLED"

        # 4. Explicit `#` without space (`释放#302`) -> immediate cancel + clear feedback.
        h["transport"].push_inbound(
            "bot_bob_c",
            ILinkInboundMessage(
                message_id="msg_hash_release",
                from_user_id="wx_bob_c",
                text="释放#302",
                context_token="ctx_b_1",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        assert "已取消作业 #302" in h["transport"].sent_messages[-1].text
        assert h["slurm"].get_job("node-3", "302").raw_state == "CANCELLED"
    finally:
        h["store"].close()


def test_v2_zero_dead_links_extend_snooze_and_contextual_admin_approval(
    tmp_path: Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        h["config"].notifications.public_base_url = "http://labrack-intranet.local:8000"
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-a-e")
        _pair_user(h, token=alice_tok, bot_token="bot_alice_e", ilink_user_id="wx_alice_e")

        # Open active window.
        h["transport"].push_inbound(
            "bot_alice_e",
            ILinkInboundMessage(
                message_id="msg_open_e",
                from_user_id="wx_alice_e",
                text="空卡",
                context_token="ctx_a_e",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        assert "集群概况" in h["transport"].sent_messages[-1].text

        # Push walltime_warning and idle_nudge with deep_link -> zero dead URLs in WeChat card.
        h["notifications"].send_private_notification(
            recipient_user_id="alice",
            category="walltime_warning",
            title="Walltime reminder: job #301 (15m left)",
            body="15 minutes remaining.",
            deep_link="/jobs/node-3/301",
            action_payload={"node_id": "node-3", "job_id": "301"},
        )
        wt_card = h["transport"].sent_messages[-1].text
        assert "http://" not in wt_card
        assert "labrack-intranet.local" not in wt_card
        assert "续4h" in wt_card
        assert "python train_secret.py" in wt_card

        h["notifications"].send_private_notification(
            recipient_user_id="alice",
            category="idle_nudge",
            title="Gentle check-in on job #301 (node-3)",
            body="Low compute for 35m.",
            deep_link="/jobs/node-3/301",
            action_payload={"node_id": "node-3", "job_id": "301", "dedup_key": "idle:node-3:301"},
        )
        idle_card = h["transport"].sent_messages[-1].text
        assert "http://" not in idle_card
        assert "没事" in idle_card

        # Snooze via `没事` -> clear feedback.
        h["transport"].push_inbound(
            "bot_alice_e",
            ILinkInboundMessage(
                message_id="msg_snooze_1",
                from_user_id="wx_alice_e",
                text="没事",
                context_token="ctx_a_e",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        assert "已静音" in h["transport"].sent_messages[-1].text

        # Extend walltime via `续4h` -> submits AdminRequest (720 -> 960m) & pushes admin card.
        h["transport"].push_inbound(
            "bot_alice_e",
            ILinkInboundMessage(
                message_id="msg_ext_1",
                from_user_id="wx_alice_e",
                text="续4h",
                context_token="ctx_a_e",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        ext_reply = h["transport"].sent_messages[-1].text
        assert "已提交延长时长申请" in ext_reply
        assert "+4h" in ext_reply
        assert "#301" in ext_reply
        extension = next(r for r in h["store"].list_admin_requests() if r.job_id == "301")
        assert extension.original_walltime_minutes == 720
        assert extension.requested_walltime_minutes == 960
        assert extension.reason == ""

        # Admin approves contextually with bare `批` (no UUID typing).
        h["transport"].push_inbound(
            "bot_alice_e",
            ILinkInboundMessage(
                message_id="msg_adm_ok",
                from_user_id="wx_alice_e",
                text="批",
                context_token="ctx_a_e",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        assert "已批准申请" in h["transport"].sent_messages[-1].text
        assert all("http://" not in m.text for m in h["transport"].sent_messages)
    finally:
        h["store"].close()


def test_v2_book_lease_deliver_push_and_free_gpu_watch(tmp_path: Path) -> None:
    h = _build_harness(tmp_path)
    try:
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-a-w")
        bob_tok = _mint_token(h["client"], h["clock"], local_username="bob", nonce="n-b-w")
        _pair_user(h, token=alice_tok, bot_token="bot_alice_w", ilink_user_id="wx_alice_w")
        _pair_user(h, token=bob_tok, bot_token="bot_bob_w", ilink_user_id="wx_bob_w")

        # Open Alice's active window so admin lease review push can reach her.
        h["transport"].push_inbound(
            "bot_alice_w",
            ILinkInboundMessage(
                message_id="msg_a_open_w",
                from_user_id="wx_alice_w",
                text="状态",
                context_token="ctx_a_w",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1

        # 1. Bob pre-warms a 1-GPU 2h interactive lease -> includes #job_id (queued),
        #    then transitioning to RUNNING + leases.tick() triggers lease.started push via wechat_push_hook.
        h["transport"].push_inbound(
            "bot_bob_w",
            ILinkInboundMessage(
                message_id="msg_b_book",
                from_user_id="wx_bob_w",
                text="约 1卡 2h",
                context_token="ctx_b_w",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        bob_msgs = [m.text for m in h["transport"].sent_messages if m.to_user_id == "wx_bob_w"]
        assert any("交互租约已入队" in t and "#" in t for t in bob_msgs)

        # Transition Bob's lease job to RUNNING and tick -> LeaseService.deliver() pushes lease.started.
        lease_job = next(j for j in h["slurm"]._jobs["node-3"] if j.lease_id)
        lease_job.raw_state = "RUNNING"
        lease_job.started_at = lease_job.submitted_at
        h["leases"].tick()
        bob_msgs_after = [m.text for m in h["transport"].sent_messages if m.to_user_id == "wx_bob_w"]
        assert any(f"交互租约已就绪 · #{lease_job.job_id}" in t for t in bob_msgs_after)
        assert all("http://" not in t for t in bob_msgs_after)

        # 2. Simulate full node-3, Bob runs `盯3`, then GPU frees up -> one-shot watch alert fires once.
        h["slurm"].upsert_node(
            RawSlurmNode(
                node_id="node-3",
                slurm_state="allocated",
                cpus_total=120,
                cpus_allocated=120,
                mem_total_gb=232,
                mem_allocated_gb=232,
                gpus_total=4,
                gpus_allocated=4,
            )
        )
        h["transport"].push_inbound(
            "bot_bob_w",
            ILinkInboundMessage(
                message_id="msg_b_watch",
                from_user_id="wx_bob_w",
                text="盯3",
                context_token="ctx_b_w",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        assert "已开启空卡提醒" in h["transport"].sent_messages[-1].text

        # Free GPUs 2 & 3 (only #301 on GPU 0 and Bob's lease on GPU 1 running -> 2 free) and poll -> watch fires once.
        lease_job.allocated_gpu_indices = [1]
        h["slurm"].upsert_node(
            RawSlurmNode(
                node_id="node-3",
                slurm_state="mixed",
                cpus_total=120,
                cpus_allocated=48,
                mem_total_gb=232,
                mem_allocated_gb=92,
                gpus_total=4,
                gpus_allocated=2,
            )
        )
        before_watch = len(h["transport"].sent_messages)
        asyncio.run(h["wechat"].poll_once())
        assert len(h["transport"].sent_messages) == before_watch + 1
        assert "空卡提醒：node-3" in h["transport"].sent_messages[-1].text

        # Next poll must not repeat the one-shot watch alert.
        asyncio.run(h["wechat"].poll_once())
        assert len(h["transport"].sent_messages) == before_watch + 1
    finally:
        h["store"].close()


def test_v2_terminal_qr_renderer_cli_notice_and_httpx_log_hygiene(tmp_path: Path) -> None:
    from labrack._qr import encode_qr_matrix, render_terminal_qr
    from labrack.logging_setup import configure_logging

    url = "https://liteapp.weixin.qq.com/q/7GiQu1?qrcode=abc1234567890&bot_type=3"
    mat = encode_qr_matrix(url)
    assert mat is not None and len(mat) >= 29
    rendered = render_terminal_qr(url)
    assert rendered is not None and "█" in rendered and "▀" in rendered

    # Logging hygiene: httpx INFO clamped to WARNING, qrcode= redacted.
    configure_logging()
    assert logging.getLogger("httpx").level == logging.WARNING
    assert "secret_qr_999" not in redact_secrets("GET /get_qrcode_status?qrcode=secret_qr_999")

    # CLI pair prints single-slot MCP warning + terminal QR + auto-polls with --wait.
    h = _build_harness(tmp_path)
    try:
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-cli-v2")

        def _forward(req: httpx.Request) -> httpx.Response:
            path = str(req.url.raw_path, "ascii")
            resp = h["client"].request(
                req.method,
                path,
                headers=dict(req.headers),
                content=req.content,
            )
            if req.method == "POST" and path.endswith("/wechat/pair") and resp.status_code == 200:
                h["transport"].confirm_qr(
                    resp.json()["qrcode"],
                    bot_token="bot_cli_v2",
                    ilink_user_id="wx_cli_v2",
                )
            return httpx.Response(
                status_code=resp.status_code,
                headers=resp.headers,
                content=resp.content,
                request=req,
            )

        def _client_factory(_url, tok):
            return LabApiClient(
                base_url="http://testserver",
                token=tok or alice_tok,
                transport=httpx.MockTransport(_forward),
            )

        out = io.StringIO()
        err = io.StringIO()
        rc = cli_main(
            ["wechat", "pair", "--wait", "--timeout", "5"],
            client_factory=_client_factory,
            stdout=out,
            stderr=err,
        )
        assert rc == 0, err.getvalue()
        output = out.getvalue()
        assert "labrack-mcp" in output
        assert "█" in output
        assert "WeChat ClawBot paired for alice" in output
        assert "bot_cli_v2" not in output
    finally:
        h["store"].close()


def test_v2_1_priority_unified_me_inbox_rich_disambiguation_and_signposts(
    tmp_path: Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-a-21")
        bob_tok = _mint_token(h["client"], h["clock"], local_username="bob", nonce="n-b-21")
        _pair_user(h, token=alice_tok, bot_token="bot_alice_21", ilink_user_id="wx_alice_21")
        _pair_user(h, token=bob_tok, bot_token="bot_bob_21", ilink_user_id="wx_bob_21")

        # 1. Warm greeting `你好` -> 2-level hierarchy (`总览`/`我`), zero "未识别", zero downstream clutter.
        h["transport"].push_inbound(
            "bot_bob_21",
            ILinkInboundMessage(
                message_id="m21_hi",
                from_user_id="wx_bob_21",
                text="你好",
                context_token="ctx_b_21",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        hi_reply = h["transport"].sent_messages[-1].text
        assert "未识别" not in hi_reply
        assert "总览" in hi_reply and "我的任务" in hi_reply and "我的信箱" in hi_reply
        assert "停1" not in hi_reply and "续4h" not in hi_reply

        # 2. Bob requests priority QOS via `提高优先级` -> directly submits for his single queued job #302.
        h["transport"].push_inbound(
            "bot_bob_21",
            ILinkInboundMessage(
                message_id="m21_pri",
                from_user_id="wx_bob_21",
                text="提高优先级 明天截稿",
                context_token="ctx_b_21",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        pri_reply = h["transport"].sent_messages[-1].text
        assert "已提交优先队列申请 · #302" in pri_reply
        assert "明天截稿" in pri_reply

        # 3. Unified `我` for admin Alice shows BOTH tasks AND unhandled inbox (`📬 未处理信箱`),
        #    while `我的任务` shows tasks only and `我的信箱` shows inbox only.
        for idx, cmd in enumerate(("我", "我的任务", "我的信箱"), start=1):
            h["transport"].push_inbound(
                "bot_alice_21",
                ILinkInboundMessage(
                    message_id=f"m21_a_{idx}",
                    from_user_id="wx_alice_21",
                    text=cmd,
                    context_token="ctx_a_21",
                ),
            )
        assert asyncio.run(h["wechat"].poll_once()) == 3
        a_replies = [m.text for m in h["transport"].sent_messages[-3:]]
        assert "🟢 运行中" in a_replies[0] and "📬 未处理信箱" in a_replies[0] and "回「批」" in a_replies[0]
        assert "🟢 运行中" in a_replies[1] and "📬 未处理信箱" not in a_replies[1]
        assert "📬 未处理信箱" in a_replies[2] and "❯ python" not in a_replies[2]

        # 4. Rich disambiguation on `续7d` when Alice has 2 tasks -> full rich card + tailored extend footer.
        h["slurm"].add_job(
            RawSlurmJob(
                job_id="309",
                node_id="node-3",
                local_username="alice",
                partition="main",
                qos="normal",
                raw_state="PENDING",
                raw_reason="Resources",
                gpu_count=1,
                cpus=24,
                mem_gb=46,
                walltime_limit_minutes=360,
                submitted_at=h["clock"]() - timedelta(minutes=5),
                command="bash eval_v2.sh",
                work_dir="/home/alice/eval_dir",
            )
        )
        h["transport"].push_inbound(
            "bot_alice_21",
            ILinkInboundMessage(
                message_id="m21_ext7d",
                from_user_id="wx_alice_21",
                text="续7d",
                context_token="ctx_a_21",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 1
        ext_disambig = h["transport"].sent_messages[-1].text
        assert "❯ python train_secret.py" in ext_disambig
        assert "❯ bash eval_v2.sh" in ext_disambig
        assert "回「续1 7d」" in ext_disambig

        # 5. Zero-dead-end signposts: wrong node (`节点9`), wrong index (`停5`), out-of-scope (`帮我跑 train.py`),
        #    and interrupting confirmation (`停` on Bob's single job -> `总览`).
        for idx, cmd in enumerate(("节点9", "停5", "帮我跑 train.py", "今天吃啥"), start=1):
            h["transport"].push_inbound(
                "bot_alice_21",
                ILinkInboundMessage(
                    message_id=f"m21_sp_{idx}",
                    from_user_id="wx_alice_21",
                    text=cmd,
                    context_token="ctx_a_21",
                ),
            )
        assert asyncio.run(h["wechat"].poll_once()) == 4
        sp_replies = [m.text for m in h["transport"].sent_messages[-4:]]
        assert "node-3" in sp_replies[0] and "💡" in sp_replies[0]
        assert "❯ python train_secret.py" in sp_replies[1] and "停1" in sp_replies[1]
        assert "终端或网页端" in sp_replies[2] and "总览" in sp_replies[2]
        assert "总览" in sp_replies[3] and "帮助" in sp_replies[3]

        # Interrupted confirmation never traps user.
        h["transport"].push_inbound(
            "bot_bob_21",
            ILinkInboundMessage(
                message_id="m21_b_stop",
                from_user_id="wx_bob_21",
                text="停",
                context_token="ctx_b_21",
            ),
        )
        h["transport"].push_inbound(
            "bot_bob_21",
            ILinkInboundMessage(
                message_id="m21_b_interrupt",
                from_user_id="wx_bob_21",
                text="总览",
                context_token="ctx_b_21",
            ),
        )
        assert asyncio.run(h["wechat"].poll_once()) == 2
        interrupted = h["transport"].sent_messages[-1].text
        assert "已自动取消刚才的停止确认" in interrupted
        assert "集群概况" in interrupted
        assert h["slurm"].get_job("node-3", "302").raw_state == "PENDING"
    finally:
        h["store"].close()


def test_start_pairing_wait_returns_expired_immediately(tmp_path: Path) -> None:
    h = _build_harness(tmp_path)
    try:
        alice_tok = _mint_token(h["client"], h["clock"], local_username="alice", nonce="n-a-exp")
        orig_start = h["transport"].start_qr_pairing

        async def _start_and_expire(*, base_url: str):
            qr = await orig_start(base_url=base_url)
            h["transport"].expire_qr(qr.qrcode)
            return qr

        h["transport"].start_qr_pairing = _start_and_expire  # type: ignore[method-assign]
        resp = h["client"].post(
            "/api/v1/wechat/pair",
            params={"wait": "true"},
            headers={"Authorization": f"Bearer {alice_tok}"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["bound"] is False
        assert body["pairing_status"] == "expired"
        assert body["qrcode"] is None
        assert body["qrcode_url"] is None
    finally:
        h["store"].close()
