"""10-second `lab mcp` setup, listing, and revocation commands."""

from __future__ import annotations

import argparse
import json
import os
import shlex
from typing import Any, Dict, List, Optional, TextIO

from labrack.client import (
    AssertionProvider,
    LabApiClient,
    LabApiError,
    LabCliError,
    clear_mcp_token,
    load_mcp_config,
    save_mcp_token,
    save_token,
)

DEFAULT_MCP_LABEL = "mcp-agent"
DEFAULT_SSH_HOST_PLACEHOLDER = "<your-node-ssh-alias>"
SSH_STDIO_FLAGS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "ClearAllForwardings=yes",
]


def ensure_cli_auth(
    client: LabApiClient,
    assertion_provider: AssertionProvider,
    *,
    node_id: Optional[str] = None,
    explicit_token: Optional[str] = None,
) -> None:
    """Auto-bootstrap a personal `cli` token on a lab host when none is saved."""
    if client.token or explicit_token is not None:
        return
    if os.environ.get("LABRACK_TOKEN") or os.environ.get("LABGPU_TOKEN"):
        return
    try:
        assertion = assertion_provider(node_id)
    except LabCliError:
        return
    res = client.mint_token("cli", "local-cli", assertion=assertion)
    token = res["token"]
    save_token(token, base_url=client.base_url)
    client.token = token


def build_mcp_snippets(ssh_host: str) -> Dict[str, Any]:
    """Build copy-paste-ready Codex CLI and standard MCP JSON snippets."""
    host = ssh_host.strip() or DEFAULT_SSH_HOST_PLACEHOLDER
    ssh_args: List[str] = [*SSH_STDIO_FLAGS, host, "labrack-mcp"]
    codex_command = "codex mcp add labrack -- ssh " + " ".join(
        shlex.quote(arg) if any(ch.isspace() for ch in arg) else arg
        for arg in ssh_args
    )
    mcp_json = {
        "mcpServers": {
            "labrack": {
                "command": "ssh",
                "args": ssh_args,
            }
        }
    }
    return {
        "ssh_host": host,
        "codex_command": codex_command,
        "mcp_json": mcp_json,
    }


def add_mcp_parser(
    subparsers: argparse._SubParsersAction,
    common: argparse.ArgumentParser,
) -> None:
    """Register `lab mcp` subcommands."""
    mcp_p = subparsers.add_parser(
        "mcp",
        parents=[common],
        help="10-second AI Agent (MCP) setup, listing, and revocation",
    )
    mcp_sub = mcp_p.add_subparsers(dest="mcp_cmd", metavar="<mcp-action>")

    setup_p = mcp_sub.add_parser(
        "setup",
        parents=[common],
        help="Mint a dedicated revocable agent token and print ready-to-paste client configs",
    )
    setup_p.add_argument(
        "--label",
        default=DEFAULT_MCP_LABEL,
        help=f"Human-readable agent label (default: {DEFAULT_MCP_LABEL})",
    )
    setup_p.add_argument(
        "--ssh-host",
        default=DEFAULT_SSH_HOST_PLACEHOLDER,
        help="SSH host alias used by your laptop to reach this node (e.g. lab-hub)",
    )
    setup_p.add_argument("--node", help="Local workstation ID")
    setup_p.add_argument("--json", action="store_true", help="Emit JSON output")

    list_p = mcp_sub.add_parser(
        "list",
        parents=[common],
        help="List your active and revoked AI Agent (MCP) tokens",
    )
    list_p.add_argument("--node", help="Local workstation ID")
    list_p.add_argument("--json", action="store_true", help="Emit JSON output")

    rev_p = mcp_sub.add_parser(
        "revoke",
        parents=[common],
        help="Immediately revoke an MCP agent token (defaults to locally saved mcp.json)",
    )
    rev_p.add_argument(
        "token_id",
        nargs="?",
        help="Token ID to revoke (omit to revoke the token saved in ~/.config/labrack/mcp.json)",
    )
    rev_p.add_argument("--node", help="Local workstation ID")
    rev_p.add_argument("--json", action="store_true", help="Emit JSON output")


def handle_mcp(
    args: argparse.Namespace,
    client: LabApiClient,
    assertion_provider: AssertionProvider,
    out: TextIO,
    err: TextIO,
    *,
    explicit_token: Optional[str] = None,
) -> int:
    """Execute `lab mcp <setup|list|revoke>`."""
    sub = getattr(args, "mcp_cmd", None)

    if sub == "setup":
        label = str(getattr(args, "label", "") or DEFAULT_MCP_LABEL).strip() or DEFAULT_MCP_LABEL
        assertion = None
        if not client.token:
            assertion = assertion_provider(getattr(args, "node", None))
        res = client.mint_token("agent", label, assertion=assertion)
        saved_path = save_mcp_token(
            res["token"],
            base_url=client.base_url,
            token_id=res["token_id"],
            label=res["label"],
        )
        snippets = build_mcp_snippets(getattr(args, "ssh_host", DEFAULT_SSH_HOST_PLACEHOLDER))
        if getattr(args, "json", False):
            out.write(
                json.dumps(
                    {
                        "token_id": res["token_id"],
                        "scope": res["scope"],
                        "label": res["label"],
                        "saved_to": str(saved_path),
                        "url": client.base_url,
                        "codex_command": snippets["codex_command"],
                        "mcp_json": snippets["mcp_json"],
                        "revoke_command": f"lab mcp revoke {res['token_id']}",
                    },
                    indent=2,
                )
                + "\n"
            )
            return 0

        out.write(
            f"MCP agent ready (id={res['token_id']}, label={res['label']})\n"
            f"Saved isolated credential to {saved_path} (your CLI login was not modified).\n\n"
            "Codex CLI (copy and run on your laptop):\n"
            f"  {snippets['codex_command']}\n\n"
            "Cursor / Claude Code / Antigravity / other MCP clients (standard MCP JSON):\n"
            f"{json.dumps(snippets['mcp_json'], indent=2)}\n\n"
            f"Revoke anytime:\n"
            f"  lab mcp revoke {res['token_id']}\n"
        )
        return 0

    if sub == "list":
        ensure_cli_auth(
            client,
            assertion_provider,
            node_id=getattr(args, "node", None),
            explicit_token=explicit_token,
        )
        res = client.list_tokens()
        local_id = load_mcp_config().get("token_id")
        agent_tokens = [
            tok for tok in res.get("tokens", []) if tok.get("scope") == "agent"
        ]
        if getattr(args, "json", False):
            out.write(
                json.dumps(
                    {"tokens": agent_tokens, "local_mcp_token_id": local_id},
                    indent=2,
                )
                + "\n"
            )
            return 0
        if not agent_tokens:
            out.write("No AI Agent (MCP) tokens found. Run `lab mcp setup` to create one.\n")
            return 0
        for tok in agent_tokens:
            status = "revoked" if tok.get("revoked_at") else "active"
            marker = "  (saved in mcp.json)" if tok["token_id"] == local_id else ""
            out.write(
                f"{tok['token_id']}  [{status}]  {tok['label']}{marker}\n"
            )
        return 0

    if sub == "revoke":
        saved_cfg = load_mcp_config()
        saved_id = saved_cfg.get("token_id")
        target_id = getattr(args, "token_id", None) or saved_id
        if not target_id:
            raise LabCliError(
                "No token ID provided and no local MCP credential found in mcp.json. "
                "Run `lab mcp list` to view active agent tokens."
            )
        ensure_cli_auth(
            client,
            assertion_provider,
            node_id=getattr(args, "node", None),
            explicit_token=explicit_token,
        )
        try:
            res = client.revoke_token(str(target_id))
        except LabApiError:
            raise
        cleared = False
        if saved_id and str(target_id) == str(saved_id):
            cleared = clear_mcp_token()
        if getattr(args, "json", False):
            out.write(
                json.dumps(
                    {
                        "token_id": res["token_id"],
                        "revoked": True,
                        "cleared_local_mcp_config": cleared,
                    },
                    indent=2,
                )
                + "\n"
            )
            return 0
        out.write(f"Revoked MCP agent token {res['token_id']}\n")
        if cleared:
            out.write("Removed local MCP credential from mcp.json.\n")
        return 0

    err.write(f"Unknown mcp subcommand: {sub}\n")
    return 1
