"""HTTP API client, local credential config, and OS identity socket seam for `lab` CLI."""

from __future__ import annotations

import getpass
import json
import os
import secrets
import socket
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import httpx

DEFAULT_API_URL = "http://127.0.0.1:8000"
DEFAULT_PEERCRED_SOCKET = "/run/labrack/peercred.sock"


class LabCliError(RuntimeError):
    """Actionable error raised by local CLI configuration or OS identity helpers."""


class LabApiError(LabCliError):
    """HTTP or transport error returned by the Thin Helper Layer API."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def response_error(response: httpx.Response) -> LabApiError:
    status = response.status_code
    detail = response.reason_phrase or f"HTTP {status}"
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        if isinstance(code := body.get("error_code"), str):
            detail = f"HTTP {status} {code}"
            if status not in (401, 403):
                if isinstance(command := body.get("command"), str):
                    detail += f" ({command} exited {body.get('exit_code')})"
                    if isinstance(stderr := body.get("raw_stderr"), str) and stderr:
                        detail += "\n" + stderr
                elif isinstance(msg := body.get("message"), str) and msg:
                    detail += f": {msg}"
        elif body.get("detail"):
            detail = str(body["detail"])
    elif response.text.strip():
        detail = response.text.strip()
    return LabApiError(status, detail)


class LabHelperOfflineError(LabApiError):
    """Raised when the Thin Helper Layer HTTP endpoint is offline or unreachable."""

    def __init__(self, base_url: str, reason: str) -> None:
        self.base_url = base_url
        self.reason = reason
        detail = (
            f"LabRack Thin Helper Layer is offline or unreachable at {base_url} "
            f"({reason})."
        )
        super().__init__(0, detail)


def get_config_dir(override: Optional[Path] = None) -> Path:
    if override is not None:
        return override
    env_dir = os.environ.get("LABRACK_CONFIG_DIR") or os.environ.get("LABGPU_CONFIG_DIR")
    if env_dir:
        return Path(env_dir)
    labrack_dir = Path.home() / ".config" / "labrack"
    legacy_dir = Path.home() / ".config" / "labgpu"
    if not labrack_dir.exists() and legacy_dir.exists():
        return legacy_dir
    return labrack_dir


def load_cli_config(config_dir: Optional[Path] = None) -> Dict[str, Any]:
    path = get_config_dir(config_dir) / "config.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_cli_config(
    data: Dict[str, Any], config_dir: Optional[Path] = None
) -> Path:
    target_dir = get_config_dir(config_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / "config.json"
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def load_token(config_dir: Optional[Path] = None) -> Optional[str]:
    env_tok = os.environ.get("LABRACK_TOKEN") or os.environ.get("LABGPU_TOKEN")
    if env_tok and env_tok.strip():
        return env_tok.strip()

    target_dir = get_config_dir(config_dir)
    cred_path = target_dir / "credentials.json"
    if cred_path.is_file():
        try:
            data = json.loads(cred_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                tok = data.get("token")
                if isinstance(tok, str) and tok.strip():
                    return tok.strip()
        except (OSError, json.JSONDecodeError):
            pass

    plain_path = target_dir / "token"
    if plain_path.is_file():
        try:
            tok = plain_path.read_text(encoding="utf-8").strip()
            return tok or None
        except OSError:
            pass
    return None


def save_token(
    token: str,
    *,
    base_url: Optional[str] = None,
    config_dir: Optional[Path] = None,
) -> Path:
    target_dir = get_config_dir(config_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    cred_path = target_dir / "credentials.json"
    payload: Dict[str, Any] = {"token": token.strip()}
    if base_url:
        payload["url"] = base_url.rstrip("/")
    cred_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if os.name == "posix":
        try:
            os.chmod(cred_path, 0o600)
        except OSError:
            pass
    return cred_path


def clear_token(config_dir: Optional[Path] = None) -> None:
    target_dir = get_config_dir(config_dir)
    for name in ("credentials.json", "token"):
        p = target_dir / name
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def load_mcp_config(config_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Read dedicated MCP credential metadata (`~/.config/labrack/mcp.json`)."""
    path = get_config_dir(config_dir) / "mcp.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_mcp_token(config_dir: Optional[Path] = None) -> Optional[str]:
    """Resolve Bearer token for `labrack-mcp` without colliding with human CLI sessions."""
    env_tok = os.environ.get("LABRACK_TOKEN") or os.environ.get("LABGPU_TOKEN")
    if env_tok and env_tok.strip():
        return env_tok.strip()

    mcp_data = load_mcp_config(config_dir)
    tok = mcp_data.get("token")
    if isinstance(tok, str) and tok.strip():
        return tok.strip()

    return load_token(config_dir)


def save_mcp_token(
    token: str,
    *,
    base_url: Optional[str] = None,
    token_id: Optional[str] = None,
    label: Optional[str] = None,
    config_dir: Optional[Path] = None,
) -> Path:
    """Persist an MCP agent credential into dedicated `mcp.json` (mode 0600 on POSIX)."""
    target_dir = get_config_dir(config_dir)
    if not target_dir.exists():
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        target_dir.mkdir(parents=True, exist_ok=True)
    mcp_path = target_dir / "mcp.json"
    payload: Dict[str, Any] = {"token": token.strip()}
    if base_url:
        payload["url"] = base_url.rstrip("/")
    if token_id:
        payload["token_id"] = token_id
    if label:
        payload["label"] = label
    mcp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if os.name == "posix":
        try:
            os.chmod(mcp_path, 0o600)
        except OSError:
            pass
    return mcp_path


def clear_mcp_token(config_dir: Optional[Path] = None) -> bool:
    """Remove dedicated `mcp.json` if present."""
    mcp_path = get_config_dir(config_dir) / "mcp.json"
    if not mcp_path.exists():
        return False
    try:
        mcp_path.unlink()
        return True
    except OSError:
        return False


def load_saved_url(config_dir: Optional[Path] = None) -> Optional[str]:
    """Return the first saved Hub URL from `config.json`, `credentials.json`, or `mcp.json`."""
    cli_url = load_cli_config(config_dir).get("url")
    if isinstance(cli_url, str) and cli_url.strip():
        return cli_url.strip().rstrip("/")
    target_dir = get_config_dir(config_dir)
    for filename in ("credentials.json", "mcp.json"):
        path = target_dir / filename
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            saved = data.get("url")
            if isinstance(saved, str) and saved.strip():
                return saved.strip().rstrip("/")
    return None


def fetch_peercred_assertion(
    socket_path: str = DEFAULT_PEERCRED_SOCKET,
    *,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """Request an OS-level SO_PEERCRED identity assertion from the local node socket."""
    if not hasattr(socket, "AF_UNIX"):
        raise LabCliError("AF_UNIX sockets are not supported on this platform")
    sock_file = Path(socket_path)
    if not sock_file.exists():
        raise LabCliError(
            f"Local identity socket not found at {socket_path}"
        )

    chunks: list[bytes] = []
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(socket_path)
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
    except OSError as exc:
        raise LabCliError(
            f"Failed reading OS identity assertion from {socket_path}: {exc}"
        ) from exc

    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        raise LabCliError(f"Empty response from identity socket {socket_path}")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LabCliError(
            f"Malformed JSON identity assertion from {socket_path}: {exc}"
        ) from exc
    if not isinstance(payload, dict) or not payload.get("proof") or not payload.get("node_id"):
        raise LabCliError(f"Incomplete OS identity assertion from {socket_path}")
    return payload


def fetch_munge_assertion(
    *,
    node_id: Optional[str] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Acquire a Route-1 MUNGE credential via `munge -n` (no shell invocation)."""
    try:
        proc = subprocess.run(
            ["munge", "-n"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise LabCliError(f"Unable to run munge: {exc}") from exc

    if proc.returncode != 0 or not proc.stdout.strip():
        err = proc.stderr.strip() or f"exit code {proc.returncode}"
        raise LabCliError(f"munge -n failed: {err}")

    uid: Optional[int] = None
    getuid = getattr(os, "getuid", None)
    if callable(getuid):
        uid = int(getuid())

    resolved_node = node_id or socket.gethostname().split(".")[0]
    return {
        "node_id": resolved_node,
        "local_username": getpass.getuser(),
        "uid": uid,
        "issued_at": datetime.now(timezone.utc).isoformat(),
        "nonce": secrets.token_hex(12),
        "proof": proc.stdout.strip(),
        "mechanism": "munge",
    }


def acquire_os_assertion(
    *,
    node_id: Optional[str] = None,
    socket_path: str = DEFAULT_PEERCRED_SOCKET,
) -> Dict[str, Any]:
    """Acquire an OS identity assertion via SO_PEERCRED socket or MUNGE fallback."""
    peercred_err: Optional[Exception] = None
    try:
        return fetch_peercred_assertion(socket_path)
    except LabCliError as exc:
        peercred_err = exc

    try:
        return fetch_munge_assertion(node_id=node_id)
    except LabCliError as munge_err:
        raise LabCliError(
            "Unable to acquire local OS identity assertion. "
            f"SO_PEERCRED: {peercred_err}. MUNGE: {munge_err}. "
            "Ensure the lab node agent is running on this workstation."
        ) from munge_err


AssertionProvider = Callable[[Optional[str]], Dict[str, Any]]


class LabApiClient:
    """Thin HTTP client targeting `/api/v1/*` on the Thin Helper Layer."""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        app: Optional[Any] = None,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = 15.0,
        config_dir: Optional[Path] = None,
    ) -> None:
        resolved_url = (
            base_url
            or os.environ.get("LABRACK_URL")
            or os.environ.get("LABGPU_URL")
            or load_saved_url(config_dir)
            or DEFAULT_API_URL
        )
        self.base_url = str(resolved_url).rstrip("/")
        self.token = token if token is not None else load_token(config_dir)
        self._owns_client = False

        if app is not None:
            from fastapi.testclient import TestClient

            self._client: httpx.Client = TestClient(app)
            self._owns_client = True
        else:
            self._client = httpx.Client(
                base_url=self.base_url,
                transport=transport,
                timeout=timeout,
            )
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "LabApiClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        json: Optional[Any] = None,
        params: Optional[Dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
    ) -> Any:
        headers: Dict[str, str] = {"Accept": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        try:
            response = self._client.request(
                method,
                path,
                json=json,
                params=params,
                headers=headers,
            )
        except httpx.RequestError as exc:
            raise LabHelperOfflineError(self.base_url, str(exc)) from exc

        if response.status_code >= 400:
            raise response_error(response)

        if response.status_code == 204 or not response.content:
            return {}
        return response.json()

    # ---- Read-only endpoints ----

    def get_health(self) -> Dict[str, Any]:
        return self.request("GET", "/api/v1/health")

    def get_fleet(self) -> Dict[str, Any]:
        return self.request("GET", "/api/v1/fleet")

    def get_node(self, node_id: str) -> Dict[str, Any]:
        return self.request("GET", f"/api/v1/nodes/{node_id}")

    def get_queue(
        self,
        *,
        node_id: Optional[str] = None,
        owner: Optional[str] = None,
        qos: Optional[str] = None,
        state: Optional[str] = None,
    ) -> Dict[str, Any]:
        params = {
            k: v
            for k, v in {
                "node_id": node_id,
                "owner": owner,
                "qos": qos,
                "state": state,
            }.items()
            if v is not None
        }
        return self.request("GET", "/api/v1/queue", params=params or None)

    def get_job_detail(self, node_id: str, job_id: str) -> Dict[str, Any]:
        return self.request("GET", f"/api/v1/jobs/{node_id}/{job_id}")

    # ---- Auth endpoints ----

    def get_auth_me(self) -> Dict[str, Any]:
        return self.request("GET", "/api/v1/auth/me")

    def mint_pairing_code(self, assertion: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("POST", "/api/v1/auth/pair/mint", json=assertion)

    def mint_token(
        self,
        scope: str,
        label: str,
        *,
        assertion: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"scope": scope, "label": label}
        if assertion is not None:
            payload["assertion"] = assertion
        return self.request("POST", "/api/v1/auth/tokens", json=payload)

    def list_tokens(self) -> Dict[str, Any]:
        return self.request("GET", "/api/v1/auth/tokens")

    def revoke_token(self, token_id: str) -> Dict[str, Any]:
        return self.request("DELETE", f"/api/v1/auth/tokens/{token_id}")

    # ---- Jobs & private history endpoints ----

    def submit_job(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("POST", "/api/v1/jobs", json=payload)

    def cancel_job(self, node_id: str, job_id: str) -> Dict[str, Any]:
        return self.request("DELETE", f"/api/v1/jobs/{node_id}/{job_id}")

    def get_my_jobs(self) -> Dict[str, Any]:
        return self.request("GET", "/api/v1/my/jobs")

    def get_my_history(self) -> Dict[str, Any]:
        return self.request("GET", "/api/v1/my/history")

    def rerun_template(
        self, template_id: str, overrides: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/api/v1/my/history/{template_id}/rerun",
            json=overrides,
        )

    # ---- Optional feature endpoints (Fairshare, Inbox) ----

    def get_fairshare_me(self) -> Dict[str, Any]:
        return self.request("GET", "/api/v1/fairshare/me")

    def get_inbox(self, *, include_dismissed: bool = False) -> Dict[str, Any]:
        params = {"include_dismissed": "true"} if include_dismissed else None
        return self.request("GET", "/api/v1/inbox", params=params)

    def mark_inbox_read(self, message_id: str) -> Dict[str, Any]:
        return self.request("POST", f"/api/v1/inbox/{message_id}/read")

    def snooze_inbox(self, message_id: str) -> Dict[str, Any]:
        return self.request("POST", f"/api/v1/inbox/{message_id}/snooze")

    def dismiss_inbox(self, message_id: str) -> Dict[str, Any]:
        return self.request("POST", f"/api/v1/inbox/{message_id}/dismiss")

    # ---- Admin request & usage observability endpoints ----

    def submit_priority_request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("POST", "/api/v1/requests/priority", json=payload)

    def get_admin_usage(
        self, *, days: int = 14, workload: str = "all"
    ) -> Dict[str, Any]:
        return self.request(
            "GET",
            "/api/v1/admin/usage",
            params={"days": int(days), "workload": workload},
        )

    def get_admin_usage_user(
        self, user_id: str, *, days: int = 14, workload: str = "all"
    ) -> Dict[str, Any]:
        return self.request(
            "GET",
            f"/api/v1/admin/usage/{user_id}",
            params={"days": int(days), "workload": workload},
        )

    def list_admin_users(self) -> Dict[str, Any]:
        return self.request("GET", "/api/v1/admin/users")

    def provision_admin_user(
        self,
        *,
        user_id: str,
        node_id: str,
        local_username: Optional[str] = None,
        display_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "user_id": user_id,
            "node_id": node_id,
        }
        if local_username:
            payload["local_username"] = local_username
        if display_name:
            payload["display_name"] = display_name
        return self.request("POST", "/api/v1/admin/users", json=payload)

    def disable_admin_user(self, user_id: str) -> Dict[str, Any]:
        return self.request("POST", f"/api/v1/admin/users/{user_id}/disable")

    # ---- Queue coordination & Unified Swap Handover endpoints ----

    def preview_swap_handover(self, swap_id: str) -> Dict[str, Any]:
        return self.request("GET", f"/api/v1/swaps/{swap_id}/handover-preview")

    def respond_swap(
        self,
        swap_id: str,
        *,
        decision: str,
        checkpoint_confirmed: bool = False,
        work_dir: Optional[str] = None,
        script_path: Optional[str] = None,
        command: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"decision": decision}
        if checkpoint_confirmed:
            payload["checkpoint_confirmed"] = True
        if work_dir is not None:
            payload["work_dir"] = work_dir
        if script_path is not None:
            payload["script_path"] = script_path
        if command is not None:
            payload["command"] = command
        return self.request(
            "POST",
            f"/api/v1/swaps/{swap_id}/respond",
            json=payload,
        )

    # ---- WeChat ClawBot 1-to-1 pairing endpoints ----

    def wechat_pair(self, *, wait: bool = False) -> Dict[str, Any]:
        return self.request("POST", "/api/v1/wechat/pair", json={"wait": wait})

    def wechat_status(self, *, poll: bool = True) -> Dict[str, Any]:
        params = None if poll else {"poll": "false"}
        return self.request("GET", "/api/v1/wechat/status", params=params)

    def wechat_unbind(self, *, user_id: Optional[str] = None) -> Dict[str, Any]:
        params = {"user_id": user_id} if user_id else None
        return self.request("DELETE", "/api/v1/wechat/binding", params=params)
