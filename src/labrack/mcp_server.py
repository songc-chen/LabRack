"""Optional thin stdio MCP wrapper delegating 100% to the Thin Helper HTTP API (#10).

IMPORTANT: ``mcp`` is imported lazily inside ``serve()`` so base installs and
Seam 1 test suites run cleanly without the optional ``mcp`` package installed.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import os
from typing import Any, Dict, Optional, Union
from urllib.parse import quote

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
    client: Optional[AgentHttpClient] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[AgentTransport] = None,
    app: Optional[Any] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    resolved_token = _resolve_token(token)

    if isinstance(client, LabApiClient):
        result = client.request(method, path, json=json_body)
        return result if isinstance(result, dict) else {"result": result}

    if isinstance(client, httpx.Client):
        headers: Dict[str, str] = {"Accept": "application/json"}
        if resolved_token and "authorization" not in {
            k.lower() for k in client.headers.keys()
        }:
            headers["Authorization"] = f"Bearer {resolved_token}"
        try:
            response = client.request(
                method,
                path,
                json=json_body,
                headers=headers,
            )
        except httpx.RequestError as exc:
            raise LabApiError(
                0, f"Unable to reach Lab GPU helper at {client.base_url}: {exc}"
            ) from exc
        return _parse_response(response)

    if isinstance(client, httpx.AsyncClient):
        headers = {"Accept": "application/json"}
        if resolved_token and "authorization" not in {
            k.lower() for k in client.headers.keys()
        }:
            headers["Authorization"] = f"Bearer {resolved_token}"

        async def _send_existing() -> httpx.Response:
            return await client.request(
                method,
                path,
                json=json_body,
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
        result = api.request(method, path, json=json_body)
        return result if isinstance(result, dict) else {"result": result}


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
