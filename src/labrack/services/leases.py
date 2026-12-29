"""Persistent lease requests and reviews. Slurm remains authoritative for jobs."""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from labrack.adapters.lease import (
    SchedulerFailure,
    parse_submission_refusal,
    submission_rejected,
)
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
    id TEXT PRIMARY KEY,
    owner TEXT,
    node TEXT,
    active INTEGER,
    payload TEXT NOT NULL,
    lease_class TEXT NOT NULL DEFAULT 'dev'
);
CREATE TABLE IF NOT EXISTS lease_receipts (
    key_hash TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, response TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lease_events (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL, delivered INTEGER DEFAULT 0
);
"""


def _lease_class(r) -> str:
    return "priority" if r.get("qos") == "priority" else "dev"


def migrate_lease_schema(db: sqlite3.Connection) -> None:
    """Idempotently migrate lease_requests to per-class uniqueness without losing history."""
    db.executescript(_SCHEMA)
    columns = {
        row[1] for row in db.execute("PRAGMA table_info(lease_requests)").fetchall()
    }
    if "lease_class" not in columns:
        db.execute(
            "ALTER TABLE lease_requests ADD COLUMN lease_class TEXT NOT NULL DEFAULT 'dev'"
        )
    db.execute(
        """
        UPDATE lease_requests
        SET lease_class = CASE
            WHEN json_extract(payload, '$.qos') = 'priority' THEN 'priority'
            ELSE 'dev'
        END
        WHERE lease_class IS NULL
           OR lease_class NOT IN ('dev', 'priority')
           OR (json_extract(payload, '$.qos') = 'priority' AND lease_class != 'priority')
        """
    )
    db.execute("DROP INDEX IF EXISTS lease_slot")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS lease_class_slot "
        "ON lease_requests(owner, node, lease_class) WHERE active=1"
    )


def downgrade_lease_slot_constraint(db: sqlite3.Connection) -> None:
    """Safely restore legacy single-slot uniqueness only if no overlapping active leases exist."""
    overlaps = db.execute(
        "SELECT owner, node, COUNT(*) FROM lease_requests "
        "WHERE active=1 GROUP BY owner, node HAVING COUNT(*) > 1"
    ).fetchall()
    if overlaps:
        pairs = ", ".join(f"{owner}@{node} ({count})" for owner, node, count in overlaps)
        raise RuntimeError(
            "Cannot restore single-slot lease constraint while overlapping active leases exist: "
            + pairs
        )
    db.execute("DROP INDEX IF EXISTS lease_class_slot")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS lease_slot "
        "ON lease_requests(owner, node) WHERE active=1"
    )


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
        "lease_class", "review_id", "review_kind", "total_minutes",
        "requested_additional_minutes", "version", "state",
    )}


def _requested_terms(r):
    return {k: r.get(k) for k in (
        "gpu_count", "duration_minutes", "earliest_start", "cpus", "mem_gb",
        "qos", "lease_class", "reason",
    )}


def _error(status, code, failure=None, **extra):
    body = dict(
        status=status, error_code=code, command=getattr(failure, "command", None),
        exit_code=getattr(failure, "exit_code", None),
        raw_stderr=getattr(failure, "raw_stderr", None),
    )
    body.update({k: v for k, v in extra.items() if v is not None})
    return status, body


class Rejected(Exception):
    def __init__(self, status, code, **extra):
        self.result = _error(status, code, **extra)


class LeaseService:
    def __init__(self, config, store, slurm, clock, *, identity=None):
        self.config, self.store, self.slurm, self.clock = config, store, slurm, clock
        self._identity = identity or IdentityResolver(config.users, store=store)
        self.db = store._conn
        self._wechat_push_hook = None
        with store._lock, self.db:
            migrate_lease_schema(self.db)
            self._resolve_reviews()

    def set_wechat_push_hook(self, hook):
        """Attach an optional active-window 1-to-1 WeChat ClawBot push hook."""
        self._wechat_push_hook = hook

    def _coexistence_enabled(self, node_id: str) -> bool:
        node = self.config.get_node(node_id)
        if node is not None and node.interactive_coexistence is not None:
            return bool(node.interactive_coexistence)
        checker = getattr(self.slurm, "supports_interactive_coexistence", None)
        if callable(checker):
            try:
                return bool(checker(node_id))
            except (AdapterError, OSError, ValueError, TypeError):
                return False
        return False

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
        if not row:
            return None
        data = json.loads(row[0])
        data.setdefault("lease_class", _lease_class(data))
        return data

    def _lock(self, owner, node):
        return _LOCKS[hash((owner, node)) % len(_LOCKS)]

    def _save(self, r):
        previous = self._load(r["lease_id"])
        r["lease_class"] = _lease_class(r)
        r.setdefault("created_at", _iso(self.clock()))
        r["updated_at"] = _iso(self.clock())
        self.db.execute(
            "INSERT INTO lease_requests(id,owner,node,active,payload,lease_class) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE "
            "SET active=excluded.active,payload=excluded.payload,lease_class=excluded.lease_class",
            (r["lease_id"], r["owner_id"], r["node_id"], r["state"] not in _TERMINAL,
             json.dumps(_persistent(r)), r["lease_class"]),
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

    @staticmethod
    def _event_body(event: dict) -> str:
        node_id = event["node_id"]
        kind = event["type"]
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if kind == "lease.failed":
            parts = [node_id]
            cid = data.get("conflict_job_id")
            cqos = data.get("conflict_qos")
            if cid:
                parts.append(f"Conflicting Job #{cid} ({cqos})" if cqos else f"Conflicting Job #{cid}")
            if data.get("refusal_reason"):
                parts.append(str(data["refusal_reason"]))
            if data.get("next_step"):
                parts.append(f"Next: {data['next_step']}")
            return " · ".join(parts) if len(parts) > 1 else f"{node_id} · {kind}"
        if kind == "lease.recovered":
            reason = data.get("reason")
            return f"{node_id} · Review reopened ({reason})" if reason else f"{node_id} · Review reopened"
        if kind == "lease.review_requested" and data.get("review_kind") == "extension":
            req = data.get("requested") if isinstance(data.get("requested"), dict) else {}
            cur = req.get("duration_minutes")
            tot = req.get("total_minutes")
            inc = req.get("requested_additional_minutes")
            if inc is None and isinstance(cur, int) and isinstance(tot, int) and tot > cur:
                inc = tot - cur
            parts = [node_id]
            if isinstance(inc, int) and isinstance(tot, int) and isinstance(cur, int):
                parts.append(f"+{inc}m ({cur}m -> {tot}m)")
            elif isinstance(tot, int):
                parts.append(f"total {tot}m")
            reason = data.get("reason")
            if isinstance(reason, str) and reason.strip():
                parts.append(reason.strip())
            return " · ".join(parts)
        return f"{node_id} · {kind}"

    def deliver(self):
        """Retry undelivered private cards without repeating scheduler operations."""
        to_push = []
        with self.store._lock, self.db:
            for eid, payload in self.db.execute(
                "SELECT id,payload FROM lease_events WHERE delivered=0"
            ).fetchall():
                event = json.loads(payload)
                kind = event["type"]
                body_text = self._event_body(event)
                category = {
                    "lease.review_requested": "admin_request",
                    "lease.expiring": "walltime_warning", "lease.idle": "idle_nudge",
                }.get(kind, "admin_decision")
                self.db.execute(
                    "INSERT OR IGNORE INTO notifications "
                    "(message_id,recipient_user_id,channel,category,title,body,"
                    "action_payload_json,status,created_at) VALUES(?,?,'inbox',?,?,?,?,'unread',?)",
                    (eid, event["recipient_id"], category, kind,
                     body_text, payload, event["occurred_at"]),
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
                    "lease.failed",
                    "lease.recovered",
                }:
                    to_push.append((eid, event["recipient_id"], category, kind, body_text, event))
        if self._wechat_push_hook is not None:
            for eid, recipient_id, category, kind, body_text, event in to_push:
                try:
                    self._wechat_push_hook(
                        recipient_id,
                        title=kind,
                        body=body_text,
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
        details = dict(
            channel=channel, correlation=key, before=before, after=_terms(r),
            job_id=r["job_id"], submitted_at=r["submitted_at"], tag=r["tag"],
            owner_id=r["owner_id"], local_username=r["local_username"],
            outcome=body.get("state", "error"), status=status, error_code=body.get("error_code"),
        )
        if op == "recover" and r.get("last_recovery"):
            details["recovery"] = r["last_recovery"]
        self.db.execute(
            "INSERT INTO audit_log(audit_id,actor_user_id,action,node_id,target_id,"
            "reason,details_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (uuid4().hex, actor, "lease_" + op, r["node_id"], r["lease_id"], reason,
             json.dumps(details), _iso(self.clock())),
        )

    def _find_proven_refusal(self, r) -> dict | None:
        """Inspect ONLY the current submission attempt's failure metadata/receipt for proven refusal.

        Prevents a prior attempt's refusal from poisoning a later reopened attempt that stalled
        on an uncertain timeout. Legacy pre-upgrade stalled rows (no _submit_key and no prior
        recovery) fall back to matching receipts by lease_id once.
        """
        candidates = []
        submit_key = r.get("_submit_key")
        last_failure = r.get("_last_failure")
        if isinstance(last_failure, dict):
            failure_key = last_failure.get("attempt_key")
            if submit_key is None or failure_key == submit_key:
                candidates.append(last_failure)

        if submit_key is not None:
            row = self._one("SELECT response FROM lease_receipts WHERE key_hash=?", (submit_key,))
            rows = [row] if row else []
        elif r.get("last_recovery") is None:
            # Legacy pre-upgrade stalled row created before _submit_key tracking.
            with self.store._lock:
                rows = self.db.execute(
                    "SELECT response FROM lease_receipts "
                    "WHERE json_extract(response, '$[1].lease_id') = ?",
                    (r["lease_id"],),
                ).fetchall()
        else:
            rows = []

        for (raw_resp,) in rows:
            try:
                parsed = json.loads(raw_resp)
            except (TypeError, ValueError):
                continue
            if not isinstance(parsed, list) or len(parsed) != 2 or not isinstance(parsed[1], dict):
                continue
            body = parsed[1]
            if body.get("lease_id") == r["lease_id"] and body.get("raw_stderr"):
                candidates.append(body)
        for item in candidates:
            cmd = item.get("command")
            code = item.get("exit_code")
            stderr = item.get("raw_stderr")
            if cmd and stderr:
                refusal = parse_submission_refusal(SchedulerFailure(cmd, code, stderr))
                if refusal is not None:
                    return refusal
        return None

    def _view(self, r, actor, admin):
        own = actor == r["owner_id"]
        data = {k: v for k, v in r.items() if not k.startswith("_") and k != "local_username"}
        data["lease_class"] = _lease_class(r)
        if not admin:
            data.pop("last_decision", None)
            data.pop("prior_decisions", None)
            data.pop("requested_terms", None)
            data.pop("last_error_code", None)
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
        if admin and r["state"] == "submitting" and r["stale"]:
            actions.append("recover")
        if own and r["state"] == "running":
            data.update(self._connection(r))
        if r["state"] == "submitting" and r["stale"]:
            data["verification_pending"] = True
            if admin:
                stalled_since = r.get("stalled_since") or r.get("updated_at") or r.get("created_at")
                if stalled_since:
                    try:
                        elapsed = max(
                            0,
                            int((self.clock() - datetime.fromisoformat(stalled_since)).total_seconds()),
                        )
                        data["elapsed_stalled_seconds"] = elapsed
                    except ValueError:
                        pass
                refusal = self._find_proven_refusal(r)
                data["refusal_evidence"] = refusal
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
        now_iso = _iso(self.clock())
        lease_class = "priority" if review else "dev"
        r = dict(
            lease_id=lid, tag="labrack:lease:" + lid, owner_id=actor, node_id=node,
            local_username=user, version=1, state="awaiting_approval" if review else "submitting",
            gpu_count=count, duration_minutes=minutes, qos=lease_class, lease_class=lease_class,
            cpus=body.get("cpus"), mem_gb=body.get("mem_gb"), jupyter=body.get("jupyter", False),
            reason=body.get("reason"), _channel=channel, stale=False, job_id=None,
            submitted_at=None, started_at=None, ends_at=None, wait_reason=None,
            created_at=now_iso, updated_at=now_iso,
            earliest_start=_iso(datetime.fromisoformat(body["earliest_start"]))
            if "earliest_start" in body else now_iso,
            review_id=uuid4().hex if review else None, review_kind="create" if review else None,
        )
        r["requested_terms"] = _requested_terms(r)
        self._limits(r, minutes)
        if review and not r["reason"]:
            raise Rejected(422, "REASON_REQUIRED")
        return r

    def _close(self, r):
        r.update(review_id=None, review_kind=None)
        r.pop("total_minutes", None)
        r.pop("requested_additional_minutes", None)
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
        stale = "_update" in r or held or r["state"] == "releasing"
        r.update(
            job_id=obs["job_id"], submitted_at=submitted, stale=stale,
            last_observation_at=_iso(self.clock()),
        )
        if not stale:
            r.pop("stalled_since", None)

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
            r.update(old, stale=True, last_observation_at=_iso(self.clock()))
            if r["state"] == "submitting":
                r.setdefault("stalled_since", old.get("updated_at") or _iso(self.clock()))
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
            review_reason = (
                r.get("review_reason") if r["review_kind"] == "extension" else r["reason"]
            )
            for user in self._identity.list_admins():
                self._event(r, "review_requested", dict(
                    review_id=r["review_id"], review_kind=r["review_kind"], owner_id=r["owner_id"],
                    requested=_terms(r), reason=review_reason,
                    actions=["decisions"],
                ), user.user_id)
        if body.get("decision"):
            self._event(r, "decided", dict(review_id=old["review_id"], decision=body["decision"],
                        reason=body.get("reason"), effective=_terms(r)))
        if r.get("last_recovery") and r["last_recovery"] != old.get("last_recovery"):
            rec = r["last_recovery"]
            if rec.get("resolution") == "reopened":
                self._event(r, "recovered", dict(
                    resolution="reopened", reason=rec.get("reason"),
                    review_id=r["review_id"], actions=[],
                ))
        if r["state"] in _TERMINAL - {"denied"}:
            payload = dict(outcome=r["state"], actions=[])
            if r["state"] == "failed":
                for field in ("refusal_reason", "conflict_job_id", "conflict_qos", "next_step"):
                    if r.get(field) is not None:
                        payload[field] = r[field]
            self._event(r, r["state"], payload)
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
        for stale_key in (
            "_last_failure", "refusal_reason", "conflict_job_id", "conflict_qos", "next_step",
        ):
            r.pop(stale_key, None)
        r["_submit_key"] = r["_intent_key"][0]
        r.update(
            state="submitting",
            stalled_since=_iso(self.clock()),
            earliest_start=_iso(max(
                self.clock(), datetime.fromisoformat(r["earliest_start"])
            )),
        )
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

    def _adapter_reconcile(self, r) -> list[dict]:
        reconcile = getattr(self.slurm, "lease_reconcile", None)
        if callable(reconcile):
            matches = reconcile(r)
            if not isinstance(matches, list):
                raise AdapterError("Invalid reconciliation result")
            return matches
        obs = self.slurm.lease_observe(r)
        return [obs] if obs else []

    def _recover(self, r, actor, b):
        if r["state"] != "submitting" or not r["stale"]:
            raise Rejected(409, "INVALID_STATE")
        if r["version"] != b["expected_version"]:
            raise Rejected(409, "STALE_VERSION")
        reason = (b.get("reason") or "").strip()
        if not reason:
            raise Rejected(422, "REASON_REQUIRED")
        resolution = b.get("resolution", "auto")
        if resolution not in {"auto", "rebind", "reopen"}:
            raise Rejected(422, "INVALID_REQUEST")

        try:
            matches = self._adapter_reconcile(r)
        except (AdapterError, OSError, ValueError, TypeError, KeyError) as exc:
            raise Rejected(
                503, "EVIDENCE_UNAVAILABLE",
                message="Scheduler evidence is currently unavailable; lease remains protected.",
            ) from exc

        valid_matches = []
        seen_jobs = set()
        for obs in matches:
            if not isinstance(obs, dict) or any(obs.get(k) != r[k] for k in (
                "lease_id", "node_id", "local_username", "tag"
            )):
                raise Rejected(
                    409, "CONFLICTING_EVIDENCE",
                    message="Observed scheduler record does not match owner, node, or lease tag.",
                )
            jid = str(obs.get("job_id") or "")
            if not jid.isdecimal():
                raise Rejected(409, "CONFLICTING_EVIDENCE")
            if jid not in seen_jobs:
                seen_jobs.add(jid)
                valid_matches.append(obs)

        if len(valid_matches) > 1:
            raise Rejected(
                409, "AMBIGUOUS_EVIDENCE",
                message="Multiple matching allocations exist in Slurm; manual reconciliation required.",
            )

        if len(valid_matches) == 1:
            if resolution == "reopen":
                raise Rejected(
                    409, "ALLOCATION_FOUND",
                    message=f"Matching Slurm allocation Job {valid_matches[0]['job_id']} exists; rebind instead of reopening.",
                )
            r["version"] += 1
            try:
                self._observe(r, valid_matches[0])
            except (AdapterError, ValueError, TypeError, KeyError) as exc:
                raise Rejected(
                    409, "CONFLICTING_EVIDENCE",
                    message="Observed allocation evidence failed binding validation.",
                ) from exc
            outcome_kind = "rebound_terminal" if r["state"] in _TERMINAL else "rebound"
            r["last_recovery"] = dict(
                resolution=outcome_kind,
                actor_id=actor,
                recovered_at=_iso(self.clock()),
                reason=reason,
                job_id=r["job_id"],
            )
            return

        # Fresh negative check confirmed zero matching jobs in queue and accounting.
        if resolution == "rebind":
            raise Rejected(
                409, "NO_ALLOCATION_FOUND",
                message="No matching Slurm allocation was found in queue or accounting.",
            )
        refusal = self._find_proven_refusal(r)
        if refusal is None:
            raise Rejected(
                409, "REFUSAL_NOT_PROVEN",
                message="No proven controller refusal was recorded; lease remains protected against duplicates.",
            )

        r["version"] += 1
        r.update(
            refusal_reason=refusal["reason"],
            conflict_job_id=refusal["conflict_job_id"],
            conflict_qos=refusal["conflict_qos"],
            next_step=refusal["next_step"],
            last_observation_at=_iso(self.clock()),
        )
        r.pop("stalled_since", None)
        r.pop("_last_failure", None)
        r.pop("_submit_key", None)
        if _lease_class(r) == "priority":
            new_review_id = uuid4().hex
            r.update(
                state="awaiting_approval",
                stale=False,
                job_id=None,
                submitted_at=None,
                started_at=None,
                ends_at=None,
                wait_reason=None,
                review_id=new_review_id,
                review_kind="create",
                last_recovery=dict(
                    resolution="reopened",
                    actor_id=actor,
                    recovered_at=_iso(self.clock()),
                    reason=reason,
                    review_id=new_review_id,
                ),
            )
        else:
            r.update(
                state="failed",
                stale=False,
                job_id=None,
                submitted_at=None,
                wait_reason=None,
                failed_at=_iso(self.clock()),
                last_recovery=dict(
                    resolution="closed_failed",
                    actor_id=actor,
                    recovered_at=_iso(self.clock()),
                    reason=reason,
                ),
            )

    def _apply(self, r, op, b, actor=None):
        if op == "create":
            if r["state"] == "submitting":
                self._submit(r)
            return
        if op == "recover":
            self._recover(r, actor, b)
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
            review_id = r["review_id"]
            review_kind = r["review_kind"]
            requested_snapshot = _requested_terms(r)
            if b["decision"] == "deny":
                if not b.get("reason"):
                    raise Rejected(422, "REASON_REQUIRED")
                decision_entry = dict(
                    review_id=review_id, review_kind=review_kind, decision="deny",
                    actor_id=actor, decided_at=_iso(self.clock()),
                    reason=b.get("reason"), requested=requested_snapshot,
                )
                r.setdefault("prior_decisions", []).append(decision_entry)
                r["last_decision"] = decision_entry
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
                decision_entry = dict(
                    review_id=review_id, review_kind=review_kind, decision="approve",
                    actor_id=actor, decided_at=_iso(self.clock()),
                    reason=b.get("reason"), requested=requested_snapshot,
                    granted={
                        "gpu_count": r["gpu_count"],
                        "duration_minutes": r["duration_minutes"],
                        "earliest_start": r["earliest_start"],
                    },
                )
                r.setdefault("prior_decisions", []).append(decision_entry)
                r["last_decision"] = decision_entry
                self._close(r)
                self._submit(r)
            else:
                if set(grant) - {"total_minutes"}:
                    raise Rejected(422, "INVALID_GRANT")
                total = grant.get("total_minutes", r["total_minutes"])
                if total <= r["duration_minutes"]:
                    raise Rejected(422, "LIMIT_EXCEEDED")
                decision_entry = dict(
                    review_id=review_id, review_kind=review_kind, decision="approve",
                    actor_id=actor, decided_at=_iso(self.clock()),
                    reason=b.get("reason"), requested=requested_snapshot,
                    granted={"total_minutes": total},
                )
                r.setdefault("prior_decisions", []).append(decision_entry)
                r["last_decision"] = decision_entry
                self._update(r, total)
            return
        if r["state"] != "running":
            raise Rejected(409, "INVALID_STATE")
        if op == "adjustments":
            total = b["total_minutes"]
            if not b.get("reason"):
                raise Rejected(422, "REASON_REQUIRED")
        elif op == "extensions":
            if r["review_id"]:
                raise Rejected(409, "REVIEW_OPEN")
            has_total = "total_minutes" in b and b["total_minutes"] is not None
            has_add = "additional_minutes" in b and b["additional_minutes"] is not None
            if has_total == has_add:
                raise Rejected(422, "INVALID_REQUEST")
            if has_add:
                add = b["additional_minutes"]
                if type(add) is not int or add <= 0:
                    raise Rejected(422, "INVALID_REQUEST")
                total = r["duration_minutes"] + add
            else:
                total = b["total_minutes"]
                if type(total) is not int or total <= 0:
                    raise Rejected(422, "INVALID_REQUEST")
            node = self.config.get_node(r["node_id"])
            ext_max = self.config.policy.priority_qos_max_walltime_minutes
            if (total <= r["duration_minutes"]
                    or total > 0xFFFFFFFE
                    or (ext_max is not None and total > ext_max)
                    or (not r["gpu_count"] and total > node.cpu_partition_max_walltime_minutes)):
                raise Rejected(422, "LIMIT_EXCEEDED")
            try:
                review = total > 120 or r["gpu_count"] > 1 or self.slurm.lease_contested(r) is not False
            except (AdapterError, OSError):
                review = True
            if review:
                clean_reason = (b.get("reason") or "").strip() or None
                r.update(
                    review_id=uuid4().hex,
                    review_kind="extension",
                    total_minutes=total,
                    requested_additional_minutes=total - r["duration_minutes"],
                    review_reason=clean_reason,
                )
                return
        self._update(r, total)

    def _admission_conflict(self, owner, node, req_class):
        """Evaluate active leases on (owner, node) under per-class coexistence & mixed-version gate."""
        with self.store._lock:
            active_rows = self.db.execute(
                "SELECT id FROM lease_requests WHERE owner=? AND node=? AND active=1",
                (owner, node),
            ).fetchall()
        active_leases = []
        for (lid,) in active_rows:
            prev = self._load(lid)
            if not prev:
                continue
            self._refresh(prev)
            if prev["state"] not in _TERMINAL:
                active_leases.append(prev)
        if not active_leases:
            return None

        same_class = [item for item in active_leases if _lease_class(item) == req_class]
        if same_class:
            prev = same_class[0]
            next_step = (
                "reconcile" if prev.get("stale")
                else ("reconnect" if prev["state"] == "running" else "wait_or_release")
            )
            if prev.get("stale") and prev["state"] == "submitting":
                msg = (
                    f"Existing {req_class} interactive lease ({prev['lease_id']}) is pending verification. "
                    "Do not submit duplicate work; ask an administrator to reconcile it."
                )
            elif prev.get("job_id"):
                msg = (
                    f"You already have an active {req_class} interactive lease (Job {prev['job_id']}) on {node}. "
                    f"Reconnect with `lab dev --lease {prev['lease_id']}` or release it first."
                )
            else:
                msg = (
                    f"You already have an active {req_class} interactive lease ({prev['lease_id']}, "
                    f"state {prev['state']}) on {node}."
                )
            return _error(
                409, "LEASE_EXISTS",
                conflict_lease_id=prev["lease_id"],
                conflict_job_id=prev.get("job_id"),
                conflict_class=_lease_class(prev),
                conflict_qos=prev.get("qos"),
                conflict_state=prev["state"],
                conflict_reason="same_class_active",
                next_step=next_step,
                message=msg,
            )

        other = active_leases[0]
        if not self._coexistence_enabled(node):
            return _error(
                409, "LEASE_EXISTS",
                conflict_lease_id=other["lease_id"],
                conflict_job_id=other.get("job_id"),
                conflict_class=_lease_class(other),
                conflict_qos=other.get("qos"),
                conflict_state=other["state"],
                conflict_reason="coexistence_disabled",
                next_step="reconnect" if other["state"] == "running" else "wait_or_release",
                message=(
                    f"Coexistence is not enabled on {node}'s controller yet; "
                    f"finish or release lease {other['lease_id']} first."
                ),
            )

        if req_class == "dev":
            if other.get("stale") or other["state"] in {"submitting", "releasing"}:
                return _error(
                    503, "EVIDENCE_UNAVAILABLE",
                    conflict_lease_id=other["lease_id"],
                    conflict_job_id=other.get("job_id"),
                    conflict_class="priority",
                    conflict_qos=other.get("qos"),
                    conflict_state=other["state"],
                    conflict_reason="priority_evidence_missing",
                    next_step="reconcile",
                    message=(
                        f"Existing priority interactive lease ({other['lease_id']}) state could not be verified. "
                        "Reconcile before submitting a new dev lease."
                    ),
                )
            if other["state"] == "running":
                jid_part = f" (Job {other['job_id']})" if other.get("job_id") else ""
                return _error(
                    409, "LEASE_EXISTS",
                    conflict_lease_id=other["lease_id"],
                    conflict_job_id=other.get("job_id"),
                    conflict_class="priority",
                    conflict_qos="priority",
                    conflict_state="running",
                    conflict_reason="priority_running",
                    next_step="reconnect",
                    message=(
                        f"Your priority interactive lease{jid_part} is already running on {node}. "
                        f"Reconnect with `lab dev --lease {other['lease_id']}` or release it before starting a new dev lease."
                    ),
                )
        return None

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
        if op in {"decisions", "adjustments", "recover"} and not admin:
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
        if target and target["owner_id"] != actor and not (
            admin and op in {"get", "decisions", "adjustments", "recover"}
        ):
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
                count = body.get("gpu_count", 0)
                minutes = body["duration_minutes"]
                req_class = "priority" if (count > 1 or minutes > 120) else "dev"
                conflict = self._admission_conflict(owner, node, req_class)
                if conflict is not None:
                    with self.store._lock, self.db:
                        self.db.execute("INSERT INTO lease_receipts VALUES(?,?,?)",
                                        (correlation, fingerprint, json.dumps(conflict)))
                    return conflict
                r = self._new(actor, body, channel)
            elif op != "recover":
                self._refresh(r)
            old = r.copy() if lid else {}
            r["_intent_key"] = (correlation, fingerprint)
            try:
                self._apply(r, op, body, actor=actor)
                pending = r["review_id"] or r["state"] in {"submitting", "queued", "releasing"}
                result = (202 if pending else 200, self._view(r, actor, admin))
            except Rejected as exc:
                r = old or r
                result = exc.result
            except SchedulerFailure as exc:
                result = _error(exc.status, exc.error_code, exc)
                if r["state"] == "submitting" and exc.command in {"sbatch", "labrack-allocate"}:
                    r["_last_failure"] = {
                        "attempt_key": r.get("_submit_key"),
                        "command": exc.command,
                        "exit_code": exc.exit_code,
                        "raw_stderr": exc.raw_stderr,
                        "error_code": exc.error_code,
                    }
                    refusal = parse_submission_refusal(exc)
                    if refusal is not None:
                        r.update(
                            state="failed",
                            stale=False,
                            failed_at=_iso(self.clock()),
                            refusal_reason=refusal["reason"],
                            conflict_job_id=refusal["conflict_job_id"],
                            conflict_qos=refusal["conflict_qos"],
                            next_step=refusal["next_step"],
                        )
                        r.pop("stalled_since", None)
                        result[1].update(
                            lease_id=r["lease_id"],
                            refusal_reason=refusal["reason"],
                            conflict_job_id=refusal["conflict_job_id"],
                            conflict_qos=refusal["conflict_qos"],
                            next_step=refusal["next_step"],
                            message=refusal["reason"],
                        )
                    else:
                        r["stale"] = True
                        r.setdefault("stalled_since", _iso(self.clock()))
                        r["last_observation_at"] = _iso(self.clock())
                        r["last_error_code"] = "UNCERTAIN_OUTCOME"
                        result = _error(503, "UNCERTAIN_OUTCOME", exc)
                        result[1].update(lease_id=r["lease_id"], stale=True)
                elif r["state"] == "releasing" or exc.command in {"squeue", "sacct"}:
                    r["stale"] = True
                    r["last_observation_at"] = _iso(self.clock())
                    result[1].update(lease_id=r["lease_id"], stale=True)
                else:
                    r = old or r
            except sqlite3.IntegrityError:
                return _error(409, "LEASE_EXISTS")
            except (AdapterError, OSError, KeyError, ValueError, TypeError):
                r["stale"] = True
                if r["state"] == "submitting":
                    r.setdefault("stalled_since", _iso(self.clock()))
                r["last_observation_at"] = _iso(self.clock())
                r["last_error_code"] = "UNCERTAIN_OUTCOME"
                result = _error(503, "UNCERTAIN_OUTCOME")
                result[1].update(lease_id=r["lease_id"], stale=True)
            with self.store._lock, self.db:
                if result[0] < 400 or r.get("stale") or r["state"] == "failed" or old:
                    self._save(r)
                if result[0] < 400:
                    self._events(old, r, body)
                elif r["state"] == "failed" and not old.get("state") == "failed":
                    payload = dict(outcome="failed", actions=[])
                    for field in ("refusal_reason", "conflict_job_id", "conflict_qos", "next_step"):
                        if r.get(field) is not None:
                            payload[field] = r[field]
                    if old.get("review_id"):
                        payload["review_id"] = old["review_id"]
                    self._event(r, "failed", payload)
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
