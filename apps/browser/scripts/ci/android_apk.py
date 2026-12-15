"""Local single-account APK build receipts, independent of API 2 attestation."""

import argparse
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile

from android_cipd import (
    android_build_uses_private_inputs, check_site_lock, installed_regular_file,
    open_legacy_android_site_lock, read_android_site_config, require_legacy_android_output,
    require_sync_solutions, retire_android_access_inputs, site_lock_mode, stream_digest,
)


ROOT = Path(__file__).resolve().parents[4]
SCRIPTS = Path(__file__).resolve().parents[1]
ANDROID_CANDIDATE_OUTPUT = 'AegisAndroidCandidate'
APK = 'apks/ChromePublic.apk'
RECEIPT = '.aegis-apk-build.json'


def require_apk_output(source, output):
    relative = output.relative_to(source / 'out')
    if (not relative.parts or relative.parts[0].lower() == ANDROID_CANDIDATE_OUTPUT.lower()
            or relative.parts[0].startswith('AegisAndroidDelivery-')):
        raise ValueError(f'Reserved Android APK output: {output}')


def verify_receipt_paths(source, output):
    require_sync_solutions(source.parent, [], files=[
        (source.name, (output / name).relative_to(source).as_posix())
        for name in ('args.gn', 'build.ninja', APK, RECEIPT)
    ])


def verify_output_paths(source, output):
    require_legacy_android_output(source.parent, source, output)
    verify_receipt_paths(source, output)


def file_digest(path):
    entry = path.lstat()
    if entry.st_uid not in (0, os.geteuid()) or entry.st_mode & 0o022 or entry.st_nlink != 1:
        raise ValueError(f'Untrusted Android APK build file: {path}')
    with installed_regular_file(path, entry, 'Invalid Android APK build file') as stream:
        return stream_digest(stream).hex()


def source_identity(source, verified=None):
    sys.path.insert(0, str(SCRIPTS))
    verifier = runpy.run_path(str(SCRIPTS / 'verify-build-source.py'))
    git = verifier['git']
    env = dict(os.environ, GIT_NO_LAZY_FETCH='1')
    if (Path(git(ROOT, 'rev-parse', '--show-toplevel', env=env)).resolve() != ROOT
            or git(ROOT, 'status', '--porcelain', env=env)):
        raise ValueError('Android APK build receipt requires a clean product checkout')
    commit = git(ROOT, 'rev-parse', 'HEAD', env=env)
    product = {'commit': commit, 'tree': git(ROOT, 'rev-parse', commit + '^{tree}', env=env)}
    if verified is None:
        verified = verifier['verify_source'](source, platform='android')
    return {'schemaVersion': 1, 'kind': 'aegis-local-apk-build', 'product': product,
            'source': {name: verified[name] for name in ('chromiumBase', 'patchDirectory',
                                                        'sourceHead', 'chromiumTree', 'v8Tree')},
            'v8Head': git(source / 'v8', 'rev-parse', 'HEAD', env=env)}


def directory_identity(path):
    info = path.stat()
    return {'path': str(path), 'device': info.st_dev, 'inode': info.st_ino}


def write_receipt(path, document):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(document, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_receipt(path):
    entry = path.lstat()
    if entry.st_uid != os.geteuid() or entry.st_mode & 0o022 or entry.st_nlink != 1:
        raise ValueError(f'Untrusted Android APK build receipt: {path}')
    with installed_regular_file(path, entry, 'Invalid Android APK build receipt') as stream:
        return json.load(stream)


def configured_site_identity():
    runner = os.environ.get('AEGIS_CI_CONFIG')
    if runner:
        return read_android_site_config(runner, candidate=True)
    marker = SCRIPTS.parent / '.chromium-root'
    return read_android_site_config(marker) if os.path.lexists(marker) else None


def decode_site_identity(value):
    identity = json.loads(value)
    return None if identity is None else tuple(map(tuple, identity))


def lock_identity(descriptor):
    entry = os.fstat(descriptor)
    return f'{entry.st_dev}:{entry.st_ino}'


def bootstrap_lock(source, expected_identity, *, exclusive):
    descriptor = open_legacy_android_site_lock(source.parent, source, expected_identity=expected_identity,
                                               exclusive=exclusive)
    try:
        print(lock_identity(descriptor))
    finally:
        os.close(descriptor)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('begin', 'seal', 'verify', 'status', 'site-identity', 'bootstrap-lock',
                                              'verify-bootstrap', 'check-output'))
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path, nargs='?')
    parser.add_argument('--staged', type=Path)
    parser.add_argument('--site-identity', type=decode_site_identity)
    parser.add_argument('--lock-inode')
    parser.add_argument('--exclusive', action='store_true')
    parser.add_argument('--verified-source', type=json.loads)
    parser.add_argument('--product-commit')
    args = parser.parse_args()
    source, output = args.source, args.output
    if args.operation == 'site-identity':
        print(json.dumps(configured_site_identity()))
        return
    if args.operation == 'bootstrap-lock':
        bootstrap_lock(source, args.site_identity, exclusive=args.exclusive)
        return
    if args.operation == 'verify-bootstrap':
        if (lock_identity(8) != args.lock_inode
                or android_build_uses_private_inputs(source.parent, source, descriptor=8,
                                                     expected_identity=args.site_identity)):
            raise ValueError('Android checkout or lock changed while initializing its lock')
        return
    if args.operation != 'status':
        require_apk_output(source, output)
    if args.operation == 'check-output':
        return

    path = output / RECEIPT
    if args.operation == 'verify' and not os.path.lexists(path):
        if file_digest(args.staged) != file_digest(output / APK):
            raise ValueError('Historical Android APK changed while staging')
        print('historical-unbound')
        return

    if sys.platform.startswith('linux'):
        mode = site_lock_mode(source.parent, 8)
        if args.operation in ('begin', 'seal') and mode != 'exclusive':
            raise ValueError('Android APK compilation requires the exclusive site lock')
    else:
        check_site_lock(source.parent, 8)
    building = args.operation == 'begin'
    if building:
        current = source_identity(source, args.verified_source)
        if not args.product_commit or current['product']['commit'] != args.product_commit:
            raise ValueError('Android APK product commit does not match the Access core commit')
        retire_android_access_inputs(source.parent, source, output)
    if building or args.operation == 'seal':
        verify_output_paths(source, output)
    elif args.operation == 'status':
        if not os.path.lexists(path):
            print('historical-unbound')
            return
        require_apk_output(source, output)
        verify_receipt_paths(source, output)
    state = 'building' if args.operation == 'seal' else 'built'
    if building:
        (output / 'apks').mkdir(parents=True, exist_ok=True)
    else:
        receipt = read_receipt(path)
        if not isinstance(receipt, dict) or receipt.get('state') != state:
            raise ValueError(f'Android APK build receipt is not {state}; rebuild the APK')
        current = source_identity(source)

    current.update(sourceDirectory=directory_identity(source), outputDirectory=directory_identity(output))
    if building:
        write_receipt(path, {**current, 'state': 'building'})
        (output / APK).unlink(missing_ok=True)
        return
    if any(receipt.get(name) != value for name, value in current.items()):
        raise ValueError('Android APK build product, source or output changed')
    hashes = {name: file_digest(output / name) for name in ('args.gn', 'build.ninja', APK)}
    if args.operation == 'seal':
        write_receipt(path, {**current, 'state': 'built', 'sha256': hashes})
    else:
        if (receipt.get('sha256') != hashes
                or (args.operation == 'verify' and file_digest(args.staged) != hashes[APK])):
            raise ValueError('Android APK or build graph does not match the build receipt')
        print(file_digest(path))


if __name__ == '__main__':
    try:
        main()
    except (ImportError, OSError, ValueError) as error:
        sys.exit(f'Android APK: {error}')
