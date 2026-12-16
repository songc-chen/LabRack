"""Exercise the internal update relay without live services."""

from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from labrack import update_relay
from labrack.adapters import FakeSlurmAdapter, FakeTelemetryAdapter, InMemoryPrivateNotifier
from labrack.api import create_app
from labrack.config import load_config
from labrack.node_agent import create_node_agent_app

CONFIG = Path(__file__).resolve().parents[1] / "config" / "fleet.example.yaml"
URL = "/internal/update"


def test_agent_reads_only_current_public_record(tmp_path, monkeypatch):
    config = load_config(CONFIG)
    monkeypatch.setattr(update_relay, "_STATE", tmp_path)
    agent = TestClient(create_node_agent_app(
        config=config, node_id=config.nodes[0].node_id,
        hmac_secret="test", agent_token="local",
    ))
    assert agent.get(URL).status_code == 401
    agent.headers["Authorization"] = "Bearer local"
    assert agent.get(URL).json() is None
    status = tmp_path / "status.json"
    status.write_text('{"signature":"test"}')
    result = agent.get(URL)
    assert result.headers["cache-control"] == "no-store"
    assert result.json() == {"signature": "test"}
    assert agent.post(URL).status_code == 405
    status.write_text("[]")
    assert agent.get(URL).status_code == 503


def test_hub_fetches_all_nodes_and_never_reuses_records(tmp_path, monkeypatch):
    monkeypatch.setattr(update_relay, "_STATE", tmp_path)
    monkeypatch.delenv("LABRACK_UPDATE_TOKEN", raising=False)
    config = load_config(CONFIG)
    for node in config.nodes:
        node.agent_url = f"http://{node.node_id}.example"
        node.agent_token_env = f"TOKEN_{node.node_id}"
        monkeypatch.setenv(node.agent_token_env, node.node_id)

    app = create_app(
        config=config,
        slurm=FakeSlurmAdapter(),
        telemetry=FakeTelemetryAdapter(),
        notifier=InMemoryPrivateNotifier(),
    )
    hub = TestClient(app)
    assert hub.get(URL).status_code == 404
    monkeypatch.setenv("LABRACK_UPDATE_TOKEN", "hub")
    assert hub.get(URL).status_code == 401
    hub.headers["Authorization"] = "Bearer hub"
    assert hub.post(URL).status_code == 405
    (tmp_path / "target.json").write_text('{"round":1}')
    values = {node.node_id: None for node in config.nodes}

    def respond(request):
        name = request.url.host.split(".")[0]
        assert request.url.path == URL
        assert request.headers["authorization"] == f"Bearer {name}"
        assert request.headers["cache-control"] == "no-cache"
        if name not in values:
            return httpx.Response(503)
        if values[name] is None:
            return httpx.Response(200, content=b"null")
        return httpx.Response(200, json=values[name])

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    result = hub.get(URL)
    assert result.headers["cache-control"] == "no-store"
    assert result.json() == {**values, "_target": {"round": 1}}
    first = config.nodes[0].node_id
    values[first] = {"signed": {"phase": "prepared"}}
    assert hub.get(URL).json()[first] == values[first]
    values[first] = []
    assert hub.get(URL).status_code == 503
    del values[first]
    assert hub.get(URL).status_code == 503


def test_updater_authenticates_records_through_hub_and_agent(tmp_path, monkeypatch):
    import importlib.util
    import time

    path = Path(__file__).resolve().parents[1] / "scripts" / "pinned_fleet.py"
    spec = importlib.util.spec_from_file_location("pinned_fleet_integration", path)
    fleet = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fleet)
    config = load_config(CONFIG)
    peers = {node.node_id: f"{i + 1:064x}" for i, node in enumerate(config.nodes)}
    cfg = {"node": config.nodes[0].node_id, "role": "worker", "peers": peers,
           "runner": str(fleet.LIB / "upgrade_labrack.sh"),
           "hub_url": "http://hub.example", "token": "hub", "repository": "owner/repo"}
    agents = {}
    for node in config.nodes:
        node.agent_url = f"http://{node.node_id}.example"
        node.agent_token_env = f"TOKEN_{node.node_id}"
        monkeypatch.setenv(node.agent_token_env, node.node_id)
        agents[node.node_id] = TestClient(create_node_agent_app(
            config=config, node_id=node.node_id, hmac_secret="test", agent_token=node.node_id))
    monkeypatch.setattr(update_relay, "_STATE", tmp_path)
    monkeypatch.setenv("LABRACK_UPDATE_TOKEN", "hub")
    node_id = config.nodes[0].node_id
    record = {"node": node_id, "kind": "receipt", "fleet": fleet.topology(cfg),
              "phase": "verified", "revision": "a" * 40, "manifest": "b" * 64,
              "timestamp": int(time.time())}
    record["mac"] = fleet.signature(cfg, record)
    (tmp_path / "status.json").write_text(__import__("json").dumps(record))
    app = create_app(config=config, slurm=FakeSlurmAdapter(), telemetry=FakeTelemetryAdapter(),
                     notifier=InMemoryPrivateNotifier())
    hub = TestClient(app)
    client = httpx.Client
    def respond(request):
        name = request.url.host.split(".")[0]
        if name == node_id:
            return agents[name].get(URL, headers={"Authorization": request.headers["authorization"]})
        return httpx.Response(200, content=b"null")
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    def read(_cfg):
        response = hub.get(URL, headers={"Authorization": "Bearer hub"})
        response.raise_for_status()
        return response.json()
    assert fleet.snapshot(cfg, read)[node_id] == record
    record["revision"] = "c" * 40
    (tmp_path / "status.json").write_text(__import__("json").dumps(record))
    assert fleet.snapshot(cfg, read)[node_id]["phase"] == "unknown"
