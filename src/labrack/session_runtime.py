"""Batch entry point for a single lease. Terminal steps never own this process."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from threading import Event
from typing import Callable, Sequence


def _directory() -> Path:
    return Path.home() / ".config" / "labrack"


def _prepare_directory() -> None:
    # Creating an empty modern directory would shadow legacy CLI credentials
    # and URL discovery. Keep a single settings location for legacy-only users.
    directory = _directory()
    legacy = directory.with_name("labgpu")
    if not directory.exists() and legacy.is_dir():
        info = legacy.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022 or legacy.is_symlink():
            raise ValueError("Unsafe legacy configuration directory")
        directory.symlink_to(legacy.name, target_is_directory=True)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)


def _port(lease_class: str = "dev") -> int:
    offset = 5000 if lease_class == "priority" else 0
    return 20000 + (os.getuid() + offset) % 10000


def _session_path(lease_id: str) -> Path | None:
    if not lease_id or not all(ch.isalnum() or ch in "_-" for ch in lease_id):
        return None
    return _directory() / "sessions" / f"{lease_id}.json"


def _token_file() -> Path:
    path = _directory() / "jupyter.token"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or not path.read_text().strip()
        ):
            raise ValueError("Invalid private token file")
    else:
        with os.fdopen(fd, "w") as handle:
            handle.write(secrets.token_hex(32))
    return path


def _start(port: int | None = None) -> subprocess.Popen:
    # No inherited token, server config, fallback ports or browser launch.
    resolved_port = port if port is not None else _port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("JUPYTER_")}
    env.update(JUPYTER_NO_CONFIG="1", JUPYTER_TOKEN_FILE=str(_token_file()))
    return subprocess.Popen(
        [
            sys.executable, "-I", "-m", "jupyter_server", "--no-browser",
            "--ServerApp.ip=127.0.0.1", f"--ServerApp.port={resolved_port}",
            "--ServerApp.port_retries=0", "--ServerApp.allow_remote_access=False",
        ],
        env=env, cwd=Path.home(), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _start_ticks(pid: int) -> int:
    # Linux proc_pid_stat field 22, after the parenthesized command name.
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])


def _listening(pid: int, port: int | None = None) -> bool:
    # Check ownership without sending a token to an unverified listener.
    resolved_port = port if port is not None else _port()
    proc = Path("/proc") / str(pid)
    if proc.stat().st_uid != os.getuid():
        return False
    address = f"0100007F:{resolved_port:04X}"
    with (proc / "net/tcp").open() as tcp:
        sockets = {
            f"socket:[{fields[9]}]"
            for line in tcp
            if (fields := line.split())[1] == address and fields[3] == "0A"
        }
    return bool(sockets) and any(
        os.readlink(fd) in sockets for fd in (proc / "fd").iterdir()
    )


def _load_state(lease_id: str) -> dict | None:
    per_lease = _session_path(lease_id)
    for candidate in (per_lease, _directory() / "session.json"):
        if candidate is None:
            continue
        try:
            state = json.loads(candidate.read_text())
            if isinstance(state, dict) and state.get("lease_id") == lease_id:
                return state
        except (OSError, ValueError):
            continue
    return None


def read_status(lease_id: str, job_id: str) -> dict:
    """Read local readiness only after the service has verified the live binding."""
    unavailable = {"jupyter_status": "unavailable", "jupyter_url": None}
    try:
        state = _load_state(lease_id)
        if not state or state["lease_id"] != lease_id or state["job_id"] != job_id:
            return unavailable
        lease_class = state.get("lease_class") or "dev"
        port = state.get("port") if type(state.get("port")) is int else _port(lease_class)
        if state.get("disabled"):
            return {"jupyter_status": "disabled", "jupyter_url": None}
        if state.get("collision"):
            return {**unavailable, "reason": f"Port {port} is already in use"}
        pid = state.get("pid")
        if type(pid) is int and pid > 0 and _start_ticks(pid) == state["ticks"] and _listening(pid, port):
            return {"jupyter_status": "ready", "jupyter_url": f"http://localhost:{port}"}
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    return unavailable


def stop_jupyter(lease_id: str, job_id: str) -> dict:
    """Stop only the owner's Jupyter server for this lease without touching the allocation."""
    state = _load_state(lease_id)
    if state is None:
        return {"jupyter_status": "disabled", "jupyter_url": None}
    if state.get("lease_id") != lease_id or state.get("job_id") != job_id:
        return {"jupyter_status": "unavailable", "jupyter_url": None}
    pid = state.get("pid")
    if type(pid) is int and pid > 0:
        try:
            if _start_ticks(pid) == state.get("ticks"):
                os.kill(pid, signal.SIGTERM)
        except (OSError, ValueError, IndexError):
            pass
    _publish({
        "lease_id": lease_id,
        "job_id": job_id,
        "lease_class": state.get("lease_class", "dev"),
        "port": state.get("port"),
        "disabled": True,
    })
    return {"jupyter_status": "disabled", "jupyter_url": None}


def jupyter_step_command(lease_id: str, job_id: str, *, lease_class: str = "dev") -> list[str]:
    """Build the overlapping Slurm step command that runs the lease Jupyter server."""
    cmd = [
        "srun",
        f"--jobid={job_id}",
        "--overlap",
        "--nodes=1",
        "--ntasks=1",
        "--immediate=5",
        sys.executable,
        "-m",
        "labrack.session_runtime",
        "--lease-id",
        lease_id,
    ]
    if lease_class == "priority":
        cmd.extend(["--lease-class", "priority"])
    return cmd


def ensure_jupyter_step(
    lease_id: str,
    job_id: str,
    *,
    lease_class: str = "dev",
    launcher: Callable[[Sequence[str]], subprocess.Popen] | None = None,
    wait_timeout: float = 10.0,
    poll_interval: float = 0.2,
) -> dict:
    """Idempotently start Jupyter inside a running Slurm allocation via an overlap step.

    Never starts a duplicate server when ``read_status`` already reports ``ready``
    or a port collision. Read-only status inspection remains in ``read_status``.
    """
    current = read_status(lease_id, job_id)
    if current["jupyter_status"] == "ready" or "reason" in current:
        return current

    cmd = jupyter_step_command(lease_id, job_id, lease_class=lease_class)
    if launcher is None:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    else:
        proc = launcher(cmd)

    deadline = time.monotonic() + max(0.0, wait_timeout)
    while True:
        status = read_status(lease_id, job_id)
        if status["jupyter_status"] == "ready" or "reason" in status:
            return status
        if proc is not None and proc.poll() is not None:
            return read_status(lease_id, job_id)
        if time.monotonic() >= deadline:
            return status
        time.sleep(poll_interval)


def _atomic_write_json(path: Path, state: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as temp:
        json.dump(state, temp)
    os.replace(temp.name, path)


def _publish(state: dict) -> None:
    lid = state.get("lease_id")
    if isinstance(lid, str):
        per_lease = _session_path(lid)
        if per_lease is not None:
            _atomic_write_json(per_lease, state)
    # Keep legacy session.json updated for single-lease/dev callers without clobbering another active lease.
    legacy = _directory() / "session.json"
    if state.get("lease_class", "dev") != "priority" or not legacy.exists():
        _atomic_write_json(legacy, state)
    else:
        try:
            existing = json.loads(legacy.read_text())
            if isinstance(existing, dict) and existing.get("lease_id") == lid:
                _atomic_write_json(legacy, state)
        except (OSError, ValueError):
            _atomic_write_json(legacy, state)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lease-id", required=True)
    parser.add_argument("--lease-class", choices=["dev", "priority"], default="dev")
    parser.add_argument("--no-jupyter", action="store_true")
    args = parser.parse_args()
    job_id = os.environ.get("SLURM_JOB_ID", "")
    if not job_id.isdecimal() or not args.lease_id or os.getuid() == 0:
        parser.error("Run inside an unprivileged Slurm allocation")

    port = _port(args.lease_class)
    state = {
        "lease_id": args.lease_id,
        "job_id": job_id,
        "lease_class": args.lease_class,
        "port": port,
        "disabled": args.no_jupyter,
    }
    child = None

    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        _prepare_directory()
        if not args.no_jupyter:
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    probe.bind(("127.0.0.1", port))
                except OSError:
                    state["collision"] = True
            if not state.get("collision"):
                child = _start(port)
                state.update(pid=child.pid, ticks=_start_ticks(child.pid))
        _publish(state)
    except (OSError, ValueError):
        print("Jupyter unavailable. Check private configuration and runtime.", file=sys.stderr)

    # Slurm owns termination. Disabled or failed Jupyter still permits shell steps.
    while child and child.poll() is None:
        if stop.wait(timeout=1):
            child.terminate()
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            return
    stop.wait()


if __name__ == "__main__":
    main()
