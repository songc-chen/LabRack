"""Offline contract tests with three independent local receipts."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location(
    "fleet", Path(__file__).resolve().parents[1] / "scripts" / "pinned_fleet.py"
)
fleet = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fleet)
REV = "a" * 40


class Fake:
    def __init__(self):
        self.calls = []
        self.broken = False
        self.latest = "b" * 40

    def latest_revision(self, cfg):
        return self.latest

    def prepare(self, cfg, rev, work):
        for name in ("release.bundle", "frontend.tar.gz"):
            (work / name).write_bytes(b"temporary")
        (work / "dist").mkdir()
        (work / "dist/index.html").write_text("presentation")
        raw = rev.encode()
        (work / "release.json").write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def apply(self, cfg, rev, work, backup):
        assert (work / "dist/index.html").exists()
        self.calls.append(cfg["node"])
        (backup / "policy").write_text("original")

    def verify(self, cfg, rev, work):
        if self.broken:
            raise ValueError("drift")


@pytest.fixture
def nodes(tmp_path):
    peers = {k: k * 64 for k in "abc"}
    adapter = Fake()

    def relay(cfg):
        data = {}
        for key in peers:
            path = tmp_path / key / "status.json"
            data[key] = json.loads(path.read_bytes()) if path.exists() else None
        target = tmp_path / "c/target.json"
        data["_target"] = json.loads(target.read_bytes()) if target.exists() else None
        return data

    def run(node, *args):
        cfg = dict(node=node, peers=peers, role="hub" if node == "c" else "worker",
                   hub_url="http://hub.invalid", token="token", repository="example/project",
                   runner=str(fleet.LIB / "upgrade_labrack.sh"))
        fleet.run(cfg, args, adapter, tmp_path / node, adapter.relay)

    adapter.relay = relay
    for key in peers:
        (tmp_path / key).mkdir()
    run("c", "select", REV)
    return run, adapter


def test_rolling_update_and_retry(nodes):
    run, adapter = nodes
    with pytest.raises(ValueError, match="Update a first"):
        run("b")
    for key in "aabcc":
        run(key)
    assert adapter.calls == list("abc")


@pytest.mark.parametrize("fault", ["stale", "missing", "revision", "digest", "identity"])
def test_preflight_fails_closed(nodes, tmp_path, fault, capsys):
    run, adapter = nodes
    path = tmp_path / "c/target.json"
    status = json.loads(path.read_bytes())
    if fault == "missing":
        path.unlink()
    else:
        field, value = {"stale": ("timestamp", 0), "revision": ("revision", "f" * 40),
                        "digest": ("manifest", "d" * 64), "identity": ("node", "a")}[fault]
        status[field] = value
        path.write_text(json.dumps(status))
    with pytest.raises(ValueError):
        run("a")
    assert not adapter.calls
    assert "b pending" in capsys.readouterr().out


def test_partial_failure_preserves_first_snapshot(nodes, tmp_path, capsys):
    run, adapter = nodes
    run("a")
    adapter.broken = True
    with pytest.raises(ValueError, match="drift"):
        run("b")
    for node in "bc":
        with pytest.raises(ValueError, match="failed"):
            run(node)
    assert adapter.calls == list("ab")
    backup = Path(json.loads((tmp_path / "b/status.json").read_bytes())["backup"])
    assert (backup / "policy").read_text() == "original"
    log = capsys.readouterr().out
    assert "a verified" in log and "b failed" in log and str(backup) in log


def test_preparation_fails_before_apply(nodes):
    run, adapter = nodes
    def corrupt(cfg, rev, work):
        (work / "release.json").write_bytes(b"invalid")
        return "bad"

    adapter.prepare = corrupt
    with pytest.raises(ValueError, match="Manifest changed"):
        run("a")
    assert not adapter.calls


@pytest.mark.parametrize("failure", ["none", "prepare", "verify"])
def test_discard_only_downloads(nodes, tmp_path, failure):
    run, adapter = nodes
    if failure == "prepare":
        prepare = adapter.prepare

        def fail(*args):
            prepare(*args)
            raise ValueError("download interrupted")

        adapter.prepare = fail
    adapter.broken = failure == "verify"
    if failure == "none":
        run("a")
        run("a")
    else:
        with pytest.raises(ValueError):
            run("a")
    work, = (tmp_path / "a/private").glob("release-*")
    assert {p.name for p in work.iterdir()} == {"release.json"}
    assert list((tmp_path / "c/private").glob("release-*/release.bundle"))
    if failure != "prepare":
        assert list((tmp_path / "a/private").glob("backup-*/policy"))


def test_replay_and_partial_reselection(nodes, tmp_path):
    run, adapter = nodes
    path = tmp_path / "a/status.json"
    run("a")
    with pytest.raises(ValueError, match="incomplete"):
        run("c", "select", "b" * 40)
    first = path.read_bytes()
    run("b")
    run("c")
    run("c", "select", "b" * 40)
    run("a")
    run("b")
    path.write_bytes(first)
    with pytest.raises(ValueError, match="order"):
        run("c")
    assert adapter.calls == list("abcab")


def test_unavailable(nodes, capsys):
    run, adapter = nodes
    adapter.relay = lambda _: {}
    with pytest.raises(ValueError, match="Unavailable"):
        run("a")
    assert "b unknown" in capsys.readouterr().out


def test_tampered_worker_receipt(nodes, tmp_path):
    run, adapter = nodes
    run("a")
    path = tmp_path / "a/status.json"
    path.write_bytes(path.read_bytes().replace(b"verified", b"failed"))
    with pytest.raises(ValueError, match="Unavailable"):
        run("b")


def test_drift_after_success_stops_next_node(nodes):
    run, adapter = nodes
    run("a")
    adapter.broken = True
    with pytest.raises(ValueError, match="drift"):
        run("a")
    with pytest.raises(ValueError, match="failed"):
        run("b")
    assert adapter.calls == ["a"]


def test_hub_reuses_staging(nodes, tmp_path):
    run, adapter = nodes
    run("a")
    run("b")
    adapter.prepare = lambda *_: pytest.fail("Redundant download")
    run("c")
    assert len(list((tmp_path / "c/private").glob("release-*"))) == 1


def test_damaged_manifest_stops_rollout(nodes, tmp_path):
    run, adapter = nodes
    run("a")
    status = tmp_path / "a/status.json"
    receipt = json.loads(status.read_bytes())
    (tmp_path / "a/private" / receipt["work"] / "release.json").write_bytes(b"drift")
    with pytest.raises(ValueError, match="Staged manifest changed"):
        run("a")
    assert json.loads(status.read_bytes())["phase"] == "failed"
    with pytest.raises(ValueError, match="failed"):
        run("b")
    assert adapter.calls == ["a"]


@pytest.mark.parametrize("uid,mode", [(1000, 0o755), (0, 0o775), (0, 0o757)])
def test_reject_untrusted_launcher_parent(tmp_path, monkeypatch, uid, mode):
    from types import SimpleNamespace
    import stat

    def metadata(path):
        if path == tmp_path:
            return SimpleNamespace(st_uid=uid, st_mode=stat.S_IFDIR | mode)
        return SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "lstat", metadata)
        with pytest.raises(ValueError, match="protected root-owned path"):
            fleet.trusted(tmp_path / "labrack-update")


def test_link_walk_rejects_writable_intermediate(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import stat

    link = tmp_path / "python"
    unsafe = tmp_path / "mutable"
    monkeypatch.setattr(Path, "is_symlink", lambda p: p == link)
    monkeypatch.setattr(Path, "readlink", lambda p: Path("mutable/../trusted/python"))
    monkeypatch.setattr(Path, "lstat", lambda p: SimpleNamespace(
        st_uid=0, st_mode=stat.S_IFDIR | (0o777 if p == unsafe else 0o755)))
    with pytest.raises(ValueError, match="protected root-owned path"):
        fleet.trusted_link(link)


@pytest.mark.parametrize("already_reported", [False, True])
def test_failure_reports_once_after_config(monkeypatch, capsys, tmp_path, already_reported):
    from types import SimpleNamespace

    cfg = tmp_path / "config"
    cfg.write_text("{}")
    monkeypatch.setattr(fleet, "CONFIG", SimpleNamespace(read_bytes=cfg.read_bytes,
                                                            stat=lambda: SimpleNamespace(st_mode=0o600)))
    monkeypatch.setattr(fleet, "sys", SimpleNamespace(flags=SimpleNamespace(isolated=1, no_site=1)))
    monkeypatch.setattr(fleet, "os", SimpleNamespace(geteuid=lambda: 0))
    monkeypatch.setattr(fleet, "trusted", lambda *_: None)
    monkeypatch.setattr(fleet, "validate", lambda *_: None)
    entries = {"a": {"phase": "verified", "backup": "safe-copy"}}
    monkeypatch.setattr(fleet, "snapshot", lambda *_: entries)

    def fail(cfg, emit):
        if already_reported:
            emit(entries)
        raise OSError("locked")

    monkeypatch.setattr(fleet, "locked_run", fail)
    with pytest.raises(OSError, match="locked"):
        fleet.main()
    assert capsys.readouterr().out.count("safe-copy") == 1


@pytest.mark.parametrize("fault", ["restart", "unavailable", "invalid"])
def test_confirm_after_restart_only(nodes, tmp_path, monkeypatch, fault):
    run, adapter = nodes
    relay = adapter.relay
    attempts = []
    monkeypatch.setattr(fleet.time, "sleep", lambda *_: None)

    def restarting(cfg):
        data = relay(cfg)
        if adapter.calls:
            attempts.append(1)
            if fault == "invalid":
                data["a"]["mac"] = "corrupted"
            elif fault == "unavailable" or len(attempts) < 3:
                raise ConnectionRefusedError()
        return data

    adapter.relay = restarting
    if fault == "restart":
        run("a")
        assert len(attempts) == 3
    else:
        with pytest.raises(ValueError, match="Applied locally"):
            run("a")
        assert len(attempts) == (1 if fault == "invalid" else 8)
        adapter.relay = relay
        with pytest.raises(ValueError, match="applied"):
            run("b")
        run("a")
    assert adapter.calls == ["a"]
    assert json.loads((tmp_path / "a/status.json").read_bytes())["phase"] == "verified"


def test_select_latest_resolves_and_validates(nodes, tmp_path, capsys):
    run, adapter = nodes
    for key in "abc":
        run(key)
    adapter.latest = "b" * 40
    run("c", "select", "--latest")
    out = capsys.readouterr().out
    assert f"Selected {'b' * 40}" in out
    assert json.loads((tmp_path / "c/target.json").read_bytes())["revision"] == "b" * 40

    for key in "abc":
        run(key)
    with pytest.raises(ValueError, match="Already applied"):
        run("c", "select", "--latest")

    adapter.latest = "not-a-sha"
    with pytest.raises(ValueError, match="Invalid resolved revision"):
        run("c", "select", "--latest")
