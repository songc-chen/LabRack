"""Owner-scoped interactive lease endpoints shared by Web, CLI and agents."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from labrack.api.deps import require_user
from labrack.services.auth import AuthContext


def _error(status: int, code: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "status": status,
            "error_code": code,
            "command": None,
            "exit_code": None,
            "raw_stderr": None,
        },
    )


class LeaseRoute(APIRoute):
    """Keep framework validation and credential errors in the lease envelope."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                return _error(422, "INVALID_REQUEST")
            except HTTPException as exc:
                if exc.status_code == 401:
                    return _error(401, "UNAUTHORIZED")
                if exc.status_code == 403 and exc.detail == "ADMIN_REQUIRED":
                    return _error(403, "ADMIN_REQUIRED")
                raise

        return handle


router = APIRouter(prefix="/leases", tags=["leases"], route_class=LeaseRoute)
Positive = Annotated[int, Field(gt=0)]
Count = Annotated[int, Field(ge=0)]
Text = Annotated[str, Field(min_length=1)]
Caller = Annotated[AuthContext, Depends(require_user)]


def _require_lease_admin(auth: AuthContext = Depends(require_user)) -> AuthContext:
    if auth.scope not in {"web", "cli"}:
        raise HTTPException(status_code=403, detail="ADMIN_REQUIRED")
    return auth


AdminCaller = Annotated[AuthContext, Depends(_require_lease_admin)]
Key = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^\S+$")]


class Input(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    @model_validator(mode="after")
    def reject_explicit_null(self):
        if any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Omit unchanged fields")
        return self


class Terms(Input):
    gpu_count: Count | None = None
    duration_minutes: Positive | None = None
    earliest_start: Text | None = None

    @field_validator("earliest_start")
    @classmethod
    def require_offset(cls, value: str | None) -> str:
        if value is None or datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("Specify a UTC offset")
        return value


class Create(Terms):
    node_id: Text
    duration_minutes: Positive
    cpu_only: bool = False
    cpus: Positive | None = Field(default=None, validation_alias=AliasChoices("cpus", "cpu_cores"))
    mem_gb: float | None = Field(default=None, gt=0, validation_alias=AliasChoices("mem_gb", "ram_gb"))
    jupyter: bool = True
    reason: Text | None = None

    @model_validator(mode="after")
    def check_resource_mode(self):
        if self.cpu_only == bool(self.gpu_count):
            raise ValueError("Select CPU only or a positive GPU count")
        return self


class Versioned(Input):
    expected_version: Positive


class Extension(Versioned):
    additional_minutes: Positive | None = None
    total_minutes: Positive | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def check_extension_amount(self):
        if (self.additional_minutes is None) == (self.total_minutes is None):
            raise ValueError("Specify exactly one of additional_minutes or total_minutes")
        return self


class Adjustment(Versioned):
    total_minutes: Positive
    reason: Text


class Recovery(Versioned):
    reason: Text
    resolution: Literal["auto", "rebind", "reopen"] = "auto"


class ExtensionGrant(Input):
    total_minutes: Positive


class Decision(Versioned):
    review_id: Text
    decision: Literal["approve", "deny"]
    reason: Text | None = None
    grant: Terms | ExtensionGrant | None = None

    @model_validator(mode="after")
    def check_denial(self):
        if self.decision == "deny" and (not self.reason or self.grant is not None):
            raise ValueError("Denial requires a reason and cannot include a grant")
        return self


def _execute(
    request: Request,
    auth: AuthContext,
    operation: str,
    lease_id: str | None = None,
    payload: Input | None = None,
    key: str | None = None,
) -> JSONResponse:
    state = request.app.state
    admin = auth.is_admin and auth.scope != "agent"
    if operation in {"decisions", "adjustments", "recover"} and not admin:
        return _error(403, "ADMIN_REQUIRED")
    if (
        operation == "create"
        and auth.scope in {"web", "agent"}
        and not state.config.policy.allow_web_submit
    ):
        return _error(403, "SUBMISSION_DISABLED")
    if payload is not None and len(request.headers.getlist("idempotency-key")) != 1:
        return _error(422, "INVALID_REQUEST")
    status, response = state.lease_service.execute(
        auth.user.user_id,
        admin,
        operation,
        lease_id,
        payload.model_dump(mode="json", exclude_unset=True) if payload else {},
        key,
        channel=auth.scope,
    )
    return JSONResponse(response, status_code=status)


@router.get("")
def list_leases(request: Request, auth: Caller):
    return _execute(request, auth, "list")


@router.get("/{lease_id}")
def get_lease(request: Request, auth: Caller, lease_id: str):
    return _execute(request, auth, "get", lease_id)


@router.post("")
def create_lease(request: Request, auth: Caller, key: Key, payload: Create):
    return _execute(request, auth, "create", payload=payload, key=key)


@router.post("/{lease_id}/decisions")
def decide(request: Request, auth: AdminCaller, key: Key, lease_id: str, payload: Decision):
    return _execute(request, auth, "decisions", lease_id, payload, key)


@router.post("/{lease_id}/extensions")
def extend(request: Request, auth: Caller, key: Key, lease_id: str, payload: Extension):
    return _execute(request, auth, "extensions", lease_id, payload, key)


@router.post("/{lease_id}/adjustments")
def adjust(request: Request, auth: AdminCaller, key: Key, lease_id: str, payload: Adjustment):
    return _execute(request, auth, "adjustments", lease_id, payload, key)


@router.post("/{lease_id}/release")
def release(request: Request, auth: Caller, key: Key, lease_id: str, payload: Versioned):
    return _execute(request, auth, "release", lease_id, payload, key)


@router.post("/{lease_id}/recover")
def recover(request: Request, auth: AdminCaller, key: Key, lease_id: str, payload: Recovery):
    return _execute(request, auth, "recover", lease_id, payload, key)
