import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tarfile

import pytest

spec = importlib.util.spec_from_file_location('package_release', Path(__file__).parents[1] / 'scripts/package_pinned_release.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def run(*args, cwd):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


@pytest.fixture
def inputs(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    run('git', 'init', '-q', cwd=repo)
    run('git', 'config', 'user.email', 'test@example.invalid', cwd=repo)
    run('git', 'config', 'user.name', 'Test', cwd=repo)
    for name, value in [('config/slurm/cli_filter.lua.example', 'policy\n'), ('scripts/upgrade_labrack.sh', 'runner\n')]:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.encode())
    run('git', 'add', '.', cwd=repo)
    run('git', 'commit', '-qm', 'fixture', cwd=repo)
    revision = run('git', 'rev-parse', 'HEAD', cwd=repo)
    out = tmp_path / 'output'
    out.mkdir()
    def builder(source):
        dist = source / 'frontend' / 'dist'
        (dist / 'assets').mkdir(parents=True)
        (dist / 'index.html').write_bytes(b'index')
        (dist / 'assets/a.js').write_bytes(b'asset')
    key = tmp_path / 'key.pem'
    run('openssl', 'genrsa', '-out', str(key), '2048', cwd=tmp_path)
    return repo, revision, out, builder, key


def test_release_matches_bundle_contract(inputs):
    repo, revision, out, builder, key = inputs
    result = module.package(repo, revision, out, builder, signing_key=key)
    assert (result / 'release.json.sig').stat().st_size > 0
    manifest = json.loads((result / 'release.json').read_text())
    h = lambda b: hashlib.sha256(b).hexdigest()
    listing = f'{h(b"asset")}  ./assets/a.js\n{h(b"index")}  ./index.html\n'.encode()
    assert manifest == {'revision': revision, 'bundle_sha256': h(listing), 'archive_sha256': h((result / 'frontend.tar.gz').read_bytes()), 'git_sha256': h((result / 'release.bundle').read_bytes()), 'policy_sha256': h(b'policy\n'), 'runner_sha256': h(b'runner\n')}
    with tarfile.open(result / 'frontend.tar.gz') as archive:
        assert sorted(archive.getnames()) == ['assets/a.js', 'index.html']
        assert all(member.isfile() for member in archive)
    refs = run('git', 'bundle', 'list-heads', str(result / 'release.bundle'), cwd=repo)
    assert refs == f'{revision} refs/heads/main'


def test_reject_dirty_checkout_and_wrong_revision(inputs):
    repo, revision, out, builder, key = inputs
    (repo / 'scripts/upgrade_labrack.sh').write_text('changed')
    with pytest.raises(ValueError, match='differs'):
        module.package(repo, revision, out, builder, signing_key=key)
    with pytest.raises(ValueError, match='full lowercase'):
        module.package(repo, revision[:8], out, builder, signing_key=key)


def test_reject_existing_output_and_bad_index(inputs):
    repo, revision, out, builder, key = inputs
    def bad_builder(source):
        (source / 'frontend' / 'dist').mkdir(parents=True)
    with pytest.raises(ValueError, match='index'):
        module.package(repo, revision, out, bad_builder, signing_key=key)
    (out / revision).mkdir()
    with pytest.raises(ValueError, match='already exists'):
        module.package(repo, revision, out, builder, signing_key=key)


def test_reject_links(inputs):
    repo, revision, out, _, key = inputs
    def link_builder(source):
        dist = source / 'frontend' / 'dist'
        (dist / 'assets').mkdir(parents=True)
        (dist / 'index.html').write_bytes(b'index')
        try:
            (dist / 'assets' / 'link').symlink_to(dist / 'index.html')
        except OSError:
            pytest.skip('Symlink creation unavailable')
    with pytest.raises(ValueError, match='Link or special'):
        module.package(repo, revision, out, link_builder, signing_key=key)


def test_build_uses_clean_archive_not_checkout_dist(inputs):
    repo, revision, out, builder, key = inputs
    stale = repo / 'frontend' / 'dist'
    stale.mkdir(parents=True)
    (stale / 'index.html').write_bytes(b'stale')
    (repo / 'untracked-secret').write_text('not part of commit')
    def checked_builder(source):
        assert not (source / 'untracked-secret').exists()
        assert not (source / 'frontend' / 'dist').exists()
        builder(source)
    result = module.package(repo, revision, out, checked_builder, signing_key=key)
    with tarfile.open(result / 'frontend.tar.gz') as archive:
        assert archive.extractfile('index.html').read() == b'index'


def test_builder_failure_leaves_no_release(inputs):
    repo, revision, out, _, key = inputs
    def broken(_source):
        raise subprocess.CalledProcessError(1, 'npm')
    with pytest.raises(subprocess.CalledProcessError):
        module.package(repo, revision, out, broken, signing_key=key)
    assert list(out.iterdir()) == []


def test_checkout_drift_during_build_stops_release(inputs):
    repo, revision, out, builder, key = inputs
    def drift(source):
        builder(source)
        (repo / 'scripts/upgrade_labrack.sh').write_text('changed')
    with pytest.raises(ValueError, match='changed during'):
        module.package(repo, revision, out, drift, signing_key=key)
    assert list(out.iterdir()) == []
