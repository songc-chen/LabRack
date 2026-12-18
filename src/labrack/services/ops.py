"""Bounded node operations. No remote command strings or caller-selected paths."""

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess

from fastapi import HTTPException
import yaml

from labrack.config import HelperConfig
from labrack.ops_apply import ACTIONS, FILES, FLEET, POLICY, RECEIPTS, SLURM, canonical, replacement, trusted

SERVICES = {"labrack-helper", "labrack-agent", "slurmctld", "slurmd", "slurmdbd"}


def node_call(state, node_id, action, payload):
    if not state.config.get_node(node_id):
        raise HTTPException(404, "Unknown node")
    try:
        return state.slurm.ops_call(node_id, action, payload)
    except Exception:
        raise HTTPException(503, "Node operation unavailable") from None


def inspect_target(target):
    if target in SERVICES:
        result = subprocess.run(
            ["/usr/bin/journalctl", "--unit", target + ".service", "--lines", "50",
             "--no-pager", "--output=json", "--output-fields=PRIORITY,__REALTIME_TIMESTAMP,MESSAGE"],
            capture_output=True, timeout=5, check=True,
        )
        # Free-form messages may include job commands, credentials or user-controlled text.
        events = []
        for line in result.stdout.splitlines()[-50:]:
            row = json.loads(line)
            event = {k: str(row[k]) for k in ("PRIORITY", "__REALTIME_TIMESTAMP")
                     if k in row and re.fullmatch("[0-9]{1,20}", str(row[k]))}
            message = str(row.get("MESSAGE", "")).lower()
            for marker in ("permission denied", "out of memory", "connection refused",
                           "timed out", "invalid configuration", "failed to start",
                           "no space left on device", "address already in use"):
                if marker in message:
                    event["summary"] = marker
                    break
            events.append(event)
        status = subprocess.run(
            ["/usr/bin/systemctl", "is-active", target + ".service"],
            capture_output=True, timeout=5, check=False,
        ).stdout.decode().strip()
        return {"events": events, "status": status if status in {
            "active", "inactive", "failed", "activating", "deactivating", "reloading"
        } else "unknown"}
    if target not in FILES:
        raise ValueError("Unknown target")
    source = Path(target).read_text(encoding="utf-8")
    if target == FLEET:
        policy = HelperConfig.model_validate(yaml.safe_load(source)).policy
        return {"policy": policy.model_dump(include=set(POLICY) | {"allow_web_submit"})}
    if target == SLURM:
        selected = []
        for line in source.splitlines():
            if re.fullmatch(r"(DefMemPerGPU|DefCpuPerGPU|PriorityWeightAge|PriorityWeightFairshare)=\d+", line):
                selected.append(line)
            elif re.match(r"PartitionName=[\w-]+ ", line):
                limit = re.search(r" MaxTime=((?:\d-)?\d{1,3}:[0-5]\d:[0-5]\d)(?: |$)", line)
                if limit:
                    selected.append(line.split()[0] + " MaxTime=" + limit[1])
        return {"settings": selected[:100]}
    return {"checks": [{"line": i, "kind": "submission error",
                        "literal": bool(re.fullmatch(r' *slurm\.log_error\("[^"\\%]+"\)', x))}
                       for i, x in enumerate(source.splitlines(), 1)
                       if x.strip().startswith("slurm.log_error(")][:100]}


def validated_fleet_hash(raw: bytes) -> str:
    """For independent review of exact bytes, never authorizes or installs a digest."""
    HelperConfig.model_validate(yaml.safe_load(raw.decode("utf-8")))
    return hashlib.sha256(raw).hexdigest()


def attest_fleet(raw: bytes, *, reviewer: str, node_id: str, key: bytes) -> dict:
    """Offline reviewer only. No service route accepts keys or creates attestations."""
    if len(key) < 32 or not reviewer or not node_id:
        raise ValueError("Missing independent reviewer identity or key")
    schema = hashlib.sha256(canonical(HelperConfig.model_json_schema())).hexdigest()
    evidence = dict(schema=schema, reviewer=reviewer, node_id=node_id,
                    sha256=validated_fleet_hash(raw))
    signature = hmac.digest(key, b"fleet-schema:" + canonical(evidence), "sha256")
    return dict(evidence, signature=signature.hex())


def preview(p):
    action, target = p["action"], p["target"]
    if action == "config" and target in FILES:
        source = Path(target).read_bytes().decode()
        candidate, before = replacement(target, source, p["arguments"])
        if target == FLEET:
            current, proposed = [HelperConfig.model_validate(yaml.safe_load(x)).model_dump()
                                 for x in (source, candidate)]
            if current.pop("policy") == proposed.pop("policy") or current != proposed:
                raise ValueError("Expected a policy-only change")
        return before
    if (action, target) in ACTIONS:
        return {"operation": action, "target": target}
    raise ValueError("Unsupported operation")


def handle_node_operation(node_id, action, payload):
    if action == "receipt":
        pid = payload["proposal_id"]
        if not re.fullmatch("[a-f0-9]{32}", pid):
            raise ValueError("Invalid receipt")
        path = RECEIPTS / pid
        trusted(path)
        return json.loads(path.read_bytes())
    if action == "inspect":
        return inspect_target(payload["target"])
    if action == "preview":
        return preview(payload)
    if action != "apply" or os.environ.get("LABRACK_OPS_APPLY_ENABLED") != "1":
        raise ValueError("Apply disabled")
    body = payload["body"]
    change = body["payload"]
    if change["action"] == "rollback":
        change = dict(change, action="config", target=body["before"]["file"],
                      arguments=payload["inverse"])
    if change["node_id"] != node_id or preview(change) != body["before"]:
        raise ValueError("Target changed")
    result = subprocess.run(
        ["/usr/bin/sudo", "-n", "/usr/local/sbin/labrack-ops-apply"],
        input=canonical(payload), capture_output=True, timeout=75, check=True,
    )
    return json.loads(result.stdout)
