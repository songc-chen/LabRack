"""Administrator agent acceptance at the HTTP, MCP and standalone wrapper seams."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import copy
import sqlite3

import httpx
import pytest

from labrack import mcp_server, ops_apply as wrapper
from labrack.services import ops
from labrack.store import OperationalStore, _SCHEMA_SQL
from test_seam1_agent_mcp import _make_harness, _mint_bearer_token


@pytest.fixture
def env():
    h = _make_harness()
    client = h["client"]
    for scope, user in [("cli", "alice"), ("agent", "alice"), ("admin_agent", "alice"),
                        ("cli", "bob")]:
        key = scope if user == "alice" else "bob"
        token = _mint_bearer_token(client, h["clock"], node_id="node-3",
                                   local_username=user, uid=1001 if user == "alice" else 1002,
                                   scope=scope, label=key, nonce="operator-test-" + key)
        h[key] = {"Authorization": "Bearer " + token["token"]}
        if scope == "admin_agent":
            h["operator"] = token
    return h


def propose(h, **changes):
    data = dict(node_id="node-3", action="drain", target="node-3", reason="Review work")
    data.update(changes)
    return h["client"].post("/api/v1/ops/proposals", json=data, headers=h["admin_agent"])


def decide(h, proposal, role="cli", decision="approve"):
    return h["client"].post("/api/ops/proposals/" + proposal["proposal_id"] + "/review",
                            headers=h[role], json={"payload_sha256": proposal["payload_sha256"],
                                                  "decision": decision})


def revoke(h):
    assert h["client"].delete("/api/auth/tokens/" + h["operator"]["token_id"],
                              headers=h["cli"]).status_code == 200


def test_console_disconnect_returns_success(monkeypatch):
    from importlib.metadata import entry_points

    monkeypatch.setattr(mcp_server, "serve", lambda: object())
    for name in ("labrack-mcp", "labgpu-mcp"):
        entry = next(iter(entry_points(group="console_scripts", name=name)), None)
        if entry is None:
            pytest.skip("Console entry points require an installed project")
        assert entry.load()() is None


def test_legacy_plain_hash_lookup_cannot_authenticate_an_operator(env):
    from labrack.services.auth import hash_secret

    token = env["operator"]["token"]
    assert env["store"].get_auth_token_by_hash(hash_secret(token)) is None
    assert env["app"].state.auth_service.authenticate_token(token).scope == "admin_agent"


def test_scope_isolation_and_revocation(env):
    h, c = env, env["client"]
    for prefix in ("/api", "/api/v1"):
        for role in ("bob", "agent", "admin_agent"):
            assert c.post(prefix + "/auth/tokens", headers=h[role],
                          json={"scope": "admin_agent", "label": "nested"}).status_code == 403
        for role in ("agent", "admin_agent"):
            assert c.get(prefix + "/admin/inbox", headers=h[role]).status_code == 403
            assert c.post(prefix + "/admin/nodes/node-3/resume", headers=h[role]).status_code == 403
            assert c.get(prefix + "/ops/proposals", headers=h[role]).status_code == 403
        for role in ("cli", "agent", "bob"):
            assert c.get(prefix + "/ops/overview", headers=h[role]).status_code == 403
        assert c.get(prefix + "/ops/overview", headers=h["admin_agent"]).status_code == 200
        assert c.get(prefix + "/leases", headers=h["admin_agent"]).status_code == 403
    proposal = propose(h).json()
    revoke(h)
    assert decide(h, proposal).status_code == 403
    assert c.get("/api/ops/overview", headers=h["admin_agent"]).status_code == 401
    assert c.get("/api/agent/status", headers=h["agent"]).status_code == 200


def test_proposal_requires_exact_human_confirmation_once(env):
    h = env
    assert propose(h, confirmed=True).status_code == 422
    assert propose(h, action="terminate").status_code == 422
    assert propose(h, target="node-1").status_code == 422
    assert propose(h, action="approve", target="unknown").status_code == 409
    p = propose(h).json()
    review = h["client"].get("/api/ops/proposals", headers=h["cli"]).json()["proposals"]
    assert review[0]["payload"]["action"] == "drain" and "token_id" not in review[0]
    for role in ("agent", "admin_agent", "bob"):
        assert decide(h, p, role).status_code == 403
    assert decide(h, dict(p, payload_sha256="0" * 64)).status_code == 409
    assert not any(a.action == "node_drain" for a in h["store"].list_audit_log())
    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(lambda _: decide(h, p).status_code, range(2)))
    assert sorted(outcomes) == [200, 409]
    records = h["store"].list_audit_log()
    assert sum(a.action == "node_drain" for a in records) == 1
    applied = next(a for a in records if a.action == "ops_applied")
    assert applied.details["proposer"] == applied.details["approver"] == "alice"
    assert applied.details["via"] == "admin_agent"


def test_reject_expire_and_demote(env):
    h = env
    p = propose(h).json()
    assert decide(h, p, decision="reject").status_code == 200
    assert decide(h, p).status_code == 409
    expired = propose(h).json()
    h["clock"].advance(minutes=30)
    assert decide(h, expired).status_code == 409
    next(u for u in h["config"].users if u.user_id == "alice").is_admin = False
    assert propose(h).status_code == 401


def test_real_fastmcp_discovery_and_cached_access(env):
    pytest.importorskip("mcp")
    server = mcp_server.serve(token=env["operator"]["token"], run=False,
                              transport=httpx.ASGITransport(app=env["app"]))
    assert {t.name for t in asyncio.run(server.list_tools())} == {
        "admin_overview", "admin_diagnostics", "propose_admin_action",
        "propose_config_change", "propose_ops_action",
    }
    revoke(env)
    with pytest.raises(Exception, match="401|revoked"):
        asyncio.run(server.call_tool("admin_overview", {}))


def test_signed_dispatch_and_tamper(env, monkeypatch):
    h = env
    key = "X" * 32
    monkeypatch.setenv("LABRACK_OPS_SIGNING_KEY_node-3", key)
    sent = []

    def adapter(node, action, payload):
        if action == "preview":
            return ops.preview(payload)
        sent.append(payload)
        wrapper.verify(payload, node, key, h["clock"]().timestamp())
        return wrapper.receipt(payload["grant"], key, "applied")

    monkeypatch.setattr(h["slurm"], "ops_call", adapter, raising=False)
    p = propose(h, action="restart-service", target="labrack-agent").json()
    assert not sent
    assert decide(h, p).status_code == 200
    now = h["clock"]().timestamp()
    for field, value in (("target", "slurmd"), ("node_id", "node-1"), ("exp", now + 1)):
        forged = copy.deepcopy(sent[0])
        forged["grant"][field] = value
        with pytest.raises(ValueError):
            wrapper.verify(forged, "node-3", key, now)
    with pytest.raises(ValueError):
        wrapper.verify(sent[0], "node-3", key, now + 60)
    sent[0]["body"]["payload"]["target"] = "labrack-helper"
    with pytest.raises(ValueError):
        wrapper.verify(sent[0], "node-3", key, now)


@pytest.mark.parametrize("field", [
    "Prolog", "Epilog", "TaskProlog", "TaskEpilog", "SrunProlog", "SrunEpilog",
    "SlurmUser", "SlurmdUser", "PluginDir", "AuthType", "CredType", "Include",
])
def test_reject_slurm_red_lines(field):
    with pytest.raises(ValueError):
        wrapper.replacement(wrapper.SLURM, field + "=1", dict(before=field+"=1", after=field+"=2"))


@pytest.mark.parametrize("call", ["os.execute", "io.popen", "io.open", "loadfile", "dofile",
                                  "package.loadlib"])
def test_reject_lua_execution(call):
    old = 'slurm.log_error("old")'
    with pytest.raises(ValueError):
        wrapper.replacement(wrapper.LUA, old, dict(before=old, after=call + '("x")'))


def test_reject_other_targets_and_unsafe_fields():
    for target, old in [("/tmp/not-config", "a"), (wrapper.FLEET, "  is_admin: false"),
                        (wrapper.FLEET, "  helper_hmac_secret_env: OLD")]:
        with pytest.raises(ValueError):
            wrapper.replacement(target, "policy:\n" + old, dict(before=old, after="  is_admin: true"))
    with pytest.raises(ValueError):
        ops.preview(dict(action="restart-service", target="slurmd"))
    with pytest.raises(ValueError):
        ops.inspect_target("/etc/passwd")
    with pytest.raises(ValueError):
        ops.handle_node_operation("node-3", "apply", {})


def test_reload_failure_restores_previous_contents(monkeypatch, tmp_path):
    path = tmp_path / "example"
    path.write_text("previous")
    calls = []

    def reload(argv):
        calls.append(path.read_text())
        if len(calls) == 1:
            raise RuntimeError("reload failed")

    monkeypatch.setattr(wrapper, "run", reload)
    monkeypatch.setattr(wrapper, "trusted", lambda p: p.stat())
    monkeypatch.setattr(wrapper.os, "fchown", lambda *args: None, raising=False)
    monkeypatch.setattr(wrapper.os, "fchmod", lambda *args: None, raising=False)
    assert wrapper.apply_file(path, "previous", "new", path.stat(), ["fake"]) == "restored"
    assert calls == ["new", "previous"]
    assert path.read_text() == "previous"


def test_backup_claim_is_exclusive_and_survives_reopen(tmp_path):
    folder = tmp_path / ("a" * 32)
    wrapper.claim(folder)
    with pytest.raises(FileExistsError):
        wrapper.claim(folder)


def test_config_approval_stops_on_changed_source(env, monkeypatch):
    h = env
    source = ["DefMemPerGPU=1000\n"]
    monkeypatch.setattr(ops.Path, "read_bytes", lambda self: source[0].encode())
    calls = []

    def adapter(node, action, payload):
        calls.append(action)
        return ops.preview(payload)

    monkeypatch.setattr(h["slurm"], "ops_call", adapter, raising=False)
    p = propose(h, action="config", target=wrapper.SLURM,
                arguments={"before": "DefMemPerGPU=1000", "after": "DefMemPerGPU=2000"}).json()
    source[0] += "PriorityWeightAge=2\n"
    assert decide(h, p).status_code == 409
    assert calls == ["preview", "preview"]


def test_syntax_failure_never_replaces_file(monkeypatch, tmp_path):
    path = tmp_path / "cli_filter.lua"
    path.write_text("original")
    monkeypatch.setattr(wrapper, "LUA", str(path))
    monkeypatch.setattr(wrapper.os, "fchown", lambda *args: None, raising=False)
    monkeypatch.setattr(wrapper.os, "fchmod", lambda *args: None, raising=False)

    def fail(command):
        assert command[:2] == ["/usr/bin/luac", "-p"]
        raise ValueError("Syntax failed")

    monkeypatch.setattr(wrapper, "run", fail)
    with pytest.raises(ValueError, match="Syntax failed"):
        wrapper.replace(path, "invalid", path.stat())
    assert path.read_text() == "original"


def test_service_projection_and_diagnostic_audit(env, monkeypatch):
    import subprocess

    def run(argv, **kwargs):
        data = (b'{"PRIORITY":"3","MESSAGE":"private test content"}\n' * 70
                if argv[0].endswith("journalctl") else b"active")
        return subprocess.CompletedProcess(argv, 0, stdout=data)

    monkeypatch.setattr(ops.subprocess, "run", run)
    monkeypatch.setattr(env["slurm"], "ops_call",
                        lambda node, action, payload: ops.handle_node_operation(node, action, payload),
                        raising=False)
    for target in ops.SERVICES:
        response = env["client"].post("/api/ops/diagnostics", headers=env["admin_agent"],
                                      json={"node_id": "node-3", "target": target})
        assert response.json() == {"events": [{"PRIORITY": "3"}] * 50, "status": "active"}
    assert sum(r.action == "ops_diagnostic" for r in env["store"].list_audit_log()) == 5


def test_lease_decision_requires_review_and_binds_version(env):
    h = env
    created = h["client"].post("/api/leases", headers={**h["bob"], "Idempotency-Key": "ops-1"},
                                json={"node_id": "node-3", "gpu_count": 1, "duration_minutes": 180,
                                      "reason": "Scheduled analysis"})
    assert created.status_code == 202, created.text
    lease = created.json()
    args = dict(expected_version=lease["version"], review_id=lease["review_id"],
                decision="deny", reason="No capacity")
    p = propose(h, action="decisions", target=lease["lease_id"], arguments=args).json()
    assert decide(h, p, "admin_agent").status_code == 403
    assert decide(h, p).status_code == 200
    result = h["client"].get("/api/leases/" + lease["lease_id"], headers=h["bob"])
    assert result.json()["state"] == "denied"


def test_wrapper_rejects_symlinks_and_writable_parents(monkeypatch):
    import stat
    from pathlib import PurePosixPath
    from types import SimpleNamespace

    class Entry(PurePosixPath):
        def lstat(self):
            return SimpleNamespace(st_uid=0, st_nlink=1, st_mode=modes[str(self)])

    modes = {"/": stat.S_IFDIR | 0o755, "/etc": stat.S_IFDIR | 0o755,
             "/etc/example": stat.S_IFLNK | 0o777}
    with pytest.raises(ValueError):
        wrapper.trusted(Entry("/etc/example"))
    modes["/etc/example"] = stat.S_IFREG | 0o644
    modes["/etc"] = stat.S_IFDIR | 0o775
    with pytest.raises(ValueError):
        wrapper.trusted(Entry("/etc/example"))


def test_safe_config_projection_and_schema(env, monkeypatch):
    import yaml

    source = yaml.safe_dump(env["config"].model_dump(mode="json"))
    monkeypatch.setattr(ops.Path, "read_bytes", lambda self: source.encode())
    p = dict(action="config", target=wrapper.FLEET, arguments={
        "before": "  allow_web_submit: true", "after": "  allow_web_submit: false",
    })
    result = ops.preview(p)
    assert "+  allow_web_submit: false" in result["diff"]
    assert "users" not in result["diff"]
    source = "policy:\n  allow_web_submit: true\n"
    with pytest.raises(ValueError):
        ops.preview(p)


def test_migration_retains_existing_credentials(tmp_path):
    db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript(_SCHEMA_SQL.replace(",'admin_agent'", ""))
        conn.execute("INSERT INTO auth_tokens VALUES ('a','hash','owner','bearer','agent',"
                     "'test','2026-01-01','2026-01-01',NULL,NULL)")
    store = OperationalStore(str(db))
    assert store.get_auth_token_by_id("a").scope == "agent"
    assert OperationalStore(str(db)).get_auth_token_by_id("a").scope == "agent"


def test_in_service_cgroup_detection_and_alias_resolution(monkeypatch, tmp_path):
    import subprocess

    cg = tmp_path / "cgroup"
    monkeypatch.setattr(wrapper, "CGROUP_FILE", cg)
    monkeypatch.setattr(
        wrapper.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout=b"labrack-m2-test.service\n" if argv[-1] == "labrack-agent.service" else b""
        ),
    )

    cg.write_text("0::/system.slice/labrack-agent.service\n", encoding="utf-8")
    assert wrapper.in_service_cgroup("labrack-agent") is True
    assert wrapper.in_service_cgroup("labrack-helper") is False

    cg.write_text("1:name=systemd:/system.slice/labrack-m2-test.service\n", encoding="utf-8")
    assert wrapper.in_service_cgroup("labrack-agent") is True
    assert wrapper.in_service_cgroup("labrack-helper") is False

    cg.write_text("0::/system.slice/labrack-agent.service.extra\n", encoding="utf-8")
    assert wrapper.in_service_cgroup("labrack-agent") is False

    cg.write_text("0::/system.slice/run-r1234.service\n", encoding="utf-8")
    assert wrapper.in_service_cgroup("labrack-agent") is False


def test_detach_in_transient_cgroup_and_recursion_guard(monkeypatch):
    import io
    import subprocess

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((argv, kwargs["input"]))
        return subprocess.CompletedProcess(argv, 0, stdout=b'{"ok":true}\n')

    monkeypatch.delenv(wrapper.DETACHED_ENV, raising=False)
    monkeypatch.setattr(wrapper, "trusted", lambda p: None)
    monkeypatch.setattr(wrapper.subprocess, "run", fake_run)
    buf = io.BytesIO()
    monkeypatch.setattr(wrapper.sys, "stdout", type("S", (), {"buffer": buf})())

    wrapper.detach_in_transient_cgroup(b'{"envelope":1}')
    assert len(seen) == 1
    argv, stdin_bytes = seen[0]
    assert argv == [
        "/usr/bin/systemd-run", "--quiet", "--pipe", "--wait", "--collect",
        "--property=Type=oneshot", "--setenv=LABRACK_OPS_DETACHED=1",
        "--", "/usr/local/sbin/labrack-ops-apply",
    ]
    assert stdin_bytes == b'{"envelope":1}'
    assert buf.getvalue() == b'{"ok":true}\n'

    # Recursion guard: refuse to re-exec if already detached
    monkeypatch.setenv(wrapper.DETACHED_ENV, "1")
    with pytest.raises(ValueError):
        wrapper.detach_in_transient_cgroup(b'{"envelope":1}')
    assert len(seen) == 1


def test_restart_service_for_action_routing():
    settings = {"service": "labrack-agent"}
    assert wrapper.restart_service_for({"action": "restart-service", "target": "labrack-agent"}, settings) == "labrack-agent"
    assert wrapper.restart_service_for({"action": "restart-service", "target": "labrack-helper"}, settings) == "labrack-helper"
    assert wrapper.restart_service_for({"action": "config", "target": wrapper.FLEET}, settings) == "labrack-agent"
    assert wrapper.restart_service_for({"action": "rollback", "target": "a" * 32}, settings) == "labrack-agent"
    assert wrapper.restart_service_for({"action": "config", "target": wrapper.SLURM}, settings) is None
    assert wrapper.restart_service_for({"action": "reload-slurm", "target": "slurm"}, settings) is None


def test_post_restart_inactive_triggers_auto_rollback_and_restored(monkeypatch, tmp_path):
    path = tmp_path / "fleet.yaml"
    path.write_text("previous", encoding="utf-8")
    calls = []

    def fake_run(argv):
        content = path.read_text(encoding="utf-8")
        calls.append((argv, content))
        # Simulate Type=simple: systemctl restart exits 0, but is-active fails on broken config
        if argv == [wrapper.SYSTEMCTL, "is-active", "--quiet", "labrack-agent"] and content == "broken":
            raise RuntimeError("unit failed after startup")

    monkeypatch.setattr(wrapper, "SERVICE_CHECK_DELAYS", (0,))
    monkeypatch.setattr(wrapper, "run", fake_run)
    monkeypatch.setattr(wrapper, "trusted", lambda p: p.stat())
    monkeypatch.setattr(wrapper.os, "fchown", lambda *args: None, raising=False)
    monkeypatch.setattr(wrapper.os, "fchmod", lambda *args: None, raising=False)

    outcome = wrapper.apply_file(
        path, "previous", "broken", path.stat(),
        [wrapper.SYSTEMCTL, "restart", "labrack-agent"],
    )
    assert outcome == "restored"
    assert path.read_text(encoding="utf-8") == "previous"
    assert calls == [
        ([wrapper.SYSTEMCTL, "restart", "labrack-agent"], "broken"),
        ([wrapper.SYSTEMCTL, "is-active", "--quiet", "labrack-agent"], "broken"),
        ([wrapper.SYSTEMCTL, "restart", "labrack-agent"], "previous"),
        ([wrapper.SYSTEMCTL, "is-active", "--quiet", "labrack-agent"], "previous"),
    ]


def test_check_config_entrypoints_validate_and_reject_invalid_yaml(env, monkeypatch, tmp_path):
    import yaml
    from labrack import __main__ as helper_main, node_agent

    cfg_data = env["config"].model_dump(mode="json")
    cfg_data["helper_hmac_secret_env"] = "LABRACK_HMAC_SECRET"
    for node in cfg_data["nodes"]:
        if node["node_id"] == "node-3":
            node["agent_token_env"] = "LABRACK_AGENT_TOKEN_NODE3"
    valid_cfg = tmp_path / "fleet.yaml"
    valid_cfg.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")
    broken_cfg = tmp_path / "broken.yaml"
    broken_cfg.write_text("policy:\n  allow_web_submit: [not-a-bool\n", encoding="utf-8")

    # Helper --check-config
    assert helper_main.main(["--config", str(valid_cfg), "--check-config"]) is None
    with pytest.raises(Exception):
        helper_main.main(["--config", str(broken_cfg), "--check-config"])

    # Node agent --check-config
    monkeypatch.setenv("LABRACK_HMAC_SECRET", "test-hmac-secret-32-bytes-minimum")
    monkeypatch.setenv("LABRACK_AGENT_TOKEN_NODE3", "test-agent-token-32-bytes-minimum")
    assert node_agent.main(["--config", str(valid_cfg), "--node-id", "node-3", "--check-config"]) == 0
    with pytest.raises(Exception):
        node_agent.main(["--config", str(broken_cfg), "--node-id", "node-3", "--check-config"])
