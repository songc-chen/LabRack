"""Coordinate a pinned update using Hub-relayed authenticated node receipts."""

import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time
from urllib.parse import urlsplit


LIB = Path("/usr/local/lib/labrack-update")
CONFIG = Path("/etc/labrack-update.json")
STATE = Path("/var/lib/labrack-update")
REPO = Path("/opt/labrack")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def trusted(path):
    """Check each component without following links."""
    path = Path(path)
    require(path.is_absolute() and ".." not in path.parts, f"Unsafe path: {path}")
    for entry in (*reversed(path.parents), path):
        st = entry.lstat()
        require(st.st_uid == 0 and not st.st_mode & 0o022
                and (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)),
                f"Expected protected root-owned path: {entry}")


def trusted_link(link):
    """Walk link components in kernel order, including relative hops."""
    base = link.parent
    pending = [link.name]
    hops = 0
    while pending:
        part = pending.pop()
        if part == "..":
            base = base.parent
            continue
        path = base / part
        if path.is_symlink():
            hops += 1
            require(hops <= 40 and path.lstat().st_uid == 0, f"Unsafe link: {path}")
            target = path.readlink()
            if target.is_absolute():
                base = Path(target.anchor)
            pending.extend(reversed(target.parts[1:] if target.anchor else target.parts))
        else:
            trusted(path)
            base = path
    return base


def tree(base):
    trusted(base)
    for child in base.iterdir():
        if child.is_symlink():
            # Python environments normally link to their base interpreter.
            require((child.is_relative_to(REPO / ".venv") or child.is_relative_to(REPO / "python"))
                    and child.lstat().st_uid == 0,
                    f"Unexpected link: {child}")
            dest = trusted_link(child)
            require(dest.is_relative_to(REPO / ".venv") or dest.is_relative_to("/usr")
                    or dest.is_relative_to(REPO / "python"), f"External link: {child}")
            trusted(dest)
        elif child.is_dir():
            tree(child)
        else:
            trusted(child)


def validate(cfg):
    peers = cfg["peers"]
    require(len(peers) == 3 and cfg["node"] in peers and "_target" not in peers and all(
        re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in peers), "Expected three node IDs")
    require(len(set(peers.values())) == 3 and all(
        re.fullmatch("[0-9a-f]{64}", key) for key in peers.values()), "Invalid receipt keys")
    require(cfg["role"] == ("hub" if cfg["node"] == list(peers)[-1] else "worker"),
            "Order the two workers before the hub")
    require(cfg["runner"] == str(LIB / "upgrade_labrack.sh"), "Unexpected runner")
    u = urlsplit(cfg["hub_url"])
    require(u.scheme in ("http", "https") and u.hostname and u.path in ("", "/")
            and u.username is None and not u.query and not u.fragment and cfg["token"],
            "Expected Hub origin and read token")


def fetch(cfg):
    u = urlsplit(cfg["hub_url"])
    connection = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = connection(u.hostname, u.port, timeout=8)
    try:
        conn.request("GET", "/internal/update", headers={
            "Cache-Control": "no-cache, no-store", "Authorization": "Bearer " + cfg["token"]})
        response = conn.getresponse()
        if response.status == 503:
            raise ConnectionError("Fleet unavailable during restart")
        require(response.status == 200 and response.getheader("Age", "0") == "0",
                "Expected current fleet status")
        raw = response.read(32769)
        require(len(raw) <= 32768, "Oversized fleet response")
        return json.loads(raw)
    finally:
        conn.close()


def signature(cfg, record):
    key = bytes.fromhex(cfg["peers"][record["node"]])
    body = {k: v for k, v in record.items() if k != "mac"}
    return hmac.new(key, json.dumps(body, sort_keys=True, separators=(",", ":")).encode(),
                    hashlib.sha256).hexdigest()


def publish(cfg, path, record):
    record["timestamp"] = int(time.time())
    record["mac"] = signature(cfg, record)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(json.dumps(record).encode())
        out.flush()
        os.fsync(out.fileno())
        os.chmod(out.name, 0o644)
    os.replace(out.name, path)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def topology(cfg):
    return hashlib.sha256(json.dumps([cfg["repository"], list(cfg["peers"])]).encode()).hexdigest()


def authenticate(cfg, record, node, kind):
    require(isinstance(record, dict) and record.get("node") == node
            and record.get("kind") == kind and record.get("fleet") == topology(cfg)
            and hmac.compare_digest(record.get("mac", ""), signature(cfg, record)),
            f"{node}: untrusted {kind}")


def snapshot(cfg, read):
    entries = {}
    try:
        data = read(cfg)
        require(set(data) == set(cfg["peers"]) | {"_target"}, "Incomplete fleet")
    except Exception as exc:
        return {name: dict(phase="unknown", error=str(exc)) for name in cfg["peers"]}
    for node in cfg["peers"]:
        try:
            item = data[node]
            if item is not None:
                authenticate(cfg, item, node, "receipt")
            entries[node] = item or {"phase": "pending"}
        except Exception as exc:
            entries[node] = dict(phase="unknown", error=str(exc))
    entries["_target"] = data["_target"]
    return entries


def confirm(cfg, read, fleet, target, status):
    """Only retry temporary transport failures, never the installation."""
    def after_restart(config):
        deadline = time.monotonic() + 15
        for attempt in range(8):
            try:
                return read(config)
            except (ConnectionError, TimeoutError):
                if attempt == 7 or time.monotonic() >= deadline:
                    raise
                time.sleep(1)

    current = snapshot(cfg, after_restart)
    require(current.pop("_target", None) == target and current == fleet,
            "Applied locally but fleet confirmation failed. Recheck on this host before continuing")
    local = fleet[cfg["node"]]
    local["phase"] = "verified"
    publish(cfg, status, local)


def report(fleet):
    for peer, data in fleet.items():
        print(peer, data["phase"], data.get("revision", "unknown"),
              "recovery", data.get("backup") or "unavailable", data.get("error", ""))


def staged(private, local):
    name = local["work"]
    require(re.fullmatch(r"release-[a-z0-9_]+", name), "Bad staging path")
    work = private / name
    require(hashlib.sha256((work / "release.json").read_bytes()).hexdigest()
            == local["manifest"], "Staged manifest changed")
    return work


def discard_downloads(work):
    """Keep the signed manifest and verification inputs, never touch backups."""
    for name in ("release.bundle", "frontend.tar.gz"):
        (work / name).unlink(missing_ok=True)
    dist = work / "dist"
    if dist.exists():
        shutil.rmtree(dist)


def prepare(cfg, adapter, private, rev):
    work = Path(tempfile.mkdtemp(dir=private, prefix="release-"))
    try:
        manifest = adapter.prepare(cfg, rev, work)
        require(manifest == hashlib.sha256((work / "release.json").read_bytes()).hexdigest(),
                "Manifest changed during preparation")
        return work, manifest
    except BaseException:
        discard_downloads(work)
        raise


def check_round(cfg, fleet, target, selecting):
    hub = list(cfg["peers"])[-1]
    if target is None:
        require(selecting and all(v["phase"] == "pending" for v in fleet.values()),
                "Missing Hub selection or previous target")
        return
    authenticate(cfg, target, hub, "target")
    if not selecting:
        require(-60 <= time.time() - target["timestamp"] <= 86400, "Stale target")
    completed = 0
    for i, (peer, item) in enumerate(fleet.items()):
        if item.get("mac") == target["previous"][peer]:
            require(not selecting, f"{peer}: previous rollout incomplete")
            continue
        resuming = not selecting and peer == cfg["node"] and item["phase"] == "applied"
        require(resuming or item["phase"] == "verified", f"{peer}: {item['phase']}")
        require(item["target"] == target["mac"] and item["revision"] == target["revision"]
                and item["manifest"] == target["manifest"], f"{peer}: different release")
        require(target["timestamp"] - 60 <= item["timestamp"] <= time.time() + 60,
                f"{peer}: invalid timestamp")
        require(i == completed, "Out-of-order receipts")
        completed += 1
    if not selecting and completed < 3:
        require(list(fleet).index(cfg["node"]) <= completed,
                f"Update {list(fleet)[completed]} first")


def run(cfg, args, adapter, root=STATE, read=fetch, emit=report):
    validate(cfg)
    node = cfg["node"]
    status = root / "status.json"
    selection = root / "target.json"
    private = root / "private"
    private.mkdir(mode=0o700, exist_ok=True)
    local = json.loads(status.read_bytes()) if status.exists() else {"phase": "pending"}
    fleet = snapshot(cfg, read)
    discard = None
    target = fleet.pop("_target", None)
    try:
        require(all(v["phase"] != "unknown" for v in fleet.values()), "Unavailable fleet")
        require(fleet[node] == local, "Local receipt missing or not published")
        if cfg["role"] == "hub":
            saved = json.loads(selection.read_bytes()) if selection.exists() else None
            require(saved == target, "Local Hub target not published")
        check_round(cfg, fleet, target, bool(args))
        if args:
            require(cfg["role"] == "hub" and len(args) == 2 and args[0] == "select"
                    and (args[1] == "--latest" or re.fullmatch("[0-9a-f]{40}", args[1])),
                    "Use select FULL_SHA or select --latest on Hub")
            rev = adapter.latest_revision(cfg) if args[1] == "--latest" else args[1]
            require(re.fullmatch("[0-9a-f]{40}", rev), "Invalid resolved revision")
            require(local.get("revision") != rev, "Already applied")
            work, manifest = prepare(cfg, adapter, private, rev)
            # Bind each host's current receipt to one successor. A completed
            # host will never accept a replay of a predecessor as a new round.
            target = dict(kind="target", node=node, fleet=topology(cfg), revision=rev,
                          manifest=manifest, work=work.name, nonce=os.urandom(16).hex(),
                          previous={name: item.get("mac") for name, item in fleet.items()})
            publish(cfg, selection, target)
            print(f"Selected {rev} for {', '.join(fleet)}")
            return

        rev = target["revision"]
        if local.get("target") == target["mac"]:
            fleet[node] = local
            work = staged(private, local)
            try:
                adapter.verify(cfg, rev, work)
            except BaseException:
                local["phase"] = "failed"
                raise
            if local["phase"] == "applied":
                confirm(cfg, read, fleet, target, status)
            return
        if cfg["role"] == "hub":
            work = staged(private, target)
        else:
            work, digest = prepare(cfg, adapter, private, rev)
            discard = work
            require(digest == target["manifest"], "Different release manifest")
        current = snapshot(cfg, read)
        require(current.pop("_target", None) == target and current == fleet, "Fleet changed")
        check_round(cfg, current, target, False)
        backup = Path(tempfile.mkdtemp(dir=private, prefix="backup-"))
        local = dict(node=node, kind="receipt", phase="applying", revision=rev,
                     fleet=topology(cfg), manifest=target["manifest"], work=work.name,
                     target=target["mac"], backup=str(backup))
        fleet[node] = local
        publish(cfg, status, local)
        discard = work
        adapter.apply(cfg, rev, work, backup)
        adapter.verify(cfg, rev, work)
        local.update(phase="applied")
        publish(cfg, status, local)
        confirm(cfg, read, fleet, target, status)
    except BaseException:
        if fleet[node] is local and local["phase"] != "applied":
            local["phase"] = "failed"
            publish(cfg, status, local)
        raise
    finally:
        if fleet[node] != local:
            fleet[node] = dict(local, error="Local receipt differs from relay")
        if isinstance(target, dict) and isinstance(target.get("previous"), dict):
            for peer, item in fleet.items():
                if item.get("mac") and item["mac"] == target.get("previous", {}).get(peer):
                    fleet[peer] = dict(item, phase="pending", error="Previous release shown")
        emit(fleet)
        if discard is not None:
            discard_downloads(discard)


def locked_run(cfg, emit):
    import fcntl

    trusted(STATE.parent)
    trusted(STATE)
    tree(STATE)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for path in [LIB, REPO, Path("/etc/labrack")]:
            tree(path)
        for path in [cfg["python"], "/etc/slurm/slurm.conf", "/etc/slurm/cli_filter.lua"]:
            trusted(path)
        require((REPO / ".git").is_dir() and (REPO / ".venv").is_dir(),
                "Expected standalone root-managed installation")
        sys.path.insert(0, str(LIB))
        import pinned_node

        run(cfg, sys.argv[1:], pinned_node, emit=emit)


def main():
    require(os.geteuid() == 0 and sys.flags.isolated and sys.flags.no_site,
            "Use /usr/local/sbin/labrack-update in the root terminal")
    trusted(CONFIG)
    require(CONFIG.stat().st_mode & 0o777 == 0o600, "Require mode 0600 for update secrets")
    cfg = json.loads(CONFIG.read_bytes())
    validate(cfg)
    reported = False

    def emit(entries):
        nonlocal reported
        reported = True
        report(entries)

    try:
        locked_run(cfg, emit)
    except BaseException:
        if not reported:
            entries = snapshot(cfg, fetch)
            entries.pop('_target', None)
            report(entries)
        raise


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        sys.exit(f"Update stopped: {error}")
