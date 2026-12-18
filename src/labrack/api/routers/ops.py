"""Proposal-only administrator API. Human review is a separate authentication path."""

import hmac
import os
from dataclasses import asdict
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from labrack.api.deps import require_admin, require_authenticated
from labrack.api.routers.leases import Adjustment, Decision
from labrack.schemas.admin import AdminDecisionRequest
from labrack.services.auth import AuthContext

from labrack.ops_apply import FILES, OUTCOMES, canonical, digest, receipt
from labrack.services.ops import SERVICES, node_call

router = APIRouter(prefix="/ops", tags=["administrator proposals"])


def require_operator(auth: AuthContext = Depends(require_authenticated)):
    if auth.scope != "admin_agent" or not auth.is_admin:
        raise HTTPException(403, "Dedicated administrator agent required")
    return auth


Operator = Annotated[AuthContext, Depends(require_operator)]
Human = Annotated[AuthContext, Depends(require_admin)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Probe(Strict):
    node_id: str
    target: str


class Proposal(Strict):
    node_id: str
    action: Literal["approve", "decline", "decisions", "adjustments", "drain", "resume",
                    "config", "reload-slurm", "restart-service", "reapply-gpu-perms", "rollback"]
    target: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")
    arguments: dict = Field(default_factory=dict)


class Review(Strict):
    payload_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    decision: Literal["approve", "reject"]


def audit(state, actor, event, node=None, target="ops", **details):
    state.store.append_audit_log(
        audit_id=uuid4().hex, actor_user_id=actor, action="ops_" + event,
        node_id=node, target_id=target, details={"via": "admin_agent", **details},
    )


@router.get("/overview")
def overview(request: Request, auth: Operator):
    state = request.app.state
    actor = auth.user.user_id
    audit(state, actor, "overview")
    inbox = state.admin_service.get_admin_inbox(actor)
    status, leases = state.lease_service.execute(actor, True, "list", None, {}, None)
    if status != 200:
        raise HTTPException(503, "Lease reviews unavailable")
    return {
        "nodes": [{"node_id": n.node_id, "slurm_state": n.slurm_state,
                   "running_count": len(n.running_jobs)} for n in inbox.drain_previews],
        "requests": [r.model_dump(include={"request_id", "node_id", "kind", "job_id",
                     "requested_walltime_minutes", "requested_qos"}) for r in inbox.requests
                     if r.status == "pending" and r.kind in {"priority", "walltime"}],
        "leases": [{k: row.get(k) for k in ("lease_id", "node_id", "version", "review_id",
                    "state", "total_minutes")} for row in leases["leases"]],
        "audit": [{"action": r.action, "node_id": r.node_id, "created_at": r.created_at}
                  for r in state.store.list_audit_log(limit=50)],
    }


@router.post("/diagnostics")
def diagnostics(probe: Probe, request: Request, auth: Operator):
    if probe.target not in FILES | SERVICES:
        raise HTTPException(422, "Unsupported diagnostic target")
    state = request.app.state
    audit(state, auth.user.user_id, "diagnostic", probe.node_id, probe.target)
    return node_call(state, probe.node_id, "inspect", {"target": probe.target})


def inverse_change(state, p):
    original = state.store.get_proposal(p.target, "consumed")
    if not original or original["payload"]["action"] != "config" or (
        original["payload"]["node_id"] != p.node_id
    ):
        raise HTTPException(409, "Unknown config backup")
    result = read_receipt(state, original)
    if result["outcome"] != "applied" or result["backup_id"] != p.target:
        raise HTTPException(409, "No verified backup")
    prior = original["payload"]
    args = prior["arguments"]
    return dict(prior, arguments={"before": args["after"], "after": args["before"]})


def snapshot(state, actor, p):
    if not state.config.get_node(p.node_id):
        raise HTTPException(404, "Unknown node")
    if p.action in {"decisions", "adjustments"}:
        model = Decision if p.action == "decisions" else Adjustment
        try:
            terms = model.model_validate(p.arguments)
            if terms.model_dump(mode="json", exclude_unset=True) != p.arguments:
                raise ValueError("Noncanonical lease terms")
        except ValueError:
            raise HTTPException(422, "Invalid lease terms") from None
        code, data = state.lease_service.execute(actor, True, "get", p.target, {}, None)
        if code != 200 or data.get("node_id") != p.node_id or (
            data.get("version") != p.arguments["expected_version"]
        ):
            raise HTTPException(409, "Lease changed")
        return {k: data.get(k) for k in ("version", "state", "review_id", "total_minutes")}
    if p.action == "config":
        if p.target not in FILES or set(p.arguments) != {"before", "after"}:
            raise HTTPException(422, "Expected one exact line replacement")
        return node_call(state, p.node_id, "preview", p.model_dump())
    if p.arguments:
        raise HTTPException(422, "Unexpected arguments")
    if p.action == "rollback":
        inverse = inverse_change(state, p)
        preview = node_call(state, p.node_id, "preview", inverse)
        prior = state.store.get_proposal(p.target, "consumed")["before"]
        if (preview["file"] != prior["file"] or preview["source_sha256"] != prior["candidate_sha256"]
                or preview["candidate_sha256"] != prior["source_sha256"]):
            raise HTTPException(409, "Backup no longer matches current state")
        return preview
    if p.action in {"approve", "decline"}:
        row = state.store.get_admin_request(p.target)
        if (not row or row.kind not in {"priority", "walltime"} or
                row.node_id != p.node_id or row.status != "pending"):
            raise HTTPException(409, "Request unavailable")
        return {k: str(v) for k, v in asdict(row).items()
                if k in {"kind", "job_id", "requested_qos", "requested_walltime_minutes",
                         "created_at", "requester_user_id"}}
    if p.action in {"drain", "resume"}:
        if p.target != p.node_id:
            raise HTTPException(422, "Node mismatch")
        inbox = state.admin_service.get_admin_inbox(actor)
        node = next(n for n in inbox.drain_previews if n.node_id == p.node_id)
        if node.slurm_state.lower() in {"unreachable", "unknown", "offline"}:
            raise HTTPException(503, "Cannot verify node state")
        return {"state": node.slurm_state, "running": sorted(j.job_id for j in node.running_jobs)}
    return node_call(state, p.node_id, "preview", p.model_dump())


@router.post("/proposals")
def propose(p: Proposal, request: Request, auth: Operator):
    state = request.app.state
    actor = auth.user.user_id
    pid = uuid4().hex
    before = snapshot(state, actor, p)
    body = dict(proposal_id=pid, proposer=actor, token_id=auth.token_id,
                exp=int(state.clock().timestamp()) + 1800, payload=p.model_dump(), before=before)
    body["payload_sha256"] = digest(body)
    audit(state, actor, "propose", p.node_id, pid, payload_sha256=body["payload_sha256"],
          operation=p.action, target_name=p.target)
    state.store.save_proposal(body)

    return {"proposal_id": pid, "payload_sha256": body["payload_sha256"], "exp": body["exp"]}


@router.get("/proposals")
def pending(request: Request, auth: Human):
    state = request.app.state
    return {"proposals": [{k: v for k, v in b.items() if k != "token_id"}
                          for b in state.store.pending_proposals()
                          if b["exp"] > state.clock().timestamp()]}


def signing_key(node):
    key = os.environ.get("LABRACK_OPS_SIGNING_KEY_" + node, "")
    if len(key) < 32:
        raise HTTPException(503, "Node signing key unavailable")
    return key


def read_receipt(state, body, response=None):
    node = body["payload"]["node_id"]
    pid = body["proposal_id"]
    actor = state.store.proposal_approval(pid)
    if not actor:
        raise HTTPException(409, "No recorded approval")
    if response is None:
        response = node_call(state, node, "receipt", {"proposal_id": pid})
    data = response.get("result", {})
    outcome = data.get("outcome")
    backup = data.get("backup_id")
    if outcome not in OUTCOMES or backup not in {None, pid}:
        raise HTTPException(503, "Invalid operation receipt")
    expected = receipt(dict(body, node_id=node, approver=actor), signing_key(node), outcome, backup)
    if data != expected["result"] or not hmac.compare_digest(
        expected["signature"], response.get("signature", "")
    ):
        raise HTTPException(503, "Unverified operation receipt")
    return data


@router.get("/proposals/{pid}/receipt")
def reconcile(pid: str, request: Request, auth: Human):
    state = request.app.state
    body = state.store.get_proposal(pid, "consumed")
    if not body or body["payload"]["action"] not in {
        "config", "rollback", "restart-service", "reload-slurm", "reapply-gpu-perms"
    }:
        raise HTTPException(404, "No node operation")
    result = read_receipt(state, body)
    audit(state, auth.user.user_id, "reconciled", result["node_id"], pid,
          proposer=body["proposer"], approver=result["approver"], outcome=result["outcome"],
          backup_id=result["backup_id"], payload_sha256=body["payload_sha256"],
          file=body["before"].get("file"), diff=body["before"].get("diff"))
    return result


def execute(state, actor, p, body):
    service = state.admin_service
    pid = body["proposal_id"]
    if p.action in {"approve", "decline"}:
        decide = service.approve_request if p.action == "approve" else service.decline_request
        decide(actor, p.target, decision=AdminDecisionRequest(note=p.reason))
    elif p.action == "drain":
        service.drain_node(actor, p.node_id, p.reason)
    elif p.action == "resume":
        service.resume_node(actor, p.node_id)
    elif p.action in {"decisions", "adjustments"}:
        code, _ = state.lease_service.execute(actor, True, p.action, p.target,
                                             p.arguments, pid, channel="admin_agent_confirmed")
        if code >= 300:
            raise HTTPException(code, "Lease action failed")
    else:
        key = signing_key(p.node_id)
        grant = dict(proposal_id=pid, node_id=p.node_id, target=p.target,
                     payload_sha256=body["payload_sha256"], approver=actor,
                     exp=min(body["exp"], int(state.clock().timestamp()) + 60))
        signature = hmac.digest(key.encode(), canonical(grant), "sha256").hex()
        envelope = dict(grant=grant, signature=signature, body=body)
        if p.action == "rollback":
            envelope["inverse"] = inverse_change(state, p)["arguments"]
        result = node_call(state, p.node_id, "apply", envelope)
        return read_receipt(state, body, result)
    return {"outcome": "applied"}


@router.post("/proposals/{pid}/review")
def review(pid: str, review: Review, request: Request, auth: Human):
    state = request.app.state
    actor = auth.user.user_id
    store = state.store
    body = next((b for b in store.pending_proposals() if b["proposal_id"] == pid), None)
    if not body or body["exp"] <= state.clock().timestamp():
        raise HTTPException(409, "Unknown, expired or consumed proposal")
    unsigned = {k: v for k, v in body.items() if k != "payload_sha256"}
    if digest(unsigned) != review.payload_sha256 or body["payload_sha256"] != review.payload_sha256:
        raise HTTPException(409, "Proposal digest mismatch")
    p = Proposal.model_validate(body["payload"])
    details = dict(proposer=body["proposer"], approver=actor, operation=p.action,
                   payload_sha256=review.payload_sha256, target_name=p.target,
                   file=body["before"].get("file"), diff=body["before"].get("diff"))
    if review.decision == "reject":
        if not store.claim_proposal(pid, "rejected"):
            raise HTTPException(409, "Already consumed")

        audit(state, actor, "rejected", p.node_id, pid, **details)
        return {"status": "rejected"}
    if snapshot(state, actor, p) != body["before"]:
        raise HTTPException(409, "Target changed since proposal")
    token = store.get_auth_token_by_id(body["token_id"])
    now = state.clock()
    if (not token or token.user_id != body["proposer"] or token.scope != "admin_agent"
            or token.revoked_at or (token.expires_at and token.expires_at <= now)
            or not state.identity.is_admin(token.user_id) or not state.identity.is_admin(actor)
            or body["exp"] <= now.timestamp()):
        raise HTTPException(403, "Authorization changed")
    if not store.claim_proposal(pid, "consumed"):
        raise HTTPException(409, "Already consumed")

    audit(state, actor, "approved", p.node_id, pid, **details)
    try:
        result = execute(state, actor, p, body)
    except Exception:
        audit(state, actor, "unknown", p.node_id, pid, **details,
              potential_backup_id=pid if p.action in {"config", "rollback"} else None)
        if p.action in {"approve", "decline", "decisions", "adjustments", "drain", "resume"}:
            raise HTTPException(503, "Outcome unknown. Inspect the original request, lease or "
                                "node and the administrator audit log. Do not replay.") from None
        raise HTTPException(503, "Outcome unknown. Reconcile the receipt without retrying.") from None
    outcome = result["outcome"]
    audit(state, actor, outcome, p.node_id, pid, **details, backup_id=result.get("backup_id"))
    if outcome != "applied":
        raise HTTPException(503, {"outcome": outcome, "backup_id": result.get("backup_id")})
    return {"status": outcome, "backup_id": result.get("backup_id")}
