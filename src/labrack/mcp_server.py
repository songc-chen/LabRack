"""Optional thin stdio MCP wrapper delegating 100% to the Thin Helper HTTP API (#10).

IMPORTANT: ``mcp`` is imported lazily inside ``serve()`` so base installs and
Seam 1 test suites run cleanly without the optional ``mcp`` package installed.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import os
from typing import Any, Dict, List, Literal, Optional, Union
from urllib.parse import quote
from uuid import uuid4

import httpx

from labrack.client import (
    DEFAULT_API_URL,
    LabApiClient,
    LabApiError,
    response_error,
    load_cli_config,
    load_mcp_config,
    load_mcp_token,
)

AgentHttpClient = Union[LabApiClient, httpx.Client, httpx.AsyncClient]
AgentTransport = Union[httpx.BaseTransport, httpx.AsyncBaseTransport]


def _resolve_base_url(base_url: Optional[str]) -> str:
    if base_url:
        return base_url.rstrip("/")
    env_url = os.environ.get("LABRACK_URL") or os.environ.get("LABGPU_URL")
    if env_url:
        return env_url.rstrip("/")
    mcp_url = load_mcp_config().get("url")
    if isinstance(mcp_url, str) and mcp_url.strip():
        return mcp_url.strip().rstrip("/")
    cfg_url = load_cli_config().get("url")
    if isinstance(cfg_url, str) and cfg_url.strip():
        return cfg_url.strip().rstrip("/")
    return DEFAULT_API_URL


def _resolve_token(token: Optional[str]) -> Optional[str]:
    if token is not None:
        cleaned = token.strip()
        return cleaned or None
    return load_mcp_token()


def _run_coro(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _parse_response(response: httpx.Response) -> Dict[str, Any]:
    if response.status_code >= 400:
        raise response_error(response)

    if response.status_code == 204 or not response.content:
        return {}
    data = response.json()
    return data if isinstance(data, dict) else {"result": data}


def _request_agent_api(
    method: str,
    path: str,
    *,
    json_body: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    resolved_token = _resolve_token(token)

    if isinstance(client, LabApiClient):
        result = client.request(
            method,
            path,
            json=json_body,
            params=params,
            idempotency_key=idempotency_key,
        )
        return result if isinstance(result, dict) else {"result": result}

    if isinstance(client, httpx.Client):
        headers: Dict[str, str] = {"Accept": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if resolved_token and "authorization" not in {
            k.lower() for k in client.headers.keys()
        }:
            headers["Authorization"] = f"Bearer {resolved_token}"
        try:
            response = client.request(
                method,
                path,
                json=json_body,
                params=params,
                headers=headers,
            )
        except httpx.RequestError as exc:
            raise LabApiError(
                0, f"Unable to reach Lab GPU helper at {client.base_url}: {exc}"
            ) from exc
        return _parse_response(response)

    if isinstance(client, httpx.AsyncClient):
        headers = {"Accept": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if resolved_token and "authorization" not in {
            k.lower() for k in client.headers.keys()
        }:
            headers["Authorization"] = f"Bearer {resolved_token}"

        async def _send_existing() -> httpx.Response:
            return await client.request(
                method,
                path,
                json=json_body,
                params=params,
                headers=headers,
            )

        try:
            response = _run_coro(_send_existing())
        except httpx.RequestError as exc:
            raise LabApiError(
                0, f"Unable to reach Lab GPU helper at {client.base_url}: {exc}"
            ) from exc
        return _parse_response(response)

    resolved_url = _resolve_base_url(base_url)

    if isinstance(transport, httpx.AsyncBaseTransport):
        headers = {"Accept": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if resolved_token:
            headers["Authorization"] = f"Bearer {resolved_token}"

        async def _send_async() -> httpx.Response:
            async with httpx.AsyncClient(
                base_url=resolved_url,
                transport=transport,
                timeout=timeout,
            ) as async_client:
                return await async_client.request(
                    method,
                    path,
                    json=json_body,
                    params=params,
                    headers=headers,
                )

        try:
            response = _run_coro(_send_async())
        except httpx.RequestError as exc:
            raise LabApiError(
                0, f"Unable to reach Lab GPU helper at {resolved_url}: {exc}"
            ) from exc
        return _parse_response(response)

    sync_transport = transport if isinstance(transport, httpx.BaseTransport) else None
    with LabApiClient(
        base_url=resolved_url,
        token=resolved_token,
        app=app,
        transport=sync_transport,
        timeout=timeout,
    ) as api:
        result = api.request(
            method,
            path,
            json=json_body,
            params=params,
            idempotency_key=idempotency_key,
        )
        return result if isinstance(result, dict) else {"result": result}


def _require_non_empty(value: Optional[str], field_name: str) -> str:
    if value is None or not value.strip():
        raise LabApiError(422, f"{field_name} is required.")
    return value.strip()


def _fleet_status(
    *,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    return _request_agent_api(
        "GET",
        "/api/v1/agent/status",
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def _explain_job(
    node_id: str,
    job_id: str,
    *,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    safe_node = quote(node_id, safe="")
    safe_job = quote(job_id, safe="")
    return _request_agent_api(
        "GET",
        f"/api/v1/agent/explain/{safe_node}/{safe_job}",
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def _submit_job(
    node_id: str,
    work_dir: str,
    *,
    command: Optional[str] = None,
    script_path: Optional[str] = None,
    gpu_count: Optional[int] = None,
    qos: str = "normal",
    cpus: Optional[int] = None,
    mem_gb: Optional[float] = None,
    min_vram_gb: Optional[float] = None,
    walltime_minutes: Optional[int] = None,
    partition: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    if walltime_minutes is None:
        raise LabApiError(422, "Choose walltime_minutes before submitting a job.")
    if gpu_count is None and not partition:
        raise LabApiError(422, "Choose gpu_count or the CPU partition before submitting a job.")
    payload: Dict[str, Any] = {
        "node_id": node_id,
        "work_dir": work_dir,
        "qos": qos,
    }
    optional_fields = {
        "gpu_count": gpu_count,
        "command": command,
        "script_path": script_path,
        "cpus": cpus,
        "mem_gb": mem_gb,
        "min_vram_gb": min_vram_gb,
        "walltime_minutes": walltime_minutes,
        "partition": partition,
    }
    for key, value in optional_fields.items():
        if value is not None:
            payload[key] = value

    return _request_agent_api(
        "POST",
        "/api/v1/agent/jobs",
        json_body=payload,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def _cancel_job(
    node_id: str,
    job_id: str,
    *,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    safe_node = quote(node_id, safe="")
    safe_job = quote(job_id, safe="")
    return _request_agent_api(
        "DELETE",
        f"/api/v1/agent/jobs/{safe_node}/{safe_job}",
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def _manage_lease(
    action: Literal["list", "get", "create", "extend", "release"],
    *,
    lease_id: Optional[str] = None,
    node_id: Optional[str] = None,
    duration_minutes: Optional[int] = None,
    gpu_count: Optional[int] = None,
    cpu_only: bool = False,
    cpus: Optional[int] = None,
    mem_gb: Optional[float] = None,
    earliest_start: Optional[str] = None,
    jupyter: bool = True,
    expected_version: Optional[int] = None,
    total_minutes: Optional[int] = None,
    reason: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    opts: Dict[str, Any] = dict(
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )
    if action == "list":
        return _request_agent_api("GET", "/api/v1/leases", **opts)

    if action == "get":
        safe_id = quote(_require_non_empty(lease_id, "lease_id"), safe="")
        return _request_agent_api("GET", f"/api/v1/leases/{safe_id}", **opts)

    if action == "create":
        resolved_node = _require_non_empty(node_id, "node_id")
        if duration_minutes is None:
            raise LabApiError(422, "duration_minutes is required to create a lease.")
        payload: Dict[str, Any] = {
            "node_id": resolved_node,
            "duration_minutes": duration_minutes,
            "jupyter": jupyter,
        }
        if cpu_only:
            payload["cpu_only"] = True
        if gpu_count is not None:
            payload["gpu_count"] = gpu_count
        for key, value in (
            ("cpus", cpus),
            ("mem_gb", mem_gb),
            ("earliest_start", earliest_start),
            ("reason", reason),
        ):
            if value is not None:
                payload[key] = value
        resolved_key = (idempotency_key or "").strip() or f"mcp-lease-create-{uuid4().hex}"
        return _request_agent_api(
            "POST",
            "/api/v1/leases",
            json_body=payload,
            idempotency_key=resolved_key,
            **opts,
        )

    if action == "extend":
        safe_id = quote(_require_non_empty(lease_id, "lease_id"), safe="")
        if expected_version is None:
            raise LabApiError(422, "expected_version is required to extend a lease.")
        if total_minutes is None:
            raise LabApiError(422, "total_minutes is required to extend a lease.")
        payload = {
            "expected_version": expected_version,
            "total_minutes": total_minutes,
        }
        if reason is not None:
            payload["reason"] = reason
        resolved_key = (idempotency_key or "").strip() or f"mcp-lease-extend-{uuid4().hex}"
        return _request_agent_api(
            "POST",
            f"/api/v1/leases/{safe_id}/extensions",
            json_body=payload,
            idempotency_key=resolved_key,
            **opts,
        )

    if action == "release":
        safe_id = quote(_require_non_empty(lease_id, "lease_id"), safe="")
        if expected_version is None:
            raise LabApiError(422, "expected_version is required to release a lease.")
        resolved_key = (idempotency_key or "").strip() or f"mcp-lease-release-{uuid4().hex}"
        return _request_agent_api(
            "POST",
            f"/api/v1/leases/{safe_id}/release",
            json_body={"expected_version": expected_version},
            idempotency_key=resolved_key,
            **opts,
        )

    raise LabApiError(
        422,
        f"Unsupported lease action {action!r}; choose list, get, create, extend, or release.",
    )


def _request_approval(
    node_id: str,
    job_id: str,
    reason: str,
    *,
    request_kind: Literal["priority", "walltime"] = "priority",
    requested_walltime_minutes: Optional[int] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    if request_kind not in {"priority", "walltime"}:
        raise LabApiError(
            422,
            f"Unsupported request_kind {request_kind!r}; choose 'priority' or 'walltime'.",
        )
    resolved_node = _require_non_empty(node_id, "node_id")
    resolved_job = _require_non_empty(job_id, "job_id")
    resolved_reason = _require_non_empty(reason, "reason")
    if request_kind == "walltime" and requested_walltime_minutes is None:
        raise LabApiError(
            422,
            "requested_walltime_minutes is required for walltime approval requests.",
        )

    payload: Dict[str, Any] = {
        "node_id": resolved_node,
        "job_id": resolved_job,
        "reason": resolved_reason,
        "requested_qos": "priority" if request_kind == "priority" else None,
    }
    if requested_walltime_minutes is not None:
        payload["requested_walltime_minutes"] = requested_walltime_minutes

    return _request_agent_api(
        "POST",
        "/api/v1/requests/priority",
        json_body=payload,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def _job_history(
    *,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    return _request_agent_api(
        "GET",
        "/api/v1/my/history",
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def _rerun_job(
    template_id: str,
    *,
    node_id: Optional[str] = None,
    qos: Optional[str] = None,
    gpu_count: Optional[int] = None,
    cpus: Optional[int] = None,
    mem_gb: Optional[float] = None,
    min_vram_gb: Optional[float] = None,
    walltime_minutes: Optional[int] = None,
    work_dir: Optional[str] = None,
    script_path: Optional[str] = None,
    command: Optional[str] = None,
    partition: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    safe_tpl = quote(_require_non_empty(template_id, "template_id"), safe="")
    overrides: Dict[str, Any] = {}
    for key, value in (
        ("node_id", node_id),
        ("qos", qos),
        ("gpu_count", gpu_count),
        ("cpus", cpus),
        ("mem_gb", mem_gb),
        ("min_vram_gb", min_vram_gb),
        ("walltime_minutes", walltime_minutes),
        ("work_dir", work_dir),
        ("script_path", script_path),
        ("command", command),
        ("partition", partition),
    ):
        if value is not None:
            overrides[key] = value
    return _request_agent_api(
        "POST",
        f"/api/v1/my/history/{safe_tpl}/rerun",
        json_body=overrides or None,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def _manage_inbox(
    action: Literal["list", "read", "snooze", "dismiss"],
    *,
    message_id: Optional[str] = None,
    include_dismissed: bool = False,
    snooze_minutes: Optional[int] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    opts: Dict[str, Any] = dict(
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )
    if action == "list":
        params = {"include_dismissed": "true"} if include_dismissed else None
        return _request_agent_api("GET", "/api/v1/inbox", params=params, **opts)

    if action == "read":
        safe_id = quote(_require_non_empty(message_id, "message_id"), safe="")
        return _request_agent_api("POST", f"/api/v1/inbox/{safe_id}/read", **opts)

    if action == "snooze":
        safe_id = quote(_require_non_empty(message_id, "message_id"), safe="")
        body = {"minutes": snooze_minutes} if snooze_minutes is not None else None
        return _request_agent_api(
            "POST", f"/api/v1/inbox/{safe_id}/snooze", json_body=body, **opts
        )

    if action == "dismiss":
        safe_id = quote(_require_non_empty(message_id, "message_id"), safe="")
        return _request_agent_api("POST", f"/api/v1/inbox/{safe_id}/dismiss", **opts)

    raise LabApiError(
        422,
        f"Unsupported inbox action {action!r}; choose list, read, snooze, or dismiss.",
    )


def _notification_prefs(
    action: Literal["get", "update"] = "get",
    *,
    inbox_enabled: Optional[bool] = None,
    enabled_channels: Optional[
        List[Literal["inbox", "wecom", "wxpusher", "email"]]
    ] = None,
    wecom_user_id: Optional[str] = None,
    wxpusher_uid: Optional[str] = None,
    email: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    opts: Dict[str, Any] = dict(
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )
    if action == "get":
        return _request_agent_api("GET", "/api/v1/me/notifications", **opts)

    if action == "update":
        payload: Dict[str, Any] = {}
        for key, value in (
            ("inbox_enabled", inbox_enabled),
            ("enabled_channels", enabled_channels),
            ("wecom_user_id", wecom_user_id),
            ("wxpusher_uid", wxpusher_uid),
            ("email", email),
        ):
            if value is not None:
                payload[key] = value
        return _request_agent_api(
            "PUT", "/api/v1/me/notifications", json_body=payload, **opts
        )

    raise LabApiError(
        422,
        f"Unsupported notification_prefs action {action!r}; choose 'get' or 'update'.",
    )


def _yield_job(
    node_id: str,
    job_id: str,
    *,
    undo: bool = False,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    safe_node = quote(_require_non_empty(node_id, "node_id"), safe="")
    safe_job = quote(_require_non_empty(job_id, "job_id"), safe="")
    return _request_agent_api(
        "POST",
        f"/api/v1/jobs/{safe_node}/{safe_job}/yield",
        json_body={"undo": undo},
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def _manage_swap(
    action: Literal["list", "preview", "create", "handover_preview", "respond"],
    *,
    node_id: Optional[str] = None,
    requester_job_id: Optional[str] = None,
    target_job_id: Optional[str] = None,
    swap_id: Optional[str] = None,
    reason_chip: Optional[str] = None,
    note: Optional[str] = None,
    decision: Optional[Literal["agree", "not_now", "yield_requeue"]] = None,
    checkpoint_confirmed: bool = False,
    work_dir: Optional[str] = None,
    script_path: Optional[str] = None,
    command: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    opts: Dict[str, Any] = dict(
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )
    if action == "list":
        return _request_agent_api("GET", "/api/v1/swaps", **opts)

    if action == "preview":
        payload: Dict[str, Any] = {
            "node_id": _require_non_empty(node_id, "node_id"),
            "requester_job_id": _require_non_empty(requester_job_id, "requester_job_id"),
            "target_job_id": _require_non_empty(target_job_id, "target_job_id"),
        }
        return _request_agent_api("POST", "/api/v1/swaps/preview", json_body=payload, **opts)

    if action == "create":
        payload = {
            "node_id": _require_non_empty(node_id, "node_id"),
            "requester_job_id": _require_non_empty(requester_job_id, "requester_job_id"),
            "target_job_id": _require_non_empty(target_job_id, "target_job_id"),
        }
        if reason_chip is not None:
            payload["reason_chip"] = reason_chip
        if note is not None:
            payload["note"] = note
        return _request_agent_api("POST", "/api/v1/swaps", json_body=payload, **opts)

    if action == "handover_preview":
        safe_id = quote(_require_non_empty(swap_id, "swap_id"), safe="")
        return _request_agent_api(
            "GET", f"/api/v1/swaps/{safe_id}/handover-preview", **opts
        )

    if action == "respond":
        safe_id = quote(_require_non_empty(swap_id, "swap_id"), safe="")
        if decision not in {"agree", "not_now", "yield_requeue"}:
            raise LabApiError(
                422,
                "decision must be 'agree', 'not_now', or 'yield_requeue'.",
            )
        payload = {"decision": decision}
        if checkpoint_confirmed:
            payload["checkpoint_confirmed"] = True
        for key, value in (
            ("work_dir", work_dir),
            ("script_path", script_path),
            ("command", command),
        ):
            if value is not None:
                payload[key] = value
        return _request_agent_api(
            "POST", f"/api/v1/swaps/{safe_id}/respond", json_body=payload, **opts
        )

    raise LabApiError(
        422,
        f"Unsupported swap action {action!r}; choose list, preview, create, handover_preview, or respond.",
    )


def _my_fairshare(
    *,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    return _request_agent_api(
        "GET",
        "/api/v1/fairshare/me",
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def fleet_status(
    *,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """Fetch unified multi-workstation GPU fleet status and the caller's own jobs."""
    return _fleet_status(
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def explain_job(
    node_id: str,
    job_id: str,
    *,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """Explain a job's plain-language state, wait reason, queue rank, and Fairshare context."""
    return _explain_job(
        node_id,
        job_id,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def submit_job(
    node_id: str,
    work_dir: str,
    *,
    command: Optional[str] = None,
    script_path: Optional[str] = None,
    gpu_count: Optional[int] = None,
    qos: str = "normal",
    cpus: Optional[int] = None,
    mem_gb: Optional[float] = None,
    min_vram_gb: Optional[float] = None,
    walltime_minutes: Optional[int] = None,
    partition: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """Submit a job via the Thin Helper API under the authenticated owner's Slurm quotas."""
    return _submit_job(
        node_id,
        work_dir,
        command=command,
        script_path=script_path,
        gpu_count=gpu_count,
        qos=qos,
        cpus=cpus,
        mem_gb=mem_gb,
        min_vram_gb=min_vram_gb,
        walltime_minutes=walltime_minutes,
        partition=partition,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def cancel_job(
    node_id: str,
    job_id: str,
    *,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """Cancel a pending or running job owned by the authenticated caller."""
    return _cancel_job(
        node_id,
        job_id,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def manage_lease(
    action: Literal["list", "get", "create", "extend", "release"],
    *,
    lease_id: Optional[str] = None,
    node_id: Optional[str] = None,
    duration_minutes: Optional[int] = None,
    gpu_count: Optional[int] = None,
    cpu_only: bool = False,
    cpus: Optional[int] = None,
    mem_gb: Optional[float] = None,
    earliest_start: Optional[str] = None,
    jupyter: bool = True,
    expected_version: Optional[int] = None,
    total_minutes: Optional[int] = None,
    reason: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """List, inspect, request, extend, or release your own Interactive Leases."""
    return _manage_lease(
        action,
        lease_id=lease_id,
        node_id=node_id,
        duration_minutes=duration_minutes,
        gpu_count=gpu_count,
        cpu_only=cpu_only,
        cpus=cpus,
        mem_gb=mem_gb,
        earliest_start=earliest_start,
        jupyter=jupyter,
        expected_version=expected_version,
        total_minutes=total_minutes,
        reason=reason,
        idempotency_key=idempotency_key,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def request_approval(
    node_id: str,
    job_id: str,
    reason: str,
    *,
    request_kind: Literal["priority", "walltime"] = "priority",
    requested_walltime_minutes: Optional[int] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """Submit a priority QOS or extended walltime approval request for your own job."""
    return _request_approval(
        node_id,
        job_id,
        reason,
        request_kind=request_kind,
        requested_walltime_minutes=requested_walltime_minutes,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def job_history(
    *,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """List your own private job templates and completed Slurm jobs."""
    return _job_history(
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def rerun_job(
    template_id: str,
    *,
    node_id: Optional[str] = None,
    qos: Optional[str] = None,
    gpu_count: Optional[int] = None,
    cpus: Optional[int] = None,
    mem_gb: Optional[float] = None,
    min_vram_gb: Optional[float] = None,
    walltime_minutes: Optional[int] = None,
    work_dir: Optional[str] = None,
    script_path: Optional[str] = None,
    command: Optional[str] = None,
    partition: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """Re-run one of your own saved job templates with optional parameter overrides."""
    return _rerun_job(
        template_id,
        node_id=node_id,
        qos=qos,
        gpu_count=gpu_count,
        cpus=cpus,
        mem_gb=mem_gb,
        min_vram_gb=min_vram_gb,
        walltime_minutes=walltime_minutes,
        work_dir=work_dir,
        script_path=script_path,
        command=command,
        partition=partition,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def manage_inbox(
    action: Literal["list", "read", "snooze", "dismiss"],
    *,
    message_id: Optional[str] = None,
    include_dismissed: bool = False,
    snooze_minutes: Optional[int] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """List, mark read, snooze, or dismiss your own 1-to-1 inbox notifications."""
    return _manage_inbox(
        action,
        message_id=message_id,
        include_dismissed=include_dismissed,
        snooze_minutes=snooze_minutes,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def notification_prefs(
    action: Literal["get", "update"] = "get",
    *,
    inbox_enabled: Optional[bool] = None,
    enabled_channels: Optional[
        List[Literal["inbox", "wecom", "wxpusher", "email"]]
    ] = None,
    wecom_user_id: Optional[str] = None,
    wxpusher_uid: Optional[str] = None,
    email: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """View or update your own 1-to-1 notification channel preferences."""
    return _notification_prefs(
        action,
        inbox_enabled=inbox_enabled,
        enabled_channels=enabled_channels,
        wecom_user_id=wecom_user_id,
        wxpusher_uid=wxpusher_uid,
        email=email,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def yield_job(
    node_id: str,
    job_id: str,
    *,
    undo: bool = False,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """Voluntarily yield (or undo yield on) one of your own pending batch jobs."""
    return _yield_job(
        node_id,
        job_id,
        undo=undo,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def manage_swap(
    action: Literal["list", "preview", "create", "handover_preview", "respond"],
    *,
    node_id: Optional[str] = None,
    requester_job_id: Optional[str] = None,
    target_job_id: Optional[str] = None,
    swap_id: Optional[str] = None,
    reason_chip: Optional[str] = None,
    note: Optional[str] = None,
    decision: Optional[Literal["agree", "not_now", "yield_requeue"]] = None,
    checkpoint_confirmed: bool = False,
    work_dir: Optional[str] = None,
    script_path: Optional[str] = None,
    command: Optional[str] = None,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """List, preview, request, or respond to peer queue swaps involving your jobs."""
    return _manage_swap(
        action,
        node_id=node_id,
        requester_job_id=requester_job_id,
        target_job_id=target_job_id,
        swap_id=swap_id,
        reason_chip=reason_chip,
        note=note,
        decision=decision,
        checkpoint_confirmed=checkpoint_confirmed,
        work_dir=work_dir,
        script_path=script_path,
        command=command,
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def my_fairshare(
    *,
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
) -> Dict[str, Any]:
    """Inspect your own cross-node decayed GPU usage and Fairshare Nice offset."""
    return _my_fairshare(
        client=client,
        base_url=base_url,
        token=token,
        transport=transport,
        app=app,
    )


def serve(
    *,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    mcp_transport: str = "stdio",
    client: Optional[AgentHttpClient] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
    run: bool = True,
) -> Any:
    """Create and optionally run the stdio FastMCP server delegating to the HTTP API."""
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("lab-gpu-helper")
    options = dict(client=client, base_url=base_url, token=token, transport=transport, app=app)
    try:
        identity = _request_agent_api("GET", "/api/v1/auth/me", **options)
    except LabApiError:
        identity = {}
    if identity.get("scope") == "admin_agent" and identity.get("is_admin") is True:
        from labrack.services.ops_tools import register

        register(mcp, lambda method, path, body=None: _request_agent_api(
            method, "/api/v1/ops/" + path, json_body=body, **options
        ))
        if run:
            mcp.run(transport=mcp_transport)
        return mcp

    @mcp.tool()
    def fleet_status() -> Dict[str, Any]:
        """Get unified GPU workstation availability and your active/queued jobs."""
        return _fleet_status(
            client=client,
            base_url=base_url,
            token=token,
            transport=transport,
            app=app,
        )

    @mcp.tool()
    def explain_job(node_id: str, job_id: str) -> Dict[str, Any]:
        """Get a plain-language wait/state and Fairshare explanation for a job."""
        return _explain_job(
            node_id,
            job_id,
            client=client,
            base_url=base_url,
            token=token,
            transport=transport,
            app=app,
        )

    @mcp.tool()
    def submit_job(
        node_id: str,
        work_dir: str,
        command: Optional[str] = None,
        script_path: Optional[str] = None,
        gpu_count: Optional[int] = None,
        qos: str = "normal",
        cpus: Optional[int] = None,
        mem_gb: Optional[float] = None,
        min_vram_gb: Optional[float] = None,
        walltime_minutes: Optional[int] = None,
        partition: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Submit a GPU job to a workstation under your own Slurm quotas."""
        return _submit_job(
            node_id,
            work_dir,
            command=command,
            script_path=script_path,
            gpu_count=gpu_count,
            qos=qos,
            cpus=cpus,
            mem_gb=mem_gb,
            min_vram_gb=min_vram_gb,
            walltime_minutes=walltime_minutes,
            partition=partition,
            client=client,
            base_url=base_url,
            token=token,
            transport=transport,
            app=app,
        )

    @mcp.tool()
    def cancel_job(node_id: str, job_id: str) -> Dict[str, Any]:
        """Cancel one of your own pending or running GPU jobs."""
        return _cancel_job(
            node_id,
            job_id,
            client=client,
            base_url=base_url,
            token=token,
            transport=transport,
            app=app,
        )

    @mcp.tool()
    def manage_lease(
        action: Literal["list", "get", "create", "extend", "release"],
        lease_id: Optional[str] = None,
        node_id: Optional[str] = None,
        duration_minutes: Optional[int] = None,
        gpu_count: Optional[int] = None,
        cpu_only: bool = False,
        cpus: Optional[int] = None,
        mem_gb: Optional[float] = None,
        earliest_start: Optional[str] = None,
        jupyter: bool = True,
        expected_version: Optional[int] = None,
        total_minutes: Optional[int] = None,
        reason: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List, inspect, request, extend, or release your own Interactive Leases.

        Up to one self-service `dev` lease and one reviewed `priority` lease may
        coexist per workstation (`dev` is admitted while `priority` awaits approval
        or waits in Slurm, and refused once `priority` is running). Always pass
        explicit `lease_id` and `expected_version` for get/extend/release.
        """
        return _manage_lease(
            action,
            lease_id=lease_id,
            node_id=node_id,
            duration_minutes=duration_minutes,
            gpu_count=gpu_count,
            cpu_only=cpu_only,
            cpus=cpus,
            mem_gb=mem_gb,
            earliest_start=earliest_start,
            jupyter=jupyter,
            expected_version=expected_version,
            total_minutes=total_minutes,
            reason=reason,
            idempotency_key=idempotency_key,
            **options,
        )

    @mcp.tool()
    def request_approval(
        node_id: str,
        job_id: str,
        reason: str,
        request_kind: Literal["priority", "walltime"] = "priority",
        requested_walltime_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Submit a priority QOS or extended walltime approval request for your own job."""
        return _request_approval(
            node_id,
            job_id,
            reason,
            request_kind=request_kind,
            requested_walltime_minutes=requested_walltime_minutes,
            **options,
        )

    @mcp.tool()
    def job_history() -> Dict[str, Any]:
        """List your own private job templates and completed Slurm jobs."""
        return _job_history(**options)

    @mcp.tool()
    def rerun_job(
        template_id: str,
        node_id: Optional[str] = None,
        qos: Optional[str] = None,
        gpu_count: Optional[int] = None,
        cpus: Optional[int] = None,
        mem_gb: Optional[float] = None,
        min_vram_gb: Optional[float] = None,
        walltime_minutes: Optional[int] = None,
        work_dir: Optional[str] = None,
        script_path: Optional[str] = None,
        command: Optional[str] = None,
        partition: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Re-run one of your own saved job templates with optional overrides."""
        return _rerun_job(
            template_id,
            node_id=node_id,
            qos=qos,
            gpu_count=gpu_count,
            cpus=cpus,
            mem_gb=mem_gb,
            min_vram_gb=min_vram_gb,
            walltime_minutes=walltime_minutes,
            work_dir=work_dir,
            script_path=script_path,
            command=command,
            partition=partition,
            **options,
        )

    @mcp.tool()
    def manage_inbox(
        action: Literal["list", "read", "snooze", "dismiss"],
        message_id: Optional[str] = None,
        include_dismissed: bool = False,
        snooze_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """List, mark read, snooze, or dismiss your own 1-to-1 inbox notifications."""
        return _manage_inbox(
            action,
            message_id=message_id,
            include_dismissed=include_dismissed,
            snooze_minutes=snooze_minutes,
            **options,
        )

    @mcp.tool()
    def notification_prefs(
        action: Literal["get", "update"] = "get",
        inbox_enabled: Optional[bool] = None,
        enabled_channels: Optional[
            List[Literal["inbox", "wecom", "wxpusher", "email"]]
        ] = None,
        wecom_user_id: Optional[str] = None,
        wxpusher_uid: Optional[str] = None,
        email: Optional[str] = None,
    ) -> Dict[str, Any]:
        """View or update your own 1-to-1 notification channel preferences."""
        return _notification_prefs(
            action,
            inbox_enabled=inbox_enabled,
            enabled_channels=enabled_channels,
            wecom_user_id=wecom_user_id,
            wxpusher_uid=wxpusher_uid,
            email=email,
            **options,
        )

    @mcp.tool()
    def yield_job(node_id: str, job_id: str, undo: bool = False) -> Dict[str, Any]:
        """Voluntarily yield (or undo yield on) one of your own pending batch jobs."""
        return _yield_job(node_id, job_id, undo=undo, **options)

    @mcp.tool()
    def manage_swap(
        action: Literal["list", "preview", "create", "handover_preview", "respond"],
        node_id: Optional[str] = None,
        requester_job_id: Optional[str] = None,
        target_job_id: Optional[str] = None,
        swap_id: Optional[str] = None,
        reason_chip: Optional[str] = None,
        note: Optional[str] = None,
        decision: Optional[Literal["agree", "not_now", "yield_requeue"]] = None,
        checkpoint_confirmed: bool = False,
        work_dir: Optional[str] = None,
        script_path: Optional[str] = None,
        command: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List, preview, request, or respond to peer queue swaps involving your jobs."""
        return _manage_swap(
            action,
            node_id=node_id,
            requester_job_id=requester_job_id,
            target_job_id=target_job_id,
            swap_id=swap_id,
            reason_chip=reason_chip,
            note=note,
            decision=decision,
            checkpoint_confirmed=checkpoint_confirmed,
            work_dir=work_dir,
            script_path=script_path,
            command=command,
            **options,
        )

    @mcp.tool()
    def my_fairshare() -> Dict[str, Any]:
        """Inspect your own cross-node decayed GPU usage and Fairshare Nice offset."""
        return _my_fairshare(**options)

    if run:
        sig = inspect.signature(mcp.run)
        if "transport" in sig.parameters:
            mcp.run(transport=mcp_transport)
        else:
            mcp.run()

    return mcp


def main() -> None:
    """Console entry points pass the return value to sys.exit on disconnect."""
    serve()


if __name__ == "__main__":
    main()
