#!/usr/bin/env python3
"""Seal an Android package and run one explicit Play or GitHub Draft stage."""
from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import sys
import xml.etree.ElementTree as ET
import zipfile


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parent / filename)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


archive = module('android_package_archive', 'android_package_archive.py')
receipt = module('android_delivery_receipt', 'android-delivery-receipt.py')
records = module('android_product_delivery', 'android_product_delivery.py')
play = module('android_play', 'android-play.py')
signer_inputs = module('android_signer_inputs', 'android_signer_inputs.py')
verifier = module('verify_aab', 'verify-aab.py')
release = module('android_github_release', 'android-github-release.py')

ROOT = Path(__file__).resolve().parents[2]
site_locks = module('android_cipd', ROOT / 'apps/browser/scripts/ci/android_cipd.py')
sys.path.insert(0, str(ROOT / 'apps/browser/scripts/ci'))
build_snapshots = module('android_build_snapshot', ROOT / 'apps/browser/scripts/ci/android_build_snapshot.py')
REPOSITORY = archive.REPOSITORY
PACKAGE_OPERATIONS = frozenset({'package', 'package-upload', 'draft'})
LOCAL_BUILD_DIRECTORIES = ('site', 'src', 'outputParent')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def plan_from_env():
    value = json.loads(os.environ['ANDROID_DELIVERY_PLAN'])
    require(isinstance(value, dict), 'Android delivery plan is invalid')
    return value


def git_output(*args):
    return subprocess.check_output(['git', '--no-replace-objects', *args], cwd=ROOT, text=True).strip()


def verify_bundle_shell_drivers(root, product_commit, *, retiring_original=False):
    for name in ('build-android.sh', 'build-android-access-core.sh', 'android-build-profile.sh', 'common.sh'):
        relative = 'apps/browser/scripts/' + name
        path = root / relative
        if retiring_original and name == 'build-android-access-core.sh':
            entry = subprocess.check_output(
                ['git', '--no-replace-objects', 'ls-tree', '-z', product_commit, '--', relative], cwd=root)
            if not entry:
                require(not os.path.lexists(path), f'Unexpected driver in original producer checkout: {relative}')
                continue
        committed = subprocess.check_output(
            ['git', '--no-replace-objects', 'show', f'{product_commit}:{relative}'], cwd=root)
        require(not path.is_symlink() and path.is_file() and path.read_bytes() == committed,
                f'Android App Bundle source driver differs from the producer commit: {relative}')


def source_identity(root=ROOT, *, retiring_original=False):
    require(git_output('-C', str(root), 'status', '--porcelain', '--untracked-files=all') == '',
            'Android packaging requires a clean committed source')
    sha = git_output('-C', str(root), 'rev-parse', 'HEAD')
    tree = git_output('-C', str(root), 'rev-parse', sha + '^{tree}')
    metadata = json.loads((root / 'apps/browser/args/android-delivery-version.json').read_text(encoding='utf-8'))
    # Only the original producer checkout may use the old independent versionCode.
    if retiring_original and isinstance(metadata, dict) and set(metadata) == {'versionName', 'versionCode'}:
        version, code = metadata['versionName'], metadata['versionCode']
        require(isinstance(version, str) and version.count('.') == 2, 'Android versionName must have three components')
    else:
        product = receipt.android_version.product_from_metadata(metadata)
        version, code = receipt.android_version.coordinates(product)
        code = str(code)
    receipt.require_version_code(version, code)
    if retiring_original or (root / '.git').exists():
        verify_bundle_shell_drivers(root, sha, retiring_original=retiring_original)
    return {'sha': sha, 'tree': tree, 'version': version, 'build': code}


def zip_symbols(out_dir, destination):
    libraries = [path for path in Path(out_dir, 'lib.unstripped').rglob('*.so') if path.is_file() and not path.is_symlink()]
    require(libraries, 'The Android producer did not generate unstripped native libraries for Release')
    with zipfile.ZipFile(destination, 'x') as zipped:
        for path in libraries:
            zipped.write(path, path.relative_to(out_dir / 'lib.unstripped').as_posix())
    archive.assert_symbols(destination)


def producer_output(run_id):
    chromium = Path(os.environ['CHROMIUM_ROOT']).resolve(strict=True)
    output = chromium / 'src' / 'out' / f'AegisAndroidDelivery-{run_id}-1'
    require(output.resolve() == output, 'Android producer requires a physical Chromium source and output path')
    return chromium, output


def delivery_site_identity():
    configured = os.environ.get('AEGIS_ANDROID_DELIVERY_SITE')
    require(configured, 'Android delivery requires AEGIS_ANDROID_DELIVERY_SITE from the workflow repository configuration')
    return site_locks.android_site_identity(configured)


def delivery_input_mode(site, lock_fd, expected_identity):
    # The direct compile entrypoint predates independent site configuration and
    # always requires authenticated private inputs.
    if expected_identity is None:
        return True
    return site_locks.android_build_uses_private_inputs(
        site, site / 'src', descriptor=lock_fd, expected_identity=expected_identity)


def retained_producer_snapshot(chromium, output):
    parent = Path(os.environ['AEGIS_ANDROID_PRIVATE_BUILD_ROOT'])
    return build_snapshots.retained_snapshot(chromium, output, parent)


def private_producer_output(chromium, output):
    record = retained_producer_snapshot(chromium, output)
    return Path(record['job']), Path(record['privateOutput'])


def producer_site_id(site, lock_fd, *, create=False):
    # A per-site directory survives remounts. The compile job sends its identity
    # directly to retirement, including when a retry sees no remaining output.
    prefix = '.aegis-producer-site-'
    registration = site_locks.site_registration(site)
    if registration is not None:
        site_locks.site_coordination(site, required=True)
        site_locks.check_site_lock(site, lock_fd)
        return registration['siteId']
    with signer_inputs.open_directory(site) as directory:
        site_locks.check_site_lock(site, lock_fd)
        if lock_fd is not None:
            require(os.path.samestat(os.fstat(lock_fd), os.stat('.aegis-cipd.lock', dir_fd=directory, follow_symlinks=False)),
                    'Use the original Android producer site')
        markers = [name for name in os.listdir(directory) if name.startswith(prefix)]
        if not markers and create:
            require(os.fstat(directory).st_uid == os.geteuid(),
                    'Have the CI administrator provision the shared site coordination directory')
            name = prefix + secrets.token_hex(16)
            os.mkdir(name, 0o700, dir_fd=directory)
            markers.append(name)
        require(len(markers) == 1 and re.fullmatch(re.escape(prefix) + '[0-9a-f]{32}', markers[0])
                and stat.S_ISDIR(os.stat(markers[0], dir_fd=directory, follow_symlinks=False).st_mode),
                'Use the original Android producer site')
        site_locks.check_site_lock(site, lock_fd)
        return markers[0][len(prefix):]


def require_producer_output(output, run_id, sha, marker_name='.aegis-producer'):
    marker = output / marker_name
    require(output.is_dir() and output.resolve() == output and marker.is_file() and not marker.is_symlink()
            and marker.read_text() == f'{run_id}\n{sha}\n', 'Cannot prove ownership of Android producer output')


def chromium_trees(chromium):
    return {
        name: subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD^{tree}'], text=True).strip()
        for name, path in (('chromium', chromium / 'src'), ('v8', chromium / 'src/v8'))
    }


def signer_assets():
    name = os.environ.get('AEGIS_ANDROID_SIGNER_RUNNER_NAME')
    require(name and os.environ.get('RUNNER_NAME') == name,
            'Android signer job does not match the admitted runner')
    home = signer_inputs.private_home(ROOT)
    jar = signer_inputs.private_file(home, home / 'tools/bundletool.jar')
    digest = os.environ['AEGIS_ANDROID_SIGNER_BUNDLETOOL_SHA256']
    require(release.is_sha(digest, 64) and archive.sha256(jar) == digest,
            'Private Android bundletool differs from its pinned SHA-256')
    return home, jar


def verify_manifest_with_jar(jar, aab, build, version_name):
    output = subprocess.run(['java', '-jar', str(jar), 'dump', 'manifest',
                             '--bundle=' + str(aab), '--module=base'],
                            capture_output=True, timeout=120, check=True)
    manifest = ET.fromstring(output.stdout)
    android = '{http://schemas.android.com/apk/res/android}'
    application = manifest.find('application')
    require(manifest.tag == 'manifest' and manifest.get('package') == archive.APPLICATION_ID
            and manifest.get(android + 'versionCode') == build,
            'Generated Android bundle package or versionCode differs from the producer')
    if version_name is not None:
        require(manifest.get(android + 'versionName') == version_name,
                'Generated Android bundle versionName differs from the producer')
    require(application is not None and application.get(android + 'debuggable', 'false') == 'false',
            'Generated App Bundle is debuggable')


def producer_spool(run_id):
    if not os.environ.get('AEGIS_ANDROID_HANDOFF_ROOT'):
        return None, 'local'
    slot = signer_inputs.spool_directory(run_id)
    source = signer_inputs.require_handoff_mount(slot.parent, readonly=False)
    return slot, hashlib.sha256(json.dumps(source).encode()).hexdigest()


def volume_bindings(reservation, output, spool):
    identity = reservation.name.removeprefix(site_locks.RESERVATION_PREFIX)
    markers = [output.parent / f'.aegis-output-binding-{identity}']
    if spool is not None:
        markers.append(spool.parent / f'.aegis-handoff-binding-{identity}')
    return markers


def published_reservation(site, run_id, *, root_fds=None):
    prefix = f'{site_locks.RESERVATION_PREFIX}{run_id}-'
    roots = site_locks.site_reservation_roots(site) if root_fds is None else root_fds
    entries = [root / name for root in roots for name in os.listdir(root if root_fds is None else root_fds[root])
               if name.startswith(prefix)]
    require(len(entries) <= 1, f'Ambiguous reservations for Android delivery run {run_id}')
    return entries[0] if entries else None


def require_output_mount(output, output_fd):
    require(os.path.samestat(os.fstat(output_fd), output.parent.lstat()),
            'Use the registered producer output mount')


def require_local_output_mount(output, output_fd):
    require_output_mount(output, output_fd)
    entry = output.lstat()
    require(stat.S_ISDIR(entry.st_mode) and entry.st_dev == os.fstat(output_fd).st_dev,
            'Use the registered producer output mount')


def local_build_identity(site, out, output_fd, expected_identity):
    with (signer_inputs.open_directory(site) as site_fd,
          signer_inputs.open_directory('src', dir_fd=site_fd) as source_fd):
        paths = (site, site / 'src', out.parent)
        fds = (site_fd, source_fd, output_fd)
        entries = tuple(map(os.fstat, fds))
        require(tuple((entry.st_dev, entry.st_ino) for entry in entries[:2]) == expected_identity,
                'Android checkout differs from the configured site and active source')
        proof = {role: {'filesystemUuid': signer_inputs.filesystem_uuid(path, fd), 'inode': entry.st_ino}
                 for role, path, fd, entry in zip(LOCAL_BUILD_DIRECTORIES, paths, fds, entries)}
        require(all(os.path.samestat(entry, path.lstat()) for entry, path in zip(entries, paths)),
                'Android local delivery directories changed during filesystem UUID verification')
    return proof


def publish_reservation(site, output, run_id, sha, spool, spool_identity, *,
                        output_fd, handoff_fd=None, lock_fd=None, nonce=None):
    require(published_reservation(site, run_id) is None, f'Android delivery run {run_id} already has a reservation')
    producer_site_id(site, lock_fd, create=True)
    require_output_mount(output, output_fd)
    nonce = secrets.token_hex(16) if nonce is None else nonce
    coordination = site_locks.site_coordination(site, required=True)
    reservation = coordination / f'{site_locks.RESERVATION_PREFIX}{run_id}-{sha}-{spool_identity}-{nonce}'
    # Bind both markers to the directories held during compilation. They survive
    # subsequent mounts of the original volumes and interrupted retirement.
    markers = volume_bindings(reservation, output, spool)
    bindings = [(markers[0], output_fd)]
    if spool is not None:
        require(handoff_fd is not None and os.path.samestat(os.fstat(handoff_fd), spool.parent.lstat()),
                'Android signing handoff mount changed before reservation')
        bindings.append((markers[1], handoff_fd))
    created = []
    with (signer_inputs.open_directory(coordination) as coordination_fd,
          signer_inputs.open_directory(output.name, dir_fd=output_fd) as run_fd):
        try:
            for marker, directory_fd in bindings:
                os.mkdir(marker.name, 0o700, dir_fd=directory_fd)
                created.append((marker.name, directory_fd))
            require_volume_bindings(reservation, output, spool)
            site_locks.check_site_lock(site, lock_fd)
            check_owner_at(run_fd, '.aegis-build-owner', run_id, sha, sync=True)
            os.fsync(run_fd)
            for _, directory_fd in bindings:
                os.fsync(directory_fd)
            # Sync can block. Recheck the bindings and lease at publication.
            require_volume_bindings(reservation, output, spool)
            site_locks.check_site_lock(site, lock_fd)
            require_output_mount(output, output_fd)
            require(os.path.samestat(os.fstat(run_fd), output.lstat()),
                    'Android producer output changed before reservation')
            if spool is not None:
                require(os.path.samestat(os.fstat(handoff_fd), spool.parent.lstat()),
                        'Android signing handoff mount changed before reservation')
            require(os.path.samestat(os.fstat(coordination_fd), coordination.lstat()),
                    'Use the registered site coordination mount')
            os.mkdir(reservation.name, 0o700, dir_fd=coordination_fd)
            os.fsync(coordination_fd)
            require(os.path.samestat(os.fstat(coordination_fd), coordination.lstat()),
                    'Use the registered site coordination mount')
        finally:
            # Once the reservation exists, a failed sync must leave its bindings
            # available for failed-compile recovery.
            if entry_at(coordination_fd, reservation.name) is None:
                for name, directory_fd in reversed(created):
                    os.rmdir(name, dir_fd=directory_fd)
    return reservation


def require_volume_bindings(reservation, output, spool):
    require(all(marker.is_dir() and not marker.is_symlink()
                for marker in volume_bindings(reservation, output, spool)),
            'Use the registered producer output mount and signing handoff mount')


def current_reservation(site, output, run_id, sha, spool, spool_identity):
    reservation = published_reservation(site, run_id)
    if reservation is not None:
        expected = re.escape(f'{site_locks.RESERVATION_PREFIX}{run_id}-{sha}-{spool_identity}-') + '[0-9a-f]{32}'
        require(re.fullmatch(expected, reservation.name) and reservation.is_dir() and not reservation.is_symlink(),
                'Use the registered producer output mount and signing handoff mount')
        require_volume_bindings(reservation, output, spool)
    return reservation


def empty_child_at(parent_fd, name, error, *, missing_ok=False, owner=None):
    entry = entry_at(parent_fd, name)
    if entry is None and missing_ok:
        return None
    require(entry is not None and stat.S_ISDIR(entry.st_mode) and entry.st_dev == os.fstat(parent_fd).st_dev,
            error)
    if owner is not None:
        require(entry.st_uid == owner and entry.st_mode & 0o077 == 0, error)
    try:
        with signer_inputs.open_directory(name, dir_fd=parent_fd) as child_fd:
            require(os.path.samestat(os.fstat(child_fd), entry) and not os.listdir(child_fd), error)
    except PermissionError:
        # A migrated legacy reservation or nonce marker can be admin-owned
        # with mode 0700. Its held parent still permits an empty-only rmdir.
        if owner is not None:
            raise
    return entry


def reservation_volume_witness(fd, error, *, create=False):
    # An empty directory encodes its identity in its name, so creation never
    # leaves partly written content to repair. A retry can reuse it after mkdir.
    prefix = '.aegis-delivery-volume-'
    names = [name for name in os.listdir(fd) if name.startswith(prefix)]
    if not names and create:
        name = prefix + secrets.token_hex(16)
        os.mkdir(name, 0o700, dir_fd=fd)
        names.append(name)
    require(len(names) == 1 and re.fullmatch(re.escape(prefix) + '[0-9a-f]{32}', names[0]), error)
    empty_child_at(fd, names[0], error, owner=os.geteuid())
    return names[0][len(prefix):]


@contextmanager
def held_reservation_roots(site, check_mounts):
    roots = site_locks.site_reservation_roots(site)
    with ExitStack() as directories:
        fds = {root: directories.enter_context(signer_inputs.open_directory(root)) for root in roots}

        def check_parents():
            check_mounts()
            require(site_locks.site_reservation_roots(site) == tuple(fds)
                    and all(os.path.samestat(os.fstat(fd), root.lstat()) for root, fd in fds.items()),
                    'Use the registered site coordination mount')

        check_parents()
        yield fds, check_parents


@contextmanager
def release_reservation(site, output, run_id, sha, operation, lock_fd, mounts, *, expected_site=None, private_parent=None):
    """Preflight the reservation, then release it after the caller's checks and cleanup."""
    spool, spool_identity, output_fd, handoff_fd, check_mounts = mounts
    changed = 'Android delivery reservation changed during cleanup'
    if expected_site is not None:
        require(producer_site_id(site, lock_fd) == expected_site, 'Use the original Android producer site')
    reservation = published_reservation(site, run_id)

    def read_private_proof():
        if operation == 'retire':
            return build_snapshots.private_retirement_preflight(site, output, private_parent)
        return None

    initial_private = read_private_proof()

    def ready_private_proof():
        proof = read_private_proof()
        if proof is None:
            require(initial_private is None, 'Private retirement proof disappeared during cleanup')
        else:
            retirement = proof.get('retirement', {})
            require(proof['retired'] and retirement.get('runId') == str(run_id) and retirement.get('productCommit') == sha,
                    'Cannot verify the completed Android private retirement')
        return proof

    if reservation is None:
        yield None, False
        private = ready_private_proof()
        # A previous invocation may have unlinked the pending name and failed
        # its final sync. Legacy retirement can also provision a root above.
        with held_reservation_roots(site, check_mounts) as (root_fds, check_parents):
            require(published_reservation(site, run_id, root_fds=root_fds) is None, changed)
            for fd in root_fds.values():
                check_parents()
                require(read_private_proof() == private, 'Private retirement changed during cleanup')
                os.fsync(fd)
                check_parents()
            require(published_reservation(site, run_id, root_fds=root_fds) is None, changed)
            if private is not None:
                require(ready_private_proof() == private, 'Private retirement changed during cleanup')
                private_fd = root_fds[site_locks.site_coordination(site)]
                build_snapshots.finish_private_retirement(site, output, directory_fd=private_fd)
                check_parents()
        return

    error = 'Use the registered producer output mount and signing handoff mount'
    run_prefix = f'{site_locks.RESERVATION_PREFIX}{run_id}-'
    active_prefix = f'{run_prefix}{sha}-{spool_identity}-'
    active_nonce = re.fullmatch(re.escape(active_prefix) + '([0-9a-f]{32})', reservation.name)
    pending = active_nonce is None
    if pending:
        match = re.fullmatch(re.escape(run_prefix) + r'cleanup-(retire|recover)-([0-9a-f]{32})-[0-9a-f]{64}',
                             reservation.name)
        require(match is not None, error)
        require(match[1] == operation, 'Android delivery cleanup is pending for a different operation')
        nonce = match[2]
    else:
        nonce = active_nonce[1]
    active = reservation.with_name(active_prefix + nonce)
    markers = volume_bindings(active, output, spool)
    bindings = list(zip(markers, (output_fd, handoff_fd)))
    require(all(fd is not None for _, fd in bindings), error)
    require_removable_reservation(reservation)

    with (held_reservation_roots(site, check_mounts) as (root_fds, check_parents),
          ExitStack() as legacy_coordination):
        coordination_fd = root_fds[reservation.parent]
        legacy_site = not pending and len(root_fds) == 1
        site_id = None if legacy_site else producer_site_id(site, lock_fd)
        root_role = '.' if reservation.parent == site else reservation.parent.name
        entry = empty_child_at(coordination_fd, reservation.name, changed)

        def sync(fd):
            check_parents()
            os.fsync(fd)
            check_parents()

        def cleanup_name(private=None, *, create=False, legacy=False):
            witnesses = {role: reservation_volume_witness(fd, error, create=create)
                         for role, (_, fd) in zip(('output', 'handoff'), bindings)}
            if operation == 'retire' and not legacy:
                witnesses['private'] = None if private is None else private['retirement']['storage']
            # The active name binds the source, nonce and local/shared route.
            # Directory identities in the record must survive a remount.
            proof = [active.name, site_id, root_role, operation, witnesses]
            digest = hashlib.sha256(json.dumps(proof, sort_keys=True, separators=(',', ':')).encode('ascii')).hexdigest()
            return f'{run_prefix}cleanup-{operation}-{nonce}-{digest}'

        def check_record(name):
            check_parents()
            require(published_reservation(site, run_id, root_fds=root_fds) == reservation.with_name(name)
                    and os.path.samestat(entry, empty_child_at(coordination_fd, name, changed)), changed)

        check_record(reservation.name)
        legacy_pending = False
        if pending:
            legacy_pending = operation == 'retire' and cleanup_name(legacy=True) == reservation.name
            if legacy_pending:
                # Old pending names are identical for public-only cleanup and
                # interrupted private cleanup that already lost its proof.
                require(initial_private is not None, 'Cannot verify private retirement for the legacy pending reservation')
            else:
                require(initial_private is None or 'retirement' in initial_private, error)
                require(cleanup_name(initial_private) == reservation.name, error)
        for marker, fd in bindings:
            empty_child_at(fd, marker.name, error, missing_ok=pending)
        yield reservation, pending
        private = ready_private_proof()

        def check_cleanup(name):
            check_record(name)
            require(ready_private_proof() == private, 'Private retirement changed during cleanup')
            require(cleanup_name(private, legacy=legacy_pending) == name, error)

        if legacy_site:
            # The active reservation predates site coordination. Its original
            # root stays held even if legacy retirement provisioned coordination.
            check_mounts()
            require(os.path.samestat(os.fstat(coordination_fd), site.lstat()), changed)
            for marker, fd in bindings:
                empty_child_at(fd, marker.name, error)
            site_id = producer_site_id(site, lock_fd, create=True)
            root = site_locks.site_coordination(site, required=True)
            root_fds[root] = legacy_coordination.enter_context(signer_inputs.open_directory(root))
            check_record(reservation.name)
            sync(coordination_fd)  # Make the site identity durable before binding it into the pending name.

        check_record(reservation.name)
        if pending:
            name = reservation.name
        else:
            for marker, fd in bindings:
                empty_child_at(fd, marker.name, error)
            name = cleanup_name(private, create=True)
            for _, fd in bindings:
                sync(fd)
            require(cleanup_name(private) == name, error)
            for marker, fd in bindings:
                empty_child_at(fd, marker.name, error)
            check_record(reservation.name)
            require(ready_private_proof() == private, 'Private retirement changed during cleanup')
            require(entry_at(coordination_fd, name) is None, 'Android delivery cleanup destination already exists')
            os.rename(reservation.name, name, src_dir_fd=coordination_fd, dst_dir_fd=coordination_fd)

        # Sync the rename even during replay, where the pending name could be
        # visible after an interrupted sync. No binding may disappear earlier.
        check_cleanup(name)
        sync(coordination_fd)
        check_cleanup(name)
        entries = [empty_child_at(fd, marker.name, error, missing_ok=pending) for marker, fd in bindings]
        for (marker, fd), original in zip(bindings, entries):
            check_cleanup(name)
            current = empty_child_at(fd, marker.name, error, missing_ok=pending)
            require((current is None and original is None)
                    or (current is not None and original is not None and os.path.samestat(current, original)), error)
            if current is not None:
                os.rmdir(marker.name, dir_fd=fd)
            sync(fd)

        check_cleanup(name)
        require(all(entry_at(fd, marker.name) is None for marker, fd in bindings), error)
        os.rmdir(name, dir_fd=coordination_fd)
        sync(coordination_fd)
        if private is not None:
            require(ready_private_proof() == private, 'Private retirement changed during cleanup')
            private_fd = root_fds[site_locks.site_coordination(site)]
            build_snapshots.finish_private_retirement(site, output, directory_fd=private_fd)
            check_parents()


def require_removable_reservation(reservation):
    if reservation is None:
        return
    parent, entry = reservation.parent.stat(), reservation.lstat()
    permitted = os.access(reservation.parent, os.W_OK | os.X_OK, effective_ids=True)
    if parent.st_mode & stat.S_ISVTX and os.geteuid() not in (0, parent.st_uid, entry.st_uid):
        permitted = False
    require(permitted,
            'CI administrator migration required before Android retirement: move the legacy reservation '
            'under the existing site lock into builder-owned coordination, preserving its name and volume bindings; then retry')


def entry_at(directory_fd, name):
    try:
        return os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def check_owner_at(fd, marker, run_id, sha, *, sync=False):
    expected = f'{run_id}\n{sha}\n'.encode('ascii')
    ownership = entry_at(fd, marker)
    require(ownership and stat.S_ISREG(ownership.st_mode), 'Cannot prove ownership of Android producer output')
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(marker, flags, dir_fd=fd), 'rb') as stream:
        require(os.path.samestat(ownership, os.fstat(stream.fileno())) and stream.read(len(expected) + 1) == expected,
                'Cannot prove ownership of Android producer output')
        if sync:
            os.fsync(stream.fileno())


def remove_recorded_output(path, run_id, sha, marker_name='.aegis-producer', *, parent_fd):
    if parent_fd is None:
        return  # This legacy output parent was already absent.
    name = path.name
    retiring = f'.{name}.retiring-{sha}'
    if entry_at(parent_fd, name) is not None:
        with signer_inputs.open_directory(name, dir_fd=parent_fd) as original:
            check_owner_at(original, marker_name, run_id, sha)
            require(entry_at(parent_fd, retiring) is None, 'Android producer retirement destination already exists')
            os.rename(name, retiring, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            require(os.path.samestat(os.fstat(original), os.stat(retiring, dir_fd=parent_fd, follow_symlinks=False)),
                    'Android producer output changed during retirement')
    if entry_at(parent_fd, retiring) is None:
        return
    with signer_inputs.open_directory(retiring, dir_fd=parent_fd) as fd:
        if entry_at(fd, marker_name) is not None:
            check_owner_at(fd, marker_name, run_id, sha)
            # Keep the retirement name and cleaned directory recoverable before
            # removing the ownership proof, including after an interrupted rename.
            os.fsync(parent_fd)
            with os.scandir(fd) as children:
                for child in list(children):
                    if child.name == marker_name:
                        continue
                    if child.is_dir(follow_symlinks=False):
                        shutil.rmtree(child.name, dir_fd=fd)
                    else:
                        os.unlink(child.name, dir_fd=fd)
            require(os.listdir(fd) == [marker_name], 'Android producer retirement directory still contains files')
            os.fsync(fd)
            os.unlink(marker_name, dir_fd=fd)
        # Without a marker only the already-empty retirement directory may be removed.
        require(os.path.samestat(os.fstat(fd), os.stat(retiring, dir_fd=parent_fd, follow_symlinks=False)),
                'Android producer retirement directory changed')
        os.rmdir(retiring, dir_fd=parent_fd)


@contextmanager
def retirement_mounts(site, output, run_id, lock_fd):
    with ExitStack() as directories:
        spool, identity = producer_spool(run_id)
        handoff_fd = directories.enter_context(signer_inputs.open_directory(spool.parent)) if spool is not None else None
        try:
            output_fd = directories.enter_context(signer_inputs.open_directory(output.parent))
        except FileNotFoundError:
            output_fd = None

        def check_mounts():
            site_locks.check_site_lock(site, lock_fd)
            if output_fd is None:
                require(not os.path.lexists(output.parent), 'Android producer output mount changed during retirement')
            else:
                require_output_mount(output, output_fd)
            if spool is not None:
                require(producer_spool(run_id) == (spool, identity)
                        and os.path.samestat(os.fstat(handoff_fd), spool.parent.lstat()),
                        'Android signing handoff mount changed during retirement')

        check_mounts()
        yield spool, identity, output_fd, handoff_fd, check_mounts


def require_legacy_signing_route(record, spool, handoff_fd):
    run_id, sha = record['origin']['runId'], record['origin']['sourceSha']
    run = {**release._get_run(run_id), 'jobs': release._get_jobs(run_id)}
    signer = release._package_job(run, run_id, sha, same_run=True)
    builder = release._successful_job(run, release.PREFIXES[run['path']] + 'compile')
    require(signer['id'] == record.get('package_job_id') and release.is_id(signer.get('runner_id'))
            and release.is_id(builder.get('runner_id')), 'Cannot identify the original Android builder and signer')
    require((builder['runner_id'] != signer['runner_id']) == (spool is not None),
            'Use the original Android signing route for legacy retirement')
    if spool is not None:
        slots = [name for name in (spool.name, f'.{spool.name}.retiring-{sha}') if entry_at(handoff_fd, name) is not None]
        require(len(slots) == 1, 'Cannot prove the original legacy Android signing handoff')
        with signer_inputs.open_directory(slots[0], dir_fd=handoff_fd) as slot_fd:
            check_owner_at(slot_fd, '.aegis-producer', run_id, sha)


def retain_legacy_retirement_proof(site, lock_fd, output_fd, record, spool, spool_identity, handoff_fd, *, owned, reserved):
    run_id, sha = record['origin']['runId'], record['origin']['sourceSha']
    # Older compile jobs did not publish a site ID. Bind verified ownership to
    # the original site, output volume and signing route before removing anything.
    error = 'Cannot prove the original Android producer site for legacy retirement'
    require(output_fd is not None, error)
    site_id = producer_site_id(site, lock_fd, create=owned)
    prefix = f'.aegis-legacy-retirement-{run_id}-{sha}-{site_id}-'
    proof = prefix + spool_identity
    existing = [name for name in os.listdir(output_fd) if name.startswith(prefix)]
    if not existing and owned:
        # A verified reservation already binds both volumes. Earlier runs only
        # recorded the package job, so recover the route from its first attempt.
        if not reserved:
            require_legacy_signing_route(record, spool, handoff_fd)
        os.mkdir(proof, 0o700, dir_fd=output_fd)
    else:
        require(existing == [proof] and stat.S_ISDIR(os.stat(proof, dir_fd=output_fd, follow_symlinks=False).st_mode),
                error)
    # The legacy proof must survive even if the other volume loses its run slot first.
    os.fsync(output_fd)


def retire_producer_output(plan):
    run_id = int(os.environ['GITHUB_RUN_ID'])
    producer = os.environ.get('AEGIS_ANDROID_RETIRE_SOURCE')
    if producer:
        checkout = Path(producer).resolve(strict=True)
        require(Path(git_output('-C', str(checkout), 'rev-parse', '--show-toplevel')).resolve() == checkout,
                'Select the root of the original producer checkout')
        source = source_identity(checkout, retiring_original=True)
        require((source['version'], source['build']) == (plan['version'], plan['build']),
                'Original Android producer version and versionCode differ from the retirement plan')
    else:
        source = source_identity()
    key = records.allocation(archive.APPLICATION_ID, plan['version'], plan['build'])
    record = release._store().read('package', key)
    origin = record.get('origin', {}) if record is not None else {}
    require(record is not None and all(record.get(field) == plan[field] for field in ('version', 'build', 'profile'))
            and origin.get('runId') == run_id and origin.get('attempt') == 1
            and origin.get('sourceSha') == source['sha'] == os.environ['GITHUB_SHA']
            and origin.get('sourceTree') == source['tree'],
            'Retain Android producer output until the sealed artifact is recorded')
    chromium, output = producer_output(run_id)
    expected_site = os.environ.get('AEGIS_ANDROID_COMPILED_SITE')
    if expected_site is not None:
        require(re.fullmatch('[0-9a-f]{32}', expected_site), 'Missing or invalid Android compile site identity')
    private_parent = os.environ.get('AEGIS_ANDROID_PRIVATE_BUILD_ROOT')
    retiring_output = f".{output.name}.retiring-{source['sha']}"
    # Older producers may predate the site lock. Only provision one where
    # evidence for the original producer is still present, then check it under lock.
    provision_lock = False
    if expected_site is None and not os.path.lexists(chromium / '.aegis-cipd.lock'):
        for directory in (output, output.with_name(retiring_output)):
            if (directory / '.aegis-producer').is_file():
                require_producer_output(directory, run_id, source['sha'])
                provision_lock = True
                break
    with (site_locks.chromium_site_lock(chromium, exclusive=True, wait_seconds=300,
                                       create=provision_lock, inspect_git=False) as lock_fd,
          retirement_mounts(chromium, output, run_id, lock_fd) as mounts,
          release_reservation(chromium, output, run_id, source['sha'], 'retire', lock_fd, mounts,
                              expected_site=expected_site, private_parent=private_parent) as (reservation, pending)):
        spool, identity, output_fd, handoff_fd, check_mounts = mounts
        private = build_snapshots.private_retirement_preflight(chromium, output, private_parent)
        if pending:
            require(private is None or private['retired'], 'Cannot verify the completed Android private retirement')
            if private is not None:
                # Upgrade recoverable older proofs and finish private bookkeeping
                # before removing any remaining reservation bindings.
                build_snapshots.retire_snapshot(chromium, output, Path(private_parent), run_id, source['sha'], lock_fd)
            return  # Run and spool cleanup was synced before the pending rename.
        owned = reservation is not None
        if reservation is None:
            if output_fd is not None and entry_at(output_fd, output.name) is not None:
                with signer_inputs.open_directory(output.name, dir_fd=output_fd) as fd:
                    check_owner_at(fd, '.aegis-producer', run_id, source['sha'])
                owned = True
            else:
                if spool is not None:
                    # A surviving legacy slot could belong to a different share.
                    retiring = f".{spool.name}.retiring-{source['sha']}"
                    require(entry_at(handoff_fd, spool.name) is None and entry_at(handoff_fd, retiring) is None,
                            'Reconcile the original signing handoff before finishing legacy Android retirement')
                if expected_site is None and output_fd is not None and entry_at(output_fd, retiring_output) is not None:
                    with signer_inputs.open_directory(retiring_output, dir_fd=output_fd) as fd:
                        if entry_at(fd, '.aegis-producer') is not None:
                            check_owner_at(fd, '.aegis-producer', run_id, source['sha'])
                            owned = True
        check_mounts()
        if expected_site is None:
            retain_legacy_retirement_proof(chromium, lock_fd, output_fd, record, spool, identity, handoff_fd,
                                           owned=owned, reserved=reservation is not None)
        if private_parent:
            private = build_snapshots.retire_snapshot(chromium, output, Path(private_parent), run_id, source['sha'], lock_fd)

        def check_cleanup_mounts():
            check_mounts()
            if private is not None:
                require(build_snapshots.private_retirement_preflight(chromium, output, private_parent) == private,
                        'Private retirement changed during cleanup')

        if spool is not None:
            check_cleanup_mounts()
            remove_recorded_output(spool, run_id, source['sha'], parent_fd=handoff_fd)
        check_cleanup_mounts()
        marker = '.aegis-build-owner' if reservation is not None else '.aegis-producer'
        remove_recorded_output(output, run_id, source['sha'], marker, parent_fd=output_fd)
        # An earlier attempt may have removed a run entry and failed to sync it.
        for directory_fd in (handoff_fd, output_fd):
            if directory_fd is not None:
                check_cleanup_mounts()
                os.fsync(directory_fd)
        check_cleanup_mounts()


def signing_job_never_started(job):
    if job.get('conclusion') == 'skipped':
        return True
    # Cancelling a workflow can cancel downstream jobs before runner assignment.
    return (job.get('conclusion') == 'cancelled' and job.get('steps') == []
            and all(key in job and job[key] is None for key in ('runner_id', 'runner_name')))


def recover_failed_compile(run_id):
    """Release a published reservation only if Actions never admitted signing."""
    require(re.fullmatch(r'[1-9][0-9]{0,15}', str(run_id)), 'Invalid compile run ID')
    run_id = int(run_id)
    run = release._get_run(run_id)
    sha, workflow = run.get('head_sha'), run.get('path')
    failed = {'failure', 'cancelled', 'timed_out'}
    require(release.is_sha(sha) and workflow in release.PREFIXES
            and release._run_identity(run, run_id, sha, workflow, completed=False)
            and run.get('status') == 'completed' and run.get('conclusion') in failed,
            'Recovery requires a terminal unsuccessful first delivery attempt')
    jobs = release._get_jobs(run_id)
    prefix = release.PREFIXES[workflow]
    compile_jobs = [job for job in jobs if job.get('name') == prefix + 'compile']
    require(len(compile_jobs) == 1 and release.is_id(compile_jobs[0].get('id'))
            and compile_jobs[0].get('conclusion') in failed
            and all(job.get('run_id') == run_id and job.get('head_sha') == sha
                    and job.get('run_attempt') == 1 and job.get('status') == 'completed' for job in jobs)
            and all(signing_job_never_started(job) for job in jobs
                    if job.get('name') in {prefix + 'package', prefix + 'vm-handoff', prefix + 'record'}),
            'Recovery requires a failed compile with no signing handoff admitted')
    chromium, output = producer_output(run_id)
    with (site_locks.chromium_site_lock(chromium, exclusive=True, wait_seconds=300,
                                       create=False, inspect_git=False) as lock_fd,
          retirement_mounts(chromium, output, run_id, lock_fd) as mounts,
          release_reservation(chromium, output, run_id, sha, 'recover', lock_fd, mounts)):
        _, _, output_fd, _, check_mounts = mounts
        require(output_fd is not None and entry_at(output_fd, output.name) is not None,
                'Cannot prove ownership of Android producer output for this recovery')
        with signer_inputs.open_directory(output.name, dir_fd=output_fd) as fd:
            check_owner_at(fd, '.aegis-build-owner', run_id, sha)
        check_mounts()


def producer_identity(plan, *, signer=False):
    require(plan['operation'] in PACKAGE_OPERATIONS, 'Android producer requires a packaging operation')
    identity = source_identity()
    require(identity['sha'] == os.environ['GITHUB_SHA'], 'Android producer checkout differs from workflow source')
    require((plan['version'], plan['build']) == (identity['version'], identity['build']),
            'Requested versionCode differs from the committed Android source')
    require(os.environ.get('GITHUB_RUN_ATTEMPT') == '1', 'Package attempt must stay on the first run')
    run_id = os.environ['GITHUB_RUN_ID']
    runner = os.environ.get('RUNNER_NAME')
    require(re.fullmatch(r'[1-9][0-9]{0,15}', run_id) is not None and runner,
            'Android producer requires an Actions run and runner identity')
    producer = os.environ.get('AEGIS_ANDROID_RELEASE_RUNNER_NAME')
    signer_name = os.environ.get('AEGIS_ANDROID_SIGNER_RUNNER_NAME') if signer else None
    require(runner == (signer_name or producer),
            'Android producer does not match the admitted runner')
    return {'repository': REPOSITORY, 'runId': run_id, 'attempt': '1', 'runner': producer,
            'source': identity, 'operation': plan['operation'], 'profile': plan['profile']}


def package_admission(plan, identity, *, recording=False):
    source_sha = plan.get('package_source_sha')
    raw = os.environ.get('AEGIS_ANDROID_PACKAGE_ADMISSION')
    if not source_sha:
        require(not raw, 'Unexpected admission for an unpinned Android package')
        return None
    admitted = json.loads(raw or 'null')
    require(isinstance(admitted, dict) and plan['operation'] == 'package'
            and plan['destination'] == 'artifacts' and source_sha == identity['sha']
            and admitted.get('source') == {'sha': identity['sha'], 'tree': identity['tree']}
            and str(admitted.get('runId')) == os.environ['GITHUB_RUN_ID']
            and admitted.get('attempt') == 1 and (recording or os.environ['GITHUB_RUN_ATTEMPT'] == '1')
            and admitted.get('profile') == plan['profile']
            and admitted.get('version') == plan['version'] == identity['version']
            and admitted.get('build') == plan['build'] == identity['build'],
            'Android package admission does not match the checked-out source, run or product')
    return admitted


def authorize_package_source(identity, admission, *, phase='signing'):
    if admission is None:
        release._assert_current_release_source({'source': {'sha': identity['sha'], 'tree': identity['tree']}})
        return
    env = os.environ.copy()
    for name in ('AEGIS_ANDROID_KEYSTORE', 'AEGIS_ANDROID_STORE_PASSWORD', 'AEGIS_ANDROID_KEY_PASSWORD',
                 'AEGIS_PLAY_JSON_KEY_DATA'):
        env.pop(name, None)
    subprocess.run(['node', str(ROOT / 'scripts/ci/release-preflight.mjs'), '--sha', identity['sha'],
                    '--package-phase', phase], env=env, check=True, timeout=180)


def producer_files(out, profile):
    files = {'unsigned.aab': out / 'apks/ChromePublic.aab'}
    if profile == 'release':
        files['symbols.zip'] = out / 'android-native-symbols.zip'
    return files


def require_producer_file(path):
    require(path.is_file() and path.resolve() == path and 0 < path.stat().st_size <= archive.MAX_MEMBER,
            'Android compile output is missing, aliased or outside the size limit')


def require_private_build_storage(site):
    configured = os.environ.get('AEGIS_ANDROID_PRIVATE_BUILD_ROOT')
    require(configured, 'Set AEGIS_ANDROID_PRIVATE_BUILD_ROOT to a build-owned private Android snapshot directory')
    requested = Path(configured)
    try:
        parent = site_locks.private_job_directory(requested)
    except FileNotFoundError as error:
        raise ValueError('Use an existing directory for AEGIS_ANDROID_PRIVATE_BUILD_ROOT') from error
    require(requested == parent, 'Use a physical absolute directory for AEGIS_ANDROID_PRIVATE_BUILD_ROOT')
    require(os.access(parent, os.W_OK | os.X_OK), 'Private Android storage must permit creating build jobs')
    try:
        minimum_free_gib = int(os.environ.get('AEGIS_ANDROID_MIN_FREE_GB', '80'))
    except ValueError as error:
        raise ValueError('Private Android free-space reserve must be a nonnegative GiB count') from error
    require(minimum_free_gib >= 0, 'Private Android free-space reserve must be a nonnegative GiB count')
    build_snapshots.require_free_space(parent, minimum_free_gib * 1024**3)
    source = site / 'src'
    metadata = source.lstat()
    require(stat.S_ISDIR(metadata.st_mode), 'Private builds require the physical registered source directory')
    site_locks.require_external_snapshot(parent, site, source)
    require(os.name == 'posix' and os.geteuid() not in (0, metadata.st_uid),
            'Private builds require distinct maintenance and unprivileged build accounts')


def prepare_delivery_output(output_fd, output, run_id, sha):
    marker = '.aegis-build-owner'
    try:
        os.mkdir(output.name, 0o755, dir_fd=output_fd)
        created = True
    except FileExistsError:
        created = False
    error = 'Delivery requires an empty registered output with only its admitted lifecycle marker'
    entry = entry_at(output_fd, output.name)
    require(entry and stat.S_ISDIR(entry.st_mode) and entry.st_uid == os.geteuid() and not entry.st_mode & 0o022, error)
    with signer_inputs.open_directory(output.name, dir_fd=output_fd) as fd:
        require(os.path.samestat(entry, os.fstat(fd)), error)
        if created:
            require(not os.listdir(fd), error)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(marker, flags, 0o644, dir_fd=fd), 'w', encoding='ascii') as stream:
                stream.write(f'{run_id}\n{sha}\n')
        require(os.listdir(fd) == [marker], error)
        ownership = entry_at(fd, marker)
        require(ownership and ownership.st_uid == entry.st_uid and ownership.st_nlink == 1
                and not ownership.st_mode & 0o022, error)
        check_owner_at(fd, marker, run_id, sha)
        require(os.path.samestat(entry, output.lstat()), error)


def compile_bundle(plan, *, outputs=None):
    producer = producer_identity(plan)
    identity = producer['source']
    package_admission(plan, identity)
    chromium, out = producer_output(producer['runId'])
    expected_identity = delivery_site_identity()
    if not os.path.lexists(chromium / '.aegis-cipd.lock'):
        fd = site_locks.open_legacy_android_site_lock(
            chromium, chromium / 'src', expected_identity=expected_identity, exclusive=True)
        os.close(fd)
    with site_locks.chromium_site_lock(chromium, exclusive=True, create=False, inspect_git=False) as lock_fd:
        return compile_locked_bundle(plan, producer, chromium, out, lock_fd,
                                     expected_identity=expected_identity, outputs=outputs)


def compile_locked_bundle(plan, producer, chromium, out, lock_fd, *, expected_identity=None, outputs=None):
    identity = producer['source']
    operator_vm = plan.get('signing_route') == 'operator-vm'
    require(not operator_vm or os.environ.get('AEGIS_ANDROID_HANDOFF_ROOT'), 'The operator VM requires a handoff spool')
    private_inputs = delivery_input_mode(chromium, lock_fd, expected_identity)
    if private_inputs:
        driver = build_snapshots.preflight_private_build()
        build_snapshots.admit_registered_sync(chromium, lock_fd, driver)
        require_private_build_storage(chromium)
        site_locks.require_registered_build_uid(chromium)
    else:
        require(not os.path.lexists(out), 'Android App Bundle requires a new output directory for this producer run')
        if out.parent.exists():
            site_locks.trusted_build_directory(out.parent)
    spool, spool_identity = producer_spool(producer['runId'])
    local_build = not private_inputs and spool is None
    with ExitStack() as directories:
        out.parent.mkdir(mode=0o755, exist_ok=True)
        output_fd = directories.enter_context(signer_inputs.open_directory(out.parent))
        root_fd = None
        if spool is not None:
            root_fd = directories.enter_context(signer_inputs.open_directory(spool.parent))

            def require_current_share():
                require(producer_spool(producer['runId']) == (spool, spool_identity)
                        and os.path.samestat(os.fstat(root_fd), spool.parent.stat()),
                        'Android signing handoff mount changed during compilation')

            require_current_share()

        require_output_mount(out, output_fd)
        if private_inputs:
            # Keep lifecycle evidence in the registered output. Build bytes stay private.
            prepare_delivery_output(output_fd, out, producer['runId'], identity['sha'])
        if spool is not None:
            require_current_share()
            slot_fd = directories.enter_context(signer_inputs.open_new_spool(spool, root_fd))

            def require_current_spool():
                require_current_share()
                require(os.path.samestat(os.fstat(slot_fd), spool.lstat()),
                        'Android signing handoff slot changed during compilation')

        # The unsigned AAB and symbols must come from this run's empty GN output.
        env = {**os.environ, 'CHROMIUM_ROOT': str(chromium), 'OUT_DIR': str(out),
               'AEGIS_ANDROID_VERSION_NAME': identity['version'], 'AEGIS_ANDROID_VERSION_CODE': identity['build']}
        if private_inputs:
            env['AEGIS_ANDROID_DELIVERY_MARKER'] = '1'
        if lock_fd is not None:
            env['AEGIS_CHROMIUM_SITE_LOCK_FD'] = str(lock_fd)
            env['AEGIS_CHROMIUM_SITE_LOCK_MODE'] = 'exclusive'
        if local_build:
            retained_identity = local_build_identity(chromium, out, output_fd, expected_identity)
            site_id = producer_site_id(chromium, lock_fd, create=True)
            initial_trees = chromium_trees(chromium)
            tool_digest = local_bundletool_digest(chromium)
            reservation_nonce = secrets.token_hex(16)
            site_locks.check_site_lock(chromium, lock_fd)
        subprocess.run(['bash', str(ROOT / 'apps/browser/scripts/build-android.sh'), '--app-bundle', plan['profile']],
                       cwd=ROOT, env=env, check=True, pass_fds=() if lock_fd is None else (lock_fd,))
        site_locks.check_site_lock(chromium, lock_fd)
        require(delivery_input_mode(chromium, lock_fd, expected_identity) == private_inputs,
                'Android delivery input mode changed during compilation')
        build_site, build_out = private_producer_output(chromium, out) if private_inputs else (chromium, out)
        require_output_mount(out, output_fd)
        if not private_inputs:
            site_locks.trusted_build_directory(build_out)
        require(source_identity() == identity, 'Android producer source changed during the build')
        require_producer_output(build_out, producer['runId'], identity['sha'], '.aegis-build-owner')
        files = producer_files(build_out, plan['profile'])
        require_producer_file(files['unsigned.aab'])
        archive.assert_aab(files['unsigned.aab'])
        if 'symbols.zip' in files:
            zip_symbols(build_out, files['symbols.zip'])
            require_producer_file(files['symbols.zip'])
        digests = {name: archive.sha256(path) for name, path in files.items()}
        if spool is not None:
            require_current_spool()

            def open_in_slot(name, flags):
                return os.open(name, flags | os.O_NOFOLLOW, 0o640, dir_fd=slot_fd)

            # Flush the staged files on their original descriptors before syncing
            # the slot entry in the parent as part of reservation publication.
            for name, path in files.items():
                with path.open('rb') as source, open(name, 'xb', opener=open_in_slot) as output:
                    shutil.copyfileobj(source, output)
                    os.fchmod(output.fileno(), 0o640)
                    if not operator_vm:
                        output.flush()
                        os.fsync(output.fileno())
            with open('.aegis-producer', 'x', encoding='ascii', opener=open_in_slot) as marker:
                marker.write(f"{producer['runId']}\n{identity['sha']}\n")
                os.fchmod(marker.fileno(), 0o640)
                if not operator_vm:
                    marker.flush()
                    os.fsync(marker.fileno())
            if not operator_vm:
                os.fsync(slot_fd)
            require_current_spool()
        site_locks.check_site_lock(chromium, lock_fd)
        trees = chromium_trees(build_site)
        handoff = {**producer, 'sha256': digests}
        if local_build:
            require_local_output_mount(out, output_fd)
            require(local_build_identity(chromium, out, output_fd, expected_identity) == retained_identity,
                    'Android local build filesystem identity changed during compilation')
            require(trees == initial_trees and producer_site_id(chromium, lock_fd) == site_id,
                    'Android local build source trees or producer site changed during compilation')
            require(local_bundletool_digest(chromium) == tool_digest,
                    'Android local bundletool changed during compilation')
            handoff['localBuild'] = {'siteId': site_id, 'siteIdentity': retained_identity,
                                     'reservationNonce': reservation_nonce,
                                     'trees': trees, 'bundletoolSha256': tool_digest}
        else:
            site_id = producer_site_id(chromium, lock_fd, create=True)
            reservation_nonce = None
            handoff['trees'] = trees
        site_locks.check_site_lock(chromium, lock_fd)
        require(delivery_input_mode(chromium, lock_fd, expected_identity) == private_inputs,
                'Android delivery input mode changed during compilation')
        require_output_mount(out, output_fd)
        if outputs is not None:
            with outputs.open('a') as stream:
                stream.write('handoff=' + json.dumps(handoff, separators=(',', ':')) + '\n')
                stream.write(f'producer_site={site_id}\n')
        # Actions admits signing only after this job succeeds. Publish the durable
        # reservation last. Earlier interruptions leave inspectable build output.
        if spool is not None:
            require_current_spool()
        site_locks.check_site_lock(chromium, lock_fd)
        require(delivery_input_mode(chromium, lock_fd, expected_identity) == private_inputs,
                'Android delivery input mode changed during compilation')
        if not operator_vm:
            publish_reservation(chromium, out, producer['runId'], identity['sha'], spool, spool_identity,
                                output_fd=output_fd, handoff_fd=root_fd, lock_fd=lock_fd, nonce=reservation_nonce)
        return handoff


def require_signer_job(job):
    require(job.get('runner_name') == os.environ['AEGIS_ANDROID_SIGNER_RUNNER_NAME']
            and job.get('runner_group_name') == os.environ['AEGIS_ANDROID_SIGNER_RUNNER_GROUP']
            and release.is_id(job.get('runner_group_id')),
            'Android package job does not match the admitted signing VM and runner group')


def require_package_runner(run_id, sha):
    jobs = release._get_jobs(run_id)
    compile_job = release._successful_job({'id': run_id, 'head_sha': sha, 'jobs': jobs}, 'delivery / compile')
    matches = [job for job in jobs if job.get('name') == 'delivery / package']
    require(len(matches) == 1, 'Android package job is missing or ambiguous')
    package_job = matches[0]
    runner_id = compile_job.get('runner_id')
    package_runner_id = package_job.get('runner_id')
    require(release.is_id(package_job.get('id')) and package_job.get('run_id') == run_id
            and package_job.get('run_attempt') == 1 and package_job.get('head_sha') == sha
            and package_job.get('status') == 'in_progress'
            and release.is_id(runner_id) and release.is_id(package_runner_id),
            'Android compile and package job identities are incomplete')
    signer_name = os.environ.get('AEGIS_ANDROID_SIGNER_RUNNER_NAME')
    if signer_name:
        require(runner_id != package_runner_id
                and compile_job.get('runner_name') == os.environ['AEGIS_ANDROID_RELEASE_RUNNER_NAME'],
                'Android compile and package jobs require separate admitted runners')
        require_signer_job(package_job)
    else:
        require(package_runner_id == runner_id, 'Android compile and package jobs must use the same runner')
    return runner_id, package_runner_id


def local_package_staging_root():
    # The retained tool requires trusted ancestry, even when workspace directories are group-writable.
    return site_locks.private_job_directory(Path(os.environ['AEGIS_ANDROID_PRIVATE_BUILD_ROOT']))


def temporary_staging_root():
    try:
        return site_locks.trusted_build_directory(Path(tempfile.gettempdir()))
    except (OSError, ValueError):
        return site_locks.trusted_build_directory(Path('/tmp'))


def local_package_input(site, out, lock_fd):
    if build_snapshots.private_packaging_required(
            site, out, os.environ.get('AEGIS_ANDROID_PRIVATE_BUILD_ROOT'), descriptor=lock_fd):
        return retained_producer_snapshot(site, out)
    site_locks.trusted_build_directory(out)
    return None


def require_local_producer(site, out, run_id, sha, *, build_output=None):
    reservation = current_reservation(site, out, run_id, sha, None, 'local')
    require(reservation is not None, 'Android signing requires the published local handoff')
    require_producer_output(build_output or out, run_id, sha, '.aegis-build-owner')
    return reservation


def require_local_build(site, out, run_id, sha, proof, lock_fd, *, expected_identity, output_fd):
    error = 'Missing or invalid Android local compile handoff evidence'
    require(isinstance(proof, dict)
            and proof.keys() == {'siteId', 'siteIdentity', 'reservationNonce', 'trees', 'bundletoolSha256'}
            and release.is_sha(proof['siteId'], 32) and release.is_sha(proof['reservationNonce'], 32)
            and release.is_sha(proof['bundletoolSha256'], 64)
            and isinstance(proof['trees'], dict) and proof['trees'].keys() == {'chromium', 'v8'}
            and all(release.is_sha(tree) for tree in proof['trees'].values()),
            error)
    retained = proof['siteIdentity']
    checkout_error = 'Android compile handoff checkout differs from the original site and active source'
    if isinstance(retained, list):
        require(len(retained) == 2 and all(isinstance(pair, list) and len(pair) == 2
                and type(pair[0]) is int and pair[0] >= 0 and type(pair[1]) is int and pair[1] > 0
                for pair in retained), error)
        # A pre-UUID handoff can prove first use only against its original live identity.
        require([pair[1] for pair in retained] == [entry[1] for entry in expected_identity], checkout_error)
        require(retained == [list(entry) for entry in expected_identity],
                'Legacy Android compile handoff has no filesystem UUID proof for the changed device. '
                'Recompile from the original site.')
    else:
        require(isinstance(retained, dict) and retained.keys() == set(LOCAL_BUILD_DIRECTORIES)
                and all(isinstance(entry, dict) and entry.keys() == {'filesystemUuid', 'inode'}
                        and release.is_sha(entry['filesystemUuid'], 32) and type(entry['inode']) is int and entry['inode'] > 0
                        for entry in retained.values()), error)
        live = local_build_identity(site, out, output_fd, expected_identity)
        require(retained['site'] == live['site'] and retained['src'] == live['src'], checkout_error)
        require(retained['outputParent'] == live['outputParent'], 'Use the registered producer output mount')
    require(producer_site_id(site, lock_fd) == proof['siteId'], 'Use the original Android producer site')
    reservation = require_local_producer(site, out, run_id, sha)
    require_local_output_mount(out, output_fd)
    require(reservation.name.rsplit('-', 1)[1] == proof['reservationNonce'],
            'Use the original Android producer reservation')
    require(chromium_trees(site) == proof['trees'], 'Android compile handoff source trees differ')
    site_locks.check_site_lock(site, lock_fd)


def open_local_bundletool(site):
    jar = site / build_snapshots.BUNDLETOOL_JAR
    site_locks.trusted_build_directory(jar.parent)
    site_locks.require_sync_solutions(site, [], files=[('src', str(jar.relative_to(site / 'src')))])
    return build_snapshots.open_bundletool(site)


def local_bundletool_digest(site):
    with open_local_bundletool(site) as jar:
        return site_locks.stream_digest(jar).hex()


def stage_local_bundletool(site, out, record, destination, lock_fd, *, local_build=None):
    if record is not None:
        return build_snapshots.stage_retained_bundletool(
            record, destination, site=site, output=out, descriptor=lock_fd)
    with open_local_bundletool(site) as source, destination.open('xb') as staged:
        os.fchmod(staged.fileno(), 0o600)
        shutil.copyfileobj(source, staged)
    require(archive.sha256(destination) == local_build['bundletoolSha256'],
            'Staged Android local bundletool differs from the compile handoff digest')
    site_locks.check_site_lock(site, lock_fd)
    return destination


def sign_and_seal(plan, handoff):
    producer = producer_identity(plan, signer=True)
    identity = producer['source']
    admission = package_admission(plan, identity)
    run_id = producer['runId']
    isolated = bool(os.environ.get('AEGIS_ANDROID_SIGNER_RUNNER_NAME'))
    require(isinstance(handoff, dict), 'Invalid Android compile handoff')
    trees = handoff.get('trees')
    local_build = handoff.get('localBuild')
    if isolated:
        home, _ = signer_assets()
        spool = signer_inputs.spool_directory(run_id)
        signer_inputs.require_handoff_mount(spool.parent, readonly=True)
        keystore = signer_inputs.private_file(home, os.environ['AEGIS_ANDROID_KEYSTORE'], secret=True)
        require(isinstance(trees, dict) and trees.keys() == {'chromium', 'v8'}
                and all(release.is_sha(tree) for tree in trees.values()),
                'Invalid Android compile source trees')
    else:
        keystore = Path(os.environ['AEGIS_ANDROID_KEYSTORE'])
        chromium, out = producer_output(run_id)
        expected_identity = delivery_site_identity()
    expected = ({**producer, 'localBuild': local_build} if not isolated and 'localBuild' in handoff
                else {**producer, 'trees': trees})
    require({key: value for key, value in handoff.items() if key != 'sha256'} == expected,
            'Android compile handoff does not match this run, runner or source')
    digests = handoff.get('sha256')
    asset_names = {'unsigned.aab', 'symbols.zip'} if plan['profile'] == 'release' else {'unsigned.aab'}
    require(isinstance(digests, dict) and digests.keys() == asset_names
            and all(release.is_sha(digest, 64) for digest in digests.values()), 'Invalid Android compile asset digests')
    builder_id, signer_id = require_package_runner(int(run_id), identity['sha'])
    store = release._store()
    require_absent(plan['version'], plan['build'], store, ('vm-handoff', 'package', 'upload-start', 'upload-result'))
    if admission is not None:
        store.require_newer_package_build(plan['version'], plan['build'])
    certificate = verifier.normalize_certificate(os.environ['AEGIS_ANDROID_CERT_SHA256'])
    release_dir = ROOT / '.artifacts/android-delivery'
    lease = nullcontext() if isolated else site_locks.chromium_site_lock(chromium, exclusive=False, inspect_git=False)
    with ExitStack() as temporary:
        # Release the site lease after the required bytes have been staged.
        with lease as lock_fd, ExitStack() as producer_directories:
            record = None
            output_fd = None
            if isolated:
                files = {name: spool / name for name in digests}
                release_dir.mkdir(parents=True, exist_ok=True)
                staging_root = release_dir
            else:
                delivery_input_mode(chromium, lock_fd, expected_identity)
                record = local_package_input(chromium, out, lock_fd)
                build_site = chromium if record is None else Path(record['job'])
                build_out = out if record is None else Path(record['privateOutput'])
                if record is None:
                    output_fd = producer_directories.enter_context(signer_inputs.open_directory(out.parent))
                    require_local_build(chromium, out, run_id, identity['sha'], local_build, lock_fd,
                                        expected_identity=expected_identity, output_fd=output_fd)
                else:
                    require('localBuild' not in handoff, 'Invalid Android compile handoff for private inputs')
                    require_local_producer(chromium, out, run_id, identity['sha'], build_output=build_out)
                    require(chromium_trees(build_site) == trees,
                            'Android compile handoff does not match this run, runner or source')
                files = producer_files(build_out, plan['profile'])
                staging_root = temporary_staging_root() if record is None else local_package_staging_root()
            temp = temporary.enter_context(tempfile.TemporaryDirectory(prefix='producer-', dir=staging_root))
            staged_inputs = Path(temp)
            unsigned = staged_inputs / 'unsigned.aab'
            for name, path in files.items():
                staged = staged_inputs / name
                if isolated:
                    signer_inputs.copy_spooled_file(spool, name, staged, archive.MAX_MEMBER)
                else:
                    require_producer_file(path)
                    shutil.copyfile(path, staged)
                require(archive.sha256(staged) == digests[name], 'Android compile asset digest mismatch')
            archive.assert_aab(unsigned)
            if isolated:
                _, jar = signer_assets()
            else:
                jar = stage_local_bundletool(chromium, out, record, staged_inputs / 'bundletool.jar', lock_fd,
                                            local_build=local_build)
                delivery_input_mode(chromium, lock_fd, expected_identity)
                if output_fd is not None:
                    require_local_output_mount(out, output_fd)
        verify_manifest_with_jar(jar, unsigned, identity['build'], identity['version'])
        symbols = staged_inputs / 'symbols.zip' if 'symbols.zip' in files else None
        if symbols is not None:
            archive.assert_symbols(symbols)
        signed = Path(temp) / 'signed.aab'
        authorize_package_source(identity, admission)
        sign_bundle(keystore, unsigned, signed, certificate, os.environ)
        require(source_identity() == identity, 'Android producer source changed before sealing')
        build_provenance = None
        if isolated:
            build_provenance = {'builderRunnerId': builder_id, 'signerRunnerId': signer_id,
                                'trees': trees, 'unsignedAssetSha256': digests}
        release_dir.mkdir(parents=True, exist_ok=True)
        return seal_package(plan, identity, signed, symbols, certificate, int(run_id),
                            build_provenance=build_provenance, local_build=local_build)


def sign_bundle(keystore, unsigned, signed, certificate, signing_env):
    signing = subprocess.run([
        'jarsigner', '-keystore', str(keystore.resolve(strict=True)),
        '-storepass:env', 'AEGIS_ANDROID_STORE_PASSWORD', '-keypass:env', 'AEGIS_ANDROID_KEY_PASSWORD',
        '-signedjar', str(signed), str(unsigned), os.environ['AEGIS_ANDROID_KEY_ALIAS'],
    ], env=signing_env, capture_output=True, timeout=120)
    require(signing.returncode == 0, 'Could not sign the current producer App Bundle with the Android upload key')
    require(verifier.certificate_sha256(signed) == certificate,
            'App Bundle certificate differs from the pinned upload key')


def seal_package(plan, identity, aab, symbols, certificate, run_id, *, build_provenance=None, local_build=None, output=None):
    version, build = plan['version'], plan['build']
    require((version, build) == (identity['version'], identity['build']),
            'Requested versionCode differs from the committed Android source')
    aab_name, symbols_name = archive.asset_names(version, build)
    files = {aab_name: aab}
    if symbols is not None:
        files[symbols_name] = symbols
    require(plan['profile'] != 'release' or symbols is not None, 'A Release package requires native symbols')
    manifest = {'schema': 'aegis-android-manifest-v1', 'repository': REPOSITORY, 'platform': 'android',
                'applicationId': archive.APPLICATION_ID, 'profile': plan['profile'], 'version': version, 'build': build,
                'source': {'sha': identity['sha'], 'tree': identity['tree'], 'dirty': False},
                'details': {'certificateSha256': certificate},
                'assets': []}
    if build_provenance:
        manifest['details']['build'] = build_provenance
    if local_build is not None:
        manifest['details']['localBuild'] = local_build
    for name, path in files.items():
        manifest['assets'].append({'name': name, 'size': Path(path).stat().st_size, 'sha256': archive.sha256(path)})
    manifest['assets'].sort(key=lambda row: row['name'])
    signature = {'schema': 'aegis-android-signature-v1', 'certificateSha256': certificate,
                 'artifactSha256': next(row['sha256'] for row in manifest['assets'] if row['name'].endswith('.aab'))}
    origin = {'repository': REPOSITORY, 'runId': run_id, 'attempt': 1, 'sourceSha': identity['sha'],
              'sourceTree': identity['tree'], 'runIdLocal': f'android-gh-{run_id}-1'}
    output = output or ROOT / '.artifacts/android-delivery'
    directory = output / 'unpacked'
    digest, origin = archive.seal(directory, manifest, origin, signature, files)
    archive.zip_flat(directory, output / 'package.zip')
    return {'origin': origin, 'profile': plan['profile'], 'version': version, 'build': build,
            'manifestSha256': digest}


def require_absent(version, build, store, kinds):
    key = records.allocation(archive.APPLICATION_ID, version, build)
    for kind in kinds:
        require(store.read(kind, key) is None, 'This versionCode is already recorded; reconcile instead of replaying')


def record_package(pending, artifact, job_id, store, *, plan=None, replay_only=False, validate_producer=None):
    key = records.allocation(archive.APPLICATION_ID, pending['version'], pending['build'])
    payload = {'origin': pending['origin'], 'package_job_id': job_id, 'artifact_id': artifact['id'],
               'artifact_digest': artifact['digest'], 'artifact_name': artifact['name'],
               'version': pending['version'], 'build': pending['build'], 'profile': pending['profile']}
    origin = pending['origin']
    identity = {'sha': origin['sourceSha'], 'tree': origin['sourceTree'],
                'version': pending['version'], 'build': pending['build']}
    admission = package_admission(plan or {}, identity, recording=True)
    if admission is not None:
        require(pending['profile'] == admission['profile'], 'Recorded package profile differs from its admission')
        payload['package_admission'] = admission
    existing = store.read('package', key)
    if existing is not None:
        require(records.canonical(existing) == records.canonical(payload),
                'Existing package record does not match this sealed artifact')
        if replay_only:
            authorize_package_source(identity, admission, phase='recording')
        return existing
    require(not replay_only, 'Existing package record is required to replay the Android receipt')

    def authorize_create():
        require(store.read('vm-handoff', key) is None, 'VersionCode is reserved for VM signing')
        authorize_package_source(identity, admission, phase='recording')
        if validate_producer is not None:
            validate_producer()

    return store.create('package', key, payload, authorize_create=authorize_create)


def register_uploaded_package(plan, store):
    require(plan['operation'] in PACKAGE_OPERATIONS, 'Android receipt requires a packaging operation')
    source = source_identity()
    require(source['sha'] == os.environ['GITHUB_SHA']
            and (source['version'], source['build']) == (plan['version'], plan['build']),
            'Android receipt must match the checked-out producer source and version')
    run_id = int(os.environ['GITHUB_RUN_ID'])
    run = release._get_run(run_id)
    run['jobs'] = release._get_jobs(run_id)
    first_attempt = os.environ['GITHUB_RUN_ATTEMPT'] == '1'
    job = release._package_job(run, run_id, source['sha'], same_run=first_attempt)
    isolated = bool(os.environ.get('AEGIS_ANDROID_SIGNER_RUNNER_NAME'))
    if isolated:
        signer_assets()
        require_signer_job(job)
    artifact_id = int(os.environ['AEGIS_ANDROID_PACKAGE_ARTIFACT_ID'])
    digest = os.environ['AEGIS_ANDROID_PACKAGE_ARTIFACT_DIGEST']
    require(release.is_id(artifact_id) and release.is_sha(digest, 64), 'Missing Android signer artifact evidence')
    name = f'android-package-{run_id}-1'
    artifact = {'id': artifact_id, 'name': name, 'digest': 'sha256:' + digest}
    certificate = verifier.normalize_certificate(os.environ['AEGIS_ANDROID_CERT_SHA256'])
    key = records.allocation(archive.APPLICATION_ID, plan['version'], plan['build'])
    replay = not isolated and store.read('package', key) is not None
    if isolated:
        staging_root = ROOT
    else:
        compile_job = release._successful_job(run, release.PREFIXES[run['path']] + 'compile')
        runner = os.environ.get('RUNNER_NAME')
        runner_id = job.get('runner_id')
        require(runner and job.get('runner_name') == compile_job.get('runner_name') == runner
                and release.is_id(runner_id) and compile_job.get('runner_id') == runner_id,
                'Android receipt requires the same runner as compile and package')
        if replay:
            # Retirement removes the tool and its private storage may be offline.
            staging_root = temporary_staging_root()
        else:
            registered, output = producer_output(run_id)
            expected_identity = delivery_site_identity()
            with site_locks.chromium_site_lock(registered, exclusive=False, inspect_git=False) as lock_fd:
                delivery_input_mode(registered, lock_fd, expected_identity)
                private = build_snapshots.private_packaging_required(
                    registered, output, os.environ.get('AEGIS_ANDROID_PRIVATE_BUILD_ROOT'), descriptor=lock_fd)
                if not private:
                    require_local_producer(registered, output, run_id, source['sha'])
            staging_root = local_package_staging_root() if private else temporary_staging_root()
    with (tempfile.TemporaryDirectory(prefix='aegis-android-record-', dir=staging_root) as temp,
          ExitStack() as producer_lease):
        bundle = Path(temp) / 'package.zip'
        directory = Path(temp) / 'package'
        release.download_package_artifact(run_id, artifact['id'], bundle, expected_digest=artifact['digest'])
        archive.extract_flat(bundle, directory)
        origin = json.loads((directory / 'package-origin.json').read_bytes())
        require(isinstance(origin, dict) and release.is_sha(origin.get('manifestSha256'), 64)
                and origin == {'repository': REPOSITORY, 'runId': run_id, 'attempt': 1,
                               'sourceSha': source['sha'], 'sourceTree': source['tree'],
                               'runIdLocal': f'android-gh-{run_id}-1', 'manifestSha256': origin['manifestSha256']},
                'Downloaded Android package does not belong to the original producer')
        manifest = archive.verify_package(directory, source['sha'], source['tree'], origin['manifestSha256'])
        require(all(manifest.get(field) == plan[field] for field in ('version', 'build', 'profile')),
                'Downloaded Android package differs from the admitted product')
        aab = directory / archive.asset_names(plan['version'], plan['build'])[0]
        details = manifest['details']
        local_build = None
        if replay:
            require('build' not in details, 'Android receipt replay requires a same-runner package')
        elif isolated:
            require('localBuild' not in details, 'Unexpected Android local compile evidence for the signing VM')
        else:
            if not private:
                # The preflight lease ended before download. Admit the current
                # live mount under a new lease, then match its retained proof.
                expected_identity = delivery_site_identity()
            lock_fd = producer_lease.enter_context(
                site_locks.chromium_site_lock(registered, exclusive=False, inspect_git=False))
            delivery_input_mode(registered, lock_fd, expected_identity)
            record = local_package_input(registered, output, lock_fd)
            require((record is not None) == private, 'Android package inputs changed before recording')
            if private:
                require('localBuild' not in details, 'Unexpected Android local compile evidence for private inputs')
            else:
                require('build' not in details, 'Android local receipt requires a same-runner package')
                local_build = details.get('localBuild')
                output_fd = producer_lease.enter_context(signer_inputs.open_directory(output.parent))
                require_local_build(registered, output, run_id, source['sha'], local_build, lock_fd,
                                    expected_identity=expected_identity, output_fd=output_fd)
            jar = stage_local_bundletool(registered, output, record, Path(temp) / 'bundletool.jar', lock_fd,
                                        local_build=local_build)
            delivery_input_mode(registered, lock_fd, expected_identity)
            if private:
                producer_lease.close()
            else:
                require_local_output_mount(output, output_fd)
        # For a new local record, admit the retained tool before starting Java.
        require(verifier.certificate_sha256(aab) == details['certificateSha256'] == certificate,
                'Downloaded App Bundle certificate differs from the pinned upload key')
        if not replay:
            if isolated:
                _, jar = signer_assets()
            verify_manifest_with_jar(jar, aab, plan['build'], plan['version'])

        def validate_producer():
            # Recheck the live inputs after authorization and before publishing the receipt ref.
            require(source_identity() == source, 'Android package source changed before recording')
            delivery_input_mode(registered, lock_fd, expected_identity)
            require_local_build(registered, output, run_id, source['sha'], local_build, lock_fd,
                                expected_identity=expected_identity, output_fd=output_fd)
            require(local_bundletool_digest(registered) == local_build['bundletoolSha256'],
                    'Android local bundletool differs from the compile handoff digest before recording')
            delivery_input_mode(registered, lock_fd, expected_identity)
            require_local_output_mount(output, output_fd)

        pending = {'origin': origin, 'profile': manifest['profile'], 'version': manifest['version'], 'build': manifest['build']}
        return record_package(pending, artifact, job['id'], store, plan=plan, replay_only=replay,
                              validate_producer=validate_producer if local_build is not None else None)


def approved_package(plan, store):
    operation = plan['operation']
    pinned = operation in {'upload', 'distribute', 'submit'}
    if pinned:
        require(plan.get('package_run_id') and plan.get('source_attempt') == '1'
                and release.is_sha(plan.get('manifest_sha256'), 64),
                'An exact first-attempt Android delivery receipt is required')
        run_id = int(plan['package_run_id'])
    else:
        require(operation in {'package-upload', 'draft'} and os.environ.get('GITHUB_RUN_ATTEMPT') == '1',
                'Same-run bundle import requires the original producer attempt')
        run_id = int(os.environ['GITHUB_RUN_ID'])
    key = records.allocation(archive.APPLICATION_ID, plan['version'], plan['build'])
    record = store.read('package', key)
    require(isinstance(record, dict) and all(record.get(field) == plan[field] for field in ('version', 'build', 'profile')),
            'Approved Android package identity is absent or differs from the delivery plan')
    origin = record.get('origin', {})
    require(isinstance(origin, dict) and origin.get('repository') == REPOSITORY
            and origin.get('runId') == run_id and type(origin.get('attempt')) is int and origin['attempt'] == 1
            and origin.get('runIdLocal') == f'android-gh-{run_id}-1'
            and release.is_sha(origin.get('sourceSha')) and release.is_sha(origin.get('sourceTree'))
            and release.is_sha(origin.get('manifestSha256'), 64)
            and release.is_id(record.get('package_job_id')) and release.is_id(record.get('artifact_id'))
            and record.get('artifact_name') == f'android-package-{run_id}-1'
            and isinstance(record.get('artifact_digest'), str)
            and re.fullmatch(r'sha256:[0-9a-f]{64}', record['artifact_digest']) is not None,
            'Android package record does not bind an exact producer and artifact')
    require(origin['sourceSha'] == os.environ['GITHUB_SHA'], 'Package source differs from the admitted workflow source')
    if pinned:
        require(origin['manifestSha256'] == plan['manifest_sha256'], 'Approved Android receipt manifest digest differs')
    return record


def verify_approved_package(plan, package_dir, approved):
    origin = approved['origin']
    directory = Path(package_dir)
    require(json.loads((directory / 'package-origin.json').read_text()) == origin,
            'Extracted Android package origin differs from the approved producer')
    manifest = archive.verify_package(directory, origin['sourceSha'], origin['sourceTree'], origin['manifestSha256'])
    require(all(manifest.get(field) == plan[field] for field in ('version', 'build', 'profile')),
            'Extracted Android package identity differs from the delivery plan')
    return manifest


def import_package(plan, store, destination):
    approved = approved_package(plan, store)
    origin = approved['origin']
    run_id = origin['runId']
    run = release._get_run(run_id)
    same_run = str(run_id) == os.environ['GITHUB_RUN_ID']
    run['jobs'] = release._get_jobs(run_id)
    job = release._package_job(run, run_id, origin['sourceSha'], same_run=same_run)
    require(job['id'] == approved['package_job_id'], 'Android package job differs from the approved producer')
    commit = release._api(f"git/commits/{origin['sourceSha']}")
    require(commit.get('sha') == origin['sourceSha'] and commit.get('tree', {}).get('sha') == origin['sourceTree'],
            'Approved Android producer tree differs from GitHub')
    destination = Path(destination)
    bundle = destination.parent / 'imported.zip'
    release.download_package_artifact(run_id, approved['artifact_id'], bundle, expected_digest=approved['artifact_digest'])
    archive.extract_flat(bundle, destination)
    return verify_approved_package(plan, destination, approved)


def validate_query(plan):
    require(plan.get('operation') in {'status-query', 'status-wait', 'status-release-wait'},
            'Query admission only accepts a read-only status operation')
    receipt.require_version_code(plan.get('version'), plan.get('build'))
    require(plan.get('destination') == 'play-internal' and not plan.get('track') and not plan.get('tag'),
            'Status cannot select a track, tag, or mutation')


def emit_receipt(record, upload_run_id=None):
    origin = record['origin']
    packaged = origin['runId']
    upload = upload_run_id is not None
    target = receipt.encode(record['profile'], record['version'], record['build'], packaged,
                            upload_run_id if upload else packaged, origin['attempt'], origin['manifestSha256'], draft=upload)
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if path:
        with Path(path).open('a') as output:
            output.write(f'\n### Android delivery receipt\n\n`{target}`\n')
    else:
        print(target)


def play_stage(plan, package_dir, client, store):
    version, build = plan['version'], plan['build']
    code = receipt.require_version_code(version, build)
    key = records.allocation(archive.APPLICATION_ID, version, build)
    approved = approved_package(plan, store)
    verify_approved_package(plan, package_dir, approved)
    origin = approved['origin']
    source = {'source': {'sha': origin['sourceSha'], 'tree': origin['sourceTree']}}

    def authorize_write():
        release._assert_current_release_source(source)

    if plan['operation'] in {'package-upload', 'upload'}:
        require(os.environ.get('GITHUB_RUN_ATTEMPT') == '1', 'Play upload requires the first workflow attempt')
        upload_run_id = int(os.environ['GITHUB_RUN_ID'])
        require_absent(version, build, store, ('upload-start', 'upload-result'))
        intent = play.draft_intent(version, build, plan['profile'], origin['manifestSha256'], plan['track'])
        client.check_test_track(code, plan['track'], authorize_write=authorize_write)
        store.create('upload-start', key, intent, authorize_create=authorize_write)
        result = client.upload_draft(Path(package_dir) / archive.asset_names(version, build)[0], code, plan['track'],
                                     authorize_write=authorize_write)
        store.create('upload-result', key, {'intent': intent, 'result': result,
                                          'uploadRunId': upload_run_id, 'uploadRunAttempt': 1})
        emit_receipt(approved, upload_run_id)
        return result
    require(plan['operation'] in {'distribute', 'submit'}, 'Unsupported Play stage')
    receipt_run = plan.get('upload_run_id')
    terminal = store.read('upload-result', key)
    require(isinstance(terminal, dict) and receipt_run and receipt_run == str(terminal.get('uploadRunId')),
            'Track changes require a receipt for the recorded Play upload')
    release.verify_play_upload(plan, origin, store.read('upload-start', key), terminal,
                               release.load_upload_run(terminal))
    if plan['operation'] == 'distribute':
        status = 'inProgress' if plan['user_fraction'] else 'completed'
        upload_result = terminal['result']
        snapshots = upload_result.get('trackVersionCodes')
        if snapshots is None:
            original = upload_result.get('retainedVersionCodes', [str(code)])
            snapshots = {upload_result['track']: [item for item in original if item != str(code)]}
        require(isinstance(snapshots, dict) and not set(snapshots) - {'internal', 'beta'},
                'Recorded Play test track snapshots are invalid')
        existing = snapshots.get(plan['track'], [])
        require(isinstance(existing, list) and all(isinstance(item, str) and receipt.CODE.fullmatch(item)
                and int(item) <= receipt.MAX_CODE for item in existing),
                'Recorded Play test track version codes are invalid')
        pending_codes = sorted(set(existing + [str(code)]), key=int)
        return client.update_track(code, plan['track'], status, plan['user_fraction'],
                                   authorize_write=authorize_write, pending_codes=pending_codes,
                                   expected_existing=existing, upload_track=upload_result['track'])
    return client.update_track(code, 'production', 'completed', '', authorize_write=authorize_write)


def main():
    command = sys_argv()
    if command == 'recover-failed-compile':
        recover_failed_compile(os.environ['GITHUB_RUN_ID'])
        return
    value = plan_from_env()
    if command == 'check-new-package':
        require(value['operation'] in PACKAGE_OPERATIONS, 'Unused-version admission requires a new package')
        if value.get('package_source_sha'):
            identity = source_identity()
            require((identity['sha'], identity['version'], identity['build']) ==
                    (value['package_source_sha'], value['version'], value['build']),
                    'Pinned Android version and build must match the committed package metadata')
        store = release._store()
        require_absent(value['version'], value['build'], store, ('vm-handoff', 'package', 'upload-start', 'upload-result'))
        if value.get('package_source_sha'):
            store.require_newer_package_build(value['version'], value['build'])
        return
    if command == 'validate-query':
        validate_query(value)
        return
    if command == 'compile':
        compile_bundle(value, outputs=Path(os.environ['GITHUB_OUTPUT']))
        return
    if command == 'verify-signer':
        home, _ = signer_assets()
        run_id = int(os.environ['GITHUB_RUN_ID'])
        require_package_runner(run_id, os.environ['GITHUB_SHA'])
        signer_inputs.require_handoff_mount(signer_inputs.spool_directory(run_id).parent, readonly=True)
        signer_inputs.private_file(home, os.environ['AEGIS_ANDROID_KEYSTORE'], secret=True)
        return
    if command == 'package':
        sign_and_seal(value, json.loads(os.environ['AEGIS_ANDROID_COMPILE_HANDOFF']))
        return
    if command == 'retire-producer-output':
        retire_producer_output(value)
        return
    if command == 'record-package':
        record = register_uploaded_package(value, release._store())
        emit_receipt(record)
        return
    if command == 'import':
        import_package(value, release._store(), ROOT / '.artifacts/android-delivery/unpacked')
        return
    if command == 'play-stage':
        key = json.loads(os.environ['AEGIS_PLAY_JSON_KEY_DATA'])
        token = play.access_token(key, play.urllib_transport, int(__import__('time').time()))
        client = play.Play(play.urllib_transport, token)
        play_stage(value, ROOT / '.artifacts/android-delivery/unpacked', client, release._store())
        return
    require(command == 'stage', 'Unknown Android delivery command')
    stage_draft(value, ROOT / '.artifacts/android-delivery/unpacked')


def stage_draft(plan, package_dir):
    require(plan.get('operation') == 'draft' and plan.get('destination') == 'github-draft',
            'Draft stage requires a GitHub Draft destination')
    approved = approved_package(plan, release._store())
    manifest = verify_approved_package(plan, package_dir, approved)
    assets = {row['name']: row['sha256'] for row in manifest['assets']}
    origin = approved['origin']
    source = {'source': {'sha': origin['sourceSha'], 'tree': origin['sourceTree']}}
    tag = plan['tag']
    head = git_output('rev-parse', 'HEAD')
    require(head == origin['sourceSha'], 'Candidate Draft checkout differs from the approved producer')
    release.require_candidate_tag_source(tag, head)
    existing = release._release_by_tag(tag)
    if existing is None:
        release._assert_current_release_source(source)
        release.require_candidate_tag_source(tag, head)
        existing = release._api('releases', {'tag_name': tag, 'target_commitish': head, 'name': tag,
                                            'body': 'Aegis Android candidate draft\n', 'draft': True,
                                            'prerelease': True, 'make_latest': 'false'})
    require(is_draft(existing, tag), 'Candidate release is no longer a draft for this tag')
    release_id = existing['id']

    def read_draft(*, complete=False):
        release.require_candidate_tag_source(tag, head)
        fresh = release._api(f'releases/{release_id}')
        require(is_draft(fresh, tag) and fresh['id'] == release_id,
                'Candidate release is no longer the same draft for this tag')
        release._verify_release_assets({'assets': assets}, fresh, complete=complete)
        return fresh

    for row in manifest['assets']:
        release._assert_current_release_source(source)
        current = read_draft()
        if row['name'] not in {item['name'] for item in current['assets']}:
            release._upload_asset_once(release_id, {**row, 'path': str(Path(package_dir) / row['name'])})
    read_draft(complete=True)
    proof_dir = ROOT / '.artifacts/release/android' / plan['build']
    proof_dir.mkdir(parents=True, exist_ok=True)
    proof = {'tag': tag, 'releaseId': release_id, 'draft': True, 'sha': head,
             'assets': assets}
    (proof_dir / 'github-draft.json').write_text(json.dumps(proof, indent=2, sort_keys=True) + '\n')



def is_draft(release_row, tag):
    return (isinstance(release_row, dict) and release_row.get('draft') is True
            and release_row.get('prerelease') is True and release_row.get('tag_name') == tag
            and release.is_id(release_row.get('id')))


def sys_argv():
    import sys
    require(len(sys.argv) == 2, 'Usage: android-delivery.py check-new-package|compile|verify-signer|package|record-package|retire-producer-output|recover-failed-compile|import|play-stage|stage|validate-query')
    return sys.argv[1]


if __name__ == '__main__':
    try:
        main()
    except (KeyError, OSError, ValueError, subprocess.SubprocessError, ET.ParseError, json.JSONDecodeError) as error:
        raise SystemExit(str(error)) from error
