"""Bridge an owner-local readiness check to the node agent on Linux."""

import hashlib
import os
import socket
import struct
import sys
import threading

from labrack import session_runtime


def _address(uid, lease_id, job_id):
    key = f"{uid}:{lease_id}:{job_id}".encode()
    return b"\0labrack-" + hashlib.sha256(key).hexdigest().encode()


def _peer_uid(conn):
    credentials = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    return struct.unpack("iII", credentials)[1]


def _port(uid):
    return 20000 + uid % 10000


def ready_port(uid, lease_id, job_id):
    """Called only on the target node after matching a running allocation."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(0.15)
        conn.connect(_address(uid, lease_id, job_id))
        if _peer_uid(conn) != uid:
            return None
        reply = conn.recv(16)
        if reply == b"1":
            return _port(uid)
        if reply.startswith(b"1:"):
            try:
                parsed = int(reply[2:].decode("ascii"))
            except ValueError:
                return None
            if 20000 <= parsed < 30000:
                return parsed
    return None


def _serve(agent_uid, lease_id, job_id):
    # An abstract socket needs no shared files and disappears with the batch job.
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(_address(os.getuid(), lease_id, job_id))
            server.listen(4)
            while True:
                conn, _ = server.accept()
                with conn:
                    try:
                        if _peer_uid(conn) != agent_uid:
                            continue
                        status = session_runtime.read_status(lease_id, job_id)
                        url = status.get("jupyter_url") or ""
                        ready_value = None
                        if status["jupyter_status"] == "ready" and url.startswith("http://localhost:"):
                            raw_port = url.removeprefix("http://localhost:").rstrip("/")
                            if raw_port.isdecimal():
                                parsed = int(raw_port)
                                if 20000 <= parsed < 30000:
                                    ready_value = parsed
                        conn.sendall(f"1:{ready_value}".encode("ascii") if ready_value else b"0")
                    except (OSError, KeyError, TypeError, ValueError):
                        continue
    except OSError:
        return  # Shell access remains available if the probe cannot start.


def main():
    """Run the existing runtime in the foreground with its original arguments."""
    agent_uid = int(sys.argv.pop(1))
    lease_id = sys.argv[sys.argv.index("--lease-id") + 1]
    try:
        threading.Thread(
            target=_serve, args=(agent_uid, lease_id, os.environ["SLURM_JOB_ID"]), daemon=True
        ).start()
    except (RuntimeError, OSError, KeyError):
        pass
    session_runtime.main()


if __name__ == "__main__":
    main()
