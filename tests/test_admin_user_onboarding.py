"""Seam 1 tests for Admin Online User Onboarding (Hub SQLite overlay & Agent sacctmgr)."""

from __future__ import annotations

import io
import json
import subprocess
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import httpx
import pytest
from fastapi.testclient import TestClient

from labrack.adapters.lease_scheduler import LeaseCommand
from labrack.adapters.ports import AdapterError, SlurmCommandError
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.cli import main as cli_main
from labrack.client import LabApiClient
from labrack.config import HelperConfig, NodeConfig, UserIdentityConfig
from labrack.main import build_demo_app
from labrack.identity import IdentityResolver
from labrack.node_agent import create_node_agent_app
from labrack.store import OperationalStore
from test_seam1_agent_mcp import _make_harness, _mint_bearer_token


def _make_agent_config(include_users: bool = False) -> HelperConfig:
    users = (
        [
            UserIdentityConfig(
                user_id="alice",
                display_name="Alice",
                aliases={"node-1": "alice"},
                is_admin=True,
            )
        ]
        if include_users
        else []
    )
    return HelperConfig(
        nodes=[
            NodeConfig(
                node_id="node-1",
                display_name="Node 1",
                gpu_model="RTX 4090",
                gpu_count=4,
                gpu_vram_gb=24.0,
                gpu_tdp_watts=450.0,
                allocatable_cpus=60,
                allocatable_mem_gb=240.0,
                total_cpus=64,
                total_mem_gb=256.0,
            )
        ],
        users=users,
    )


def _setup_admin_env():
    h = _make_harness()
    client = h["client"]
    for scope, user, uid in [
        ("cli", "alice", 1001),
        ("agent", "alice", 1001),
        ("admin_agent", "alice", 1001),
        ("cli", "bob", 1002),
    ]:
        key = scope if user == "alice" else "bob"
        tok = _mint_bearer_token(
            client,
            h["clock"],
            node_id="node-3",
            local_username=user,
            uid=uid,
            scope=scope,
            label=key,
            nonce=f"onboard-{key}",
        )
        h[key] = {"Authorization": f"Bearer {tok['token']}"}
    return h


# ---------------------------------------------------------------------------
# 1. Node Agent POST /slurm/provision-user & LeaseCommand.checked decoupling
# ---------------------------------------------------------------------------


def test_lease_command_checked_does_not_require_worker_config_users():
    cfg = _make_agent_config(include_users=False)
    cmd = LeaseCommand(
        node_id="node-1",
        local_username="dave",
        lease_id="lease_123",
        tag="labrack:lease:lease_123",
        gpu_count=1,
        duration_minutes=60,
        qos="dev",
    )
    record = cmd.checked(cfg, "node-1")
    assert record["local_username"] == "dave"
    assert record["node_id"] == "node-1"
    assert record["partition"] == "main"

    with pytest.raises(AdapterError, match="Unknown lease node"):
        cmd.checked(cfg, "node-2")

    bad_tag = cmd.model_copy(update={"tag": "labrack:lease:wrong"})
    with pytest.raises(AdapterError, match="Invalid lease identity"):
        bad_tag.checked(cfg, "node-1")


def test_node_agent_provision_user_guardrails_and_argv():
    cfg = _make_agent_config(include_users=False)
    calls: List[List[str]] = []

    def fake_runner(
        argv: Sequence[str], stdin_text: Optional[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            args=list(argv), returncode=0, stdout="Modified user associations...\n", stderr=""
        )

    uid_map = {"dave": 1020, "sysuser": 999, "root": 0}

    def fake_uid(username: str) -> int:
        if username not in uid_map:
            raise KeyError(username)
        return uid_map[username]

    app = create_node_agent_app(
        config=cfg,
        node_id="node-1",
        hmac_secret="test-hmac",
        agent_token="secret-agent-token",
        runner=fake_runner,
        username_to_uid=fake_uid,
    )
    client = TestClient(app)
    headers = {"Authorization": "Bearer secret-agent-token"}

    # Auth required
    assert client.post("/slurm/provision-user", json={"local_username": "dave"}).status_code == 401
    assert (
        client.post(
            "/slurm/provision-user",
            json={"local_username": "dave"},
            headers={"Authorization": "Bearer wrong"},
        ).status_code
        == 403
    )

    # Reject root, system UID, missing OS user, and invalid syntax
    assert (
        client.post(
            "/slurm/provision-user", json={"local_username": "root"}, headers=headers
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/slurm/provision-user", json={"local_username": "dave;rm -rf /"}, headers=headers
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/slurm/provision-user", json={"local_username": "sysuser"}, headers=headers
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/slurm/provision-user", json={"local_username": "ghost"}, headers=headers
        ).status_code
        == 403
    )
    assert calls == []

    # Valid non-root user runs strictly hardcoded add + modify argv (never priority/long/Operator)
    resp = client.post(
        "/slurm/provision-user", json={"local_username": "dave"}, headers=headers
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["returncode"] == 0
    assert calls == [
        ["sacctmgr", "-i", "add", "user", "dave", "Account=lab", "DefaultAccount=lab"],
        ["sacctmgr", "-i", "modify", "user", "dave", "set", "QOS=dev,normal", "DefaultQOS=normal"],
    ]
    joined = " ".join(" ".join(c) for c in calls).lower()
    assert "priority" not in joined
    assert "long" not in joined
    assert "operator" not in joined


def test_node_agent_provision_user_preserves_raw_stderr():
    cfg = _make_agent_config(include_users=False)

    def failing_runner(
        argv: Sequence[str], stdin_text: Optional[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=list(argv),
            returncode=1,
            stdout="",
            stderr="sacctmgr: error: Access/permission denied by slurmdbd\n",
        )

    app = create_node_agent_app(
        config=cfg,
        node_id="node-1",
        hmac_secret="test-hmac",
        agent_token="secret-agent-token",
        runner=failing_runner,
        username_to_uid=lambda u: 1020,
    )
    client = TestClient(app)
    resp = client.post(
        "/slurm/provision-user",
        json={"local_username": "dave"},
        headers={"Authorization": "Bearer secret-agent-token"},
    )
    assert resp.status_code == 200
    assert resp.json()["returncode"] == 1
    assert "Access/permission denied by slurmdbd" in resp.json()["stderr"]


def test_slurm_route2_adapter_provision_user_remote_and_local(monkeypatch):
    # Remote agent path via httpx MockTransport
    monkeypatch.setenv("TEST_AGENT_TOK", "tok")
    agent_cfg = _make_agent_config(include_users=False)
    agent_cfg.nodes[0].agent_url = "http://agent.local:8420"
    agent_cfg.nodes[0].agent_token_env = "TEST_AGENT_TOK"
    seen_paths: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        payload = json.loads(request.content.decode("utf-8"))
        if payload["local_username"] == "bad":
            return httpx.Response(
                200,
                json={"returncode": 1, "stdout": "", "stderr": "slurmdbd rejected"},
            )
        return httpx.Response(
            200,
            json={"returncode": 0, "stdout": "Modified user associations", "stderr": ""},
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = Route2SlurmAdapter(
        agent_cfg,
        http_client=http_client,
    )
    adapter.provision_user("node-1", "dave")
    assert seen_paths == ["/slurm/provision-user"]

    with pytest.raises(SlurmCommandError) as exc_info:
        adapter.provision_user("node-1", "bad")
    assert exc_info.value.exit_code == 1
    assert "slurmdbd rejected" in exc_info.value.raw_stderr

    # Local runner path
    local_cfg = _make_agent_config(include_users=False)
    local_calls: List[List[str]] = []

    def local_runner(node_id, argv, stdin_text=None):
        local_calls.append(list(argv))
        return subprocess.CompletedProcess(args=list(argv), returncode=0, stdout="ok", stderr="")

    local_adapter = Route2SlurmAdapter(local_cfg, runner=local_runner)
    local_adapter.provision_user("node-1", "dave")
    assert len(local_calls) == 2
    assert local_calls[0][:4] == ["sacctmgr", "-i", "add", "user"]
    assert local_calls[1][:4] == ["sacctmgr", "-i", "modify", "user"]


# ---------------------------------------------------------------------------
# 2. Hub SQLite Overlay, Admin API, RBAC, Pairing, Leases & Fairshare
# ---------------------------------------------------------------------------


def test_admin_users_rbac_enforced_across_v1_and_alias():
    h = _setup_admin_env()
    client = h["client"]

    for prefix in ("/api/v1", "/api"):
        # Unauthenticated -> 401
        assert client.get(f"{prefix}/admin/users").status_code == 401
        assert (
            client.post(
                f"{prefix}/admin/users",
                json={"user_id": "dave", "node_id": "node-1"},
            ).status_code
            == 401
        )
        assert client.post(f"{prefix}/admin/users/dave/disable").status_code == 401

        # Regular user, agent token (even admin's), and admin_agent token -> 403
        for role in ("bob", "agent", "admin_agent"):
            assert client.get(f"{prefix}/admin/users", headers=h[role]).status_code == 403
            assert (
                client.post(
                    f"{prefix}/admin/users",
                    json={"user_id": "dave", "node_id": "node-1"},
                    headers=h[role],
                ).status_code
                == 403
            )
            assert (
                client.post(
                    f"{prefix}/admin/users/dave/disable",
                    headers=h[role],
                ).status_code
                == 403
            )

        # Human admin -> 200
        res = client.get(f"{prefix}/admin/users", headers=h["cli"])
        assert res.status_code == 200
        assert res.json()["total"] >= 2


def test_provision_user_lifecycle_cross_node_and_disable():
    h = _setup_admin_env()
    client = h["client"]
    slurm = h["slurm"]

    # 1. Provision new user dave on node-1
    res = client.post(
        "/api/v1/admin/users",
        json={"user_id": "dave", "display_name": "Dave Lin", "node_id": "node-1"},
        headers=h["cli"],
    )
    assert res.status_code == 200
    body = res.json()
    assert body["user"]["user_id"] == "dave"
    assert body["user"]["display_name"] == "Dave Lin"
    assert body["user"]["aliases"] == {"node-1": "dave"}
    assert body["user"]["is_admin"] is False
    assert body["user"]["source"] == "managed"
    assert body["user"]["enabled"] is True
    assert body["onboarding_commands"] == [
        "lab auth web",
        "lab auth token --label node-1 --save",
    ]
    assert ("node-1", "dave") in slurm.provisioned_users

    # 2. Immediately eligible for token minting & Interactive Lease creation (zero restart)
    dave_tok = _mint_bearer_token(
        client,
        h["clock"],
        node_id="node-1",
        local_username="dave",
        uid=1020,
        scope="cli",
        label="dave-cli",
        nonce="dave-nonce-1",
    )
    dave_headers = {"Authorization": f"Bearer {dave_tok['token']}"}
    me = client.get("/api/v1/auth/me", headers=dave_headers)
    assert me.status_code == 200
    assert me.json()["user"]["user_id"] == "dave"
    assert me.json()["is_admin"] is False

    lease_res = client.post(
        "/api/v1/leases",
        json={
            "node_id": "node-1",
            "gpu_count": 1,
            "duration_minutes": 60,
            "reason": "interactive debugging",
        },
        headers={**dave_headers, "Idempotency-Key": "dave-lease-1"},
    )
    assert lease_res.status_code in (200, 201, 202), lease_res.text

    # 3. Map same canonical user onto node-2 with a different local Linux username (merges Fairshare)
    res2 = client.post(
        "/api/v1/admin/users",
        json={"user_id": "dave", "node_id": "node-2", "local_username": "dave_w2"},
        headers=h["cli"],
    )
    assert res2.status_code == 200
    assert res2.json()["user"]["aliases"] == {"node-1": "dave", "node-2": "dave_w2"}
    assert res2.json()["user"]["display_name"] == "Dave Lin"
    assert ("node-2", "dave_w2") in slurm.provisioned_users

    # IdentityResolver resolves both node aliases to the same canonical user_id
    ident = h["app"].state.identity
    assert ident.resolve("node-1", "dave").user_id == "dave"
    assert ident.resolve("node-2", "dave_w2").user_id == "dave"
    assert ident.is_admin("dave") is False

    # 4. Idempotent re-run succeeds cleanly
    res_idem = client.post(
        "/api/v1/admin/users",
        json={"user_id": "dave", "node_id": "node-1", "local_username": "dave"},
        headers=h["cli"],
    )
    assert res_idem.status_code == 200

    # 5. Audit log recorded admin_user_provision
    audit = client.get("/api/v1/admin/audit", headers=h["cli"]).json()["entries"]
    assert any(
        e["action"] == "admin_user_provision" and e["target_id"] == "dave"
        for e in audit
    )

    # 6. Disable managed user: revokes tokens, blocks auth & pairing, preserves audit history
    dis = client.post("/api/v1/admin/users/dave/disable", headers=h["cli"])
    assert dis.status_code == 200
    assert dis.json()["user"]["enabled"] is False
    assert dis.json()["revoked_tokens"] >= 1

    assert client.get("/api/v1/auth/me", headers=dave_headers).json()["authenticated"] is False

    # Config-seeded admin cannot be disabled via API (409)
    dis_admin = client.post("/api/v1/admin/users/alice/disable", headers=h["cli"])
    assert dis_admin.status_code == 409

    # Audit log contains disable event and preserves prior provision events
    audit_after = client.get("/api/v1/admin/audit", headers=h["cli"]).json()["entries"]
    assert any(
        e["action"] == "admin_user_disable" and e["target_id"] == "dave"
        for e in audit_after
    )


def test_provision_user_validation_conflicts_and_failure_atomicity():
    h = _setup_admin_env()
    client = h["client"]
    slurm = h["slurm"]

    # Unknown node -> 404
    assert (
        client.post(
            "/api/v1/admin/users",
            json={"user_id": "dave", "node_id": "node-999"},
            headers=h["cli"],
        ).status_code
        == 404
    )

    # local: prefix and root -> 422
    assert (
        client.post(
            "/api/v1/admin/users",
            json={"user_id": "local:node-1:dave", "node_id": "node-1"},
            headers=h["cli"],
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/admin/users",
            json={"user_id": "root", "node_id": "node-1"},
            headers=h["cli"],
        ).status_code
        == 422
    )

    # Alias already bound to another user -> 409
    assert (
        client.post(
            "/api/v1/admin/users",
            json={"user_id": "mallory", "node_id": "node-3", "local_username": "alice"},
            headers=h["cli"],
        ).status_code
        == 409
    )

    # Missing OS user -> 400 and NOT written to SQLite
    slurm.missing_os_users.add(("node-1", "ghost"))
    res_missing = client.post(
        "/api/v1/admin/users",
        json={"user_id": "ghost", "node_id": "node-1"},
        headers=h["cli"],
    )
    assert res_missing.status_code == 400
    assert "does not exist" in res_missing.json()["detail"]
    assert h["app"].state.store.get_managed_user("ghost") is None

    # sacctmgr failure preserves raw stderr and does NOT write to SQLite
    slurm.provision_failures[("node-1", "broken")] = (1, "slurmdbd: Account lab missing")
    res_fail = client.post(
        "/api/v1/admin/users",
        json={"user_id": "broken", "node_id": "node-1"},
        headers=h["cli"],
    )
    assert res_fail.status_code == 400
    assert "slurmdbd: Account lab missing" in res_fail.json()["detail"]
    assert h["app"].state.store.get_managed_user("broken") is None


def test_identity_resolver_persists_across_restart_and_keeps_is_admin_config_only(tmp_path):
    store = OperationalStore(tmp_path / "helper.db")
    cfg_users = [
        UserIdentityConfig(
            user_id="alice",
            display_name="Alice",
            aliases={"node-1": "alice"},
            is_admin=True,
        )
    ]
    store.upsert_managed_user_alias(
        user_id="dave",
        display_name="Dave",
        node_id="node-1",
        local_username="dave",
        now=datetime(2026, 12, 25, tzinfo=timezone.utc),
    )
    resolver = IdentityResolver(cfg_users, store=store)
    assert resolver.resolve("node-1", "dave").is_mapped is True
    assert resolver.is_admin("dave") is False
    assert resolver.is_admin("alice") is True


# ---------------------------------------------------------------------------
# 3. CLI & --demo parity
# ---------------------------------------------------------------------------


def test_cli_admin_user_list_add_disable_and_demo_parity():
    app = build_demo_app()
    tc = TestClient(app)

    admin_user = next(u for u in app.state.config.users if u.is_admin)
    admin_node, admin_local = next(iter(admin_user.aliases.items()))
    alice_tok = _mint_bearer_token(
        tc,
        lambda: app.state.clock(),
        node_id=admin_node,
        local_username=admin_local,
        uid=1001,
        scope="cli",
        label="demo-admin",
        nonce="demo-admin-1",
    )["token"]

    def make_client(url, token):
        return LabApiClient(
            base_url="http://testserver",
            token=token or alice_tok,
            app=app,
        )

    # lab admin user add
    out = io.StringIO()
    err = io.StringIO()
    rc = cli_main(
        ["admin", "user", "add", "dave", "--node", "node-1", "--display-name", "Dave"],
        client_factory=make_client,
        stdout=out,
        stderr=err,
    )
    assert rc == 0, err.getvalue()
    assert "Provisioned dave (Dave) on node-1" in out.getvalue()
    assert "lab auth web" in out.getvalue()

    # lab admin user list --json
    out = io.StringIO()
    err = io.StringIO()
    rc = cli_main(
        ["admin", "user", "list", "--json"],
        client_factory=make_client,
        stdout=out,
        stderr=err,
    )
    assert rc == 0, err.getvalue()
    listed = json.loads(out.getvalue())
    assert any(
        u["user_id"] == "dave" and u["source"] == "managed" and u["aliases"] == {"node-1": "dave"}
        for u in listed["users"]
    )

    # lab admin user disable
    out = io.StringIO()
    err = io.StringIO()
    rc = cli_main(
        ["admin", "user", "disable", "dave"],
        client_factory=make_client,
        stdout=out,
        stderr=err,
    )
    assert rc == 0, err.getvalue()
    assert "Disabled managed user dave" in out.getvalue()
