"""Exercise the actual sbatch module in an isolated local user home."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import time

import httpx
import pytest

from labrack.session_runtime import read_status


pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.getuid() == 0, reason="Unprivileged Linux lease runtime"
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SLURM_JOB_ID", "71")
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    return tmp_path / ".config/labrack"


@contextmanager
def launch(*flags):
    proc = subprocess.Popen(
        [sys.executable, "-m", "labrack.session_runtime", "--lease-id", "L7", *flags],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )
    try:
        yield proc
    finally:
        proc.terminate()
        stdout, stderr = proc.communicate(timeout=10)
        assert not stdout and not stderr


def wait_for(proc, predicate):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        assert proc.poll() is None
        status = read_status("L7", "71")
        if predicate(status):
            return status
        time.sleep(0.1)
    pytest.fail("Runtime did not reach expected state")


def test_disabled_lease_survives_disconnect(home):
    with launch("--no-jupyter") as proc:
        status = wait_for(proc, lambda value: value["jupyter_status"] == "disabled")
        assert status["jupyter_url"] is None
        assert not (home / "jupyter.token").exists()
        proc.send_signal(signal.SIGHUP)
        assert read_status("L8", "71")["jupyter_status"] == "unavailable"
        assert read_status("L7", "72")["jupyter_status"] == "unavailable"
        assert proc.poll() is None


def test_busy_port_does_not_replace_listener_or_release_lease(home):
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 20000 + os.getuid() % 10000))
        listener.listen()
        with launch() as proc:
            status = wait_for(proc, lambda value: "reason" in value)
            assert status["jupyter_status"] == "unavailable"
            assert status["jupyter_url"] is None
            assert listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
            assert not (home / "jupyter.token").exists()


def test_jupyter_reconnect(home):
    pytest.importorskip("jupyter_server")
    port = 20000 + os.getuid() % 10000
    token_file = home / "jupyter.token"
    with launch() as proc:
        status = wait_for(proc, lambda value: value["jupyter_status"] == "ready")
        assert status["jupyter_url"] == f"http://localhost:{port}"
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        token = token_file.read_text()
        assert token and token not in str(status)
        url = f"http://127.0.0.1:{port}/api/kernels"
        assert httpx.get(url, trust_env=False).status_code in (401, 403)
        headers = {"Authorization": f"token {token}"}
        assert httpx.get(url, headers=headers, trust_env=False).status_code == 200
        proc.send_signal(signal.SIGHUP)
        assert read_status("L7", "71") == status


def test_registered_kernel_survives_disconnected_client(home):
    pytest.importorskip("jupyter_server")
    pytest.importorskip("ipykernel")
    spec = Path.home() / ".local/share/jupyter/kernels/fixture"
    spec.mkdir(parents=True)
    (spec / "kernel.json").write_text(json.dumps({
        "argv": [sys.executable, "-m", "ipykernel_launcher", "-f", "{connection_file}"],
        "display_name": "Fixture", "language": "python",
    }))
    with launch() as proc:
        wait_for(proc, lambda value: value["jupyter_status"] == "ready")
        token = (home / "jupyter.token").read_text()
        url = f"http://127.0.0.1:{20000 + os.getuid() % 10000}/api/kernels"
        headers = {"Authorization": f"token {token}"}
        kernel = httpx.post(url, headers=headers, json={"name": "fixture"},
                            timeout=20, trust_env=False).raise_for_status().json()
        proc.send_signal(signal.SIGHUP)
        time.sleep(1)
        current = httpx.get(url, headers=headers, trust_env=False).raise_for_status().json()
        assert [row["id"] for row in current] == [kernel["id"]]



def test_runtime_preserves_legacy_client_settings(home, monkeypatch):
    from labrack.client import load_cli_config

    for key in ("LABRACK_CONFIG_DIR", "LABGPU_CONFIG_DIR"):
        monkeypatch.delenv(key, raising=False)
    legacy = home.with_name("labgpu")
    legacy.mkdir(parents=True, mode=0o700)
    saved = {"url": "https://saved.example.test"}
    (legacy / "config.json").write_text(json.dumps(saved))
    with launch("--no-jupyter") as proc:
        wait_for(proc, lambda value: value["jupyter_status"] == "disabled")
        assert load_cli_config() == saved
        assert (home / "config.json").samefile(legacy / "config.json")
