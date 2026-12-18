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
    qrcode = pair.json()["qrcode"]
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
