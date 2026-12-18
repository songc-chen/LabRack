"""Seam 1 tests for 10-second MCP setup, isolated mcp.json store, and CLI revocation UX."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

from labrack.adapters import (
    FakeIdentityVerifierAdapter,
    FakeSlurmAdapter,
    FakeTelemetryAdapter,
    InMemoryPrivateNotifier,
)
from labrack.api import create_app
from labrack.cli import build_parser, main as cli_main
from labrack.client import (
    LabApiClient,
    LabApiError,
    load_mcp_config,
    load_mcp_token,
    load_saved_url,
    load_token,
    save_mcp_token,
    save_token,
)
from labrack.config import load_config
from labrack.mcp_server import _resolve_base_url, _resolve_token, fleet_status
from labrack.store import OperationalStore

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config" / "fleet.example.yaml"
FIXED_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)


def _make_test_app():
    config = load_config(EXAMPLE_CONFIG_PATH)
    verifier = FakeIdentityVerifierAdapter(clock=lambda: FIXED_NOW)
    store = OperationalStore(sqlite_path=None, clock=lambda: FIXED_NOW)
    app = create_app(
        config=config,
        slurm=FakeSlurmAdapter(nodes=[], jobs=[], clock=lambda: FIXED_NOW),
        telemetry=FakeTelemetryAdapter(snapshots=[]),
        identity_verifier=verifier,
        notifier=InMemoryPrivateNotifier(),
        clock=lambda: FIXED_NOW,
        store=store,
        static_dir=None,
    )
    return app, verifier


def _make_client_factory(
    app: Any, config_dir: Path, base_url: str = "http://127.0.0.1:8000"
):
    def factory(url_override: str | None, token_override: str | None) -> LabApiClient:
        return LabApiClient(
            base_url=url_override or load_saved_url(config_dir) or base_url,
            token=token_override,
            app=app,
            config_dir=config_dir,
        )

    return factory


def _alice_assertion_provider(_verifier: FakeIdentityVerifierAdapter):
    counter = {"n": 0}

    def _provide(_node_id: str | None) -> Dict[str, Any]:
        counter["n"] += 1
        nonce = f"nonce-mcp-ux-{counter['n']}"
        proof = FakeIdentityVerifierAdapter.make_proof(
            node_id="node-3",
            local_username="alice",
            nonce=nonce,
            issued_at=FIXED_NOW,
            uid=1001,
        )
        return {
            "node_id": "node-3",
            "local_username": "alice",
            "uid": 1001,
            "issued_at": FIXED_NOW.isoformat(),
            "nonce": nonce,
            "proof": proof,
            "mechanism": "so_peercred",
        }

    return _provide


def test_isolated_mcp_store_does_not_overwrite_cli_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LABRACK_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("LABRACK_TOKEN", raising=False)
    monkeypatch.delenv("LABGPU_TOKEN", raising=False)
    monkeypatch.delenv("LABRACK_URL", raising=False)
    monkeypatch.delenv("LABGPU_URL", raising=False)

    save_token("cli-secret-token", base_url="http://10.0.0.3:8000", config_dir=tmp_path)
    save_mcp_token(
        "mcp-secret-token",
        base_url="http://127.0.0.1:8000",
        token_id="tok_mcp_1",
        label="codex",
        config_dir=tmp_path,
    )

    assert load_token(tmp_path) == "cli-secret-token"
    assert load_mcp_token(tmp_path) == "mcp-secret-token"
    assert _resolve_token(None) == "mcp-secret-token"
    assert _resolve_base_url(None) == "http://127.0.0.1:8000"
    assert load_mcp_config(tmp_path)["token_id"] == "tok_mcp_1"

    # Explicit env override still takes precedence over mcp.json
    monkeypatch.setenv("LABRACK_TOKEN", "env-override-token")
    assert load_mcp_token(tmp_path) == "env-override-token"


def test_mcp_setup_list_and_revoke_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("LABRACK_CONFIG_DIR", str(cfg_dir))
    monkeypatch.delenv("LABRACK_TOKEN", raising=False)
    monkeypatch.delenv("LABGPU_TOKEN", raising=False)
    monkeypatch.delenv("LABRACK_URL", raising=False)
    monkeypatch.delenv("LABGPU_URL", raising=False)

    app, verifier = _make_test_app()
    factory = _make_client_factory(app, cfg_dir)
    provider = _alice_assertion_provider(verifier)

    out = io.StringIO()
    err = io.StringIO()
    rc = cli_main(
        ["mcp", "setup", "--label", "coding-agent", "--ssh-host", "lab-hub"],
        client_factory=factory,
        assertion_provider=provider,
        stdout=out,
        stderr=err,
    )
    assert rc == 0, err.getvalue()
    text = out.getvalue()
    assert "codex mcp add labrack -- ssh" in text
    assert "lab-hub labrack-mcp" in text
    assert '"mcpServers"' in text
    assert "lab mcp revoke " in text

    mcp_cfg = load_mcp_config(cfg_dir)
    assert mcp_cfg["label"] == "coding-agent"
    assert mcp_cfg["token_id"]
    minted_token = mcp_cfg["token"]
    assert minted_token not in text  # plaintext token never printed to setup stdout
    assert not (cfg_dir / "credentials.json").exists()

    # Authenticated MCP call succeeds via mcp.json
    with TestClient(app) as tc:
        status = fleet_status(client=tc, token=load_mcp_token(cfg_dir))
        assert status["auth_scope"] == "agent"

    # `lab mcp list` auto-bootstraps human CLI auth without manual `--url` or prior CLI token
    list_out = io.StringIO()
    list_err = io.StringIO()
    rc = cli_main(
        ["mcp", "list"],
        client_factory=factory,
        assertion_provider=provider,
        stdout=list_out,
        stderr=list_err,
    )
    assert rc == 0, list_err.getvalue()
    assert mcp_cfg["token_id"] in list_out.getvalue()
    assert "(saved in mcp.json)" in list_out.getvalue()

    # `lab mcp revoke` with no token_id revokes the saved mcp.json token and cleans up mcp.json
    rev_out = io.StringIO()
    rev_err = io.StringIO()
    rc = cli_main(
        ["mcp", "revoke"],
        client_factory=factory,
        assertion_provider=provider,
        stdout=rev_out,
        stderr=rev_err,
    )
    assert rc == 0, rev_err.getvalue()
    assert f"Revoked MCP agent token {mcp_cfg['token_id']}" in rev_out.getvalue()
    assert not (cfg_dir / "mcp.json").exists()

    # Immediately retrying with the revoked token fails with 401
    with TestClient(app) as tc:
        with pytest.raises(LabApiError) as exc_info:
            fleet_status(client=tc, token=minted_token)
        assert exc_info.value.status_code == 401


def test_auth_token_agent_save_preserves_cli_credentials_and_clean_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("LABRACK_CONFIG_DIR", str(cfg_dir))
    monkeypatch.delenv("LABRACK_TOKEN", raising=False)
    monkeypatch.delenv("LABGPU_TOKEN", raising=False)

    app, verifier = _make_test_app()
    factory = _make_client_factory(app, cfg_dir)
    provider = _alice_assertion_provider(verifier)

    # First mint & save a human CLI token
    out1 = io.StringIO()
    rc1 = cli_main(
        ["auth", "token", "--scope", "cli", "--label", "my-cli", "--save"],
        client_factory=factory,
        assertion_provider=provider,
        stdout=out1,
        stderr=io.StringIO(),
    )
    assert rc1 == 0
    cli_tok = load_token(cfg_dir)
    assert cli_tok

    # Next mint & save an agent token -> must write to mcp.json and keep credentials.json intact
    out2 = io.StringIO()
    rc2 = cli_main(
        ["auth", "token", "--scope", "agent", "--label", "my-agent", "--save"],
        client_factory=factory,
        assertion_provider=provider,
        stdout=out2,
        stderr=io.StringIO(),
    )
    assert rc2 == 0
    assert load_token(cfg_dir) == cli_tok
    assert load_mcp_token(cfg_dir) != cli_tok

    # Help text has no leftover LABGPU / ~/.config/labgpu wording
    help_text = build_parser().format_help()
    assert "LABRACK_URL" in help_text
    assert "~/.config/labrack/config.json" in help_text
    assert "LABGPU_URL" not in help_text
    assert "~/.config/labgpu" not in help_text


def test_scripts_include_labrack_mcp_symlink() -> None:
    setup_sh = (REPO_ROOT / "scripts" / "setup_pilot_node.sh").read_text(encoding="utf-8")
    upgrade_sh = (REPO_ROOT / "scripts" / "upgrade_labrack.sh").read_text(encoding="utf-8")

    assert "ln -sf /opt/labrack/.venv/bin/labrack-mcp /usr/local/bin/labrack-mcp" in setup_sh
    assert "labrack-mcp" in upgrade_sh
    assert "/usr/local/bin/" in upgrade_sh
