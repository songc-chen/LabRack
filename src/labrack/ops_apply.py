#!/usr/bin/python3 -IS
"""Standalone administrator-installed executable. Only system standard library imports."""

import difflib
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

SLURM = "/etc/slurm/slurm.conf"
LUA = "/etc/slurm/cli_filter.lua"
FLEET = "/etc/labrack/fleet.yaml"
FILES = {SLURM, LUA, FLEET}
BACKUPS = Path("/var/backups/labrack-ops")
SETTINGS = Path("/etc/labrack-ops.json")
RECEIPTS = Path("/var/lib/labrack-ops/receipts")
OUTCOMES = {"applied", "restored", "recovery_failed", "unknown", "rejected"}
SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"
CGROUP_FILE = Path("/proc/self/cgroup")
DETACHED_ENV = "LABRACK_OPS_DETACHED"
SERVICE_CHECK_DELAYS = (0.3, 0.5, 0.7)
RELOAD = ["/usr/bin/scontrol", "reconfigure"]
ACTIONS = {
    ("reload-slurm", "slurm"): RELOAD,
    ("restart-service", "labrack-helper"): [SYSTEMCTL, "restart", "labrack-helper"],
    ("restart-service", "labrack-agent"): [SYSTEMCTL, "restart", "labrack-agent"],
    ("reapply-gpu-perms", "labrack-gpu-perms.service"):
        [SYSTEMCTL, "restart", "labrack-gpu-perms.service"],
}
POLICY = {
    "dashboard_refresh_seconds": 1, "max_submit_jobs_per_user": 1,
    "walltime_warning_minutes": 1, "fairshare_half_life_hours": 1,
    "telemetry_staleness_seconds": 5, "idle_squatting_window_minutes": 5,
}


def check(ok):
    if not ok:
        raise ValueError("Unsafe or stale operation")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def verify(envelope, node_id, key, now):
    grant, body = envelope["grant"], envelope["body"]
    check(len(key) >= 32 and hmac.compare_digest(
        hmac.digest(key.encode(), canonical(grant), "sha256").hex(), envelope["signature"]
    ))
    p = body["payload"]
    check(grant["node_id"] == node_id == p["node_id"])
    check(grant["target"] == p["target"])
    check(re.fullmatch("[a-f0-9]{32}", grant["proposal_id"]))
    check(grant["proposal_id"] == body["proposal_id"])
    check(now < grant["exp"] <= min(body["exp"], now + 60))
    check(grant["payload_sha256"] == body["payload_sha256"] ==
          digest({k: v for k, v in body.items() if k != "payload_sha256"}))
    return p


def trusted(path, directory=False):
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        check(info.st_uid == 0 and not info.st_mode & 0o022)
        if item != path or directory:
            check(stat.S_ISDIR(info.st_mode))
        else:
            check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return info


def time_seconds(value):
    days, separator, clock = value.partition("-")
    if not separator:
        days, clock = "0", value
    hours, minutes, seconds = map(int, clock.split(":"))
    check(not separator or hours < 24)
    return ((int(days) * 24 + hours) * 60 + minutes) * 60 + seconds


def replacement(target, source, arguments):
    """Limit changes to one safe scalar in an existing, trusted configuration."""
    check(target in FILES and set(arguments) == {"before", "after"})
    old, new = arguments["before"], arguments["after"]
    check(all(isinstance(x, str) and 0 < len(x) <= 512 and x.isascii()
              and x.isprintable() for x in (old, new)))
    lines = source.split("\n")
    check(old != new and lines.count(old) == 1 and "\r" not in source)
    i = lines.index(old)
    if target == SLURM:
        pattern = r"(DefMemPerGPU|DefCpuPerGPU|PriorityWeightAge|PriorityWeightFairshare)=([1-9]\d{0,8})"
        a, b = (re.fullmatch(pattern, x) for x in (old, new))
        if not (a and b and a[1] == b[1]):
            # Permit a time limit change without altering any other partition option.
            partition = (
                r"(PartitionName=[A-Za-z0-9_-]+(?: [A-Za-z]+=[\w.,:-]+)* MaxTime=)"
                r"((?:\d-)?\d{1,3}:[0-5]\d:[0-5]\d)((?: [A-Za-z]+=[\w.,:-]+)*)"
            )
            a, b = (re.fullmatch(partition, x) for x in (old, new))
            check(a and b and a[1] == b[1] and a[3] == b[3])
            check(old.lower().count("maxtime=") == 1)
            check(all(0 < time_seconds(value) <= 604800 for value in (a[2], b[2])))
        check(not i or not lines[i-1].rstrip().endswith("\\"))
    elif target == LUA:
        pattern = r'( *slurm\.log_error\(")[^"\\%]+("\))'
        a, b = (re.fullmatch(pattern, x) for x in (old, new))
        check(a and b and a[1] == b[1])
        check(not re.search(r"\]=*\]|\[=*\[", new))
    else:
        # Never accept arbitrary YAML, user mappings, credentials or executable settings.
        check(lines.count("policy:") == 1 and i > lines.index("policy:"))
        check(all(not x.strip() or x.startswith("  ") for x in lines[lines.index("policy:")+1:i]))
        pattern = r"  ([a-z_]+): ([1-9]\d{0,7}|true|false)"
        a, b = (re.fullmatch(pattern, x) for x in (old, new))
        check(a and b and a[1] == b[1])
        if b[1] == "allow_web_submit":
            check(a[2] in {"true", "false"} and b[2] in {"true", "false"})
        else:
            check(b[1] in POLICY and a[2].isdigit() and b[2].isdigit()
                  and int(b[2]) >= POLICY[b[1]])
    lines[i] = new
    diff = "".join(difflib.unified_diff([old + "\n"], [new + "\n"], target, target, n=0))
    candidate = "\n".join(lines)
    return candidate, {"file": target, "source_sha256": digest(source),
                       "candidate_sha256": digest(candidate), "diff": diff}


def validate_fleet(source, candidate, settings):
    """Require separate trusted schema attestations for both exact byte streams."""
    policy = settings.get("fleet_validation", {})
    reviewer = policy.get("reviewer")
    schema = policy.get("schema")
    secret = policy.get("verification_key", "")
    check(reviewer and isinstance(schema, str) and re.fullmatch("[a-f0-9]{64}", schema))
    check(len(secret) >= 32 and secret != settings.get("key"))
    for text in (source, candidate):
        fingerprint = hashlib.sha256(text.encode()).hexdigest()
        evidence = dict(schema=schema, reviewer=reviewer, sha256=fingerprint,
                        node_id=settings["node_id"])
        expected = hmac.digest(secret.encode(), b"fleet-schema:" + canonical(evidence), "sha256")
        check(hmac.compare_digest(expected.hex(), policy.get("attestations", {}).get(fingerprint, "")))


def receipt(grant, key, outcome, backup_id=None):
    check(outcome in OUTCOMES)
    data = dict(proposal_id=grant["proposal_id"], node_id=grant["node_id"],
                payload_sha256=grant["payload_sha256"], approver=grant["approver"],
                outcome=outcome, backup_id=backup_id)
    signature = hmac.digest(key.encode(), b"receipt:" + canonical(data), "sha256").hex()
    return {"result": data, "signature": signature}


def persist_receipt(data):
    check(stat.S_IMODE(trusted(RECEIPTS, directory=True).st_mode) == 0o750)
    path = RECEIPTS / data["result"]["proposal_id"]
    fd, name = tempfile.mkstemp(dir=RECEIPTS)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical(data))
            stream.flush()
            os.fsync(fd)
            os.fchown(fd, 0, RECEIPTS.stat().st_gid)
            os.fchmod(fd, 0o640)
        os.replace(name, path)
        sync_directory(RECEIPTS)
    finally:
        Path(name).unlink(missing_ok=True)


def run(argv):
    subprocess.run(argv, check=True, timeout=30, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   env={"PATH": "/usr/sbin:/usr/bin", "LANG": "C"}, cwd="/")


def reload_and_verify(reload_command):
    run(reload_command)
    if len(reload_command) == 3 and reload_command[:2] == [SYSTEMCTL, "restart"]:
        service = reload_command[2]
        for delay in SERVICE_CHECK_DELAYS:
            if delay > 0:
                time.sleep(delay)
            run([SYSTEMCTL, "is-active", "--quiet", service])


def restart_service_for(payload, settings):
    action, target = payload["action"], payload["target"]
    if action in {"restart-service", "reapply-gpu-perms"}:
        return target if (action, target) in ACTIONS else None
    if action == "rollback" or (action == "config" and target == FLEET):
        service = settings.get("service")
        return service if service in {"labrack-agent", "labrack-helper"} else None
    return None


def unit_names(service):
    unit = service if service.endswith(".service") else service + ".service"
    names = {unit}
    try:
        proc = subprocess.run(
            [SYSTEMCTL, "show", "-p", "Id", "--value", unit],
            check=False, timeout=5, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/sbin:/usr/bin", "LANG": "C"}, cwd="/",
        )
        canonical_id = proc.stdout.decode("utf-8", errors="ignore").strip()
        if canonical_id.endswith(".service"):
            names.add(canonical_id)
    except Exception:
        pass
    return names


def in_service_cgroup(service):
    try:
        text = CGROUP_FILE.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    targets = unit_names(service)
    for line in text.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3 and any(seg in targets for seg in parts[2].strip("/").split("/")):
            return True
    return False


def detach_in_transient_cgroup(raw):
    check(os.environ.get(DETACHED_ENV) != "1")
    trusted(Path(SYSTEMD_RUN))
    proc = subprocess.run(
        [
            SYSTEMD_RUN, "--quiet", "--pipe", "--wait", "--collect",
            "--property=Type=oneshot", f"--setenv={DETACHED_ENV}=1",
            "--", "/usr/local/sbin/labrack-ops-apply",
        ],
        input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=75, check=True,
        env={"PATH": "/usr/sbin:/usr/bin", "LANG": "C"}, cwd="/",
    )
    try:
        sys.stdout.buffer.write(proc.stdout)
        sys.stdout.buffer.flush()
    except BrokenPipeError:
        pass


def sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def replace(path, contents, info):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(contents.encode())
            stream.flush()
            os.fchown(fd, info.st_uid, info.st_gid)
            os.fchmod(fd, stat.S_IMODE(info.st_mode))
            os.fsync(fd)
        if str(path) == LUA:
            run(["/usr/bin/luac", "-p", name])
        check(trusted(path) == info)
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def apply_file(path, previous, candidate, info, reload_command):
    replace(path, candidate, info)
    try:
        reload_and_verify(reload_command)
    except Exception:
        try:
            current = trusted(path)
            check(path.read_bytes() == candidate.encode())
            replace(path, previous, current)
            reload_and_verify(reload_command)
            check(path.read_bytes() == previous.encode())
        except Exception:
            return "recovery_failed"
        return "restored"
    return "applied"


def dispatch(body, folder, settings):
    service = settings["service"]
    p = body["payload"]
    target, action = p["target"], p["action"]
    if (action, target) in ACTIONS:
        reload_and_verify(ACTIONS[action, target])
        return "applied"
    if action == "rollback":
        check(re.fullmatch("[a-f0-9]{32}", target))
        backup = BACKUPS / target / "backup.json"
        trusted(backup)
        entry = json.loads(backup.read_bytes())
        target = entry["target"]
    else:
        check(action == "config")
    check(target in FILES)
    path = Path(target)
    info = trusted(path)
    source = path.read_bytes().decode()
    if action == "rollback":
        check(digest(source) == entry["after"])
        args = entry["inverse"]
    else:
        args = p["arguments"]
    candidate, before = replacement(target, source, args)
    check(before == body["before"])
    if action == "rollback":
        check(candidate == entry["previous"])
    if target == FLEET:
        validate_fleet(source, candidate, settings)
    record = {"target": target, "previous": source, "after": digest(candidate),
              "inverse": {"before": args["after"], "after": args["before"]}}
    with (folder / "backup.json").open("xb") as backup_file:
        backup_file.write(canonical(record))
        backup_file.flush()
        os.fsync(backup_file.fileno())
    sync_directory(folder)
    check(service in {"labrack-agent", "labrack-helper"})
    reload_command = [SYSTEMCTL, "restart", service] if target == FLEET else RELOAD
    return apply_file(path, source, candidate, info, reload_command)


def claim(folder):
    folder.mkdir(mode=0o700, exist_ok=False)
    sync_directory(folder.parent)


def main():
    import fcntl

    check(os.geteuid() == 0 and sys.flags.isolated and sys.flags.no_site and len(sys.argv) == 1)
    check(Path(sys.argv[0]) == Path("/usr/local/sbin/labrack-ops-apply"))
    check(stat.S_IMODE(trusted(Path(sys.argv[0])).st_mode) == 0o755)
    os.umask(0o077)
    check(trusted(SETTINGS).st_mode & 0o077 == 0)
    settings = json.loads(SETTINGS.read_bytes())
    trusted(BACKUPS, directory=True)
    raw = sys.stdin.buffer.read(65537)
    check(len(raw) <= 65536)
    envelope = json.loads(raw)
    payload = verify(envelope, settings["node_id"], settings["key"], time.time())
    target_service = restart_service_for(payload, settings)
    if target_service and in_service_cgroup(target_service):
        detach_in_transient_cgroup(raw)
        return
    with (BACKUPS / "audit.jsonl").open("ab", buffering=0) as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        verify(envelope, settings["node_id"], settings["key"], time.time())
        grant = envelope["grant"]
        folder = BACKUPS / grant["proposal_id"]
        claim(folder)
        entry = dict(grant, proposer=envelope["body"]["proposer"])
        log.write(canonical(dict(entry, result="started")) + b"\n")
        os.fsync(log.fileno())
        persist_receipt(receipt(grant, settings["key"], "unknown"))
        try:
            outcome = dispatch(envelope["body"], folder, settings)
        except Exception:
            outcome = "unknown"
        backup_id = folder.name if (folder / "backup.json").is_file() else None
        result = receipt(grant, settings["key"], outcome, backup_id)
        log.write(canonical(dict(entry, result=outcome, backup_id=backup_id)) + b"\n")
        os.fsync(log.fileno())
        persist_receipt(result)
        try:
            print(json.dumps(result), flush=True)
        except BrokenPipeError:
            pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("Operation rejected or failed. Consult the local audit log.")
