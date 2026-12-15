"""Local Linux login fixtures. No sshd, installed hooks or live helper required."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import httpx
import pytest

from labrack import cli, mcp_server
from labrack.client import LabApiClient

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Ubuntu login hooks")
LOGIN = Path(__file__).resolve().parents[1] / "scripts" / "login"
WORKER = "http://hub.example.test:8000"
HUB = "http://127.0.0.1:8000"
CAMPUS = "https://campus.example.test:8443"
SAVED = "https://saved.example.test"
OTHER = "https://other.example.test"


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith(("LABRACK_", "LABGPU_")) or name in ("BASH_ENV", "ENV"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def render(home, origin=WORKER):
    profile = home / "labrack.sh"
    source = (LOGIN / profile.name).read_text()
    profile.write_text(source.replace("@HELPER_ORIGIN@", origin).replace(
        "/opt/labrack/.venv/bin/python", shlex.quote(sys.executable)
    ))
    return profile


def discover(home, origin=WORKER):
    profile = render(home, origin)
    result = subprocess.run(
        ["sh", "-euc", '. "$1"; . "$1"; printenv LABRACK_URL || :', "login", profile],
        capture_output=True, text=True, timeout=5, check=True,
    )
    assert result.stderr == ""
    return result.stdout.removesuffix("\n")


def check_clients(expected, explicit=None):
    requests = []

    def respond(request):
        requests.append((request.method, str(request.url).split("/api/")[0]))
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(respond)
    args = ["status", "--json"]
    if explicit:
        args.extend(["--url", explicit])
    assert cli.main(args, client_factory=lambda url, token: LabApiClient(
        base_url=url, token="", transport=transport
    )) == 0
    mcp_server._fleet_status(base_url=explicit, transport=transport, token="fixture")
    assert requests == [("GET", expected)] * 3


@pytest.mark.parametrize("origin", [WORKER, HUB])
def test_first_login_and_fresh_login_after_set_url(home, monkeypatch, origin):
    assert discover(home, origin) == origin
    assert list(home.iterdir()) == [home / "labrack.sh"]
    monkeypatch.setenv("LABRACK_URL", origin)
    check_clients(origin)
    assert cli.main(["auth", "set-url", SAVED]) == 0
    monkeypatch.delenv("LABRACK_URL")
    assert discover(home, origin) == ""
    check_clients(SAVED)


def save(directory, url):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "config.json").write_text(json.dumps({"url": url}))


def test_directory_selection(home, monkeypatch):
    modern = home / ".config/labrack"
    save(home / ".config/labgpu", SAVED)
    assert discover(home) == ""
    check_clients(SAVED)
    modern.mkdir()
    assert discover(home) == WORKER
    save(modern, OTHER)
    assert discover(home) == ""
    check_clients(OTHER)
    save(home / "legacy", SAVED)
    monkeypatch.setenv("LABGPU_CONFIG_DIR", str(home / "legacy"))
    assert discover(home) == ""
    check_clients(SAVED)
    monkeypatch.setenv("LABRACK_CONFIG_DIR", str(home / "custom"))
    assert discover(home) == WORKER
    save(home / "custom", OTHER)
    assert discover(home) == ""
    check_clients(OTHER)
    with LabApiClient(config_dir=home / "legacy", token="") as client:
        assert client.base_url == SAVED


@pytest.mark.parametrize("modern,legacy", [(OTHER, ""), ("", OTHER), (OTHER, WORKER)])
def test_explicit_overrides(home, monkeypatch, modern, legacy):
    save(home / ".config/labrack", SAVED)
    monkeypatch.setenv("LABRACK_URL", modern)
    monkeypatch.setenv("LABGPU_URL", legacy)
    assert discover(home) == modern
    check_clients(OTHER)
    check_clients(CAMPUS, explicit=CAMPUS)


@pytest.mark.parametrize("content", ["{", "[]", '{"url": 1}', '{"url": null}', None])
def test_bad_settings_remain_untouched(home, content):
    config = home / ".config/labrack/config.json"
    config.parent.mkdir(parents=True)
    if content is None:
        config.symlink_to(home / "missing")
    else:
        config.write_text(content)
    assert discover(home) == ""
    assert config.is_symlink() if content is None else config.read_text() == content


def test_motd_is_a_static_hint(home):
    banner = home / "99-labrack"
    banner.write_text((LOGIN / banner.name).read_text().replace("@CAMPUS_ORIGIN@", CAMPUS))
    banner.chmod(0o755)
    result = subprocess.run([banner], capture_output=True, text=True, check=True, env={})
    assert result.stdout == (
        f"LabRack dashboard: {CAMPUS}\n"
        "Pair your browser: run labrack auth web and open the link it prints.\n"
    )
    assert result.stderr == ""


@pytest.mark.parametrize("command", [
    "ssh command", "scp -t target", "rsync --server", "internal-sftp",
    "vscode-server", "labrack-mcp", "batch",
])
def test_quiet_startup_with_or_without_profile(home, command):
    profile = render(home)
    env = dict(os.environ, SSH_ORIGINAL_COMMAND=command)
    if command == "batch":
        env["SLURM_JOB_ID"] = "42"
    payload = b"protocol\x00data\n"

    def probe(hook):
        script = hook + 'cat; echo diagnostic >&2; exit 23'
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-euc", script, "probe", profile],
            capture_output=True, input=payload, env=env, timeout=5,
        )
        return result.stdout, result.stderr, result.returncode

    assert probe('. "$1"; . "$1"; ') == probe("") == (payload, b"diagnostic\n", 23)


def test_only_explicit_pairing_mints_a_link(home, monkeypatch, capsys):
    calls = []
    link = f"{CAMPUS}/#bind=TESTONLY"

    def mint(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json={
            "pairing_url": link, "pairing_code": "TESTONLY", "expires_at": "soon",
        })

    monkeypatch.setenv("LABRACK_URL", discover(home))
    assert cli.main(
        ["auth", "web"],
        client_factory=lambda url, token: LabApiClient(transport=httpx.MockTransport(mint)),
        assertion_provider=lambda node: {"fixture": True},
    ) == 0
    assert calls == [("POST", WORKER + "/api/v1/auth/pair/mint")]
    assert link in capsys.readouterr().out


def test_discovery_before_optional_attach(home, monkeypatch):
    save(home / ".config/labrack", "")
    monkeypatch.setenv("LABRACK_NO_AUTO_ATTACH", "1")
    monkeypatch.setenv("LABRACK_DEV_PROMPT", "off")
    assert discover(home) == WORKER
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-euc",
         '. "$1"; . "$1"; printf "%s %s %s" "$LABRACK_URL" "$LABRACK_NO_AUTO_ATTACH" "$LABRACK_DEV_PROMPT"',
         "terminal", render(home)],
        capture_output=True, text=True, check=True,
    )
    assert result.stdout == f"{WORKER} 1 off"
    assert not result.stderr
