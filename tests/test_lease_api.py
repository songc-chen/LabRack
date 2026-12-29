"""C-01 HTTP fixtures through both API prefixes with real token verification."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from labrack.adapters import FakeIdentityVerifierAdapter
from labrack.main import build_demo_app


@pytest.fixture
def client():
    app = build_demo_app()
    with TestClient(app) as http:
        yield http
    app.state.store.close()


def identity(client, username="bob", scope="cli"):
    now = client.app.state.clock()
    nonce = uuid4().hex
    assertion = {
        "node_id": "node-1",
        "local_username": username,
        "uid": 1001,
        "nonce": nonce,
        "issued_at": now,
    }
    assertion["proof"] = FakeIdentityVerifierAdapter.make_proof(**assertion)
    assertion["issued_at"] = now.isoformat()
    assertion["mechanism"] = "so_peercred"
    if scope == "web":
        pair = client.post("/api/auth/pair/mint", json=assertion)
        response = client.post("/api/auth/pair/exchange", json={"code": pair.json()["pairing_code"]})
        assert response.status_code == 200, response.text
        return {"Idempotency-Key": "web"}
    response = client.post(
        "/api/auth/tokens", json={"scope": scope, "label": "test", "assertion": assertion}
    )
    assert response.status_code == 200, response.text
    return {
        "Authorization": f"Bearer {response.json()['token']}",
        "Idempotency-Key": "first",
    }


REQUEST = {"node_id": "node-1", "gpu_count": 2, "duration_minutes": 240, "reason": "Test"}
API = "/api/v1/leases"
ALIAS = "/api/leases"


def test_lease_identity_replay_and_review_authority(client):
    owner = identity(client)
    peer = identity(client, "carol")
    admin = identity(client, "alice_w1")
    agent = identity(client, "alice_w1", "agent")
    submitted = client.post(API, headers=owner, json=REQUEST)
    assert submitted.status_code == 202, submitted.text
    lease = submitted.json()
    assert lease["state"] == "awaiting_approval"
    assert lease["owner_id"] == "bob" and lease["job_id"] is None
    assert client.post(ALIAS, headers=owner, json=REQUEST).json() == lease
    changed = client.post(ALIAS, headers=owner, json=dict(REQUEST, duration_minutes=180))
    assert changed.status_code == 409 and changed.json()["error_code"] == "KEY_REUSED"
    path = f"{ALIAS}/{lease['lease_id']}"
    assert client.get(path, headers=owner).json()["lease_id"] == lease["lease_id"]
    assert client.get(path, headers=peer).status_code == 403
    assert client.get(API, headers=peer).json()["leases"] == []
    assert client.get(API, headers=agent).json()["leases"] == []
    assert client.get(API, headers=admin).json()["leases"][0]["review_id"] == lease["review_id"]
    target = {"expected_version": lease["version"]}
    for caller in (peer, admin):
        denied = client.post(path + "/release", headers=caller, json=target)
        assert denied.status_code == 403
        assert denied.json()["error_code"] == "NOT_OWNER"
        assert denied.json()["raw_stderr"] is None
    decision = dict(target, review_id=lease["review_id"], decision="deny")
    assert client.post(path + "/decisions", headers=admin, json=decision).status_code == 422
    decision["reason"] = "Insufficient capacity"
    for caller in (agent, owner):
        assert client.post(path + "/decisions", headers=caller, json=decision).status_code == 403
    result = client.post(path + "/decisions", headers=admin, json=decision)
    assert result.status_code == 200 and result.json()["state"] == "denied"
    assert client.post(path + "/decisions", headers=admin, json=decision).json() == result.json()
    assert client.post(ALIAS, headers=owner, json=REQUEST).json() == lease


def test_strict_create_and_action_inputs(client):
    owner = identity(client)
    assert client.get(API).status_code == 401
    assert client.post(API, headers={"Authorization": owner["Authorization"]}, json=REQUEST).status_code == 422
    for changes in (
        {"gpu_count": 0}, {"cpu_only": True}, {"gpu_count": True},
        {"duration_minutes": 0}, {"duration_minutes": "90"}, {"mem_gb": -1},
        {"cpus": 0}, {"earliest_start": "2026-12-16T12:00:00"},
        {"jupyter": "true"}, {"qos": "priority"}, {"command": "hostname"},
        {"work_dir": "/tmp"}, {"script_path": "train"}, {"owner_id": "alice"},
        {"job_id": "42"}, {"is_admin": True}, {"tag": "labrack:lease:other"},
    ):
        response = client.post(API, headers=owner, json=dict(REQUEST, **changes))
        assert response.status_code == 422, response.text
        assert response.json()["command"] is None
    assert client.get(API, headers=owner).json()["leases"] == []
    for action in ("release", "decisions", "extensions", "adjustments"):
        response = client.post(f"{API}/missing/{action}", headers=owner, json={})
        assert response.status_code == 422


def test_policy_and_revocation_apply_before_replay(client):
    agent = identity(client, scope="agent")
    web = identity(client, scope="web")
    assert client.post(API, headers=web, json=REQUEST).status_code == 202
    client.app.state.config.policy.allow_web_submit = False
    for caller in (agent, web):
        assert client.post(API, headers=caller, json=REQUEST).status_code == 403
        assert client.get(API, headers=caller).status_code == 200
    token = client.get("/api/auth/tokens", headers=web).json()["tokens"]
    token_id = next(item["token_id"] for item in token if item["is_current"])
    assert client.delete(f"/api/auth/tokens/{token_id}", headers=web).status_code == 200
    assert client.post(API, headers=web, json=REQUEST).status_code == 401


def test_legacy_review_requester_is_private_on_open_and_closed_cards(client):
    admin = identity(client, "alice_w1")
    owner = identity(client)
    outsider = identity(client, "carol")
    store = client.app.state.store
    path = "/api/v1/inbox"
    baseline = client.get(path, headers=admin).json()["unread_count"]
    closed = client.post(API, headers=owner, json=REQUEST).json()
    release = client.post(f"{API}/{closed['lease_id']}/release", headers=owner,
                          json={"expected_version": closed["version"]})
    assert release.status_code == 200
    pending = client.post(API, headers={**owner, "Idempotency-Key": "next"}, json=REQUEST).json()
    with store._lock, store._conn:
        store._conn.execute(
            """UPDATE notifications SET action_payload_json =
                   json_remove(action_payload_json, '$.data.owner_id')
               WHERE category='admin_request' AND recipient_user_id='alice'
                 AND json_extract(action_payload_json,'$.type')='lease.review_requested'"""
        )

    def cards(headers):
        inbox = client.get(path + "?include_dismissed=true", headers=headers).json()
        return {m["action_payload"]["lease_id"]: m for m in inbox["messages"]
                if m["action_payload"].get("type") == "lease.review_requested"}

    reviews = cards(admin)
    assert set(reviews) == {pending["lease_id"], closed["lease_id"]}
    assert client.get(path, headers=admin).json()["unread_count"] == baseline + 1
    assert client.get("/api/v1/admin/inbox", headers=admin).json()["pending_count"] == 1
    for lease, status in ((pending, "unread"), (closed, "acted")):
        card = reviews[lease["lease_id"]]
        assert card["status"] == status
        payload = card["action_payload"]
        assert payload["data"]["owner_id"] == "bob"
        assert payload["data"]["actions"] == (["decisions"] if status == "unread" else [])
        assert payload["data"]["requested"]["gpu_count"] == 2
        assert payload["data"]["reason"] == REQUEST["reason"]
        assert "owner_id" not in store.get_notification(card["message_id"]).action_payload["data"]
        for caller in (outsider, owner):
            assert not cards(caller)
            for operation in ("read", "dismiss"):
                assert client.post(f"{path}/{card['message_id']}/{operation}", headers=caller).status_code == 403

    message_id = reviews[pending["lease_id"]]["message_id"]
    read = client.post(f"{path}/{message_id}/read", headers=admin).json()
    assert read["action_payload"]["data"]["owner_id"] == "bob"
    assert read["action_payload"]["data"]["actions"] == ["decisions"]
    assert client.get(path, headers=admin).json()["unread_count"] == baseline
    dismissed = client.post(f"{path}/{message_id}/dismiss", headers=admin).json()
    assert dismissed["action_payload"]["data"]["owner_id"] == "bob"
    assert dismissed["action_payload"]["data"]["actions"] == []
    assert cards(admin)[pending["lease_id"]]["status"] == "dismissed"


@pytest.mark.parametrize("mismatch", ["recipient", "node", "role"])
def test_legacy_owner_lookup_requires_matching_admin_card(client, mismatch):
    admin = identity(client, "alice_w1")
    owner = identity(client)
    client.post(API, headers=owner, json=REQUEST)
    store = client.app.state.store
    card = next(n for n in store.list_notifications("alice") if n.category == "admin_request")
    with store._lock, store._conn:
        store._conn.execute(
            """UPDATE notifications SET action_payload_json =
                   json_remove(action_payload_json, '$.data.owner_id') WHERE message_id=?""",
            (card.message_id,),
        )
        if mismatch == "role":
            next(u for u in client.app.state.config.users if u.user_id == "alice").is_admin = False
        else:
            field = "$.recipient_id" if mismatch == "recipient" else "$.node_id"
            store._conn.execute(
                """UPDATE notifications SET action_payload_json =
                       json_set(action_payload_json, ?, 'other') WHERE message_id=?""",
                (field, card.message_id),
            )
    messages = client.get("/api/v1/inbox", headers=admin).json()["messages"]
    view = next(m for m in messages if m["message_id"] == card.message_id)
    assert "owner_id" not in view["action_payload"]["data"]
    assert view["action_payload"]["data"]["actions"] == []


def test_admin_inbox_and_owner_binding(client):
    owner = identity(client)
    admin = identity(client, "alice_w1")
    request = client.post(API, headers=owner, json=REQUEST).json()
    inbox = client.get("/api/v1/admin/inbox", headers=admin)
    assert inbox.status_code == 200
    assert inbox.json()["lease_reviews"][0]["lease_id"] == request["lease_id"]
    light = client.get("/api/v1/admin/inbox?include_previews=false", headers=admin).json()
    assert light["drain_previews"] == []
    assert light["pending_count"] == inbox.json()["pending_count"]
    pending = inbox.json()["pending_count"]
    assert pending > 0
    path = API + "/" + request["lease_id"]
    response = client.post(path + "/decisions", headers=admin, json={
        "decision": "approve", "review_id": request["review_id"], "expected_version": 1,
        "grant": {"gpu_count": 1, "duration_minutes": 120},
    })
    assert response.status_code == 202, response.text
    queued = response.json()
    resolved = client.get("/api/v1/admin/inbox", headers=admin).json()
    assert resolved["pending_count"] == pending - 1
    assert resolved["lease_review_history"][0]["outcome"] == "approve"
    assert resolved["lease_review_history"][0]["review_id"] == request["review_id"]
    assert client.get("/api/v1/admin/inbox", headers=owner).status_code == 403
    assert queued["qos"] == "priority" and queued["submitted_at"]
    client.app.state.slurm.start_job("node-1", queued["job_id"], allocated_gpu_indices=[1])
    assert "ssh" not in client.get(path, headers=admin).json()
    running = client.get(path, headers=owner).json()
    assert running["state"] == "running" and running["jupyter_url"] is None
    assert client.post(path + "/release", headers=owner, json={
        "expected_version": running["version"],
    }).json()["state"] == "released"


def test_incremental_lease_extension_api_contract_and_optional_reason(client):
    owner = identity(client)
    admin = identity(client, "alice_w1")
    # Create a 60-minute dev GPU lease and start it on node-1
    created = client.post(
        API,
        headers={**owner, "Idempotency-Key": "create-dev-ext"},
        json={"node_id": "node-1", "gpu_count": 1, "duration_minutes": 60},
    )
    assert created.status_code == 202, created.text
    lease = created.json()
    client.app.state.slurm.start_job("node-1", lease["job_id"], allocated_gpu_indices=[0])
    running = client.get(f"{API}/{lease['lease_id']}", headers=owner).json()
    assert running["state"] == "running" and running["duration_minutes"] == 60
    ext_url = f"{API}/{lease['lease_id']}/extensions"
    alias_ext_url = f"{ALIAS}/{lease['lease_id']}/extensions"

    # Ambiguous or missing amount payloads -> 422 INVALID_REQUEST
    for bad_payload in (
        {"expected_version": running["version"]},
        {"expected_version": running["version"], "additional_minutes": 30, "total_minutes": 90},
        {"expected_version": running["version"], "additional_minutes": None, "total_minutes": 90},
        {"expected_version": running["version"], "additional_minutes": 0},
        {"expected_version": running["version"], "additional_minutes": -15},
    ):
        resp = client.post(
            ext_url,
            headers={**owner, "Idempotency-Key": f"bad-{uuid4().hex}"},
            json=bad_payload,
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["error_code"] == "INVALID_REQUEST"

    # Self-service incremental extension (60 + 30 = 90 <= 120) applies immediately without reason
    applied = client.post(
        ext_url,
        headers={**owner, "Idempotency-Key": "ext-self-service"},
        json={"expected_version": running["version"], "additional_minutes": 30, "reason": "   "},
    )
    assert applied.status_code == 200, applied.text
    applied_body = applied.json()
    assert applied_body["duration_minutes"] == 90
    assert applied_body["review_id"] is None

    # Idempotent replay returns exact prior result without double-adding
    replay = client.post(
        alias_ext_url,
        headers={**owner, "Idempotency-Key": "ext-self-service"},
        json={"expected_version": running["version"], "additional_minutes": 30, "reason": "   "},
    )
    assert replay.status_code == 200 and replay.json() == applied_body

    # Stale expected_version returns 409 STALE_VERSION without double-adding
    stale = client.post(
        ext_url,
        headers={**owner, "Idempotency-Key": "ext-stale"},
        json={"expected_version": running["version"], "additional_minutes": 30},
    )
    assert stale.status_code == 409 and stale.json()["error_code"] == "STALE_VERSION"

    # Legacy total_minutes caller still works identically (90 -> 120)
    legacy = client.post(
        alias_ext_url,
        headers={**owner, "Idempotency-Key": "ext-legacy-total"},
        json={"expected_version": applied_body["version"], "total_minutes": 120},
    )
    assert legacy.status_code == 200, legacy.text
    legacy_body = legacy.json()
    assert legacy_body["duration_minutes"] == 120

    # Adjustment still requires non-empty reason and total_minutes
    bad_adj = client.post(
        f"{API}/{lease['lease_id']}/adjustments",
        headers={**admin, "Idempotency-Key": "adj-no-reason"},
        json={"expected_version": legacy_body["version"], "total_minutes": 100},
    )
    assert bad_adj.status_code == 422

    # Uncapped GPU priority lease extends beyond 7 days (10080m) with omitted reason
    client.app.state.config.policy.priority_qos_max_walltime_minutes = None
    pri_create = client.post(
        API,
        headers={**owner, "Idempotency-Key": "create-pri-ext"},
        json={
            "node_id": "node-1",
            "gpu_count": 2,
            "duration_minutes": 10080,
            "reason": "Long training run",
        },
    )
    # Release dev lease first so priority lease can coexist or run cleanly
    assert client.post(
        f"{API}/{lease['lease_id']}/release",
        headers={**owner, "Idempotency-Key": "rel-dev-ext"},
        json={"expected_version": legacy_body["version"]},
    ).status_code == 200
    if pri_create.status_code == 409:
        pri_create = client.post(
            API,
            headers={**owner, "Idempotency-Key": "create-pri-ext-2"},
            json={
                "node_id": "node-1",
                "gpu_count": 2,
                "duration_minutes": 10080,
                "reason": "Long training run",
            },
        )
    assert pri_create.status_code == 202, pri_create.text
    pri = pri_create.json()
    approved = client.post(
        f"{API}/{pri['lease_id']}/decisions",
        headers={**admin, "Idempotency-Key": "approve-pri"},
        json={"expected_version": pri["version"], "review_id": pri["review_id"], "decision": "approve"},
    )
    assert approved.status_code == 202, approved.text
    pri_q = approved.json()
    client.app.state.slurm.start_job("node-1", pri_q["job_id"], allocated_gpu_indices=[0, 1])
    pri_run = client.get(f"{API}/{pri['lease_id']}", headers=owner).json()
    assert pri_run["duration_minutes"] == 10080

    # Request +2880m (2 days) beyond 7 days WITHOUT a reason -> 202 pending review
    pending_ext = client.post(
        f"{API}/{pri['lease_id']}/extensions",
        headers={**owner, "Idempotency-Key": "ext-beyond-7d"},
        json={"expected_version": pri_run["version"], "additional_minutes": 2880},
    )
    assert pending_ext.status_code == 202, pending_ext.text
    pending_body = pending_ext.json()
    assert pending_body["review_kind"] == "extension"
    assert pending_body["total_minutes"] == 12960
    assert pending_body["requested_additional_minutes"] == 2880
    assert pending_body.get("review_reason") is None

    # Admin notification includes +2880m and 12960m, and omits blank reason
    admin_inbox = client.get("/api/v1/inbox", headers=admin).json()["messages"]
    ext_card = next(
        m for m in admin_inbox
        if m["action_payload"].get("type") == "lease.review_requested"
        and m["action_payload"].get("lease_id") == pri["lease_id"]
        and m["action_payload"]["data"].get("review_kind") == "extension"
    )
    assert "+2880m" in ext_card["body"] and "12960m" in ext_card["body"]
    assert ext_card["action_payload"]["data"]["reason"] is None

    # Approving updates Slurm TimeLimit to 12960 and subsequent extension adds from 12960
    decided = client.post(
        f"{API}/{pri['lease_id']}/decisions",
        headers={**admin, "Idempotency-Key": "approve-ext-1"},
        json={
            "expected_version": pending_body["version"],
            "review_id": pending_body["review_id"],
            "decision": "approve",
        },
    )
    assert decided.status_code == 200, decided.text
    after_approve = decided.json()
    assert after_approve["duration_minutes"] == 12960
    assert after_approve["review_id"] is None

    # Second extension with an explicit note adds on top of 12960 -> 13080
    second_ext = client.post(
        f"{API}/{pri['lease_id']}/extensions",
        headers={**owner, "Idempotency-Key": "ext-second"},
        json={
            "expected_version": after_approve["version"],
            "additional_minutes": 120,
            "reason": "Final evaluation epoch",
        },
    )
    assert second_ext.status_code == 202, second_ext.text
    second_body = second_ext.json()
    assert second_body["total_minutes"] == 13080
    assert second_body["requested_additional_minutes"] == 120
    assert second_body["review_reason"] == "Final evaluation epoch"

    # Deny still requires reason
    assert client.post(
        f"{API}/{pri['lease_id']}/decisions",
        headers={**admin, "Idempotency-Key": "deny-no-reason"},
        json={
            "expected_version": second_body["version"],
            "review_id": second_body["review_id"],
            "decision": "deny",
        },
    ).status_code == 422

    # Finite policy cap rejects extension exceeding cap with 422 LIMIT_EXCEEDED
    denied = client.post(
        f"{API}/{pri['lease_id']}/decisions",
        headers={**admin, "Idempotency-Key": "deny-with-reason"},
        json={
            "expected_version": second_body["version"],
            "review_id": second_body["review_id"],
            "decision": "deny",
            "reason": "Queue busy",
        },
    ).json()
    client.app.state.config.policy.priority_qos_max_walltime_minutes = 13000
    capped = client.post(
        f"{API}/{pri['lease_id']}/extensions",
        headers={**owner, "Idempotency-Key": "ext-over-cap"},
        json={"expected_version": denied["version"], "additional_minutes": 60},
    )
    assert capped.status_code == 422 and capped.json()["error_code"] == "LIMIT_EXCEEDED"


def test_cpu_only_incremental_extension_enforces_partition_cap(client):
    owner = identity(client)
    created = client.post(
        API,
        headers={**owner, "Idempotency-Key": "create-cpu-ext"},
        json={"node_id": "node-1", "gpu_count": 0, "cpu_only": True, "duration_minutes": 60},
    )
    assert created.status_code == 202, created.text
    lease = created.json()
    client.app.state.slurm.start_job("node-1", lease["job_id"], allocated_gpu_indices=[])
    running = client.get(f"{API}/{lease['lease_id']}", headers=owner).json()
    cap = client.app.state.config.get_node("node-1").cpu_partition_max_walltime_minutes
    over = client.post(
        f"{API}/{lease['lease_id']}/extensions",
        headers={**owner, "Idempotency-Key": "cpu-over-cap"},
        json={"expected_version": running["version"], "additional_minutes": cap},
    )
    assert over.status_code == 422 and over.json()["error_code"] == "LIMIT_EXCEEDED"
