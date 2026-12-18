"""Regression evidence for Inbox compatibility, review and recovery."""

import io
import json

import pytest

from labrack import cli, ops_apply as wrapper
from labrack.services import ops
from labrack.client import LabApiClient
from labrack.store import NotificationRecord
from test_admin_ops import decide, env, propose, revoke


@pytest.mark.parametrize("decision", ["approve", "reject", "expire"])
def test_inbox_across_review(env, decision):
    h = env
    h["store"].create_notification(NotificationRecord(
        message_id="independent", recipient_user_id="alice", channel="inbox",
        category="walltime_warning", title="Unrelated", body="Existing message", deep_link=None,
        action_type=None, action_payload={}, status="unread", created_at=h["clock"](),
    ))
    proposal = propose(h).json()
    pid = "ops_" + proposal["proposal_id"]

    def check(count, status):
        for prefix in ("/api", "/api/v1"):
            data = h["client"].get(prefix + "/inbox", headers=h["cli"]).json()
            rows = {r["message_id"]: r for r in data["messages"]}
            assert data["unread_count"] == count
            assert rows[pid]["category"] == "admin_request"
            assert rows[pid]["status"] == status
            assert rows["independent"]["status"] == "unread"
            assert pid not in h["client"].get(prefix + "/inbox", headers=h["bob"]).text
        out = io.StringIO()
        assert cli.main(["inbox", "--json"], stdout=out, client_factory=lambda *_: LabApiClient(
            app=h["app"], token=h["cli"]["Authorization"].split()[1],
        )) == 0
        assert json.loads(out.getvalue())["unread_count"] == count

    check(2, "unread")
    if decision == "expire":
        h["clock"].advance(minutes=31)
        assert h["store"].count_unread("alice") == 1
    else:
        assert decide(h, proposal, decision=decision).status_code == 200
    check(1, "acted")
    assert h["client"].get("/api/ops/proposals", headers=h["cli"]).json()["proposals"] == []


def test_downgrade_storage_preserves_sessions_and_notices(env):
    h = env
    p = propose(h).json()
    assert decide(h, p, decision="reject").status_code == 200
    revoke(h)
    rows = h["store"]._conn.execute("SELECT * FROM auth_tokens").fetchall()
    assert all(row["scope"] in {"web", "cli", "agent"} for row in rows)
    ops = next(r for r in rows if r["token_id"] == h["operator"]["token_id"])
    assert ops["scope"] == "agent" and ops["revoked_at"] and ops["token_hash"].startswith("ops:")
    assert h["client"].get("/api/auth/sessions", headers=h["cli"]).status_code == 200
    assert h["client"].get("/api/inbox", headers=h["cli"]).status_code == 200
    assert any(a.action == "ops_rejected" for a in h["store"].list_audit_log())


@pytest.mark.parametrize("decision", ["approve", "decline"])
def test_batch_review(env, decision):
    h = env
    response = h["client"].post("/api/requests/priority", headers=h["cli"], json={
        "node_id": "node-3", "job_id": "302", "requested_qos": "priority",
        "requested_walltime_minutes": 360, "reason": "Conference deadline",
    })
    assert response.status_code == 200, response.text
    target = response.json()["request_id"]
    p = propose(h, action=decision, target=target).json()
    assert h["store"].get_admin_request(target).status == "pending"
    assert decide(h, p).status_code == 200
    assert h["store"].get_admin_request(target).status == decision + "d"
    assert any(a.action == "ops_applied" and a.target_id == p["proposal_id"]
               for a in h["store"].list_audit_log())


def test_running_lease_adjustment(env):
    h = env
    response = h["client"].post("/api/leases", headers={**h["bob"], "Idempotency-Key": "short"},
                                json={"node_id": "node-3", "gpu_count": 1, "duration_minutes": 60})
    assert response.status_code in {200, 202}, response.text
    lease = response.json()
    job = next(j for j in h["slurm"]._jobs["node-3"] if j.lease_id == lease["lease_id"])
    job.raw_state = "RUNNING"
    job.started_at = h["clock"]()
    current = h["client"].get("/api/leases/" + lease["lease_id"], headers=h["bob"]).json()
    p = propose(h, action="adjustments", target=lease["lease_id"], arguments={
        "expected_version": current["version"], "total_minutes": 90, "reason": "Finish analysis",
    }).json()
    assert job.walltime_limit_minutes == 60
    assert decide(h, p).status_code == 200
    assert job.walltime_limit_minutes == 90


@pytest.fixture
def node(env, monkeypatch):
    key = "test-only" * 5
    monkeypatch.setenv("LABRACK_OPS_SIGNING_KEY_node-3", key)
    state = dict(source="DefMemPerGPU=1000\n", receipts={}, calls=[], outcome="applied")

    def adapter(node_id, action, payload):
        if action == "receipt":
            return state["receipts"][payload["proposal_id"]]
        if action == "preview":
            if payload["action"] == "config":
                return wrapper.replacement(payload["target"], state["source"], payload["arguments"])[1]
            return ops.preview(payload)
        assert action == "apply"
        p = wrapper.verify(payload, node_id, key, env["clock"]().timestamp())
        state["calls"].append(p["action"])
        grant = payload["grant"]
        pid = grant["proposal_id"]
        backup = None
        if p["action"] in {"config", "rollback"}:
            backup = pid
            candidate, before = wrapper.replacement(
                wrapper.SLURM, state["source"], payload.get("inverse", p["arguments"])
            )
            assert before == payload["body"]["before"]
            if state["outcome"] == "applied":
                state["source"] = candidate
        state["receipts"][pid] = wrapper.receipt(grant, key, state["outcome"], backup)
        if state.get("interrupt"):
            raise TimeoutError("Service restarted")
        return state["receipts"][pid]

    monkeypatch.setattr(env["slurm"], "ops_call", adapter, raising=False)
    return state


def config_proposal(h):
    return propose(h, action="config", target=wrapper.SLURM,
                   arguments={"before": "DefMemPerGPU=1000", "after": "DefMemPerGPU=2000"}).json()


@pytest.mark.parametrize("action,target", list(wrapper.ACTIONS))
def test_fixed_actions_and_interrupted_reconciliation(env, node, action, target):
    node["interrupt"] = True
    p = propose(env, action=action, target=target).json()
    pid = p["proposal_id"]
    assert decide(env, p).status_code == 503
    assert decide(env, p).status_code == 409
    url = f"/api/ops/proposals/{pid}/receipt"
    assert env["client"].get(url, headers=env["admin_agent"]).status_code == 403
    response = env["client"].get(url, headers=env["cli"])
    assert response.json()["outcome"] == "applied"
    history = [r for r in env["store"].list_audit_log() if r.target_id == pid]
    assert {r.action for r in history} >= {"ops_approved", "ops_unknown", "ops_reconciled"}
    assert all(r.details["via"] == "admin_agent" for r in history)
    reconciled = next(r for r in history if r.action == "ops_reconciled")
    assert reconciled.details["proposer"] == reconciled.details["approver"] == "alice"
    node["receipts"][pid]["result"]["outcome"] = "restored"
    assert env["client"].get(url, headers=env["cli"]).status_code == 503
    assert node["calls"] == [action]


@pytest.mark.parametrize("drift", [True, False])
def test_exact_inverse_review_and_source_drift(env, node, drift):
    initial = config_proposal(env)
    assert decide(env, initial).status_code == 200
    p = propose(env, action="rollback", target=initial["proposal_id"]).json()
    review = env["client"].get("/api/ops/proposals", headers=env["cli"]).json()["proposals"][0]
    assert review["before"]["file"] == wrapper.SLURM
    assert "-DefMemPerGPU=2000\n+DefMemPerGPU=1000" in review["before"]["diff"]
    if drift:
        node["source"] += "PriorityWeightAge=9\n"
        assert decide(env, p).status_code == 409
        assert node["calls"] == ["config"]
    else:
        assert decide(env, p).status_code == 200
        assert node["source"] == "DefMemPerGPU=1000\n"
        audit = next(r for r in env["store"].list_audit_log()
                     if r.action == "ops_applied" and r.target_id == p["proposal_id"])
        assert audit.details["diff"] == review["before"]["diff"]
        assert audit.details["backup_id"] == p["proposal_id"]


@pytest.mark.parametrize("outcome", ["restored", "recovery_failed", "unknown"])
def test_outcome_audit_keeps_backup_and_diff(env, node, outcome):
    node["outcome"] = outcome
    p = config_proposal(env)
    response = decide(env, p)
    assert response.status_code == 503
    audit = next(r for r in env["store"].list_audit_log() if r.action == "ops_" + outcome)
    assert audit.details["backup_id"] == p["proposal_id"]
    assert audit.details["diff"] and audit.details["file"] == wrapper.SLURM
    assert decide(env, p).status_code == 409


def test_reconcile_with_reopened_database_and_cli(env, node, tmp_path):
    import sqlite3

    from labrack.store import OperationalStore

    node["interrupt"] = True
    p = config_proposal(env)
    assert decide(env, p).status_code == 503
    db = tmp_path / "restart.sqlite"
    with sqlite3.connect(db) as database:
        env["store"]._conn.backup(database)
    reopened = OperationalStore(str(db), clock=env["clock"])
    env["app"].state.store = reopened
    try:
        out = io.StringIO()
        assert cli.main(["auth", "receipt", p["proposal_id"]], stdout=out,
                        client_factory=lambda *_: LabApiClient(
                            app=env["app"], token=env["cli"]["Authorization"].split()[1],
                        )) == 0
        assert json.loads(out.getvalue())["outcome"] == "applied"
        assert node["calls"] == ["config"]
        assert decide(env, p).status_code == 409
    finally:
        env["app"].state.store = env["store"]
        reopened.close()


def test_wrapper_reports_failed_recovery(monkeypatch, tmp_path):
    path = tmp_path / "example"
    path.write_text("previous")
    monkeypatch.setattr(wrapper, "trusted", lambda p: p.stat())
    monkeypatch.setattr(wrapper, "replace", lambda path, text, info: path.write_text(text))

    def fail(argv):
        raise RuntimeError("Unavailable service")

    monkeypatch.setattr(wrapper, "run", fail)
    assert wrapper.apply_file(path, "previous", "new", path.stat(), ["fake"]) == "recovery_failed"


def test_rendered_partition_examples_round_trip(monkeypatch):
    import re
    from pathlib import Path

    template = (Path(__file__).resolve().parents[1] / "config/slurm/slurm.conf.example").read_text()
    lines = [re.sub(r"<[A-Z_]+>", "42", line) for line in template.splitlines()
             if line.startswith("PartitionName=")]
    assert len(lines) == 2
    monkeypatch.setattr(ops.Path, "read_text", lambda *_args, **_kwargs: "\n".join(lines))
    settings = ops.inspect_target(wrapper.SLURM)["settings"]
    assert settings == ["PartitionName=main MaxTime=7-00:00:00", "PartitionName=cpu MaxTime=1-00:00:00"]
    for old in lines:
        new = re.sub(r"MaxTime=\S+", "MaxTime=12:00:00", old)
        for left, right in ((old, new), (new, old)):
            assert wrapper.replacement(wrapper.SLURM, left, dict(before=left, after=right))[0] == right


def test_interruption_before_final_receipt_stays_unknown(env, node):
    node.update(interrupt=True, outcome="unknown")
    p = config_proposal(env)
    assert decide(env, p).status_code == 503
    pid = p["proposal_id"]
    url = f"/api/v1/ops/proposals/{pid}/receipt"
    assert env["client"].get(url, headers=env["cli"]).json()["outcome"] == "unknown"
    assert decide(env, p).status_code == 409
    assert propose(env, action="rollback", target=pid).status_code == 409
    assert node["calls"] == ["config"]
    events = [r for r in env["store"].list_audit_log() if r.target_id == pid]
    assert any(r.action == "ops_reconciled" and r.details["outcome"] == "unknown" for r in events)


def test_control_failure_directs_human_to_audit(env, monkeypatch):
    p = propose(env).json()

    def interrupted(*args):
        raise TimeoutError()

    monkeypatch.setattr(env["app"].state.admin_service, "drain_node", interrupted)
    response = decide(env, p)
    assert response.status_code == 503
    assert "audit log" in response.text and "receipt" not in response.text
    assert decide(env, p).status_code == 409


def test_partition_limit_preserves_other_fields():
    old = "PartitionName=gpu Nodes=ALL MaxTime=01:00:00 State=UP"
    new = old.replace("01:", "02:")
    assert wrapper.replacement(wrapper.SLURM, old, dict(before=old, after=new))[0] == new
    for bad in (new.replace("UP", "DOWN"), new.replace("02:", "999:"), new + " MaxTime=02:00:00"):
        with pytest.raises(ValueError):
            wrapper.replacement(wrapper.SLURM, old, dict(before=old, after=bad))


def test_fleet_boundary_requires_attested_bytes_both_directions(env, monkeypatch, tmp_path):
    import yaml

    path = tmp_path / "fleet.yaml"
    original = yaml.safe_dump(env["config"].model_dump(mode="json"))
    old, new = "  allow_web_submit: true", "  allow_web_submit: false"
    candidate, before = wrapper.replacement(wrapper.FLEET, original, dict(before=old, after=new))
    path.write_bytes(original.encode())
    monkeypatch.setattr(wrapper, "Path", lambda target: path)
    monkeypatch.setattr(wrapper, "BACKUPS", tmp_path)
    monkeypatch.setattr(wrapper, "trusted", lambda p: p.stat())
    monkeypatch.setattr(wrapper, "replace", lambda p, text, info: p.write_bytes(text.encode()))
    monkeypatch.setattr(wrapper, "run", lambda argv: None)
    folder = tmp_path / ("a" * 32)
    folder.mkdir()
    settings = {"service": "labrack-agent"}
    body = {"payload": dict(action="config", target=wrapper.FLEET,
                            arguments=dict(before=old, after=new)), "before": before}
    with pytest.raises(ValueError):
        wrapper.dispatch(body, folder, settings)
    assert path.read_bytes() == original.encode()
    key = b"offline-test-key" * 3
    settings["node_id"] = "node-3"

    def attest(data):
        return ops.attest_fleet(data, reviewer="reviewer", node_id="node-3", key=key)

    with pytest.raises(ValueError):
        attest(b"policy: {}")
    approved = [attest(x.encode()) for x in (original, candidate)]
    evidence = {r["sha256"]: r["signature"] for r in approved}
    policy = settings["fleet_validation"] = dict(
        reviewer="reviewer", schema=approved[0]["schema"], verification_key=key.decode(),
        attestations=evidence,
    )
    for field, wrong in (("schema", "0" * 64), ("reviewer", "other")):
        bad = dict(settings, fleet_validation={**policy, field: wrong})
        with pytest.raises(ValueError):
            wrapper.dispatch(body, folder, bad)
    with pytest.raises(ValueError):
        wrapper.dispatch(body, folder, dict(settings, node_id="node-1"))
    with pytest.raises(ValueError):
        wrapper.dispatch(body, folder, dict(settings, key=key.decode()))
    assert wrapper.dispatch(body, folder, settings) == "applied"
    rollback = tmp_path / ("b" * 32)
    rollback.mkdir()
    inverse = wrapper.replacement(wrapper.FLEET, candidate, dict(before=new, after=old))[1]
    body = {"payload": dict(action="rollback", target=folder.name), "before": inverse}
    policy["attestations"] = {approved[1]["sha256"]: approved[1]["signature"]}
    with pytest.raises(ValueError):
        wrapper.dispatch(body, rollback, settings)
    assert path.read_bytes() == candidate.encode()
    policy["attestations"] = evidence
    assert wrapper.dispatch(body, rollback, settings) == "applied"
    assert path.read_bytes() == original.encode()
