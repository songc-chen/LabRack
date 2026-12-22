"""Per-node operations for the trusted updater. Never import from the checkout."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


RELEASE_KEY = Path("/etc/labrack-update/release.pub")
REPO = Path("/opt/labrack")
UNITS = Path("/etc/systemd/system")
CONFIG = Path("/etc/labrack")
SLURM = Path("/etc/slurm/slurm.conf")
POLICY = Path("/etc/slurm/cli_filter.lua")
PLUGIN = Path("/usr/lib/slurm/cli_filter_lua.so")
TEMPLATE = "config/slurm/cli_filter.lua.example"
RUNNER = "scripts/upgrade_labrack.sh"
GPU = "labrack-gpu-perms.service"


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _run(*args, cwd=None):
    return subprocess.check_output(args, cwd=REPO if cwd is None else cwd)


def _sha(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _metadata(path):
    info = path.lstat()
    item = {"uid": info.st_uid, "gid": info.st_gid, "mode": stat.S_IMODE(info.st_mode)}
    if stat.S_ISREG(info.st_mode):
        item["sha256"] = _sha(path)
    else:
        _require(stat.S_ISDIR(info.st_mode), f"Unsupported recovery entry: {path}")
    return item


def _config_snapshot():
    _require(CONFIG.is_dir() and not CONFIG.is_symlink(), "Missing configuration directory")
    return {str(path): _metadata(path) for path in (CONFIG, *CONFIG.rglob("*"))}


def _bundle(root):
    """Match bundle_hash in upgrade_labrack.sh, with C locale sorting."""
    _require(root.is_dir() and not root.is_symlink(), "Invalid dashboard directory")
    files = []
    for path in root.rglob("*"):
        _require(not path.is_symlink(), "Linked dashboard entry")
        if path.is_dir():
            continue
        name = os.fsencode(path.relative_to(root).as_posix())
        _require(path.is_file() and not any(c in name for c in b"\\\n\r"),
                 "Unsupported dashboard entry")
        files.append((name, path))
    _require((root / "index.html").stat().st_size, "Empty dashboard")
    digest = hashlib.sha256()
    for name, path in sorted(files):
        digest.update(_sha(path).encode() + b"  ./" + name + b"\n")
    return digest.hexdigest()


class _AssetRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        _require(target.scheme == "https" and target.netloc in {
            "release-assets.githubusercontent.com", "objects.githubusercontent.com"
        }, "Unexpected release redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _LatestRedirect(HTTPRedirectHandler):
    def __init__(self, repository):
        self.repository = repository
        self.revision = None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        pattern = rf"^/{re.escape(self.repository)}/releases/tag/labrack-([0-9a-f]{{40}})$"
        match = re.fullmatch(pattern, target.path)
        _require(target.scheme == "https" and target.netloc == "github.com" and match,
                 "Unexpected latest release redirect")
        self.revision = match.group(1)
        return None


def _proxy_handler():
    proxy = os.environ.get("LABRACK_UPDATE_PROXY", "")
    if proxy:
        try:
            p = urlsplit(proxy)
            valid = (p.scheme == "http" and p.hostname and p.port and
                     p.username is None and p.password is None and
                     not p.path and not p.query and not p.fragment and
                     not any(c.isspace() for c in proxy))
        except ValueError:
            valid = False
        _require(valid, "Invalid update proxy; expected http://HOST:PORT")
    return ProxyHandler({"https": proxy} if proxy else {})


def latest_revision(cfg):
    """Resolve the newest labrack-<40-hex-SHA> release tag from GitHub."""
    repository = cfg["repository"]
    _require(re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", repository),
             "Invalid release repository")
    url = f"https://github.com/{repository}/releases/latest"
    redirect = _LatestRedirect(repository)
    client = build_opener(_proxy_handler(), redirect)
    resp = None
    try:
        resp = client.open(Request(url, method="HEAD"), timeout=30)
    except HTTPError:
        if redirect.revision is None:
            raise
    finally:
        if resp is not None:
            resp.close()
    _require(redirect.revision is not None, "Could not resolve latest labrack-<SHA> release")
    return redirect.revision


def _download(url, target):
    client = build_opener(_proxy_handler(), _AssetRedirect())
    print(f"Downloading {target.name}", flush=True)
    remaining = 65536 if target.name.startswith("release.json") else 512 * 1024**2
    with client.open(url, timeout=60) as response, target.open("xb") as out:
        _require(response.status == 200, "Unexpected release response")
        while block := response.read(65536):
            remaining -= len(block)
            _require(remaining >= 0, f"Oversized release asset: {target.name}")
            out.write(block)


def _unpack(archive, dest):
    dest.mkdir()
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle:
            rel = Path(member.name)
            _require(not rel.is_absolute() and ".." not in rel.parts, "Invalid asset path")
            if member.isdir():
                continue
            _require(member.isfile() and rel.parts, "Unexpected archive entry")
            path = dest / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as src, path.open("xb") as dst:
                shutil.copyfileobj(src, dst)


def _manifest(work, rev):
    try:
        _run("openssl", "dgst", "-sha256", "-verify", str(RELEASE_KEY),
             "-signature", "release.json.sig", "release.json", cwd=work)
    except subprocess.CalledProcessError as exc:
        raise ValueError("Invalid release signature") from exc
    manifest = json.loads((work / "release.json").read_bytes())
    _require(manifest["revision"] == rev and re.fullmatch("[a-f0-9]{40}", rev),
             "Release revision mismatch")
    for key in ("git", "bundle", "archive", "runner", "policy"):
        _require(re.fullmatch("[a-f0-9]{64}", manifest[key + "_sha256"]),
                 f"Invalid {key} digest")
    return manifest


def _check_artifacts(cfg, work, manifest):
    for name, key in (("release.bundle", "git"), ("frontend.tar.gz", "archive")):
        _require(_sha(work / name) == manifest[key + "_sha256"], f"Wrong {name} digest")
    _require(_sha(Path(cfg["runner"])) == manifest["runner_sha256"],
             "Provision the approved runner before applying this revision")


def _policy(template):
    text = template.decode()
    site = POLICY.read_text(encoding="utf-8")
    for name in ("qos_limits", "default_qos", "partition_limits", "default_partition"):
        pattern = rf"^local {name} = .+$"
        values = re.findall(pattern, site, re.M)
        _require(len(values) == 1, f"Missing or duplicate site setting: {name}")
        text, count = re.subn(pattern, lambda _: values[0], text, flags=re.M)
        _require(count == 1, f"Review policy format change: {name}")
    return text.encode()


def _check_filter():
    _require(PLUGIN.is_file() and not PLUGIN.is_symlink(), "Missing installed Lua plugin")
    pattern = rb"(?mi)^[ \t]*CliFilterPlugins[ \t]*=[ \t]*cli_filter/lua[ \t]*$"
    _require(re.search(pattern, _run("scontrol", "show", "config")),
             "Lua is not active. Schedule plugin setup separately")


def _check_host(cfg):
    """The launcher separately checks the full Git, config and environment trees."""
    for path in [RELEASE_KEY, Path(cfg["runner"]), Path(cfg["python"]), SLURM, POLICY, PLUGIN,
                 UNITS / GPU, *(UNITS / unit for unit in _apps(cfg))]:
        for entry in (*reversed(path.parents), path):
            info = entry.lstat()
            expected = stat.S_ISREG if entry == path else stat.S_ISDIR
            _require(info.st_uid == 0 and not info.st_mode & 0o022 and expected(info.st_mode),
                     f"Provision a protected, unlinked path: {entry}")
    python = REPO / ".venv/bin/python"
    _require(python.resolve(strict=True) == Path(cfg["python"]), "Unexpected interpreter")
    profiles = {"route2": "nvidia_ml_py", "mcp": "mcp", "jupyter": "jupyter_server"}
    installed = {name for name, pkg in profiles.items()
                 if any((REPO / ".venv/lib").glob(f"python*/site-packages/{pkg}-*.dist-info"))}
    _require("route2" in installed and installed == set(cfg["extras"]), "Runtime profile drift")
    for unit in [GPU, *_apps(cfg)]:
        fragment = _run("systemctl", "show", "-p", "FragmentPath", "--value", unit)
        _require(fragment.strip() == os.fsencode(UNITS / unit), f"Unexpected unit path: {unit}")
        _run("systemctl", "is-active", "--quiet", unit)
        if unit != GPU:
            user = _run("systemctl", "show", "-p", "User", "--value", unit)
            start = _run("systemctl", "show", "-p", "ExecStart", "--value", unit)
            _require(user.strip() == b"labrack" and b"path=" + os.fsencode(python) + b" ;" in start,
                     f"Unexpected service identity or interpreter: {unit}")
    if cfg["role"] == "worker":
        helper = "labrack-helper.service"
        load = _run("systemctl", "show", "-p", "LoadState", "--value", helper).strip()
        active = _run("systemctl", "show", "-p", "ActiveState", "--value", helper).strip()
        _require(load in (b"not-found", b"loaded") and active == b"inactive"
                 and not (UNITS / helper).is_symlink(), "Unexpected worker Helper state")


def prepare(cfg, rev, work):
    """Fetch a signed release from the configured public GitHub repository."""
    repository = cfg["repository"]
    _require(re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", repository),
             "Invalid release repository")
    origin = f"https://github.com/{repository}/releases/download/labrack-{rev}"
    _require(re.fullmatch("[a-f0-9]{40}", rev), "Full commit ID required")
    _require(not any(work.iterdir()), "Use a fresh release directory")
    _check_host(cfg)
    for name in ("release.json", "release.json.sig"):
        _download(f"{origin}/{name}", work / name)
    manifest = _manifest(work, rev)
    for name in ("release.bundle", "frontend.tar.gz"):
        _download(f"{origin}/{name}", work / name)
    _check_artifacts(cfg, work, manifest)
    _unpack(work / "frontend.tar.gz", work / "dist")
    _require(_bundle(work / "dist") == manifest["bundle_sha256"], "Wrong asset digest")
    with tempfile.TemporaryDirectory(dir=work) as bare:
        _run("git", "init", "--bare", "-q", cwd=bare)
        _run("git", "-c", "fetch.fsckObjects=true", "fetch", "--no-tags",
             str(work / "release.bundle"), "refs/heads/main", cwd=bare)
        _require(_run("git", "rev-parse", "FETCH_HEAD^{commit}", cwd=bare).strip()
                 == rev.encode(), "Git bundle targets another revision")
        for path, key in ((TEMPLATE, "policy"), (RUNNER, "runner")):
            data = _run("git", "cat-file", "blob", f"{rev}:{path}", cwd=bare)
            _require(hashlib.sha256(data).hexdigest() == manifest[key + "_sha256"],
                     f"Wrong Git blob: {path}")
            if path == TEMPLATE:
                (work / "cli_filter.lua").write_bytes(_policy(data))
    _check_filter()
    (work / "original.json").write_text(json.dumps({
        "config": _config_snapshot(),
        "policy": _sha(POLICY), "slurm": _sha(SLURM), "plugin": _sha(PLUGIN),
        "rendered": _sha(work / "cli_filter.lua"),
        "head": _run("git", "rev-parse", "HEAD").decode().strip(),
    }))
    return _sha(work / "release.json")


def _apps(cfg):
    return ["labrack-agent.service"] + (["labrack-helper.service"] if cfg["role"] == "hub" else [])


def _unchanged(original):
    _require(_config_snapshot() == original["config"], "LabRack configuration drift")
    _require(_sha(SLURM) == original["slurm"] and _sha(PLUGIN) == original["plugin"],
             "Slurm configuration or plugin changed")
    _check_filter()


def apply(cfg, rev, work, backup):
    """Called once under the fleet gate, with a new private backup directory."""
    _check_host(cfg)
    manifest = _manifest(work, rev)
    original = json.loads((work / "original.json").read_bytes())
    _check_artifacts(cfg, work, manifest)
    _unchanged(original)
    rendered = work / "cli_filter.lua"
    _require(_sha(rendered) == original["rendered"] and _sha(POLICY) == original["policy"],
             "Policy drift since selection")
    _require(_bundle(work / "dist") == manifest["bundle_sha256"], "Staged assets changed")
    current = _run("git", "rev-parse", "HEAD").decode().strip()
    _require(current == original["head"], "Installed revision changed since selection")
    _require(not any(backup.iterdir()), "Refusing to overwrite recovery material")
    metadata = original["config"].copy()
    saved = backup / "labrack"
    shutil.copytree(CONFIG, saved, symlinks=True)
    for name, item in metadata.items():
        copy = saved / Path(name).relative_to(CONFIG)
        _require(_metadata(copy).get("sha256") == item.get("sha256"),
                 f"Backup mismatch: {name}")
    for path in [SLURM, POLICY, UNITS / GPU, *(UNITS / app for app in _apps(cfg))]:
        metadata[str(path)] = _metadata(path)
        shutil.copy2(path, backup / path.name)
        _require(metadata[str(path)]["sha256"] == _sha(backup / path.name),
                 f"Backup mismatch: {path}")
    # Store source ownership separately. The recovery copy stays private to root.
    (backup / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
    _require(_config_snapshot() == original["config"], "LabRack configuration drift")
    record = backup / "recovery.txt"
    record.write_text(f"revision={current}\nrole={cfg['role']}\nbackup={backup}\n")
    _run("git", "fetch", "--no-tags", str(work / "release.bundle"), "refs/heads/main")
    _require(_run("git", "rev-parse", "FETCH_HEAD").strip() == rev.encode(),
             "Fetched revision mismatch")
    args = [cfg["runner"], "--role", cfg["role"], "--python", cfg["python"],
            "--revision", rev, "--dist", str(work / "dist"),
            "--bundle-sha256", manifest["bundle_sha256"], "--rollback", str(record)]
    for extra in cfg["extras"]:
        args.extend(["--extra", extra])
    subprocess.run(args, cwd=REPO, check=True)
    if original["rendered"] != original["policy"]:
        with tempfile.TemporaryDirectory(dir=POLICY.parent) as private:
            candidate = Path(private) / POLICY.name
            shutil.copyfile(rendered, candidate)
            candidate.chmod(0o644)
            candidate.replace(POLICY)
    verify(cfg, rev, work)


def verify(cfg, rev, work):
    """Read installed state only. Never submit a scheduler job."""
    _check_host(cfg)
    manifest = _manifest(work, rev)
    original = json.loads((work / "original.json").read_bytes())
    _require(_run("git", "rev-parse", "HEAD").strip() == rev.encode(), "Wrong HEAD")
    _run("git", "diff", "--quiet", "HEAD", "--")
    _require(_sha(REPO / TEMPLATE) == manifest["policy_sha256"]
             and _sha(REPO / RUNNER) == manifest["runner_sha256"], "Installed source drift")
    _require(_bundle(REPO / "frontend/dist") == manifest["bundle_sha256"],
             "Installed asset drift")
    _require(_sha(POLICY) == original["rendered"], "Installed policy drift")
    _unchanged(original)
    for unit in _apps(cfg):
        _require(_sha(UNITS / unit) == _sha(REPO / "scripts/systemd" / unit),
                 f"Installed unit differs from release: {unit}")
