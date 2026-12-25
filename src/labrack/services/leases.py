"""Persistent lease requests and reviews. Slurm remains authoritative for jobs."""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from labrack.adapters.lease import SchedulerFailure, submission_rejected
from labrack.adapters.ports import AdapterError
from labrack.identity import IdentityResolver
from labrack.services.partition_defaults import (
    fetch_node_partition_defaults,
    is_gpu_shared_ram_mode,
)

_TERMINAL = {"expired", "released", "completed", "failed", "denied"}
_ENDS = {
    "TIMEOUT": "expired", "COMPLETED": "completed", "CANCELLED": "released",
    "FAILED": "failed", "NODE_FAIL": "failed", "OUT_OF_MEMORY": "failed",
    "BOOT_FAIL": "failed", "DEADLINE": "failed", "PREEMPTED": "failed",
}
# The helper runs one worker. Share locks across request and maintenance services.
_LOCKS = [threading.RLock() for _ in range(64)]
_KEY_LOCKS = [threading.Lock() for _ in range(64)]
_SCHEMA = """
CREATE TABLE IF NOT EXISTS lease_requests (
    id TEXT PRIMARY KEY, owner TEXT, node TEXT, active INTEGER, payload TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS lease_slot ON lease_requests(owner,node) WHERE active=1;
CREATE TABLE IF NOT EXISTS lease_receipts (
    key_hash TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, response TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lease_events (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL, delivered INTEGER DEFAULT 0
);
"""


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _persistent(r):
    # Readiness belongs to one observation, never to the durable lease.
    return {k: v for k, v in r.items() if k != "_ready_port"}


def _terms(r):
    return {k: r.get(k) for k in (
        "gpu_count", "duration_minutes", "earliest_start", "cpus", "mem_gb", "qos",
        "review_id", "review_kind", "total_minutes", "version", "state",
    )}


def _error(status, code, failure=None):
    return status, dict(
        status=status, error_code=code, command=getattr(failure, "command", None),
        exit_code=getattr(failure, "exit_code", None),
        raw_stderr=getattr(failure, "raw_stderr", None),
    )


class Rejected(Exception):
    def __init__(self, status, code):
        self.result = _error(status, code)


class LeaseService:
    def __init__(self, config, store, slurm, clock, *, identity=None):
        self.config, self.store, self.slurm, self.clock = config, store, slurm, clock
        self._identity = identity or IdentityResolver(config.users, store=store)
        self.db = store._conn
        self._wechat_push_hook = None
        with store._lock, self.db:
            self.db.executescript(_SCHEMA)
            self._resolve_reviews()

    def set_wechat_push_hook(self, hook):
        """Attach an optional active-window 1-to-1 WeChat ClawBot push hook."""
        self._wechat_push_hook = hook

    def _resolve_reviews(self, lease_id=None):
        # Also repair earlier cards on startup, without disturbing an open extension.
        self.db.execute(
            """
            UPDATE notifications AS n SET status='acted', acted_at=?
            FROM lease_requests AS l
            WHERE n.category='admin_request' AND n.status IN ('unread','read')
              AND json_extract(n.action_payload_json,'$.type')='lease.review_requested'
              AND l.id=json_extract(n.action_payload_json,'$.lease_id')
              AND json_extract(l.payload,'$.review_id') IS NOT
                  json_extract(n.action_payload_json,'$.data.review_id')
              AND (? IS NULL OR l.id=?)
            """, (_iso(self.clock()), lease_id, lease_id),
        )

    def review_history(self, recipient):
        """Project only the recipient's recent closed reviews and their outcomes."""
        with self.store._lock:
            rows = self.db.execute(
                """
                SELECT n.action_payload_json, l.owner, n.created_at,
                       json_extract(d.payload,'$.data.decision')
                FROM notifications n
                JOIN lease_requests l ON l.id=json_extract(n.action_payload_json,'$.lease_id')
                LEFT JOIN (
                    SELECT json_extract(payload,'$.data.review_id') AS review_id, payload
                    FROM lease_events WHERE json_extract(payload,'$.type')='lease.decided'
                    LIMIT -1
                ) d ON d.review_id=
                      json_extract(n.action_payload_json,'$.data.review_id')
                WHERE n.recipient_user_id=? AND n.category='admin_request'
                  AND json_extract(n.action_payload_json,'$.type')='lease.review_requested'
                  AND json_extract(l.payload,'$.review_id') IS NOT
                      json_extract(n.action_payload_json,'$.data.review_id')
                ORDER BY n.rowid DESC LIMIT 20
                """, (recipient,),
            ).fetchall()
        history = []
        for payload, owner, created, decision in rows:
            event = json.loads(payload)
            data = event["data"]
            requested = data["requested"]
            history.append(dict(
                review_id=data["review_id"], review_kind=data["review_kind"],
                owner_id=owner, node_id=event["node_id"], requested_at=created,
                gpu_count=requested["gpu_count"], cpus=requested["cpus"],
                minutes=requested.get("total_minutes") or requested["duration_minutes"],
                outcome=decision or "closed",
            ))
        return history

    def _one(self, sql, args=()):
        with self.store._lock:
            return self.db.execute(sql, args).fetchone()

    def _load(self, lid):
        row = self._one("SELECT payload FROM lease_requests WHERE id=?", (lid,))
        return json.loads(row[0]) if row else None

    def _lock(self, owner, node):
        return _LOCKS[hash((owner, node)) % len(_LOCKS)]

    def _save(self, r):
        previous = self._load(r["lease_id"])
        self.db.execute(
            "INSERT INTO lease_requests VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE "
            "SET active=excluded.active,payload=excluded.payload",
            (r["lease_id"], r["owner_id"], r["node_id"], r["state"] not in _TERMINAL,
             json.dumps(_persistent(r))),
        )
        if previous and previous.get("review_id") and previous["review_id"] != r["review_id"]:
            self._resolve_reviews(r["lease_id"])

    def _intent(self, r):
        # Commit the slot before crossing the process boundary, even if the reply is lost.
        with self.store._lock, self.db:
            self._save(r)
            key, fingerprint = r["_intent_key"]
            pending = _error(503, "UNCERTAIN_OUTCOME")
            pending[1].update(lease_id=r["lease_id"], stale=True)
            self.db.execute("INSERT INTO lease_receipts VALUES(?,?,?)",
                            (key, fingerprint, json.dumps(pending)))

    def _event(self, r, kind, data, recipient=None, suffix=None):
        recipient = recipient or r["owner_id"]
        eid = _hash([r["lease_id"], recipient, kind, suffix or r["version"]])
        event = dict(
            event_id=eid, type="lease." + kind, recipient_id=recipient,
            occurred_at=_iso(self.clock()), data=data,
            **{k: r[k] for k in ("lease_id", "node_id", "job_id", "version")},
        )
        self.db.execute("INSERT OR IGNORE INTO lease_events(id,payload) VALUES(?,?)",
                        (eid, json.dumps(event)))

    def deliver(self):
        """Retry undelivered private cards without repeating scheduler operations."""
        to_push = []
        with self.store._lock, self.db:
            for eid, payload in self.db.execute(
                "SELECT id,payload FROM lease_events WHERE delivered=0"
            ).fetchall():
                event = json.loads(payload)
                kind = event["type"]
                category = {
                    "lease.review_requested": "admin_request",
                    "lease.expiring": "walltime_warning", "lease.idle": "idle_nudge",
                }.get(kind, "admin_decision")
                self.db.execute(
                    "INSERT OR IGNORE INTO notifications "
                    "(message_id,recipient_user_id,channel,category,title,body,"
                    "action_payload_json,status,created_at) VALUES(?,?,'inbox',?,?,?,?,'unread',?)",
                    (eid, event["recipient_id"], category, kind,
                     f"{event['node_id']} · {kind}", payload, event["occurred_at"]),
                )
                resolved_immediately = False
                if kind == "lease.review_requested":
                    current = self._load(event["lease_id"])
                    if not current or current.get("review_id") != event["data"]["review_id"]:
                        resolved_immediately = True
                        self.db.execute(
                            "UPDATE notifications SET status='acted', acted_at=? WHERE message_id=? AND status IN ('unread','read')",
                            (_iso(self.clock()), eid),
                        )
                self.db.execute("UPDATE lease_events SET delivered=1 WHERE id=?", (eid,))
                if not resolved_immediately and kind in {
                    "lease.started",
                    "lease.expiring",
                    "lease.idle",
                    "lease.review_requested",
                    "lease.decided",
                    "lease.adjusted",
                }:
                    to_push.append((eid, event["recipient_id"], category, kind, event))
        if self._wechat_push_hook is not None:
            for eid, recipient_id, category, kind, event in to_push:
                try:
                    self._wechat_push_hook(
                        recipient_id,
                        title=kind,
                        body=f"{event['node_id']} · {kind}",
                        deep_link=None,
                        category=category,
                        action_payload=event,
                        message_id=eid,
                    )
                except Exception:  # noqa: BLE001 - silent fallback to Inbox by contract
                    pass

    def _flush(self):
        try:
            self.deliver()
        except sqlite3.Error:
            pass  # The durable outbox remains pending for the next tick.

    def _audit(self, r, actor, channel, op, key, before, reason, result):
        status, body = result
        self.db.execute(
            "INSERT INTO audit_log(audit_id,actor_user_id,action,node_id,target_id,"
            "reason,details_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (uuid4().hex, actor, "lease_" + op, r["node_id"], r["lease_id"], reason,
             json.dumps(dict(
                 channel=channel, correlation=key, before=before, after=_terms(r),
                 job_id=r["job_id"], submitted_at=r["submitted_at"], tag=r["tag"],
                 owner_id=r["owner_id"], local_username=r["local_username"],
                 outcome=body.get("state", "error"), status=status, error_code=body.get("error_code"),
             )), _iso(self.clock())),
        )

    def _view(self, r, actor, admin):
        own = actor == r["owner_id"]
        data = {k: v for k, v in r.items() if not k.startswith("_") and k != "local_username"}
        actions = []
        if r["state"] not in _TERMINAL and not r["stale"]:
            if own and r["state"] != "releasing":
                actions.append("release")
            if r["review_id"] and admin:
                actions.append("decisions")
            if r["state"] == "running":
                if own and not r["review_id"]:
                    actions.append("extensions")
                if admin:
                    actions.append("adjustments")
        if own and r["state"] == "running":
            data.update(self._connection(r))
        return dict(data, actions=actions, cpu_only=r["gpu_count"] == 0,
                    cpu_cores=r["cpus"], ram_gb=r["mem_gb"])

    def _connection(self, r):
        port = r.get("_ready_port")
        live = r["state"] == "running" and not r["stale"]
        if live and r["jupyter"] and type(port) is int and 20000 <= port < 30000:
            return dict(ssh="ssh " + r["node_id"], jupyter_status="ready",
                        jupyter_url=f"http://localhost:{port}")
        return dict(ssh="ssh " + r["node_id"] if live else None,
                    jupyter_status="unavailable" if r["jupyter"] else "disabled",
                    jupyter_url=None)

    def _mapping(self, owner, node):
        return self._identity.local_username_for(owner, node)

    def _limits(self, r, duration):
        n = self.config.get_node(r["node_id"])
        policy = self.config.policy
        gpus = r["gpu_count"]
        shared_ram = False
        if gpus > 0:
            part_map = fetch_node_partition_defaults(self.slurm, n)
            shared_ram = is_gpu_shared_ram_mode(n, part_map)
            if shared_ram and r.get("mem_gb") is not None:
                raise Rejected(422, "SHARED_RAM_NO_MEM")
        cpus, mem = n.estimate_job_resources(gpu_count=gpus, cpus=r["cpus"], mem_gb=r["mem_gb"])
        maximum = getattr(policy, r["qos"] + "_qos_max_walltime_minutes")
        if not gpus:
            maximum = (
                n.cpu_partition_max_walltime_minutes
                if maximum is None
                else min(maximum, n.cpu_partition_max_walltime_minutes)
            )
        if (duration < 1 or (maximum is not None and duration > maximum) or not 0 <= gpus <= n.gpu_count
                or cpus > (n.allocatable_cpus if gpus else n.resolved_cpu_partition_max_cpus)
                or (not shared_ram and mem > (n.allocatable_mem_gb if gpus else n.resolved_cpu_partition_max_mem_gb))):
            raise Rejected(422, "LIMIT_EXCEEDED")
        r["partition"] = n.partition if gpus else n.cpu_partition
        r["shared_ram_mode"] = shared_ram

    def _new(self, actor, body, channel):
        node = body["node_id"]
        user = self._mapping(actor, node)
        if not user:
            raise Rejected(403, "NOT_OWNER")
        count, minutes = body.get("gpu_count", 0), body["duration_minutes"]
        review = count > 1 or minutes > 120
        lid = uuid4().hex
        r = dict(
            lease_id=lid, tag="labrack:lease:" + lid, owner_id=actor, node_id=node,
            local_username=user, version=1, state="awaiting_approval" if review else "submitting",
            gpu_count=count, duration_minutes=minutes, qos="priority" if review else "dev",
            cpus=body.get("cpus"), mem_gb=body.get("mem_gb"), jupyter=body.get("jupyter", False),
            reason=body.get("reason"), _channel=channel, stale=False, job_id=None,
            submitted_at=None, started_at=None, ends_at=None, wait_reason=None,
            earliest_start=_iso(datetime.fromisoformat(body["earliest_start"]))
            if "earliest_start" in body else _iso(self.clock()),
            review_id=uuid4().hex if review else None, review_kind="create" if review else None,
        )
        self._limits(r, minutes)
        if review and not r["reason"]:
            raise Rejected(422, "REASON_REQUIRED")
        return r

    def _close(self, r):
        r.update(review_id=None, review_kind=None)
        r.pop("total_minutes", None)
        r.pop("review_reason", None)

    def _observe(self, r, obs):
        if not isinstance(obs, dict) or any(obs.get(k) != r[k] for k in (
            "lease_id", "node_id", "local_username", "tag"
        )):
            raise AdapterError("Unknown allocation")
        timestamp = datetime.fromisoformat(obs["submitted_at"])
        if not timestamp.tzinfo or not str(obs["job_id"]).isdecimal():
            raise AdapterError("Missing binding evidence")
        submitted = _iso(timestamp)
        if r["job_id"] and (r["job_id"] != obs["job_id"] or r["submitted_at"] != submitted):
            raise AdapterError("Allocation identity changed")
        state = obs["state"]
        if r["state"] == "releasing" and "_cancel_from" in r:
            # Only a verified live binding can restore an undelivered release.
            r["state"] = r.pop("_cancel_from")
        if state in _ENDS:
            r.update(state=_ENDS[state], wait_reason=None)
            self._close(r)
            r.pop("_update", None)
        elif state in {"PENDING", "RUNNING"}:
            if state == "PENDING" and r["state"] == "running":
                raise AdapterError("Inconsistent scheduler state")
            if r["state"] != "releasing":
                r["state"] = "running" if state == "RUNNING" else "queued"
            if state == "RUNNING":
                start = datetime.fromisoformat(obs["started_at"])
                duration = obs["duration_minutes"]
                if duration == r.get("_update"):
                    r.pop("_update")
                    self._close(r)
                r.update(started_at=_iso(start), duration_minutes=duration, wait_reason=None,
                         ends_at=_iso(start + timedelta(minutes=duration)))
            else:
                future = datetime.fromisoformat(r["earliest_start"]) > self.clock()
                r["wait_reason"] = "future_start" if future else obs.get("wait_reason")
        else:
            raise AdapterError("Unknown scheduler state")
        r.pop("_ready_port", None)
        if state == "RUNNING" and r["jupyter"] and obs.get("jupyter_port") is not None:
            r["_ready_port"] = obs["jupyter_port"]
        held = state == "PENDING" and obs.get("wait_reason") in {"JobHeldUser", "JobHeldAdmin"}
        r.update(job_id=obs["job_id"], submitted_at=submitted,
                 stale="_update" in r or held or r["state"] == "releasing")

    def _refresh(self, r):
        if r["state"] in _TERMINAL or r["state"] == "awaiting_approval":
            return
        old = r.copy()
        try:
            if self._mapping(r["owner_id"], r["node_id"]) != r["local_username"]:
                raise AdapterError("Mapping changed")
            self._observe(r, self.slurm.lease_observe(r))
        except (AdapterError, OSError, ValueError, TypeError, KeyError):
            r.clear()
            r.update(old, stale=True)
        changed = any(old.get(k) != r.get(k) for k in ("state", "duration_minutes", "job_id"))
        if changed:
            r["version"] += 1
        if _persistent(r) != _persistent(old):
            with self.store._lock, self.db:
                self._save(r)
                if changed:
                    self._events(old, r, {})
                    self._audit(r, "scheduler", "scheduler", "reconcile", None,
                                _terms(old), None, (200, r))

    def _events(self, old, r, body):
        if r["review_id"] and r["review_id"] != old.get("review_id"):
            for user in self._identity.list_admins():
                self._event(r, "review_requested", dict(
                    review_id=r["review_id"], review_kind=r["review_kind"], owner_id=r["owner_id"],
                    requested=_terms(r), reason=r.get("review_reason", r["reason"]),
                    actions=["decisions"],
                ), user.user_id)
        if body.get("decision"):
            self._event(r, "decided", dict(review_id=old["review_id"], decision=body["decision"],
                        reason=body.get("reason"), effective=_terms(r)))
        if r["state"] in _TERMINAL - {"denied"}:
            self._event(r, r["state"], dict(outcome=r["state"], actions=[]))
        elif r["state"] == "running":
            if old.get("_cancel_from", old.get("state")) != "running":
                self._event(r, "started", dict(**self._connection(r), ends_at=r["ends_at"],
                                               actions=["release"]))
            elif old["duration_minutes"] != r["duration_minutes"]:
                self._event(r, "adjusted", dict(total_minutes=r["duration_minutes"],
                                                ends_at=r["ends_at"], actions=["release"]))

    def _submit(self, r):
        if r["_channel"] in {"web", "agent"} and not self.config.policy.allow_web_submit:
            raise Rejected(403, "SUBMISSION_DISABLED")
        r.update(state="submitting", earliest_start=_iso(max(
            self.clock(), datetime.fromisoformat(r["earliest_start"])
        )))
        self._intent(r)
        self._observe(r, self.slurm.lease_submit(r))
        if r["stale"]:
            raise AdapterError("Unconfirmed scheduler promotion")

    def _update(self, r, total):
        self._limits(r, total)
        end = datetime.fromisoformat(r["started_at"]) + timedelta(minutes=total)
        if total == r["duration_minutes"] or end <= self.clock():
            raise Rejected(422, "LIMIT_EXCEEDED")
        r["_update"] = total
        self._intent(r)
        self.slurm.lease_update(r, total)
        self._observe(r, self.slurm.lease_observe(r))
        if r["stale"]:
            raise AdapterError("Awaiting time change confirmation")

    def _apply(self, r, op, b):
        if op == "create":
            if r["state"] == "submitting":
                self._submit(r)
            return
        if op not in {"decisions", "adjustments", "release", "extensions"}:
            raise Rejected(422, "INVALID_REQUEST")
        if r["state"] in _TERMINAL or r["state"] == "releasing":
            raise Rejected(409, "INVALID_STATE")
        if r["stale"]:
            raise Rejected(503, "STALE_ALLOCATION")
        if r["version"] != b["expected_version"]:
            raise Rejected(409, "STALE_VERSION")
        r["version"] += 1
        if op == "release":
            self._close(r)
            if r["state"] == "awaiting_approval":
                r["state"] = "released"
            else:
                r["_cancel_from"] = r["state"]
                r["state"] = "releasing"
                self._intent(r)
                # Clear proof of non-delivery durably before crossing the adapter.
                previous = r.pop("_cancel_from")
                with self.store._lock, self.db:
                    self._save(r)
                try:
                    self.slurm.lease_cancel(r)
                except AdapterError as exc:
                    if isinstance(exc, SchedulerFailure) and (
                        exc.error_code == "CANCEL_NOT_SENT" or exc.command in {"squeue", "sacct"}
                    ):
                        r["_cancel_from"] = previous
                        raise
                    # Expiry can win between the version check and the command.
                    observed = self.slurm.lease_observe(r)
                    if not observed or observed["state"] not in _ENDS:
                        raise
                    self._observe(r, observed)
                else:
                    self._observe(r, self.slurm.lease_observe(r))
            return
        if op == "decisions":
            if not r["review_id"] or r["review_id"] != b["review_id"]:
                raise Rejected(409, "REVIEW_CLOSED")
            create = r["review_kind"] == "create"
            if b["decision"] not in {"approve", "deny"}:
                raise Rejected(422, "INVALID_REQUEST")
            if b["decision"] == "deny":
                if not b.get("reason"):
                    raise Rejected(422, "REASON_REQUIRED")
                self._close(r)
                if create:
                    r["state"] = "denied"
                return
            grant = b.get("grant", {})
            if create:
                if set(grant) - {"duration_minutes", "gpu_count", "earliest_start"}:
                    raise Rejected(422, "INVALID_GRANT")
                r.update(grant)
                self._limits(r, r["duration_minutes"])
                self._close(r)
                self._submit(r)
            else:
                if set(grant) - {"total_minutes"}:
                    raise Rejected(422, "INVALID_GRANT")
                total = grant.get("total_minutes", r["total_minutes"])
                if total <= r["duration_minutes"]:
                    raise Rejected(422, "LIMIT_EXCEEDED")
                self._update(r, total)
            return
        if r["state"] != "running":
            raise Rejected(409, "INVALID_STATE")
        total = b["total_minutes"]
        if op == "adjustments" and not b.get("reason"):
            raise Rejected(422, "REASON_REQUIRED")
        if op == "extensions":
            if r["review_id"]:
                raise Rejected(409, "REVIEW_OPEN")
            node = self.config.get_node(r["node_id"])
            ext_max = self.config.policy.priority_qos_max_walltime_minutes
            if (total <= r["duration_minutes"]
                    or (ext_max is not None and total > ext_max)
                    or (not r["gpu_count"] and total > node.cpu_partition_max_walltime_minutes)):
                raise Rejected(422, "LIMIT_EXCEEDED")
            try:
                review = total > 120 or r["gpu_count"] > 1 or self.slurm.lease_contested(r) is not False
            except (AdapterError, OSError):
                review = True
            if review:
                if not b.get("reason"):
                    raise Rejected(422, "REASON_REQUIRED")
                r.update(review_id=uuid4().hex, review_kind="extension", total_minutes=total,
                         review_reason=b["reason"])
                return
        self._update(r, total)

    def execute(self, actor, admin, operation, lease_id, body, key, channel="cli"):
        try:
            # A create key can race across different node slots. Always lock key first.
            guard = _KEY_LOCKS[hash((actor, operation, lease_id, key)) % len(_KEY_LOCKS)]
            with guard if key else nullcontext():
                return self._execute(actor, admin, operation, lease_id, body, key, channel)
        except Rejected as exc:
            return exc.result
        finally:
            self._flush()

    def _execute(self, actor, admin, op, lid, body, key, channel):
        user = self._identity.get_user(actor)
        if not user:
            return _error(403, "NOT_OWNER")
        if op == "create" and channel in {"web", "agent"} and not self.config.policy.allow_web_submit:
            return _error(403, "SUBMISSION_DISABLED")
        admin = admin and user.is_admin and channel != "agent"
        if op in {"decisions", "adjustments"} and not admin:
            return _error(403, "ADMIN_REQUIRED")
        if op == "list":
            with self.store._lock:
                ids = self.db.execute("SELECT id FROM lease_requests WHERE owner=? OR ? ORDER BY rowid DESC",
                                      (actor, int(admin))).fetchall()
            return 200, {"leases": [
                self._execute(actor, admin, "get", row[0], {}, None, channel)[1] for row in ids
            ]}
        target = self._load(lid) if lid else None
        if lid and not target:
            historical = self._one(
                "SELECT requester_user_id FROM admin_requests WHERE kind='reservation' "
                "AND (request_id=? OR created_reservation_name=?)", (lid, lid)
            )
            if not historical:
                historical = self._one(
                    "SELECT actor_user_id FROM audit_log WHERE (audit_id=? OR target_id=?) "
                    "AND action LIKE '%reservation%'", (lid, lid)
                )
            if historical and (admin or historical[0] == actor):
                return _error(409, "HISTORICAL_READ_ONLY")
            return _error(404, "LEASE_NOT_FOUND")
        if target and target["owner_id"] != actor and not (admin and op in {"get", "decisions", "adjustments"}):
            with self.store._lock, self.db:
                denial = _error(403, "NOT_OWNER")
                cid = _hash([actor, op, lid, key])
                if key and not self._one("SELECT 1 FROM lease_receipts WHERE key_hash=?", (cid,)):
                    self._audit(target, actor, channel, op, cid, _terms(target), None, denial)
                    self.db.execute("INSERT INTO lease_receipts VALUES(?,?,?)",
                                    (cid, _hash(body), json.dumps(denial)))
            return denial
        owner, node = (target["owner_id"], target["node_id"]) if target else (actor, body["node_id"])
        with self._lock(owner, node):
            r = self._load(lid) if lid else None
            if op == "get":
                self._refresh(r)
                return 200, self._view(r, actor, admin)
            if not key:
                return _error(422, "KEY_REQUIRED")
            if not self._mapping(owner, node) or (r and self._mapping(owner, node) != r["local_username"]):
                return _error(403, "NOT_OWNER")
            correlation = _hash([actor, op, lid, key])
            fingerprint = _hash(body)
            receipt = self._one("SELECT fingerprint,response FROM lease_receipts WHERE key_hash=?",
                                (correlation,))
            if receipt:
                if fingerprint != receipt[0]:
                    return _error(409, "KEY_REUSED")
                status, response = json.loads(receipt[1])
                if response.get("jupyter_url"):
                    # Preserve the outcome but refresh transient connection details.
                    current = self._load(response["lease_id"])
                    self._refresh(current)
                    response.update(self._connection(current))
                return status, response
            if not lid:
                active = self._one("SELECT id FROM lease_requests WHERE owner=? AND node=? AND active=1",
                                   (owner, node))
                if active:
                    previous = self._load(active[0])
                    self._refresh(previous)
                    if previous["state"] not in _TERMINAL:
                        conflict = _error(409, "LEASE_EXISTS")
                        with self.store._lock, self.db:
                            self.db.execute("INSERT INTO lease_receipts VALUES(?,?,?)",
                                            (correlation, fingerprint, json.dumps(conflict)))
                        return conflict
                r = self._new(actor, body, channel)
            else:
                self._refresh(r)
            old = r.copy() if lid else {}
            r["_intent_key"] = (correlation, fingerprint)
            try:
                self._apply(r, op, body)
                pending = r["review_id"] or r["state"] in {"submitting", "queued", "releasing"}
                result = (202 if pending else 200, self._view(r, actor, admin))
            except Rejected as exc:
                r = old or r
                result = exc.result
            except SchedulerFailure as exc:
                result = _error(exc.status, exc.error_code, exc)
                if r["state"] == "submitting" and exc.command in {"sbatch", "labrack-allocate"}:
                    if submission_rejected(exc):
                        r.update(state="failed")
                    else:
                        r["stale"] = True
                        result = _error(503, "UNCERTAIN_OUTCOME", exc)
                        result[1].update(lease_id=r["lease_id"], stale=True)
                elif r["state"] == "releasing" or exc.command in {"squeue", "sacct"}:
                    r["stale"] = True
                    result[1].update(lease_id=r["lease_id"], stale=True)
                else:
                    r = old or r
            except sqlite3.IntegrityError:
                return _error(409, "LEASE_EXISTS")
            except (AdapterError, OSError, KeyError, ValueError, TypeError):
                r["stale"] = True
                result = _error(503, "UNCERTAIN_OUTCOME")
                result[1].update(lease_id=r["lease_id"], stale=True)
            with self.store._lock, self.db:
                if result[0] < 400 or r.get("stale") or r["state"] == "failed" or old:
                    self._save(r)
                if result[0] < 400:
                    self._events(old, r, body)
                elif r["state"] == "failed" and not old.get("state") == "failed":
                    self._event(r, "failed", dict(outcome="failed", actions=[]))
                self._audit(r, actor, channel, op, correlation, _terms(old), body.get("reason"), result)
                self.db.execute("INSERT OR REPLACE INTO lease_receipts VALUES(?,?,?)",
                                (correlation, fingerprint, json.dumps(result)))
            return result

    def emergency_cancel(self, lease_id, node_id, job_id):
        r = self._load(lease_id)
        if not r:
            raise AdapterError("Missing lease")
        with self._lock(r["owner_id"], node_id):
            r = self._load(lease_id)
            self._refresh(r)
            if (r["node_id"] != node_id or r["job_id"] != job_id or r["stale"]
                    or r["state"] not in {"queued", "running"}):
                raise AdapterError("Invalid emergency target")
            self.slurm.lease_cancel(r)
            self._refresh(r)

    def _record_idle(self, r, now, detached, zero_compute):
        short = r["duration_minutes"] <= 120
        last = datetime.fromisoformat(r["_sample"]) if "_sample" in r else None
        if last is None or not 0 < (now - last).total_seconds() <= self.config.policy.telemetry_staleness_seconds:
            r.pop("_idle", None)
        if zero_compute is not True or r["stale"] or (short and detached is not True):
            r.pop("_idle", None)
        else:
            r.setdefault("_idle", _iso(now))
        r["_sample"] = _iso(now)
        with self.store._lock, self.db:
            self._save(r)
            if "_idle" in r and now < datetime.fromisoformat(r["ends_at"]):
                minutes = int((now - datetime.fromisoformat(r["_idle"])).total_seconds() / 60)
                if minutes >= (30 if short else 360):
                    self._event(r, "idle", dict(idle_minutes=minutes, detached=detached,
                                               actions=["release"]), suffix=r["_idle"])

    def sample_idle(self, lease_id, *, job_id, submitted_at, detached, zero_compute):
        """Consume a bound runtime sample. Missing telemetry breaks continuity."""
        r = self._load(lease_id)
        if not r:
            return
        with self._lock(r["owner_id"], r["node_id"]):
            r = self._load(lease_id)
            if (r["state"] != "running" or r["job_id"] != job_id
                    or r["submitted_at"] != submitted_at):
                return
            self._record_idle(r, self.clock(), detached, zero_compute)
        self._flush()

    def _sample_activity(self, r):
        """Compare successive samples from the same live allocation and cgroup."""
        observe = getattr(self.slurm, "lease_activity", None)
        started = self.clock()
        evidence = None
        if observe and r["state"] == "running" and not r["stale"]:
            try:
                obs = observe(r)
                if (obs and obs["state"] == "RUNNING" and all(obs[k] == r[k] for k in (
                    "node_id", "lease_id", "local_username", "tag", "job_id",
                )) and _iso(datetime.fromisoformat(obs["submitted_at"])) == r["submitted_at"]):
                    sample = obs["activity"]
                    if (type(sample["cpu_usec"]) is int and sample["cpu_usec"] >= 0
                            and isinstance(sample["cgroup"], str) and sample["cgroup"]
                            and type(sample["detached"]) is bool and type(sample["gpu_zero"]) is bool):
                        evidence = sample
            except (AdapterError, OSError, KeyError, ValueError, TypeError):
                pass

        now = self.clock()
        max_gap = self.config.policy.telemetry_staleness_seconds
        if not 0 <= (now - started).total_seconds() <= max_gap:
            evidence = None
        previous = r.pop("_activity", None)
        if evidence is None:
            changed = previous is not None or "_idle" in r or "_sample" in r
            r.pop("_idle", None)
            r.pop("_sample", None)
            if changed:
                with self.store._lock, self.db:
                    self._save(r)
            return

        zero_compute = bool(previous and evidence["gpu_zero"] and previous["gpu_zero"]
                            and previous["cgroup"] == evidence["cgroup"]
                            and previous["cpu_usec"] == evidence["cpu_usec"])
        detached = bool(previous and previous["detached"] and evidence["detached"])
        r["_activity"] = evidence
        self._record_idle(r, now, detached, zero_compute)

    def tick(self):
        with self.store._lock:
            active = self.db.execute("SELECT id,owner,node FROM lease_requests WHERE active=1").fetchall()
        for lid, owner, node in active:
            with self._lock(owner, node):
                r = self._load(lid)
                self._refresh(r)
                self._sample_activity(r)
                if r["state"] == "running" and not r["stale"]:
                    remaining = (datetime.fromisoformat(r["ends_at"]) - self.clock()).total_seconds() / 60
                    thresholds = (15,) if r["duration_minutes"] <= 120 else (1440, 120, 30)
                    due = [t for t in thresholds if 0 < remaining <= t <= r["duration_minutes"]]
                    if due:
                        threshold = min(due)
                        with self.store._lock, self.db:
                            self._event(r, "expiring", dict(remaining_minutes=threshold,
                                        ends_at=r["ends_at"], actions=["release"]),
                                        suffix=[r["ends_at"], threshold])
        self._flush()
