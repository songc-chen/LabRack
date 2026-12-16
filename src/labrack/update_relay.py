"""Read-only transfer of update records. The root updater verifies signatures."""

import hmac
import json
import os
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from labrack.config import HelperConfig

_STATE = Path("/var/lib/labrack-update")
_NO_CACHE = {"Cache-Control": "no-store"}


def _record(name: str) -> dict | None:
    try:
        data = json.loads((_STATE / name).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        pass
    raise HTTPException(503, "Unreadable update record", headers=_NO_CACHE)


def agent_update() -> JSONResponse:
    return JSONResponse(_record("status.json"), headers=_NO_CACHE)


def _collect(config: HelperConfig) -> dict:
    records = {}
    with httpx.Client(timeout=2, trust_env=False) as client:
        for node in config.nodes:
            token = os.getenv(node.agent_token_env or "", "").strip()
            if not token or not node.agent_url:
                raise ValueError("Missing node agent settings")
            response = client.get(
                node.agent_url.rstrip("/") + "/internal/update",
                headers={"Authorization": f"Bearer {token}", "Cache-Control": "no-cache"},
            )
            response.raise_for_status()
            record = response.json()
            if record is not None and not isinstance(record, dict):
                raise ValueError("Invalid status record")
            records[node.node_id] = record
    if len(records) != 3 or "_target" in records:
        raise ValueError("Invalid update fleet")
    return records


def register_update_relay(app: FastAPI, config: HelperConfig) -> None:
    @app.get("/internal/update", include_in_schema=False)
    def relay(request: Request) -> JSONResponse:
        token = os.getenv("LABRACK_UPDATE_TOKEN", "").strip()
        if not token:
            raise HTTPException(404, headers=_NO_CACHE)
        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            presented.encode(), token.encode()
        ):
            raise HTTPException(401, headers=_NO_CACHE)
        try:
            records = _collect(config)
        except (httpx.HTTPError, ValueError, RecursionError) as exc:
            raise HTTPException(503, "Update fleet unavailable", headers=_NO_CACHE) from exc
        records["_target"] = _record("target.json")
        return JSONResponse(records, headers=_NO_CACHE)
