"""Create an offline pinned release from a reviewed, clean Git checkout."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile


def git(repo, *args, binary=False):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=not binary)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def files_under(root):
    files = []
    for base, dirs, names in os.walk(root, followlinks=False):
        for name in dirs + names:
            p = Path(base) / name
            mode = p.lstat().st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise ValueError(f'Link or special file: {p}')
        files.extend(Path(base) / n for n in names)
    return sorted(files, key=lambda p: os.fsencode('./' + p.relative_to(root).as_posix()))


def build_frontend(source):
    subprocess.run(['npm', 'ci'], cwd=source / 'frontend', check=True)
    subprocess.run(['npm', 'run', 'build'], cwd=source / 'frontend', check=True)


def package(repo, revision, output, builder=build_frontend, *, signing_key):
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('Revision must be a full lowercase SHA-1')
    repo, output = map(Path, (repo, output))
    if any(p.is_symlink() for path in (repo, output) for p in (path, *path.parents)):
        raise ValueError('Linked input or output path')
    repo, output = repo.resolve(strict=True), output.resolve(strict=True)
    if not output.is_dir() or output == repo or repo in output.parents:
        raise ValueError('Output must be an existing directory outside the checkout')
    if git(repo, 'rev-parse', 'HEAD').strip() != revision or git(repo, 'status', '--porcelain', '--untracked-files=no').strip():
        raise ValueError('Checkout differs from requested revision')
    if git(repo, 'cat-file', '-t', revision).strip() != 'commit':
        raise ValueError('Revision is not a commit')
    policy = git(repo, 'show', f'{revision}:config/slurm/cli_filter.lua.example', binary=True)
    runner = git(repo, 'show', f'{revision}:scripts/upgrade_labrack.sh', binary=True)
    target = output / revision
    if target.exists() or target.is_symlink():
        raise ValueError('Release already exists')
    with tempfile.TemporaryDirectory(dir=output, prefix='.release-') as temp:
        tmp = Path(temp)
        source = tmp / 'source'
        source.mkdir()
        archive_data = git(repo, 'archive', '--format=tar', revision, binary=True)
        with tarfile.open(fileobj=io.BytesIO(archive_data)) as source_archive:
            for member in source_archive.getmembers():
                if not (member.isfile() or member.isdir()) or Path(member.name).is_absolute() or '..' in Path(member.name).parts:
                    raise ValueError('Git archive contains links or unsafe paths')
            source_archive.extractall(source, filter='data')
        builder(source)
        dist = source / 'frontend' / 'dist'
        if not dist.is_dir() or dist.is_symlink() or not (dist / 'index.html').is_file() or not (dist / 'index.html').stat().st_size:
            raise ValueError('Missing built index.html')
        paths = files_under(dist)
        data = [(p.relative_to(dist).as_posix(), p.read_bytes()) for p in paths]
        for name, _ in data:
            if '\n' in name or '\r' in name or '\\' in name:
                raise ValueError('Unsupported filename for sha256sum')
        listing = b''.join(f'{digest(content)}  ./{name}\n'.encode() for name, content in data)
        archive = tmp / 'frontend.tar.gz'
        with tarfile.open(archive, 'w:gz') as tar:
            for name, content in data:
                info = tarfile.TarInfo(name)
                info.size = len(content)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(content))
        bare = tmp / 'source.git'
        subprocess.run(['git', 'clone', '--quiet', '--bare', '--no-hardlinks', str(repo), str(bare)], check=True)
        git(bare, 'update-ref', 'refs/heads/main', revision)
        bundle = tmp / 'release.bundle'
        git(bare, 'bundle', 'create', str(bundle), 'refs/heads/main')
        if git(bare, 'bundle', 'list-heads', str(bundle)).strip() != f'{revision} refs/heads/main':
            raise ValueError('Bundle ref does not match revision')
        if git(repo, 'rev-parse', 'HEAD').strip() != revision or git(repo, 'status', '--porcelain', '--untracked-files=no').strip():
            raise ValueError('Checkout changed during packaging')
        if [(p.relative_to(dist).as_posix(), p.read_bytes()) for p in files_under(dist)] != data:
            raise ValueError('Frontend changed during packaging')
        result = {'revision': revision, 'bundle_sha256': digest(listing), 'archive_sha256': digest(archive.read_bytes()),
                  'policy_sha256': digest(policy), 'runner_sha256': digest(runner), 'git_sha256': digest(bundle.read_bytes())}
        release = tmp / 'release'
        release.mkdir()
        for name in ('frontend.tar.gz', 'release.bundle'):
            (tmp / name).replace(release / name)
        (release / 'release.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
        subprocess.run(['openssl', 'dgst', '-sha256', '-sign', str(signing_key),
                        '-out', str(release / 'release.json.sig'), str(release / 'release.json')],
                       check=True)
        release.rename(target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('repo', 'revision', 'output'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--signing-key', required=True, type=Path)
    parser.add_argument('--publish', metavar='OWNER/REPO', help='Upload signed assets using gh')
    a = parser.parse_args()
    result = package(a.repo, a.revision, a.output, signing_key=a.signing_key)
    print(result)
    if a.publish:
        subprocess.run(['gh', 'release', 'create', f'labrack-{a.revision}',
                        '--repo', a.publish, '--target', a.revision, '--title', a.revision,
                        '--notes', f'Pinned LabRack release {a.revision}',
                        *(str(result / name) for name in ('release.json', 'release.json.sig',
                                                         'release.bundle', 'frontend.tar.gz'))],
                       check=True)


if __name__ == '__main__':
    main()
