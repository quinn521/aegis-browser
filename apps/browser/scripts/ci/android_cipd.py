"""Verify installed Android host tools against the CIPD archives pinned for Chromium."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess  # nosec B404 - literal argument arrays, no shell
import tempfile
import zipfile


PINS = Path(__file__).resolve().parents[2] / 'ci-pins' / 'android-cipd-linux-amd64.json'
BUNDLETOOLS = 'src/third_party/android_build_tools/bundletool/cipd'
TEST_TOOLS = 'src/third_party/hamcrest/cipd'


def stream_digest(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.digest()


def relative_path(name):
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or '..' in path.parts or path.as_posix() != name:
        raise ValueError(f'Invalid package path: {name!r}')
    return path


def installed_file(path, site):
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError(f'Installed package parent is redirected: {path}')
    if path.is_symlink():
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(site / '.cipd' / 'pkgs'):
            raise ValueError(f'Installed package file is redirected: {path}')
        return resolved
    return path


def verify_directory(directory, expected):
    """Check the union of all packages deployed into this directory."""
    pending = [directory]
    while pending:
        for path in pending.pop().iterdir():
            if stat.S_ISDIR(path.lstat().st_mode):
                pending.append(path)
            elif path.relative_to(directory).as_posix() not in expected:
                raise ValueError(f'Unexpected installed package file: {path}')


def verify_archive(archive, directory, site, pin):
    """Authenticate the reference before opening any installed file it names."""
    package = pin['package']
    with archive.open('rb') as reference:
        # CIPD SHA256 instance IDs append the hash-algorithm byte to the digest.
        identity = base64.urlsafe_b64encode(stream_digest(reference) + b'\x02').decode('ascii')
        if identity != pin['instance_id']:
            raise ValueError(f'Archive differs from pinned instance: {package}')
        with zipfile.ZipFile(reference) as contents:
            manifest = json.loads(contents.read('.cipdpkg/manifest.json'))
            if manifest['package_name'] != package:
                raise ValueError(f'Archive package name differs from {package}')
            checked = set()
            for item in contents.infolist():
                if item.is_dir() or item.filename.startswith('.cipdpkg/'):
                    continue
                relative = relative_path(item.filename)
                path = directory / relative
                if relative.as_posix() in checked or path.parent.resolve(strict=True) != path.parent:
                    raise ValueError(f'Duplicate or redirected package path: {path}')
                checked.add(relative.as_posix())
                mode = item.external_attr >> 16
                actual = path.lstat()
                if stat.S_ISLNK(mode):
                    if not stat.S_ISLNK(actual.st_mode) or os.fsencode(os.readlink(path)) != contents.read(item):
                        raise ValueError(f'Installed package symlink differs: {path}')
                    continue
                if not stat.S_ISREG(mode):
                    raise ValueError(f'Unsupported archive member: {relative}')
                path = installed_file(path, site)
                actual = path.stat()
                execute = 0o111 if mode & stat.S_IXUSR else 0
                if (not stat.S_ISREG(actual.st_mode) or actual.st_size != item.file_size or
                        actual.st_mode & 0o111 != execute or (execute and not os.access(path, os.X_OK))):
                    raise ValueError(f'Installed package file type, size or mode differs: {path}')
                with contents.open(item) as expected, path.open('rb') as installed:
                    if stream_digest(expected) != stream_digest(installed):
                        raise ValueError(f'Installed package bytes differ: {path}')
            if not checked:
                raise ValueError(f'No payload in pinned package: {package}')
            if 'version_file' in manifest:
                relative = relative_path(manifest['version_file'])
                path = installed_file(directory / relative, site)
                if (not stat.S_ISREG(path.stat().st_mode) or relative.as_posix() in checked or
                        json.loads(path.read_bytes()) != {'package_name': package, 'instance_id': identity}):
                    raise ValueError(f'Installed package version file differs: {path}')
                checked.add(relative.as_posix())
            return checked


def run_tool(argv):
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
    return subprocess.run(argv, check=True, stdout=subprocess.PIPE, text=True).stdout  # nosec B603


def required_packages(pins, profile):
    if profile not in ('apk', 'internal', 'aab'):
        raise ValueError(f'Unknown Android build profile: {profile}')
    return {path: packages for path, packages in pins['packages'].items()
            if (path != BUNDLETOOLS or profile == 'aab') and (path != TEST_TOOLS or profile == 'internal')}


def verify(source, profile, chromium_commit, *, archives=None):
    source = source.resolve(strict=True)
    pins = json.loads(PINS.read_text(encoding='utf-8'))
    if chromium_commit != pins['chromiumCommit']:
        raise ValueError('No Android CIPD pins for this Chromium commit')
    git = shutil.which('git')
    cipd = shutil.which('cipd')
    if not git or not cipd:
        raise ValueError('Android package verification requires Git and the depot_tools CIPD client')
    deps = source / 'DEPS'
    git_command = [git, '--no-replace-objects', '-C', str(source)]
    try:
        run_tool(git_command + ['merge-base', '--is-ancestor', chromium_commit, 'HEAD'])
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        raise ValueError('Chromium checkout does not descend from the pinned commit') from error
    if not stat.S_ISREG(deps.lstat().st_mode):
        raise ValueError('Chromium DEPS must be a regular file')
    for command in (['rev-parse', f'{chromium_commit}:DEPS'], ['rev-parse', 'HEAD:DEPS'],
                    ['hash-object', '--no-filters', str(deps)]):
        if run_tool(git_command + command).strip() != pins['depsBlob']:
            raise ValueError('Chromium DEPS differs from the Android tool package pins')
    site = source.parent
    required = required_packages(pins, profile)
    with tempfile.TemporaryDirectory(prefix='aegis-cipd-') as temp:
        temp = Path(temp)
        inventory = temp / 'installed.json'
        run_tool([cipd, 'installed', '-root', str(site), '-json-output', str(inventory)])
        registered = json.loads(inventory.read_text(encoding='utf-8'))['result']
        receipt = []
        for subdir, pins_for_dir in sorted(required.items()):
            directory = site / relative_path(subdir)
            if not directory.is_relative_to(source) or directory.resolve(strict=True) != directory:
                raise ValueError(f'Invalid CIPD installation directory: {directory}')
            actual = sorted((row['pin']['package'], row['pin']['instance_id']) for row in registered.get(subdir, []))
            expected = sorted((pin['package'], pin['instance_id']) for pin in pins_for_dir)
            if actual != expected:
                raise ValueError(f'Installed CIPD instances differ from Chromium DEPS: {directory}')
            expected_files = set()
            for pin in pins_for_dir:
                identity = pin['instance_id']
                if archives is None:
                    archive = temp / 'reference.cipd'
                    run_tool([cipd, 'pkg-fetch', pin['package'], '-version', identity, '-out', str(archive)])
                else:
                    archive = archives / (identity + '.cipd')
                files = verify_archive(archive, directory, site, pin)
                expected_files.update(files)
                receipt.append({'directory': subdir, 'package': pin['package'], 'instance': identity, 'files': len(files)})
                if archives is None:
                    archive.unlink()
            verify_directory(directory, expected_files)
    encoded = json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode()
    return {'chromiumCommit': chromium_commit, 'profile': profile, 'packages': receipt,
            'verifiedCipdSha256': hashlib.sha256(encoded).hexdigest()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--chromium-commit', required=True)
    parser.add_argument('--profile', choices=['apk', 'internal', 'aab'], required=True)
    parser.add_argument('--archives', type=Path, help='Read <instance-id>.cipd files from an offline reference store')
    args = parser.parse_args()
    print(json.dumps(verify(args.source, args.profile, args.chromium_commit, archives=args.archives), indent=2))
