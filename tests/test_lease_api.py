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
