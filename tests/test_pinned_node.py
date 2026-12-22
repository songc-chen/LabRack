"""Exercise the release publisher and node adapter without network or a live host."""

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest


def load_script(name):
    path = Path(__file__).parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def host(tmp_path, monkeypatch):
    node = load_script("pinned_node")
    publish = load_script("package_pinned_release")
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo).decode().strip()

    git("init", "-q", "-b", "main")
    git("config", "core.autocrlf", "false")
    git("config", "user.email", "publisher@example.invalid")
    git("config", "user.name", "Publisher")
    policy = (
        b'local default_qos = "normal"\nlocal qos_limits = {}\n'
        b'local default_partition = "main"\nlocal partition_limits = {}\n'
    )
    unit = "labrack-agent.service"
    for name, data in (
        (node.RUNNER, b"trusted runner"),
        (node.TEMPLATE, policy),
        ("scripts/systemd/" + unit, b"agent"),
    ):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    git("add", ".")
    git("commit", "-qm", "Initial")
    previous = git("rev-parse", "HEAD")
    (repo / node.TEMPLATE).write_bytes(policy + b"-- new rule\n")
    git("commit", "-qam", "Policy change")
    revision = git("rev-parse", "HEAD")

    def build(source):
        assert (source / node.TEMPLATE).read_bytes() == policy + b"-- new rule\n"
        dist = source / "frontend/dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_bytes(b"dashboard")
        (dist / "assets/main.js").write_bytes(b"client")

    key = tmp_path / "key.pem"
    monkeypatch.setattr(node, "RELEASE_KEY", tmp_path / "release.pub")
    subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout",
                    "-out", str(node.RELEASE_KEY)], check=True)
    release = publish.package(repo, revision, tmp_path, builder=build, signing_key=key)
    git("checkout", "-qb", "installed", previous)
    monkeypatch.setattr(node, "REPO", repo)
    for name in ("UNITS", "CONFIG", "SLURM", "POLICY", "PLUGIN"):
        monkeypatch.setattr(node, name, tmp_path / getattr(node, name).name)
    node.CONFIG.mkdir()
    (node.CONFIG / "local.yaml").write_bytes(b"local")
    node.UNITS.mkdir()
    (node.UNITS / unit).write_bytes(b"agent")
    (node.UNITS / node.GPU).write_bytes(b"gpu")
    node.SLURM.write_bytes(b"CliFilterPlugins=cli_filter/lua\n")
    node.POLICY.write_bytes(policy.replace(b"normal", b"dev"))
    node.PLUGIN.write_bytes(b"existing plugin")
    runner = tmp_path / "trusted"
    shutil.copyfile(repo / node.RUNNER, runner)
    cfg = dict(repository="example/LabRack", role="worker", runner=str(runner),
               extras=["route2", "jupyter"], python="/usr/bin/python3.12")
    work, backup = tmp_path / "stage", tmp_path / "backup"
    work.mkdir()
    backup.mkdir()

    def download(url, target):
        assert url == f"https://github.com/example/LabRack/releases/download/labrack-{revision}/{target.name}"
        shutil.copyfile(release / target.name, target)

    def command(*args, cwd=repo):
        if args[0] in ("git", "openssl"):
            return subprocess.check_output(args, cwd=cwd)
        if args[:3] == ("scontrol", "show", "config"):
            return node.SLURM.read_bytes()
        if args[0] == "systemctl":
            return b"inactive\n" if args[1] == "show" else b""
        pytest.fail(f"Unexpected command: {args}")

    def run_upgrade(args, cwd, check):
        assert args[0] == str(runner) and cwd == repo and check
        assert args[args.index("--revision") + 1] == revision
        assert "jupyter" in args and "route2" in args
        assert (backup / "labrack/local.yaml").is_file()
        metadata = json.loads((backup / "metadata.json").read_text())
        for source in (node.CONFIG / "local.yaml", node.POLICY):
            info = source.stat()
            assert metadata[str(source)] == dict(
                uid=info.st_uid, gid=info.st_gid, mode=info.st_mode & 0o7777,
                sha256=node._sha(source),
            )
        assert (backup / "recovery.txt").read_text().startswith(f"revision={previous}\n")
        assert (backup / node.POLICY.name).read_bytes() == node.POLICY.read_bytes()
        git("merge", "--ff-only", "FETCH_HEAD")
        shutil.copytree(work / "dist", repo / "frontend/dist")

    monkeypatch.setattr(node, "_download", download)
    monkeypatch.setattr(node, "_check_host", lambda cfg: None, raising=False)
    monkeypatch.setattr(node, "_run", command)
    monkeypatch.setattr(node, "subprocess", SimpleNamespace(run=run_upgrade, CalledProcessError=subprocess.CalledProcessError))
    return SimpleNamespace(node=node, cfg=cfg, rev=revision, work=work,
                           backup=backup, release=release, git=git)


def test_update_preserves_site_settings_and_detects_post_install_drift(host):
    h = host
    before = h.node.POLICY.read_bytes()
    digest = h.node.prepare(h.cfg, h.rev, h.work)
    assert digest == h.node._sha(h.release / "release.json")
    h.node.apply(h.cfg, h.rev, h.work, h.backup)
    assert h.git("rev-parse", "HEAD") == h.rev
    assert h.node.POLICY.read_bytes() == before + b"-- new rule\n"
    (h.node.REPO / "frontend/dist/assets/main.js").write_bytes(b"wrong")
    with pytest.raises(ValueError, match="asset drift"):
        h.node.verify(h.cfg, h.rev, h.work)


@pytest.mark.parametrize("artifact", ["frontend.tar.gz", "release.bundle"])
def test_wrong_archive_stops_selection(host, artifact):
    h = host
    (h.release / artifact).write_bytes(b"wrong")
    with pytest.raises(ValueError, match="digest"):
        h.node.prepare(h.cfg, h.rev, h.work)
    assert h.git("rev-parse", "HEAD") != h.rev


def test_policy_changed_since_selection_stops_before_upgrade(host):
    h = host
    h.node.prepare(h.cfg, h.rev, h.work)
    h.node.POLICY.write_bytes(b"manual edit")
    with pytest.raises(ValueError, match="Policy drift"):
        h.node.apply(h.cfg, h.rev, h.work, h.backup)
    assert not list(h.backup.iterdir())
    assert h.git("rev-parse", "HEAD") != h.rev


@pytest.mark.parametrize("target,reason", [
    ("POLICY", "policy drift"),
    ("SLURM", "Slurm configuration"),
    ("PLUGIN", "Slurm configuration"),
    ("CONFIG", "LabRack configuration drift"),
])
def test_configuration_drift_preserves_original(host, target, reason):
    h = host
    before = h.node.POLICY.read_bytes()
    h.node.prepare(h.cfg, h.rev, h.work)
    h.node.apply(h.cfg, h.rev, h.work, h.backup)
    path = h.node.CONFIG / "local.yaml" if target == "CONFIG" else getattr(h.node, target)
    path.write_bytes(b"unexpected")
    with pytest.raises(ValueError, match=reason):
        h.node.verify(h.cfg, h.rev, h.work)
    assert (h.backup / h.node.POLICY.name).read_bytes() == before
    assert h.git("rev-parse", "HEAD") == h.rev


@pytest.mark.parametrize("name", ["release.json", "release.json.sig"])
def test_require_publisher_signature_before_bundle_download(host, name):
    (host.release / name).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="signature"):
        host.node.prepare(host.cfg, host.rev, host.work)
    assert not (host.work / "release.bundle").exists()


def test_asset_redirect_allowlist():
    from urllib.request import Request

    node = load_script("pinned_node")
    request = Request("https://github.com/example/LabRack/releases/download/tag/asset")

    def redirect(url):
        return node._AssetRedirect().redirect_request(request, None, 302, "", {}, url)

    valid = "https://release-assets.githubusercontent.com/download?token=test"
    assert redirect(valid).full_url == valid
    for url in (valid.replace("https:", "http:"), valid.replace(".com/", ".com.evil/"),
                valid.replace(".com/", ".com@evil/"), "file:///tmp/asset"):
        with pytest.raises(ValueError, match="redirect"):
            redirect(url)

@pytest.mark.parametrize("proxy", ["https://localhost:8080", "http://user:pass@localhost:8080", "http://localhost:8080/path", "http://localhost", "http://localhost:8080?x=1"])
def test_invalid_update_proxy_fails_closed(monkeypatch, tmp_path, proxy):
    node = load_script("pinned_node")
    monkeypatch.setenv("LABRACK_UPDATE_PROXY", proxy)
    with pytest.raises(ValueError, match="Invalid update proxy"):
        node._download("https://github.com/file", tmp_path / "release.json")


def test_update_proxy_uses_connect(monkeypatch, tmp_path):
    import socketserver
    import threading

    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    requests = []
    class Proxy(socketserver.StreamRequestHandler):
        def handle(self):
            requests.append(self.rfile.readline())
            self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
    with socketserver.TCPServer(("127.0.0.1", 0), Proxy) as server:
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        monkeypatch.setenv("LABRACK_UPDATE_PROXY", f"http://127.0.0.1:{server.server_address[1]}")
        node = load_script("pinned_node")
        with pytest.raises(Exception):
            node._download("https://github.com/file", tmp_path / "release.json")
        thread.join(timeout=5)
    assert len(requests) == 1 and requests[0].startswith(b"CONNECT github.com:443 HTTP/1.")

def test_default_download_ignores_ambient_proxy(monkeypatch, tmp_path):
    node = load_script("pinned_node")
    monkeypatch.delenv("LABRACK_UPDATE_PROXY", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid.example:1")
    observed = []
    def fake_handler(proxies):
        observed.append(proxies)
        return object()
    def stop(*args):
        raise RuntimeError("captured")
    monkeypatch.setattr(node, "ProxyHandler", fake_handler)
    monkeypatch.setattr(node, "build_opener", stop)
    with pytest.raises(RuntimeError, match="captured"):
        node._download("https://github.com/file", tmp_path / "release.json")
    assert observed == [{}]


def test_latest_revision_validates_redirect_and_fails_closed(monkeypatch):
    node = load_script("pinned_node")
    rev = "a1b2c3d4" * 5
    cfg = {"repository": "owner/repo"}
    handler = node._LatestRedirect("owner/repo")
    valid = f"https://github.com/owner/repo/releases/tag/labrack-{rev}"
    assert handler.redirect_request(None, None, 302, "Found", {}, valid) is None
    assert handler.revision == rev

    for bad in (
        valid.replace("https:", "http:"),
        valid.replace("github.com", "github.com.evil"),
        f"https://github.com/other/repo/releases/tag/labrack-{rev}",
        "https://github.com/owner/repo/releases/tag/v1.0.0",
        "https://github.com/owner/repo/releases/tag/labrack-short",
    ):
        h = node._LatestRedirect("owner/repo")
        with pytest.raises(ValueError, match="Unexpected latest release redirect"):
            h.redirect_request(None, None, 302, "Found", {}, bad)

    # Full latest_revision() happy path + missing-redirect fail-closed
    class FakeOpener:
        def __init__(self, redirect_handler, location):
            self._redirect = redirect_handler
            self._location = location

        def open(self, req, timeout=30):
            assert req.get_method() == "HEAD"
            assert req.full_url == "https://github.com/owner/repo/releases/latest"
            if self._location is not None:
                self._redirect.redirect_request(req, None, 302, "Found", {}, self._location)
            return None

    monkeypatch.setattr(node, "build_opener", lambda _p, r: FakeOpener(r, valid))
    assert node.latest_revision(cfg) == rev

    monkeypatch.setattr(node, "build_opener", lambda _p, r: FakeOpener(r, None))
    with pytest.raises(ValueError, match="Could not resolve latest"):
        node.latest_revision(cfg)
