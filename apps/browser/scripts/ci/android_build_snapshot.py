"""Copy Android build inputs into storage owned exclusively by the build account."""
from pathlib import Path
from contextlib import ExitStack, contextmanager
from functools import partial
import errno
import os
import json
import hashlib
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import argparse
import runpy
import sys

if __package__:
    from .android_cipd import private_job_directory, require_external_snapshot
    from .android_cipd import android_build_uses_private_inputs, check_site_lock, site_lock_mode, site_registration
    from .android_cipd import android_site_identity, trusted_build_directory
    from .android_cipd import read_package_pins, require_free_space, required_packages, verify_installation
    from .android_cipd import private_member, site_coordination, site_coordination_id, staging_space
    from .android_cipd import require_registered_build_uid, require_registered_mount_view, require_sync_solutions
    from .android_cipd import BUNDLETOOLS, DAWN, GCLIENT_ARGS, REQUIRED_GENERATED_FILES
    from .android_cipd import linux_mounts, scoped_git_trust, stream_digest
    from .android_cipd import committed_crlf_bytes
else:
    from android_cipd import private_job_directory, require_external_snapshot
    from android_cipd import android_build_uses_private_inputs, check_site_lock, site_lock_mode, site_registration
    from android_cipd import android_site_identity, trusted_build_directory
    from android_cipd import read_package_pins, require_free_space, required_packages, verify_installation
    from android_cipd import private_member, site_coordination, site_coordination_id, staging_space
    from android_cipd import require_registered_build_uid, require_registered_mount_view, require_sync_solutions
    from android_cipd import BUNDLETOOLS, DAWN, GCLIENT_ARGS, REQUIRED_GENERATED_FILES
    from android_cipd import linux_mounts, scoped_git_trust, stream_digest
    from android_cipd import committed_crlf_bytes


BUNDLETOOL_JAR = Path(BUNDLETOOLS) / 'bundletool.jar'
NODE_GCS_DESTINATIONS = {
    'node-linux': 'src/third_party/node/linux',
    'node-modules': 'src/third_party/node/node_modules',
}
# Chromium 158.0.8127.92 DEPS selects this for checkout_linux and checkout_x64.
LINUX_HOST_SYSROOT = {
    'destination': 'src/build/linux/debian_bullseye_amd64-sysroot',
    'bucket': 'chrome-linux-sysroot', 'role': 'host-sysroot',
    'objectName': 'f851add76bdae472fb6c94b4f920bc4a132d85ac607951391297f636af7e934e',
    'sha256': 'f851add76bdae472fb6c94b4f920bc4a132d85ac607951391297f636af7e934e',
    'generation': 1792192152972543, 'size': 19314716,
}


def git_environment():
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_TERMINAL_PROMPT='0')
    return environment


_PINNED_EXECUTABLES = {}


def active_git_executable():
    pinned = _PINNED_EXECUTABLES.get('git')
    if pinned:
        return pinned
    try:
        return trusted_executable('git')
    except ValueError:
        if sys.platform != 'darwin':
            raise
        found = shutil.which('git')
        if not found:
            raise
        target = Path(found).resolve(strict=True)
        metadata = target.stat()
        if (stat.S_ISREG(metadata.st_mode) and metadata.st_uid in {0, os.getuid(), os.geteuid()}
                and not (metadata.st_mode & 0o022)
                and any(target.is_relative_to(Path(prefix))
                        for prefix in ('/Applications/Xcode.app/', '/Library/Developer/'))):
            return str(target)
        raise


def snapshot_git(repository, *arguments, input=None):
    return subprocess.check_output(
        [active_git_executable(), '--no-replace-objects', '-c', f'core.hooksPath={os.devnull}',
         '-c', 'core.fsmonitor=false', '-c', f'core.attributesFile={os.devnull}',
         '-C', str(repository), *arguments],
        input=input, env=dict(git_environment(), GIT_ATTR_NOSYSTEM='1'))


def trusted_program(path):
    if not path:
        raise ValueError('Missing required build executable')
    target = Path(path).resolve(strict=True)
    trusted_build_directory(target.parent)
    metadata = target.stat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid not in (0, os.geteuid())
            or metadata.st_mode & 0o022):
        raise ValueError(f'Build driver is writable by another account: {target}')
    return str(target)


def trusted_executable(name):
    found = shutil.which(name)
    if not found:
        raise ValueError(f'Missing required build executable: {name}')
    validated = trusted_program(found)
    return validated if isinstance(validated, str) else found


@contextmanager
def pinned_executables(executables):
    previous_pinned = dict(_PINNED_EXECUTABLES)
    _PINNED_EXECUTABLES.update(executables)
    bin_dir = None
    try:
        raw_temp = Path(tempfile.gettempdir()).resolve(strict=True)
        validated_temp = trusted_build_directory(raw_temp)
        temp_root = validated_temp if isinstance(validated_temp, Path) else raw_temp
        candidate_dir = temp_root / f'aegis-trusted-bin-{secrets.token_hex(16)}'
        os.mkdir(candidate_dir, 0o700)
        bin_dir = candidate_dir
        with open_directory(bin_dir) as directory_fd:
            os.fchmod(directory_fd, 0o700)
            for name, target in executables.items():
                os.symlink(target, name, dir_fd=directory_fd)
        current = os.environ.get('PATH')
        pinned = f'{bin_dir}{os.pathsep}{current}' if current else str(bin_dir)
        os.environ['PATH'] = pinned
        try:
            yield pinned
        finally:
            if current is None:
                os.environ.pop('PATH', None)
            else:
                os.environ['PATH'] = current
    finally:
        if bin_dir is not None:
            shutil.rmtree(bin_dir)
        _PINNED_EXECUTABLES.clear()
        _PINNED_EXECUTABLES.update(previous_pinned)


@contextmanager
def open_directory(path, *, parent=None, expected=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if expected is not None and not os.path.samestat(expected, os.fstat(fd)):
            raise ValueError(f'Snapshot directory changed during copying: {path}')
        yield fd
    finally:
        os.close(fd)


def open_directories(stack, root, parts):
    for part in parts:
        root = stack.enter_context(open_directory(part, parent=root))
    return root


def open_regular(path, *, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    stream = os.fdopen(fd, 'rb')
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        stream.close()
        raise ValueError(f'Expected a regular snapshot input: {path}')
    return stream


def git_blob_digest(blob, size):
    digest = hashlib.sha1() if len(blob) == 40 else hashlib.sha256()
    digest.update(f'blob {size}\0'.encode('ascii'))
    return digest


def matches_committed_crlf(repository, path, blob, copied_digest):
    expanded = committed_crlf_bytes(partial(snapshot_git, repository), path, blob)
    if expanded is None:
        return False
    expected = git_blob_digest(blob, len(expanded))
    expected.update(expanded)
    return copied_digest.digest() == expected.digest()


def copy_regular(source, destination, *, reserve=0, parent=None, blob=None, executable=None,
                 repository=None):
    """Read through a descriptor, without following an installed file link."""
    with open_regular(source, parent=parent) as incoming:
        metadata = os.fstat(incoming.fileno())
        digest = None
        if blob is not None:
            if bool(metadata.st_mode & stat.S_IXUSR) != executable:
                raise ValueError(f'Tracked snapshot file has a different Git mode: {destination}')
            digest = git_blob_digest(blob, metadata.st_size)
        require_free_space(destination.parent, reserve, incoming=metadata.st_size)
        with destination.open('xb') as output:
            while block := incoming.read(8 * 1024 * 1024):
                require_free_space(destination.parent, reserve, incoming=len(block))
                output.write(block)
                if digest is not None:
                    digest.update(block)
            if (digest is not None and digest.hexdigest().encode('ascii') != blob
                    and (repository is None or not matches_committed_crlf(
                        repository, destination.relative_to(repository), blob, digest))):
                raise ValueError(f'Tracked snapshot file differs from its Git blob: {destination}')
            os.fchmod(output.fileno(), 0o700 if executable else 0o600)


@contextmanager
def donor_git(root, directory, source, relative, entry):
    """Anchor read-only Git commands to the selected repository's metadata."""
    with ExitStack() as stack:
        if stat.S_ISDIR(entry.st_mode):
            git_dir = stack.enter_context(open_directory('.git', parent=directory, expected=entry))
        elif stat.S_ISREG(entry.st_mode):
            with open_regular('.git', parent=directory) as pointer:
                data = pointer.read(4097)
                if not os.path.samestat(entry, os.fstat(pointer.fileno())):
                    raise ValueError(f'Git pointer changed during copying: {source / relative}')
            value = os.fsdecode(data.removeprefix(b'gitdir: ').rstrip(b'\r\n'))
            path = Path(value)
            normalized = Path(os.path.normpath(source / relative / path))
            if (not data.startswith(b'gitdir: ') or len(data) > 4096 or not value
                    or any(char in value for char in ('\x00', '\r', '\n'))
                    or not normalized.is_relative_to(source) or normalized == source
                    or value != (str(normalized) if path.is_absolute()
                                 else os.path.relpath(normalized, source / relative))):
                raise ValueError(f'Git pointer must select physical same-source metadata: {source / relative}')
            git_dir = open_directories(stack, root, normalized.relative_to(source).parts)
        else:
            raise ValueError(f'Expected physical Git metadata: {source / relative}')
        try:
            os.stat('commondir', dir_fd=git_dir, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError(f'Git metadata must be self-contained: {source / relative}')
        git_bin = active_git_executable()
        command = [git_bin, '--no-replace-objects', '-c', f'core.hooksPath={os.devnull}',
                   '-c', 'core.fsmonitor=false', '-c', 'advice.graftFileDeprecated=false',
                   '--git-dir=.', '--work-tree=.']
        env = dict(git_environment(), GIT_COMMON_DIR='.', GIT_OPTIONAL_LOCKS='0', GIT_GRAFT_FILE=os.devnull)
        # Explicit --git-dir bypasses Git's worktree ownership check. Preserve
        # the site's exact safe.directory grant before using the held metadata.
        if any(os.fstat(fd).st_uid != os.geteuid() for fd in (directory, git_dir)):
            operator_env = {key: value for key, value in env.items() if not key.startswith('GIT_')}
            trust = scoped_git_trust(source / relative, git_bin, operator_env)
            if len(trust) == 2 and relative not in (Path(), Path('v8')):
                trust = scoped_git_trust(source, git_bin, operator_env)
            if len(trust) == 2:
                raise ValueError(f'Git requires an exact safe.directory grant: {source / relative}')
        options = {'env': env, 'pass_fds': (git_dir,)}
        if sys.platform.startswith('linux'):
            options['cwd'] = f'/proc/self/fd/{git_dir}'
        else:
            # The local POSIX fixtures can also run without procfs.
            options['preexec_fn'] = partial(os.fchdir, git_dir)

        def query(*arguments, raw=False):
            result = subprocess.check_output([*command, *arguments], **options)
            return result if raw else result.decode().strip()

        yield query, command, options


def import_git(source, destination, git, *, reserve=0, lineage=None, expected_head=None):
    # Import selected objects and rebuild the index in private storage.
    query, command, options = git
    head = query('rev-parse', '--verify', 'HEAD^{commit}')
    if expected_head is not None and head != expected_head:
        raise ValueError(f'Git repository differs from its admitted revision: {source}')
    if query('diff-index', '--cached', '--name-only', '-z', '--no-ext-diff', '--no-renames',
             '--ignore-submodules=none', head, '--', raw=True):
        raise ValueError(f'Android source index differs from HEAD: {source}')
    index_rows = query('ls-files', '-v', '-z', raw=True).split(b'\0')[:-1]
    if any(not row.startswith(b'H ') for row in index_rows):
        raise ValueError(f'Android source index hides tracked files: {source}')
    commits = [head]
    if lineage is not None and head != lineage[0]:
        base, patches = lineage
        limit = sum(1 for line in (patches / 'series').read_text().splitlines()
                    if line.strip() and not line.lstrip().startswith('#'))
        walk = query('rev-list', '--first-parent', f'--max-count={limit + 1}', head).splitlines()
        if base not in walk:
            raise ValueError(f'Android source lacks its pinned patch lineage: {source}')
        commits = walk[:walk.index(base) + 1]
        edges = query('rev-list', '--parents', '--no-walk=unsorted', *commits[:-1]).splitlines()
        if edges != [f'{child} {parent}' for child, parent in zip(commits, commits[1:])]:
            raise ValueError(f'Android patch lineage must be linear: {source}')
    # Walk the selected commit trees without walking beyond their parents.
    # Passing the resulting object IDs explicitly avoids importing unrelated
    # history and alternate descendants, including unrelated delta bases.
    object_ids = query('rev-list', '--objects', '--no-object-names', '--no-walk=unsorted',
                       *commits, raw=True)
    snapshot_git(destination, 'init', '-q', '--template=',
                 '--object-format=' + ('sha1' if len(head) == 40 else 'sha256'))
    (destination / '.git/shallow').write_text(commits[-1] + '\n', encoding='ascii')
    packs = destination / '.git/objects/pack'
    pack = packs / 'incoming.pack'
    with (pack.open('xb') as stream,
          subprocess.Popen([*command, 'pack-objects', '--stdout', '--no-reuse-delta'],
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, **options) as process):
        try:
            process.stdin.write(object_ids)
            process.stdin.close()
            while block := process.stdout.read(1024 * 1024):
                require_free_space(packs, reserve, incoming=len(block))
                stream.write(block)
            if process.wait() != 0:
                raise ValueError(f'Unable to export the admitted Git objects: {source}')
        finally:
            if process.poll() is None:
                process.kill()
    # A v2 index needs at most forty bytes per selected object plus fanout
    # and headers (including SHA-256 and large offsets).
    require_free_space(packs, reserve, incoming=4096 + 48 * object_ids.count(b'\n'))
    digest = snapshot_git(destination, '-c', 'pack.writeReverseIndex=false',
                          'index-pack', str(pack)).decode().strip()
    for suffix in ('.pack', '.idx'):
        pack.with_suffix(suffix).rename(packs / f'pack-{digest}{suffix}')
    (destination / '.git/HEAD').write_text(head + '\n', encoding='ascii')
    require_free_space(destination, reserve, incoming=4096 + sum(len(row) + 128 for row in index_rows))
    snapshot_git(destination, 'read-tree', head)
    snapshot_git(destination, 'fsck', '--strict', '--no-reflogs', '--no-dangling', head)
    return snapshot_git(destination, 'ls-files', '--stage', '-z')


def private_source_directory(root, relative, reserve):
    for part in relative.parts:
        target = root / part
        if not os.path.lexists(target):
            staging_space(root, reserve, entries=1)
            target.mkdir(mode=0o700)
        if not stat.S_ISDIR(target.lstat().st_mode):
            raise ValueError(f'Expected a physical private source directory: {target}')
        root = target
    return root


def copy_source(source, destination, *, reserve=0, lineages=None, dependencies=None,
                source_fd=None, expected_head=None):
    if source_fd is None:
        with open_directory(source) as root:
            return copy_source(source, destination, reserve=reserve, lineages=lineages,
                               dependencies=dependencies, source_fd=root, expected_head=expected_head)
    # The caller admits nested repositories by physical source-relative path
    # and commit. Gitlinks alone do not select repositories for this profile.
    repositories = {Path(): expected_head, **(dependencies or {})}
    staging_space(destination.parent, reserve, entries=1)
    destination.mkdir(mode=0o700)
    links = {}

    for relative, revision in sorted(repositories.items()):
        target = private_source_directory(destination, relative, reserve)
        with ExitStack() as stack:
            directory = open_directories(stack, source_fd, relative.parts)
            entry = os.stat('.git', dir_fd=directory, follow_symlinks=False)
            with donor_git(source_fd, directory, source, relative, entry) as git:
                rows = import_git(source / relative, target, git, reserve=reserve, expected_head=revision,
                                  lineage=(lineages or {}).get(source / relative))
            files_by_directory = {}
            for row in rows.split(b'\0')[:-1]:
                header, _, path = row.partition(b'\t')
                mode, blob, _ = header.split()
                member = Path(os.fsdecode(path))
                if not relative.parts and member.parts[0] == 'out':
                    raise ValueError(f'Tracked snapshot file overlaps the build output: {member}')
                if mode == b'160000':
                    private_source_directory(target, member, reserve)
                    continue
                files_by_directory.setdefault(member.parent, []).append((member.name, mode, blob))
            for folder, files in files_by_directory.items():
                with ExitStack() as parents:
                    incoming = open_directories(parents, directory, folder.parts)
                    output = private_source_directory(target, folder, reserve)
                    for name, mode, blob in files:
                        if mode == b'120000':
                            value = os.readlink(name, dir_fd=incoming)
                            data = os.fsencode(value)
                            digest = git_blob_digest(blob, len(data))
                            digest.update(data)
                            if digest.hexdigest().encode('ascii') != blob:
                                raise ValueError(f'Tracked snapshot link differs from its Git blob: {output / name}')
                            links[relative / folder / name] = value
                        else:
                            copy_regular(name, output / name, reserve=reserve, parent=incoming,
                                         blob=blob, executable=mode == b'100755', repository=target)

    # Resolve link chains against the captured link text, without walking
    # donor paths or opening link targets. Internal dangling links are valid.
    for member, value in links.items():
        resolved = Path()
        pending = list(reversed((*member.parent.parts, member.name)))
        followed = 0
        while pending:
            part = pending.pop()
            if part == '..':
                if not resolved.parts:
                    raise ValueError(f'Snapshot input link escapes the source: {source / member}')
                resolved = resolved.parent
            elif resolved / part in links:
                target = Path(links[resolved / part])
                if target.is_absolute():
                    raise ValueError(f'Snapshot input link escapes the source: {source / member}')
                followed += 1
                if followed > 40:
                    raise ValueError(f'Too many snapshot input links: {source / member}')
                pending.extend(reversed(target.parts))
            else:
                resolved /= part
        output = destination / member
        staging_space(output.parent, reserve, entries=1)
        output.symlink_to(value)


def private_git_lineages(source, admission, query):
    base = admission['chromiumBase']
    v8_base = query('rev-parse', '--verify', base + ':v8')
    if admission['donorHead'] == base and admission['donorV8Head'] == v8_base:
        return {}
    browser = Path(__file__).resolve().parents[2]
    pin = json.loads((browser / 'ci-pins/android.json').read_bytes())
    patches = (browser / pin['patchDirectory']).resolve(strict=True)
    if not patches.is_relative_to(browser):
        raise ValueError('Android patches must be inside the browser directory')
    return {source: (base, patches), source / 'v8': (v8_base, patches / 'v8')}


def copy_generated_files(root, job, admission, reserve):
    staging_space(job, reserve, entries=1)
    with tempfile.TemporaryDirectory(prefix='.generated-staging-', dir=job) as directory:
        staged = Path(directory) / 'input'
        for path, digest in sorted(required_generated_files(admission).items()):
            relative = Path(path).relative_to('src')
            with ExitStack() as stack:
                incoming = open_directories(stack, root, relative.parent.parts)
                copy_regular(relative.name, staged, reserve=reserve, parent=incoming)
            with staged.open('rb') as stream:
                if stream_digest(stream).hex() != digest:
                    raise ValueError(f'Generated {path} differs from the admitted sync')
            target = private_source_directory(job / 'src', relative.parent, reserve) / relative.name
            if os.path.lexists(target):
                raise ValueError(f'Generated input overlaps tracked source: {path}')
            staged.rename(target)


def _destination_holds_only_tracked_source(job, rel_path):
    target = job / rel_path
    if target.parent.resolve() != target.parent:
        return False
    if not os.path.lexists(target):
        return True
    rel_posix = Path(rel_path).as_posix()
    if (not rel_posix.startswith('src/') or target.is_symlink() or not target.is_dir()
            or target.resolve() != target or not (job / 'src/.git').exists()):
        return False
    sub_prefix = rel_posix.removeprefix('src/')
    raw = snapshot_git(job / 'src', 'ls-tree', '-rz', 'HEAD', '--', sub_prefix)
    tracked_files = set()
    tracked_dirs = set()
    for row in (item for item in raw.split(b'\0') if item):
        meta, path_bytes = row.split(b'\t', 1)
        _, kind, _ = meta.split()
        full_rel = os.fsdecode(path_bytes)
        if kind != b'blob' or not full_rel.startswith(sub_prefix + '/'):
            return False
        sub_rel = Path(full_rel).relative_to(sub_prefix).as_posix()
        tracked_files.add(sub_rel)
        for parent in Path(sub_rel).parents:
            if parent.as_posix() != '.':
                tracked_dirs.add(parent.as_posix())
    if not tracked_files:
        return False
    actual_files = set()
    actual_dirs = set()
    pending = list(target.iterdir())
    while pending:
        item = pending.pop()
        sub_rel = item.relative_to(target).as_posix()
        st = item.lstat()
        if stat.S_ISDIR(st.st_mode):
            actual_dirs.add(sub_rel)
            pending.extend(item.iterdir())
        else:
            actual_files.add(sub_rel)
    return actual_files == tracked_files and actual_dirs == tracked_dirs


def _merge_staged_tool_directory(staged_dir, target_dir, *, reserve):
    target_dir.chmod(0o700)
    for child in sorted(staged_dir.iterdir()):
        dest = target_dir / child.name
        child_stat = child.lstat()
        if stat.S_ISDIR(child_stat.st_mode):
            if os.path.lexists(dest):
                dest_stat = dest.lstat()
                if not stat.S_ISDIR(dest_stat.st_mode):
                    raise ValueError(f'Private CIPD directory collides with tracked source file: {dest}')
                _merge_staged_tool_directory(child, dest, reserve=reserve)
            else:
                staging_space(target_dir, reserve, entries=1)
                child.rename(dest)
        else:
            if os.path.lexists(dest):
                raise ValueError(f'Private CIPD file collides with tracked source entry: {dest}')
            staging_space(target_dir, reserve, entries=1)
            child.rename(dest)


def create_snapshot(site, parent, *, profile='apk', minimum_free_gib=80, admission=None, descriptor=8):
    """Return a retained private copy. Callers must verify it before compiling."""
    site = Path(site).resolve(strict=True)
    driver = preflight_private_build()
    validate_sync_admission(site, admission, current_product_commit(driver))
    if receipt_digest(admit_registered_sync(site, descriptor, driver)) != receipt_digest(admission):
        raise ValueError('Private copying requires the provider-authenticated sync admission')
    require_registered_build_uid(site)
    parent = private_job_directory(Path(parent))
    if type(minimum_free_gib) is not int or minimum_free_gib < 0:
        raise ValueError('Private Android free-space reserve must be a nonnegative GiB count')
    reserve = minimum_free_gib * 1024**3
    require_free_space(parent, reserve)
    required = required_packages(admitted_package_pins(admission), profile)
    payloads = set(required) | selected_gcs_destinations(admission)
    source = site / 'src'
    require_external_snapshot(parent, site, source)
    with open_directory(site) as site_fd, open_directory('src', parent=site_fd) as root:
        source_identity = os.fstat(root)
        if os.geteuid() == 0 or source_identity.st_uid == os.geteuid():
            raise ValueError('Private builds require distinct maintenance and unprivileged build accounts')
        if (source_identity.st_dev, source_identity.st_ino) != (admission['sourceDevice'], admission['sourceInode']):
            raise ValueError('Registered source changed before private copying')
        entry = os.stat('.git', dir_fd=root, follow_symlinks=False)
        with donor_git(root, root, source, Path(), entry) as (query, _, _):
            donor_head = query('rev-parse', '--verify', 'HEAD^{commit}')
            lineages = private_git_lineages(source, admission, query)
        if donor_head != admission['donorHead']:
            raise ValueError('The registered donor HEAD changed before copying')
        staging_space(parent, reserve, entries=1)
        job = Path(tempfile.mkdtemp(prefix='android-build-', dir=parent))
        # Keep unsuccessful private jobs for diagnosis until explicit cleanup.
        dependencies = selected_git_dependencies(admission)
        dependencies[Path('v8')] = admission['donorV8Head']
        copy_source(source, job / 'src', reserve=reserve, lineages=lineages, dependencies=dependencies,
                    source_fd=root, expected_head=donor_head)
        for path in payloads:
            if not _destination_holds_only_tracked_source(job, path):
                raise ValueError(f'Tracked source overlaps a private tool destination: {path}')
        copy_generated_files(root, job, admission, reserve)
        copy_regular('.gclient', job / '.gclient', reserve=reserve, parent=site_fd)
    if not os.path.samestat(source_identity, source.lstat()):
        raise ValueError('Registered source changed during private copying')
    state = {'site': str(site), 'sourceDevice': source_identity.st_dev,
             'sourceInode': source_identity.st_ino, 'donorHead': donor_head,
             'minimumFreeGiB': minimum_free_gib, 'buildProfile': profile}
    validate_sync_admission(site, admission, current_product_commit(driver))
    check_site_lock(site, descriptor)
    if (snapshot_git(job / 'src', 'rev-parse', 'HEAD').decode().strip() != admission['donorHead']
            or snapshot_git(job / 'src/v8', 'rev-parse', 'HEAD').decode().strip() != admission['donorV8Head']):
        raise ValueError('Private copying did not preserve the admitted donor')
    state['syncAdmission'] = admission
    private = (job / 'src').stat()
    state.update(privateSourceDevice=private.st_dev, privateSourceInode=private.st_ino)
    validate_snapshot_origin(job, site, state, admission)
    state['privateStorage'] = create_storage_binding(job, private)
    descriptor = os.open(job / 'origin.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    flush_directory(job)
    return job


def registry_path(site, output, parent, *, legacy=False):
    if not legacy and site_coordination(Path(site)) != Path(site):
        name = Path(output).name
        if name in ('', '.', '..'):
            raise ValueError('Invalid Android output record name')
        identity = site_coordination_id(Path(site)) + '/' + name
    else:
        identity = str(site) + '\0' + str(output)
    key = hashlib.sha256(os.fsencode(identity)).hexdigest()
    return private_job_directory(Path(parent)) / (key + '.json')


def flush_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def storage_marker(binding):
    if (not isinstance(binding, dict) or not is_digest(binding.get('nonce'), 32)
            or any(type(binding.get(name)) is not int or binding[name] <= 0
                   for name in ('rootInode', 'markerInode', 'jobInode'))):
        raise ValueError('Invalid private storage binding')
    return '.aegis-private-binding-' + binding['nonce']


def require_storage_mount(root, *paths):
    if sys.platform.startswith('linux'):
        mounts = list(linux_mounts())
        if any(target.is_relative_to(path) for _, _, target in mounts for path in paths):
            raise ValueError('Private storage contains an unexpected child mount')
        require_registered_mount_view(root, *paths, subtrees=True, mounts=mounts)


def create_storage_binding(job, source_entry):
    root = job.parent
    nonce = secrets.token_hex(16)
    marker = '.aegis-private-binding-' + nonce
    require_storage_mount(root, job)
    with (open_directory(root, expected=root.lstat()) as root_fd,
          open_directory(job.name, parent=root_fd) as job_fd,
          open_directory('src', parent=job_fd, expected=source_entry) as source_fd):
        root_entry, job_entry, source = map(os.fstat, (root_fd, job_fd, source_fd))
        if root_entry.st_dev != job_entry.st_dev or root_entry.st_dev != source.st_dev:
            raise ValueError('Private source and job must be on their private root mount')
        os.mkdir(marker, 0o700, dir_fd=root_fd)
        with open_directory(marker, parent=root_fd) as marker_fd:
            os.fchmod(marker_fd, 0o700)
            marker_entry = os.fstat(marker_fd)
            os.fsync(marker_fd)
        # Persist the job entry and nonce marker before publishing any proof.
        os.fsync(root_fd)
    return {'nonce': nonce, 'rootInode': root_entry.st_ino,
            'markerInode': marker_entry.st_ino, 'jobInode': job_entry.st_ino}


def validate_storage_binding(job, binding, source_inode, *, removing=False):
    root = job.parent
    marker = storage_marker(binding)
    if private_job_directory(root) != root:
        raise ValueError('Private storage binding requires its physical root')
    require_storage_mount(root, job, root / marker)
    try:
        with open_directory(root, expected=root.lstat()) as root_fd:
            root_entry = os.fstat(root_fd)

            def check_directory(fd, inode):
                entry = os.fstat(fd)
                if (entry.st_dev != root_entry.st_dev or entry.st_ino != inode
                        or entry.st_uid != os.geteuid() or entry.st_mode & 0o077):
                    raise ValueError('Private storage binding differs from its original directory')

            check_directory(root_fd, binding['rootInode'])
            with open_directory(marker, parent=root_fd) as marker_fd:
                check_directory(marker_fd, binding['markerInode'])
            # A previous retirement may have removed part or all of the renamed tree.
            if removing and not os.path.lexists(job):
                return
            with open_directory(job.name, parent=root_fd) as job_fd:
                check_directory(job_fd, binding['jobInode'])
                if not removing or os.path.lexists(job / 'src'):
                    with open_directory('src', parent=job_fd) as source_fd:
                        check_directory(source_fd, source_inode)
    except OSError as error:
        raise ValueError('Private storage binding requires its original marker and physical directories') from error


def private_retirement_volume(site, root, root_fd, witness=None):
    """A reusable volume marker outlives all per-job entries on this site."""
    prefix = '.aegis-private-volume-' + site_coordination_id(Path(site)) + '-'
    error = 'Private retirement requires its original private storage volume'
    root_entry = os.fstat(root_fd)
    if witness is None:
        # Called under the site's exclusive lease, with the old job or binding verified.
        names = [name for name in os.listdir(root_fd) if name.startswith(prefix)]
        if not names:
            name = prefix + secrets.token_hex(16)
            os.mkdir(name, 0o700, dir_fd=root_fd)
            names.append(name)
        if len(names) != 1 or not is_digest(names[0][len(prefix):], 32):
            raise ValueError(error)
        nonce = names[0][len(prefix):]
    else:
        if not isinstance(witness, dict) or not is_digest(witness.get('nonce'), 32):
            raise ValueError(error)
        nonce = witness['nonce']
    marker = prefix + nonce
    require_storage_mount(root, root / marker)
    try:
        with open_directory(marker, parent=root_fd) as marker_fd:
            entry = os.fstat(marker_fd)
            actual = {'nonce': nonce, 'rootInode': root_entry.st_ino, 'markerInode': entry.st_ino}
            if (root_entry.st_uid != os.geteuid() or root_entry.st_mode & 0o077
                    or entry.st_dev != root_entry.st_dev or entry.st_uid != os.geteuid()
                    or entry.st_mode & 0o077 or os.listdir(marker_fd)
                    or (witness is not None and actual != witness)):
                raise ValueError(error)
            if witness is None:
                os.fsync(marker_fd)
                os.fsync(root_fd)
            if (not os.path.samestat(root_entry, root.lstat())
                    or not os.path.samestat(entry, os.stat(marker, dir_fd=root_fd, follow_symlinks=False))):
                raise ValueError(error)
    except OSError as cause:
        raise ValueError(error) from cause
    return actual


def private_provenance_path(site, output):
    name = Path(output).name
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]*', name):
        raise ValueError('Invalid Android private provenance output')
    return site_coordination(Path(site)) / ('.aegis-private-build-' + name + '.json')


def write_private_record(path, record, *, replace=False):
    # Publication and retirement writers hold the exclusive site lease.
    # A rename installs a single-link file even if the writer dies immediately.
    fd, temporary = tempfile.mkstemp(prefix='.private-record-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        if not replace and os.path.lexists(path):
            raise FileExistsError(path)
        os.replace(temporary, path)
        flush_directory(path.parent)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def write_private_provenance(site, output, record, *, replace=True):
    write_private_record(private_provenance_path(site, output), record, replace=replace)


def read_private_record(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'r', encoding='utf-8') as stream:
        entry = os.fstat(stream.fileno())
        if (not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.geteuid()
                or entry.st_mode & 0o077 or entry.st_nlink != 1):
            raise ValueError('Private provenance and registry must belong exclusively to the builder')
        record = json.load(stream)
    if not isinstance(record, dict):
        raise ValueError(f'Invalid private Android record: {path}')
    return record


def private_retirement_preflight(site, output, parent):
    """The builder's durable proof survives removal of all output and registry data."""
    path = private_provenance_path(site, output)
    if not os.path.lexists(path):
        return None
    record = read_private_record(path)
    if (type(record.get('schemaVersion')) is not int or record['schemaVersion'] not in (1, 2)
            or record.get('outputName') != Path(output).name
            or not isinstance(record.get('privateRoot'), str)
            or not isinstance(record.get('jobName'), str)
            or not re.fullmatch('android-build-[A-Za-z0-9_-]+', record['jobName'])
            or type(record.get('retired')) is not bool
            or ('publication' in record and not isinstance(record['publication'], dict))):
        raise ValueError('Invalid retained private build provenance')
    publication = record.get('publication', {})
    inputs = publication.get('verified')
    bound = isinstance(inputs, dict) and 'privateStorage' in inputs
    if (record['schemaVersion'] == 2) != bound:
        raise ValueError('Invalid retained private storage binding in provenance')
    if bound:
        storage_marker(inputs['privateStorage'])
        if inputs.get('receiptKind') != 'build-inputs':
            raise ValueError('Private storage binding requires a complete build input seal')
        site_coordination(Path(site), required=True, protected=True)
    if not parent:
        raise ValueError('Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT for this private Android delivery, then retry retirement')
    try:
        root = private_job_directory(Path(parent))
    except FileNotFoundError as error:
        raise ValueError('Restore the original AEGIS_ANDROID_PRIVATE_BUILD_ROOT before retirement') from error
    if str(root) != record['privateRoot']:
        raise ValueError('Restore the original AEGIS_ANDROID_PRIVATE_BUILD_ROOT before retirement')
    if 'retirement' in record:
        retirement = record['retirement']
        if (not isinstance(retirement, dict) or not isinstance(retirement.get('runId'), str)
                or not is_digest(retirement.get('productCommit'), 40)
                or not isinstance(retirement.get('storage'), dict)):
            raise ValueError('Invalid private retirement proof')
        with open_directory(root, expected=root.lstat()) as root_fd:
            private_retirement_volume(site, root, root_fd, retirement['storage'])
    return record


def private_packaging_required(site, output, parent, *, source=None, descriptor=None, expected_identity=None):
    # An earlier protected build's output key remains bound through retirement
    # and replay, independent of the active production entrypoint.
    check_site_lock(site, descriptor)
    registered = site_registration(site) is not None
    if (not registered and re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]*', Path(output).name)
            and private_retirement_preflight(site, output, parent) is not None):
        if expected_identity is not None:
            if (descriptor is None or source not in (site / 'src', site / 'src.next')
                    or android_site_identity(site) != expected_identity):
                raise ValueError('Android checkout differs from the configured site and active source')
            if sys.platform.startswith('linux'):
                site_lock_mode(site, descriptor)
        trusted_build_directory(site_coordination(site))
        require_registered_mount_view(site, site, subtrees=True)
        return True
    admission_source = source or site / 'src'
    if registered and expected_identity is not None and admission_source == site / 'src.next':
        # The retained private selector may address either checkout after rotation.
        admission_source = site / 'src'
    private = android_build_uses_private_inputs(site, admission_source, descriptor=descriptor,
                                                expected_identity=expected_identity)
    if private:
        require_product_verifier()
        private_retirement_preflight(site, output, parent)
    if private and not parent:
        raise ValueError('Restore AEGIS_ANDROID_PRIVATE_BUILD_ROOT for protected Android packaging')
    return private


def private_output_selector(site, source, output):
    """Map a physical registered APK output key to its stable registry selector."""
    if (source not in (site / 'src', site / 'src.next') or output.parent != source / 'out'
            or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}', output.name)
            or '..' in output.name):
        raise ValueError('Private Android OUT_DIR must be a safe physical direct child of src/out or src.next/out')
    canonical = site / 'src/out' / output.name
    paths = (output,) if output == canonical else (output, canonical)
    if any(path.resolve() != path for path in paths):
        raise ValueError('Private Android OUT_DIR must be a physical direct child of the registered output directory')
    require_registered_mount_view(site, *paths, subtrees=True)
    require_sync_solutions(site, [path.relative_to(site).as_posix() for path in paths])
    return canonical


def finish_private_retirement(site, output, *, directory_fd):
    path = private_provenance_path(site, output)
    try:
        os.unlink(path.name, dir_fd=directory_fd)
    except FileNotFoundError:
        return
    os.fsync(directory_fd)


def record_snapshot(site, output, job, verified):
    """Publish sealed location and identities while holding the exclusive site lease."""
    site_coordination(Path(site), required=True)  # Registry keys must not change after publication.
    job = private_job_directory(Path(job))
    output = Path(output)
    relative = output.relative_to(Path(site) / 'src/out')
    if len(relative.parts) != 1 or not re.fullmatch('android-build-[A-Za-z0-9_-]+', job.name):
        raise ValueError('Private publication requires a generated job and a direct output name')
    private_out = job / 'src/out' / relative
    if private_out.resolve() != private_out:
        raise ValueError('Snapshot output must be a physical private directory')
    bound = 'privateStorage' in verified
    if bound or verified.get('receiptKind') == 'build-inputs':
        origin = read_private_context(job)
        validate_input_seal(job, origin, verified)
    if bound:
        site_coordination(Path(site), required=True, protected=True)
        validate_storage_binding(job, verified['privateStorage'], verified['privateSourceInode'])
    value = {'site': str(site), 'output': str(output), 'job': str(job),
             'privateOutput': str(private_out), 'verified': verified, 'jobName': job.name,
             'siteId': (site_coordination_id(Path(site)) if site_coordination(Path(site)) != Path(site) else None),
             'outputName': relative.as_posix()}
    path = registry_path(site, output, job.parent)
    proof = {'schemaVersion': 2 if bound else 1, 'outputName': relative.as_posix(), 'privateRoot': str(job.parent),
             'jobName': job.name, 'retired': False, 'publication': value}
    existing = private_retirement_preflight(site, output, job.parent)
    if existing is None:
        require_unused_output(site, output, job.parent)
        # Commit the complete publication before writing the registry. Readers
        # can recover from this record alone under a shared lease.
        write_private_provenance(site, output, proof, replace=False)
    elif existing != proof or os.path.lexists(path.with_suffix('.retiring.json')):
        raise ValueError('Android output already has a retained record; choose a fresh OUT_DIR')
    else:
        flush_directory(private_provenance_path(site, output).parent)
    if os.path.lexists(path):
        if read_private_record(path) != value:
            raise ValueError('Private registry differs from the retained job provenance')
        flush_directory(path.parent)
    else:
        write_private_record(path, value)
    return value


def require_unused_output(site, output, parent):
    registry = registry_path(site, output, parent)
    for path in (private_provenance_path(site, output), registry, registry.with_suffix('.retiring.json')):
        if os.path.lexists(path):
            raise ValueError('Android output already has a retained record; choose a fresh OUT_DIR '
                             'directly below src/out, for example AegisAndroid-2')


def resolve_private_identity(site, output, parent, *, descriptor=8, allowed_profiles=('apk',)):
    """Resolve selectors through live protected provenance, never supplied JSON."""
    held_mode = site_lock_mode(site, descriptor)  # Inspect only; never convert the lease.
    # Identity callers must use the stable selector passed to the registry.
    output = private_output_selector(site, site / 'src', output)
    site_coordination(site, required=True, protected=True)
    # Recompute authenticated payloads in revalidate_private_inputs under this lease.
    record = retained_snapshot(site, output, parent, descriptor=descriptor, verify_gcs_payloads=False)
    job = Path(record['job'])
    origin = read_private_context(job)
    inputs = record['verified']
    if inputs.get('profile') not in allowed_profiles:
        raise ValueError('Private input verification belongs to another profile')
    revalidate_private_inputs(job, inputs, descriptor=descriptor, retained_site=site,
                              recorded_site=Path(record['site']))
    current = verify_snapshot_source(job, descriptor=descriptor, retained_site=site)
    for field in ('platform', 'chromiumBase', 'patchDirectory', 'sourceHead', 'chromiumTree', 'v8Tree'):
        if current.get(field) != inputs.get(field):
            raise ValueError(f'Private identity differs from the sealed source: {field}')
    driver = require_product_verifier()
    commit = inputs['productCommit']
    tree = product_git(driver, 'rev-parse', '--verify', f'{commit}^{{tree}}')
    if not is_digest(tree, 40) or current_product_commit(driver) != commit:
        raise ValueError('Private identity product commit changed or its tree is invalid')
    if site_lock_mode(site, descriptor) != held_mode:
        raise ValueError('Private identity lost its inherited site lease mode')
    return {'source': str(job / 'src'), 'output': record['privateOutput'],
            'verified': current, 'productCommit': commit, 'productTree': tree,
            'profile': inputs['profile'], 'inputSealSha256': origin['buildInputsSha256']}


def validate_retained_seal(job, inputs, *, recorded_site, profile=None):
    origin = read_private_context(job)
    admission = origin['syncAdmission']
    source_tuple = validate_snapshot_origin(job, recorded_site, origin, admission,
                                            storage_binding=inputs.get('privateStorage'))
    validate_input_seal(job, origin, inputs, profile=profile, source_tuple=source_tuple)
    return admission, source_tuple


def require_snapshot_selector(site, output, record):
    if record.get('siteId') is not None:
        if record['siteId'] != site_coordination_id(Path(site)) or record['outputName'] != Path(output).name:
            raise ValueError('Snapshot record belongs to another site or output')
    elif record['site'] != str(site) or record['output'] != str(output):
        raise ValueError('Snapshot record belongs to another output')


def retirement_registry_path(site, output, parent, provenance):
    path = registry_path(site, output, parent)
    publication = (provenance or {}).get('publication', {})
    if publication.get('siteId') is not None:
        return path
    # Registry-only jobs used a path-derived key. After migration, the protected
    # publication preserves that key even if the old site alias disappears.
    legacy = registry_path(publication.get('site', site), publication.get('output', output), parent, legacy=True)
    if legacy != path and any(os.path.lexists(entry) for entry in (legacy, legacy.with_suffix('.retiring.json'))):
        if any(os.path.lexists(entry) for entry in (path, path.with_suffix('.retiring.json'))):
            raise ValueError('Ambiguous private Android retirement registry')
        return legacy
    return path


def retained_snapshot(site, output, parent, *, descriptor=None, retiring_legacy=False, verify_gcs_payloads=True):
    """Resolve a build-owned record without trusting public sidecar files."""
    provenance = private_retirement_preflight(site, output, parent)
    if provenance is None and not retiring_legacy:
        raise ValueError('Private Android output requires live retained provenance')
    path = (retirement_registry_path(site, output, parent, provenance) if retiring_legacy
            else registry_path(site, output, parent))
    if (os.path.lexists(path.with_suffix('.retiring.json'))
            or (provenance and (provenance['retired'] or ('retirement' in provenance and not retiring_legacy)))):
        raise ValueError('Private Android output is being retired')
    publication = provenance.get('publication') if provenance is not None else None
    if publication is not None and not os.path.lexists(path):
        record = publication
    else:
        record = read_private_record(path)
        if publication is not None and record != publication:
            raise ValueError('Private registry differs from the retained job provenance')
    historical_selector = retiring_legacy and provenance and 'retirement' in provenance and publication == record
    if record.get('siteId') is not None or not historical_selector:
        require_snapshot_selector(site, output, record)
    name = record.get('jobName', Path(record['job']).name)
    if provenance is not None and name != provenance['jobName']:
        raise ValueError('Private registry differs from the retained job provenance')
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]*', name):
        raise ValueError('Snapshot job escaped private build storage')
    requested_job = Path(parent).resolve(strict=True) / name
    if requested_job.resolve(strict=True) != requested_job:
        raise ValueError('Snapshot job must be a physical child of private build storage')
    job = private_job_directory(requested_job)
    relative = Path(output).relative_to(Path(site) / 'src/out')
    private_out = job / 'src/out' / relative
    if private_out.resolve() != private_out:
        raise ValueError('Snapshot record has an invalid private output')
    inputs = record['verified']
    if 'privateStorage' in inputs:
        if provenance is None or provenance['schemaVersion'] != 2:
            raise ValueError('Private storage binding requires its protected publication')
        if record['job'] != str(job) or record['privateOutput'] != str(private_out):
            raise ValueError('Private publication differs from the physical job or output path')
    if inputs.get('receiptKind') == 'build-inputs':
        # The publication preserves the build namespace's selectors. The live
        # coordination directory and lock come from the caller's mount view.
        recorded_site = Path(record['site'])
        if (not recorded_site.is_absolute() or record['output'] != str(recorded_site / 'src/out' / relative)
                or record.get('siteId') != inputs.get('siteId')):
            raise ValueError('Private publication differs from its original site or output')
        if inputs.get('profile') == 'apk' and recorded_site != Path(site):
            site_lock_mode(site, descriptor)
            site_coordination(Path(site), required=True, protected=True)
        # The AAB handoff reads these receipts without re-admitting the live donor.
        admission, source_tuple = validate_retained_seal(job, inputs, recorded_site=recorded_site)
        if not retiring_legacy:
            validate_sealed_gcs(job, inputs, admission, source_tuple=source_tuple,
                                verify_payloads=verify_gcs_payloads)
    return {**record, 'job': str(job), 'privateOutput': str(private_out)}


def retire_snapshot(site, output, parent, run_id, product_commit, descriptor):
    """Remove only a recorded delivery's authenticated private job, retryably."""
    check_site_lock(site, descriptor)
    provenance = private_retirement_preflight(site, output, parent)
    parent = private_job_directory(Path(parent))
    root_entry = parent.lstat()
    path = retirement_registry_path(site, output, parent, provenance)
    retiring_record = path.with_suffix('.retiring.json')
    owner = {'runId': str(run_id), 'productCommit': product_commit}
    publication = (provenance or {}).get('publication')
    retired = bool(provenance and provenance['retired'])
    prepared = (provenance or {}).get('retirement')
    has_registry, has_ticket = map(os.path.lexists, (path, retiring_record))
    bound = bool(provenance and provenance['schemaVersion'] == 2)
    if prepared and prepared != {**owner, 'storage': prepared['storage']}:
        raise ValueError('Private retirement belongs to another producer')
    if has_ticket:
        record = read_private_record(retiring_record)
        if record.pop('retirement', None) != owner:
            raise ValueError('Private retirement belongs to another producer')
    elif retired:
        record = publication
    else:
        if publication is None and not has_registry:
            if provenance is None:
                return None
            raise ValueError('Private delivery lacks its retained registry; restore private storage before retrying')
        record = retained_snapshot(site, output, parent, descriptor=descriptor, retiring_legacy=True)
        marker = Path(record['privateOutput']) / '.aegis-build-owner'
        if marker.is_symlink() or not marker.is_file() or marker.read_text() != f'{run_id}\n{product_commit}\n':
            raise ValueError('Private retirement lacks the matching producer marker')
    if record is None:
        raise ValueError('Cannot verify the original private storage for legacy retirement; restore its retained records')
    if publication is not None and record != publication:
        raise ValueError('Private retirement differs from the protected publication')
    if record.get('siteId') is not None or prepared is None or publication is None:
        require_snapshot_selector(site, output, record)
    name = record.get('jobName', Path(record['job']).name)
    if (not isinstance(name, str) or not re.fullmatch('android-build-[A-Za-z0-9_-]+', name)
            or record['job'] != str(parent / name)
            or record['privateOutput'] != str(parent / name / 'src/out' / Path(output).name)):
        raise ValueError('Private retirement requires a generated build-job name')
    if provenance is not None and name != provenance['jobName']:
        raise ValueError('Private registry differs from the retained job provenance')
    original, retiring = parent / name, parent / ('.' + name + '.retiring')
    require_storage_mount(parent, path, retiring_record, original, retiring)
    has_job, has_tree = map(os.path.lexists, (original, retiring))
    if (has_job and has_tree) or (retired and (has_job or has_tree or has_registry)):
        raise ValueError('Ambiguous private retirement job')
    inputs = record['verified']
    if bound != ('privateStorage' in inputs):
        raise ValueError('Private retirement requires the protected storage binding')
    binding_marker = None
    if bound:
        binding = inputs['privateStorage']
        binding_marker = parent / storage_marker(binding)
        if not retired or prepared is None or os.path.lexists(binding_marker):
            validate_storage_binding(original if has_job else retiring, binding, inputs['privateSourceInode'],
                                     removing=not has_job)
    elif retired and prepared is None and not has_ticket:
        raise ValueError('Cannot verify the original private storage for legacy retirement; restore its retained records')

    with open_directory(parent, expected=root_entry) as root_fd:
        if prepared is None:
            storage = private_retirement_volume(site, parent, root_fd)
            prepared = {**owner, 'storage': storage}
            provenance = {**(provenance or {}), 'schemaVersion': 2 if bound else 1, 'outputName': Path(output).name,
                          'privateRoot': str(parent), 'jobName': name, 'publication': record,
                          'retired': retired, 'retirement': prepared}
            check_site_lock(site, descriptor)
            write_private_provenance(site, output, provenance)
        else:
            # A visible write from a failed attempt may still need its parent synced.
            flush_directory(private_provenance_path(site, output).parent)

        def check_volume():
            check_site_lock(site, descriptor)
            require_storage_mount(parent, path, retiring_record, original, retiring)
            private_retirement_volume(site, parent, root_fd, prepared['storage'])

        check_volume()
        if not retired:
            if not has_ticket:
                write_private_record(retiring_record, {**record, 'retirement': owner})
            else:
                os.fsync(root_fd)
            check_volume()
            if has_registry:
                if read_private_record(path) != record:
                    raise ValueError('Private build registry changed during retirement')
                os.unlink(path.name, dir_fd=root_fd)
            if has_job:
                if private_job_directory(original) != original:
                    raise ValueError('Private retirement requires a physical job directory')
                os.rename(original.name, retiring.name, src_dir_fd=root_fd, dst_dir_fd=root_fd)
                os.fsync(root_fd)
            if has_job or has_tree:
                if private_job_directory(retiring) != retiring:
                    raise ValueError('Private retirement requires a physical job directory')
                for _, _, _, directory_fd in os.fwalk(retiring.name, dir_fd=root_fd, follow_symlinks=False):
                    if os.fstat(directory_fd).st_uid != os.geteuid():
                        raise ValueError('Private retirement encountered another account owner')
                    os.fchmod(directory_fd, 0o700)
                shutil.rmtree(retiring.name, dir_fd=root_fd)
            os.fsync(root_fd)
            check_volume()
            provenance = {**provenance, 'retired': True}
            write_private_provenance(site, output, provenance)

        check_volume()
        if has_ticket or not retired:
            os.unlink(retiring_record.name, dir_fd=root_fd)
        os.fsync(root_fd)  # The job and retiring record must be durable before removing the job marker.
        check_volume()
        if binding_marker is not None and os.path.lexists(binding_marker):
            validate_storage_binding(retiring, binding, inputs['privateSourceInode'], removing=True)
            check_volume()
            os.rmdir(binding_marker.name, dir_fd=root_fd)
        if binding_marker is not None:
            os.fsync(root_fd)  # Also sync a prior attempt's visible marker removal.
        check_volume()
    return provenance


def read_private_context(job):
    path = job / 'origin.json'
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as stream:
        metadata = os.fstat(stream.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o022 or metadata.st_nlink != 1):
            raise ValueError('Private context must belong exclusively to the build account')
        context = json.load(stream)
    if not isinstance(context, dict):
        raise ValueError('Invalid private snapshot context')
    return context


def require_exclusive_build_lease(site, descriptor):
    if site_lock_mode(site, descriptor) != 'exclusive':
        raise ValueError('Private Android compilation requires an exclusive inherited site lease')


def check_snapshot_lease(job, source, descriptor, *, require_inputs=False, profile=None, exclusive=False):
    job = private_job_directory(Path(job))
    if job / 'src' != Path(source):
        raise ValueError('Private build source differs from the admitted snapshot')
    origin = read_private_context(job)
    site = Path(origin['site'])
    if exclusive:
        require_exclusive_build_lease(site, descriptor)
    else:
        check_site_lock(site, descriptor)
    details = (site / 'src').lstat()
    if (details.st_dev, details.st_ino) != (origin['sourceDevice'], origin['sourceInode']):
        raise ValueError('Registered source was replaced during private compilation')
    private = Path(source).lstat()
    if (private.st_dev, private.st_ino) != (origin['privateSourceDevice'], origin['privateSourceInode']):
        raise ValueError('Private source was replaced after admission')
    admission = origin.get('syncAdmission')
    if not isinstance(admission, dict):
        raise ValueError('Private compilation requires registered sync admission')
    driver = require_product_verifier()
    validate_sync_admission(site, admission, current_product_commit(driver))
    validate_snapshot_origin(job, site, origin, admission)
    if require_inputs:
        inputs = origin.get('buildInputs')
        if not isinstance(inputs, dict):
            raise ValueError('Private compilation requires sealed input verification')
        validate_input_seal(job, origin, inputs, profile=profile)
        revalidate_private_inputs(job, inputs, descriptor=descriptor)
    return site


def validate_snapshot_origin(job, site, origin, admission, *, storage_binding=None):
    if (origin.get('site') != str(site) or origin.get('donorHead') != admission['donorHead']
            or any(type(origin.get(name)) is not int or origin[name] != admission[name]
                   for name in ('sourceDevice', 'sourceInode'))):
        raise ValueError('Private snapshot origin differs from the admitted donor')
    private = (job / 'src').lstat()
    original = (origin.get('privateSourceDevice'), origin.get('privateSourceInode'))
    if storage_binding is not None:
        validate_storage_binding(job, storage_binding, original[1])
    if (not stat.S_ISDIR(private.st_mode)
            or any(type(value) is not int for value in original)
            or original[1] != private.st_ino
            or (storage_binding is None and original[0] != private.st_dev)
            or (private.st_dev, private.st_ino) == (admission['sourceDevice'], admission['sourceInode'])):
        raise ValueError('Private snapshot requires its admitted independent source inode')
    config = job / '.gclient'
    if (config.is_symlink() or not config.is_file()
            or hashlib.sha256(config.read_bytes()).hexdigest() != admission['gclientSha256']):
        raise ValueError('Private snapshot configuration differs from the admitted sync')
    # The protected provider declares the expected output of each required
    # deterministic hook for the admitted revision/configuration.
    with open_directory(job / 'src', expected=private) as source:
        validate_generated_files(source, admission, private=True)
    return original


def validate_input_seal(job, origin, inputs, *, profile=None, source_tuple=None):
    if not isinstance(inputs, dict) or origin.get('buildInputsSha256') != receipt_digest(inputs):
        raise ValueError('Private input verification seal is inconsistent')
    if (inputs.get('receiptKind') != 'build-inputs' or inputs.get('profile') not in ('apk', 'internal', 'aab')
            or inputs['profile'] != origin.get('buildProfile')
            or (profile is not None and inputs['profile'] != profile)):
        raise ValueError('Private input verification belongs to another profile or receipt kind')
    for field in ('gitDependenciesSha256', 'verifiedCipdSha256', 'verifiedGcsSha256', 'privateCipdPayloadSha256'):
        if not is_digest(inputs.get(field)):
            raise ValueError(f'Private input verification is missing {field}')
    for field in ('sourceHead', 'chromiumTree', 'v8Tree'):
        if not is_digest(inputs.get(field), 40):
            raise ValueError(f'Private input verification is missing {field}')
    if 'privateStorage' in origin or 'privateStorage' in inputs:
        storage_marker(inputs.get('privateStorage'))
        if receipt_digest(origin.get('privateStorage')) != receipt_digest(inputs['privateStorage']):
            raise ValueError('Private storage binding differs from its sealed origin')
        if inputs['profile'] == 'aab' and not is_digest(inputs.get('bundletoolSha256')):
            raise ValueError('Private AAB input seal is missing its bundletool digest')
    admission = origin['syncAdmission']
    validate_receipt_binding(inputs, admission, inputs, job, source_tuple=source_tuple)
    validate_dependency_digest(inputs, admission)
    if receipt_digest(origin.get('buildInputs')) != receipt_digest(inputs):
        raise ValueError('Private input verification differs from its sealed record')


def seal_private_inputs(job, inputs):
    context = read_private_context(job)
    context['buildInputs'] = inputs
    context['buildInputsSha256'] = receipt_digest(inputs)
    validate_input_seal(job, context, inputs)
    descriptor, temporary = tempfile.mkstemp(prefix='.private-context-', dir=job)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(context, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, job / 'origin.json')
        flush_directory(job)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)
    return context


def require_product_verifier():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    driver_path = trusted_program(Path(__file__).with_name('candidate.py'))
    driver = runpy.run_path(driver_path, init_globals={'_PINNED_GIT_EXECUTABLE': active_git_executable()})
    methods = ('git', 'admit_android_sync', 'verify_android_private_deps', 'verify_android_private_gcs')
    version = driver.get('ANDROID_PRIVATE_INPUTS_API')
    if type(version) is not int or version != 2 or not all(callable(driver.get(name)) for name in methods):
        raise ValueError('Formal Android builds require the versioned recursive dependency verifier '
                         'with authenticated sync, GCS and generated inputs from #444 (API 2)')
    return driver


def is_digest(value, length=64):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{' + str(length) + '}', value) is not None


def receipt_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def private_cipd_client():
    # A depot_tools launcher can bootstrap even for `installed`. Private builds
    # must use the administrator's executable, including with offline archives.
    configured = os.environ.get('CUSTOM_CIPD_CLIENT', '')
    client = Path(configured)
    if not configured or not client.is_absolute() or not client.is_file() or not os.access(client, os.X_OK):
        raise ValueError('Set CUSTOM_CIPD_CLIENT to the absolute provisioned executable for offline private builds')
    return trusted_program(client)


def preflight_private_build():
    driver = require_product_verifier()
    private_cipd_client()
    return driver


def product_git(driver, *arguments):
    root = Path(__file__).resolve().parents[4]
    operator_environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    trust = scoped_git_trust(root, active_git_executable(), operator_environment)
    return driver['git'](root, '--no-replace-objects', *trust, *arguments, env=git_environment())


def current_product_commit(driver):
    root = Path(__file__).resolve().parents[4]
    commit = product_git(driver, 'rev-parse', '--verify', 'HEAD^{commit}')
    if not is_digest(commit, 40):
        raise ValueError('Private Android build requires a complete product commit')
    if callable(driver.get('product_status')) and driver['product_status'](root):
        raise ValueError('Android product files changed during private compilation')
    return commit


def source_identity(job):
    return {'sourceHead': snapshot_git(job / 'src', 'rev-parse', 'HEAD').decode().strip(),
            'chromiumTree': snapshot_git(job / 'src', 'rev-parse', 'HEAD^{tree}').decode().strip(),
            'v8Tree': snapshot_git(job / 'src/v8', 'rev-parse', 'HEAD^{tree}').decode().strip()}


ADMISSION_BINDINGS = ('productCommit', 'siteId', 'chromiumBase', 'donorHead', 'donorV8Head',
                      'sourceDevice', 'sourceInode', 'syncReceiptSha256', 'gclientSha256', 'syncConfigSha256',
                      'gclientArgsSha256')


def receipt_admission_binding(admission):
    return {**{name: admission[name] for name in ADMISSION_BINDINGS},
            'syncAdmissionSha256': receipt_digest(admission)}


def validate_receipt_binding(receipt, admission, verified, job, *, source_tuple=None):
    if (not isinstance(receipt, dict) or type(receipt.get('schemaVersion')) is not int
            or receipt['schemaVersion'] != 1):
        raise ValueError('Invalid private Android input receipt')
    private = (job / 'src').lstat()
    if not stat.S_ISDIR(private.st_mode):
        raise ValueError('Private Android input receipt requires a physical source directory')
    device, inode = source_tuple if source_tuple is not None else (private.st_dev, private.st_ino)
    if inode != private.st_ino:
        raise ValueError('Private Android input receipt names a different source inode')
    expected = {**receipt_admission_binding(admission),
                **{name: verified[name] for name in ('sourceHead', 'chromiumTree', 'v8Tree')},
                'privateSourceDevice': device, 'privateSourceInode': inode}
    for name, value in expected.items():
        if type(receipt.get(name)) is not type(value) or receipt[name] != value:
            raise ValueError(f'Private input receipt differs from the admitted {name}')


def source_member(path):
    if (not isinstance(path, str) or any(char in path for char in ('\x00', '\n', '\r', '\\'))):
        raise ValueError('Invalid admitted source path')
    relative = Path(path)
    if (relative.as_posix() != path or len(relative.parts) < 2 or relative.parts[0] != 'src'
            or any(part.casefold() in ('..', '.git', 'out', '__pycache__') for part in relative.parts)):
        raise ValueError(f'Invalid admitted source path: {path}')
    return relative.relative_to('src')


def selected_git_dependencies(admission):
    dependencies = admission.get('gitDependencies')
    if not isinstance(dependencies, dict):
        raise ValueError('Android sync admission requires the selected Git dependency revisions')
    selected = {}
    for path, revision in dependencies.items():
        relative = source_member(path)
        if relative == Path('v8') or not is_digest(revision, 40):
            raise ValueError(f'Invalid admitted Git dependency: {path}')
        selected[relative] = revision
    return selected


def validate_dependency_digest(receipt, admission):
    selected_git_dependencies(admission)
    if receipt.get('gitDependenciesSha256') != receipt_digest(admission['gitDependencies']):
        raise ValueError('Private gitDependenciesSha256 differs from the admitted Git revisions')


def admitted_package_pins(admission):
    pins = read_package_pins(admission['chromiumBase'])
    if 'dawn' in pins and admission['gitDependencies'].get(DAWN) != pins['dawn']['revision']:
        raise ValueError('Android sync admission must select the pinned Dawn Git revision')
    return pins


def required_generated_files(admission):
    generated = admission.get('generatedFiles')
    if not isinstance(generated, dict) or set(generated) != REQUIRED_GENERATED_FILES:
        raise ValueError('Android sync admission requires the exact generated file manifest')
    if (any(not is_digest(value) for value in generated.values())
            or generated[GCLIENT_ARGS] != admission['gclientArgsSha256']):
        raise ValueError('Android sync admission has an invalid generated file digest')
    return generated


def validate_generated_files(source, admission, *, private=False):
    for path, digest in required_generated_files(admission).items():
        relative = Path(path).relative_to('src')
        try:
            with ExitStack() as stack:
                directory = open_directories(stack, source, relative.parent.parts)
                with open_regular(relative.name, parent=directory) as stream:
                    entry = os.fstat(stream.fileno())
                    if private and (entry.st_nlink != 1 or entry.st_mode & 0o022):
                        raise ValueError(f'Expected build-owned generated file: {path}')
                    if stream_digest(stream).hex() != digest:
                        raise ValueError(f'Generated {path} differs from the admitted sync')
        except OSError as error:
            raise ValueError(f'Expected physical generated {path} from the admitted sync') from error


def validate_sync_admission(site, admission, product_commit, *, retained=False):
    if (not isinstance(admission, dict) or type(admission.get('schemaVersion')) is not int
            or admission['schemaVersion'] != 1):
        raise ValueError('Invalid registered Android sync admission')
    for name in ('productCommit', 'chromiumBase', 'donorHead', 'donorV8Head'):
        if not is_digest(admission.get(name), 40):
            raise ValueError(f'Missing admitted {name}')
    for name in ('syncReceiptSha256', 'gclientSha256', 'syncConfigSha256', 'gclientArgsSha256'):
        if not is_digest(admission.get(name)):
            raise ValueError(f'Missing admitted {name}')
    if (not is_digest(product_commit, 40) or admission['productCommit'] != product_commit
            or admission.get('syncHostCpu') != 'x64' or not is_digest(admission.get('siteId'), 32)
            or admission.get('siteId') != site_coordination_id(site)):
        raise ValueError('Android sync admission differs from this product or site')
    selected_git_dependencies(admission)
    required_generated_files(admission)
    selected_gcs_destinations(admission)
    for name in ('sourceDevice', 'sourceInode'):
        if type(admission.get(name)) is not int or admission[name] < (1 if name == 'sourceInode' else 0):
            raise ValueError(f'Invalid admitted {name}')
    if retained:
        return
    source = (site / 'src').lstat()
    if not stat.S_ISDIR(source.st_mode):
        raise ValueError('Android sync admission requires the physical registered source')
    if (source.st_dev, source.st_ino) != (admission.get('sourceDevice'), admission.get('sourceInode')):
        raise ValueError('Android sync admission names another registered checkout')
    with open_directory(site) as site_fd, open_directory('src', parent=site_fd, expected=source) as root:
        for name, field in (('.gclient', 'gclientSha256'),
                            ('.aegis-android-sync-architecture', 'syncReceiptSha256')):
            try:
                with open_regular(name, parent=site_fd) as stream:
                    if stream_digest(stream).hex() != admission[field]:
                        raise ValueError(f'Admitted Android sync input changed: {site / name}')
            except OSError as error:
                raise ValueError(f'Expected a physical admitted Android sync input: {site / name}') from error
        validate_generated_files(root, admission)
        with open_directory('v8', parent=root) as v8:
            for directory, relative, field in ((root, Path(), 'donorHead'), (v8, Path('v8'), 'donorV8Head')):
                entry = os.stat('.git', dir_fd=directory, follow_symlinks=False)
                with donor_git(root, directory, site / 'src', relative, entry) as (query, _, _):
                    if query('rev-parse', '--verify', 'HEAD^{commit}') != admission[field]:
                        raise ValueError(f'Admitted Android donor changed: {field}')


def admit_registered_sync(site, descriptor, driver):
    check_site_lock(site, descriptor)
    browser = Path(__file__).resolve().parents[2]
    product_commit = current_product_commit(driver)
    admission = driver['admit_android_sync'](site, lock_fd=descriptor, site_id=site_coordination_id(site),
                                           browser=browser, product_commit=product_commit)
    validate_sync_admission(site, admission, product_commit)
    site_coordination(site, required=True, protected=True)
    pin = json.loads((browser / 'ci-pins/android.json').read_bytes())
    if admission['chromiumBase'] != pin['commit']:
        raise ValueError('Android sync admission differs from the committed Chromium pin')
    admitted_package_pins(admission)
    check_site_lock(site, descriptor)
    return admission


def payload_digest(job, directories):
    job = job.resolve(strict=True)
    entries = []
    for directory in sorted(set(directories)):
        relative = Path(directory)
        if relative.is_absolute() or '..' in relative.parts or not relative.parts or relative.parts[0] != 'src':
            raise ValueError('Private payload directory must belong to src')
        root = job / relative
        if root.is_symlink() or not root.is_dir() or root.resolve() != root:
            raise ValueError(f'Missing physical private payload: {root}')
        pending = [root]
        while pending:
            path = pending.pop()
            metadata = path.lstat()
            name = path.relative_to(job).as_posix()
            mode = stat.S_IMODE(metadata.st_mode)
            if stat.S_ISDIR(metadata.st_mode):
                entries.append((name, 'directory', mode))
                pending.extend(path.iterdir())
            elif stat.S_ISLNK(metadata.st_mode):
                # CIPD authenticates the link text, including internal dangling
                # NDK links. Resolve existing ancestors to retain escape checks.
                if not path.resolve(strict=False).is_relative_to(root):
                    raise ValueError(f'Private payload link escapes its authenticated directory: {path}')
                entries.append((name, 'symlink', mode, os.readlink(path)))
            elif stat.S_ISREG(metadata.st_mode):
                digest = hashlib.sha256()
                descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                with os.fdopen(descriptor, 'rb') as stream:
                    before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(before.st_mode) or not os.path.samestat(metadata, before):
                        raise ValueError(f'Private payload changed during verification: {path}')
                    for block in iter(lambda: stream.read(1024 * 1024), b''):
                        digest.update(block)
                    after = os.fstat(stream.fileno())
                    if (before.st_size, before.st_ctime_ns) != (after.st_size, after.st_ctime_ns):
                        raise ValueError(f'Private payload changed during verification: {path}')
                entries.append((name, 'file', mode, digest.hexdigest()))
            else:
                raise ValueError(f'Unsupported private payload entry: {path}')
    encoded = json.dumps(sorted(entries), separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def selected_gcs_destinations(admission):
    if not isinstance(admission, dict):
        raise ValueError('Invalid registered Android sync admission')
    selected = admission.get('gcsObjects')
    if not isinstance(selected, list) or not selected:
        raise ValueError('Android sync admission lacks the complete selected GCS archive set')
    destinations = set()
    roles = set()
    identities = set()
    webui_objects = []
    host_sysroots = []
    for item in selected:
        if (not isinstance(item, dict) or not isinstance(item.get('destination'), str)
                or not is_digest(item.get('sha256'))
                or type(item.get('size')) is not int or item['size'] <= 0
                or not isinstance(item.get('bucket'), str)
                or not re.fullmatch('[a-z0-9][a-z0-9._-]*[a-z0-9]', item['bucket'])
                or not isinstance(item.get('objectName'), str) or not item['objectName']
                or any(character in item['objectName'] for character in ('\x00', '\n', '\r', '\\'))
                or not isinstance(item.get('role'), str)
                or not re.fullmatch('[a-z][a-z0-9-]*', item['role'])
                or type(item.get('generation')) is not int or item['generation'] <= 0):
            raise ValueError('Invalid pinned GCS object')
        source_member(item['destination'])
        object_name = Path(item['objectName'])
        if (object_name.is_absolute() or object_name.as_posix() != item['objectName']
                or '..' in object_name.parts):
            raise ValueError('Invalid pinned GCS object name')
        destinations.add(item['destination'])
        roles.add(item['role'])
        if item['role'] in NODE_GCS_DESTINATIONS or item['destination'] in NODE_GCS_DESTINATIONS.values():
            webui_objects.append((item['role'], item['destination'], item['bucket']))
        if item['destination'] == LINUX_HOST_SYSROOT['destination'] or item['role'] == LINUX_HOST_SYSROOT['role']:
            host_sysroots.append({name: item[name] for name in LINUX_HOST_SYSROOT})
        identity = (item['bucket'], item['objectName'], item['generation'], item['destination'])
        if identity in identities:
            raise ValueError('Duplicate selected GCS object')
        identities.add(identity)
    if not {'clang', 'clang-runtime', 'rust'} <= roles:
        raise ValueError('GCS compiler receipt lacks Clang, runtime or Rust coverage')
    expected_webui = sorted((role, destination, 'chromium-nodejs')
                            for role, destination in NODE_GCS_DESTINATIONS.items())
    if sorted(webui_objects) != expected_webui:
        raise ValueError('GCS receipt requires the pinned Linux WebUI Node and node_modules destinations')
    if host_sysroots != [LINUX_HOST_SYSROOT]:
        raise ValueError('GCS receipt requires the pinned Linux host sysroot')
    return destinations


def validate_gcs_receipt(receipt, admission, profile, job, *, verified=None, source_tuple=None,
                         verify_payloads=True):
    if verified is None:
        verified = source_identity(job)
    validate_receipt_binding(receipt, admission, verified, job, source_tuple=source_tuple)
    if profile not in ('apk', 'internal', 'aab') or receipt.get('profile') != profile:
        raise ValueError('GCS receipt differs from the admitted build')
    destinations = selected_gcs_destinations(admission)
    # JSON equality also distinguishes booleans from integer archive identities.
    if receipt_digest(receipt.get('objects')) != receipt_digest(admission['gcsObjects']):
        raise ValueError('GCS receipt lacks the complete selected archive set')
    payloads = receipt.get('payloads')
    if not isinstance(payloads, dict) or set(payloads) != destinations:
        raise ValueError('GCS receipt lacks a complete private payload manifest')
    for destination, expected in payloads.items():
        if not is_digest(expected) or (verify_payloads and payload_digest(job, [destination]) != expected):
            raise ValueError(f'Private GCS payload differs from its authenticated archive: {destination}')
    content = {name: value for name, value in receipt.items() if name != 'verifiedGcsSha256'}
    digest = receipt_digest(content)
    if receipt.get('verifiedGcsSha256') != digest:
        raise ValueError('GCS receipt digest is incomplete or inconsistent')


def validate_sealed_gcs(job, inputs, admission, *, source_tuple=None, verify_payloads=True):
    receipt = inputs.get('gcsReceipt')
    validate_gcs_receipt(receipt, admission, inputs['profile'], job, verified=inputs, source_tuple=source_tuple,
                         verify_payloads=verify_payloads)
    if receipt['verifiedGcsSha256'] != inputs['verifiedGcsSha256']:
        raise ValueError('Private GCS receipt differs from the input seal')


def validate_cipd_receipt(inventory, required, admission, profile):
    if (not isinstance(inventory, dict) or inventory.get('receiptKind') != 'tool-inventory'
            or inventory.get('chromiumCommit') != admission['chromiumBase']
            or inventory.get('sourceHead') != admission['donorHead'] or inventory.get('profile') != profile
            or not isinstance(inventory.get('packages'), list) or not required):
        raise ValueError('Private CIPD receipt differs from the admitted donor or profile')
    expected = sorted((directory, pin['package'], pin['instance_id'])
                      for directory, pins in required.items() for pin in pins)
    if not expected:
        raise ValueError('Private CIPD receipt lacks the selected package set')
    packages = inventory['packages']
    for row in packages:
        if (not isinstance(row, dict) or set(row) != {'directory', 'package', 'instance', 'files'}
                or not all(isinstance(row.get(name), str) for name in ('directory', 'package', 'instance'))
                or type(row.get('files')) is not int or row['files'] <= 0):
            raise ValueError('Invalid private CIPD package receipt')
    if (sorted((row['directory'], row['package'], row['instance']) for row in packages) != expected
            or inventory.get('verifiedCipdSha256') != receipt_digest(packages)):
        raise ValueError('Private CIPD receipt lacks the complete verified package set')


@contextmanager
def open_bundletool(root):
    with ExitStack() as stack:
        try:
            root_fd = stack.enter_context(open_directory(root))
            directory = open_directories(stack, root_fd, BUNDLETOOL_JAR.parent.parts)
            jar = stack.enter_context(open_regular(BUNDLETOOL_JAR.name, parent=directory))
        except OSError as error:
            raise ValueError('Expected a physical bundletool.jar') from error
        entry = os.fstat(jar.fileno())
        if entry.st_nlink != 1 or entry.st_uid != os.geteuid() or entry.st_mode & 0o022:
            raise ValueError('Expected a private, unshared bundletool.jar')
        yield jar


def stage_retained_bundletool(record, destination, *, site, output, descriptor=None):
    """Stage the sealed AAB tool while the caller holds a registered site lease."""
    inputs = record.get('verified')
    if (not isinstance(inputs, dict) or inputs.get('receiptKind') != 'build-inputs'
            or inputs.get('profile') != 'aab' or not is_digest(inputs.get('bundletoolSha256'))):
        raise ValueError('Retained AAB requires an authenticated bundletool digest')
    site, output = Path(site), Path(output)
    if descriptor is not None:
        site_lock_mode(site, descriptor)
    recorded_site = Path(record['site'])
    if record.get('siteId') is not None:
        if record['siteId'] != site_coordination_id(site) or record['outputName'] != output.name:
            raise ValueError('Snapshot record belongs to another site or output')
    elif record['site'] != str(site) or record['output'] != str(output):
        raise ValueError('Snapshot record belongs to another site or output')
    job = Path(record['job'])
    provenance = private_retirement_preflight(site, output, job.parent)
    if (provenance is None or provenance['retired'] or 'retirement' in provenance
            or provenance.get('publication') != record):
        raise ValueError('Retained AAB requires its protected publication')
    registry = registry_path(site, output, job.parent)
    if os.path.lexists(registry.with_suffix('.retiring.json')):
        raise ValueError('Private Android output is being retired')
    if os.path.lexists(registry) and read_private_record(registry) != record:
        raise ValueError('Private registry differs from the retained job provenance')
    validate_retained_seal(job, inputs, recorded_site=recorded_site, profile='aab')

    destination = Path(destination)
    staging = private_job_directory(destination.parent)
    expected = inputs['bundletoolSha256']
    with open_bundletool(job) as jar, open_directory(staging, expected=staging.lstat()) as directory:
        size = os.fstat(jar.fileno()).st_size
        fd = os.open(destination.name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                     dir_fd=directory)
        try:
            with os.fdopen(fd, 'w+b') as staged:
                copied = stream_digest(jar, staged, size=size).hex()
                staged.flush()
                staged.seek(0)
                if copied != expected or stream_digest(staged, size=size).hex() != expected:
                    raise ValueError('Staged bundletool.jar differs from its authenticated digest')
        except BaseException:
            os.unlink(destination.name, dir_fd=directory)
            raise
    return destination


def verify_private_inputs(job, site, verified, profile):
    if not isinstance(verified, dict) or profile not in ('apk', 'internal', 'aab'):
        raise ValueError('Invalid private Android source verification or profile')
    for name in ('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree'):
        if not is_digest(verified.get(name), 40):
            raise ValueError(f'Private Android build is missing its verified {name}')
    actual = source_identity(job)
    if any(verified[name] != value for name, value in actual.items()):
        raise ValueError('Private Android source differs from its verified input identity')
    # #444 authenticates the selected recursive Git inputs and tool archives.
    driver = preflight_private_build()
    browser = Path(__file__).resolve().parents[2]
    product_commit = current_product_commit(driver)
    origin = read_private_context(job)
    admission = origin.get('syncAdmission')
    validate_sync_admission(site, admission, product_commit)
    if verified['chromiumBase'] != admission['chromiumBase']:
        raise ValueError('Private source verification names another admitted Chromium base')
    if origin.get('buildProfile') != profile:
        raise ValueError('Private snapshot was copied for another Android build profile')
    validate_snapshot_origin(job, site, origin, admission)
    pins = admitted_package_pins(admission)
    dependency_receipt = driver['verify_android_private_deps'](
        job, admission=admission, browser=browser, product_commit=product_commit)
    validate_receipt_binding(dependency_receipt, admission, verified, job)
    validate_dependency_digest(dependency_receipt, admission)
    required = required_packages(pins, profile)
    roots = {Path(name) for name in required}
    sealed_tools = {}
    for relative in roots:
        target = job / relative
        if not _destination_holds_only_tracked_source(job, relative):
            raise ValueError(f'Expected an empty private CIPD destination: {target}')
    reference = os.environ.get('AEGIS_ANDROID_CIPD_ARCHIVES')
    client = private_cipd_client()
    donor_head = origin.get('donorHead')
    if origin.get('site') != str(site) or donor_head != admission['donorHead']:
        raise ValueError('Private build lacks its registered donor identity')
    minimum_free_gib = origin.get('minimumFreeGiB', 0)
    if type(minimum_free_gib) is not int or minimum_free_gib < 0:
        raise ValueError('Private Android free-space reserve must be a nonnegative GiB count')
    reserve = minimum_free_gib * 1024**3
    staging_space(job, reserve, entries=1)
    with tempfile.TemporaryDirectory(prefix='.cipd-staging-', dir=job) as directory:
        tools = Path(directory)
        git_bin = _PINNED_EXECUTABLES.get('git') or trusted_executable('git')
        inventory = verify_installation(site / 'src', site, profile, verified['chromiumBase'],
                                        donor_head, pins, required,
                                        Path(reference) if reference else None, git_bin, client,
                                        tools, reserve=reserve)
        validate_cipd_receipt(inventory, required, admission, profile)
        for relative in roots:
            staged = tools / relative
            if staged.resolve(strict=True) != staged or not staged.is_dir():
                raise ValueError(f'Expected a physical authenticated CIPD directory: {relative}')
        if profile == 'aab':
            if BUNDLETOOLS not in required:
                raise ValueError('Private AAB requires the pinned bundletool CIPD package')
            with open_bundletool(tools) as jar:
                sealed_tools['bundletoolSha256'] = stream_digest(jar).hex()
        for relative in sorted(roots):
            if any(parent in roots for parent in relative.parents):
                continue
            existing_target = job / relative
            if os.path.lexists(existing_target):
                if not _destination_holds_only_tracked_source(job, relative):
                    raise ValueError(f'Expected an empty private CIPD destination: {existing_target}')
                _merge_staged_tool_directory(tools / relative, existing_target, reserve=reserve)
            else:
                target = private_member(job, relative, reserve=reserve)
                staging_space(target.parent, reserve, entries=1)
                (tools / relative).rename(target)
    require_free_space(job, reserve)
    gcs_reference = os.environ.get('AEGIS_ANDROID_GCS_ARCHIVES')
    gcs = driver['verify_android_private_gcs'](job, admission=admission, browser=browser,
                                              product_commit=product_commit, profile=profile,
                                              archives=Path(gcs_reference) if gcs_reference else None)
    validate_gcs_receipt(gcs, admission, profile, job, verified=verified)
    storage = {'privateStorage': origin['privateStorage']} if 'privateStorage' in origin else {}
    return {**verified, **receipt_admission_binding(admission), **storage, **sealed_tools,
            'schemaVersion': 1, 'receiptKind': 'build-inputs', 'profile': profile,
            'privateSourceDevice': (job / 'src').stat().st_dev,
            'privateSourceInode': (job / 'src').stat().st_ino,
            'verifiedCipdSha256': inventory['verifiedCipdSha256'],
            'gitDependenciesSha256': dependency_receipt['gitDependenciesSha256'],
            'verifiedGcsSha256': gcs['verifiedGcsSha256'],
            'productCommit': product_commit, 'siteId': admission['siteId'],
            'syncConfigSha256': admission['syncConfigSha256'], 'gcsReceipt': gcs, 'cipdReceipt': inventory,
            'privateCipdPayloadSha256': payload_digest(job, required)}


def revalidate_private_inputs(job, inputs, *, descriptor=8, retained_site=None, recorded_site=None):
    origin = read_private_context(job)
    retained = retained_site is not None
    site = retained_site if retained else Path(origin['site'])
    if retained:
        site_lock_mode(site, descriptor)
        site_coordination(site, required=True, protected=True)
    else:
        check_snapshot_lease(job, job / 'src', descriptor)
    admission = origin['syncAdmission']
    driver = preflight_private_build()
    product_commit = current_product_commit(driver)
    validate_sync_admission(site, admission, product_commit, retained=retained)
    # The retained caller resolved these inputs through protected provenance.
    source_tuple = validate_snapshot_origin(job, recorded_site if retained else site, origin, admission,
                                            storage_binding=inputs.get('privateStorage') if retained else None)
    validate_input_seal(job, origin, inputs, source_tuple=source_tuple)
    if not retained and receipt_digest(admit_registered_sync(site, descriptor, driver)) != receipt_digest(admission):
        raise ValueError('Registered sync admission changed during private compilation')
    browser = Path(__file__).resolve().parents[2]
    if source_identity(job) != {name: inputs[name] for name in ('sourceHead', 'chromiumTree', 'v8Tree')}:
        raise ValueError('Private source identity changed during compilation')
    current = driver['verify_android_private_deps'](
        job, admission=admission, browser=browser, product_commit=product_commit)
    validate_receipt_binding(current, admission, inputs, job)
    for name in ('chromiumBase', 'sourceHead', 'chromiumTree', 'v8Tree', 'gitDependenciesSha256', 'syncConfigSha256'):
        if current.get(name) != inputs[name]:
            raise ValueError(f'Private dependency input changed during compilation: {name}')
    required = required_packages(admitted_package_pins(admission), inputs['profile'])
    validate_cipd_receipt(inputs.get('cipdReceipt'), required, admission, inputs['profile'])
    if inputs['cipdReceipt']['verifiedCipdSha256'] != inputs['verifiedCipdSha256']:
        raise ValueError('Private CIPD receipt differs from the input seal')
    if payload_digest(job, required) != inputs['privateCipdPayloadSha256']:
        raise ValueError('Private CIPD payload changed during compilation')
    if inputs['profile'] == 'aab' and 'bundletoolSha256' in inputs:
        with open_bundletool(job) as jar:
            if stream_digest(jar).hex() != inputs['bundletoolSha256']:
                raise ValueError('Private bundletool.jar differs from its authenticated digest')
    validate_sealed_gcs(job, inputs, admission, source_tuple=source_tuple)
    check_site_lock(site, descriptor)


def verify_snapshot_source(job, *, descriptor=8, retained_site=None):
    """Supply a fresh context to #444, whose shell protocol holds its lease on 8."""
    browser = Path(__file__).resolve().parents[2]
    context = read_private_context(job) if retained_site is None else None
    check_site_lock(retained_site if retained_site is not None else Path(context['site']), descriptor)
    sys.path.insert(0, str(browser / 'scripts'))
    verifier = runpy.run_path(str(browser / 'scripts/verify-build-source.py'))
    if retained_site is not None:
        # The retained caller has verified the sealed context separately.
        # Passing it to the compilation verifier would re-admit the live donor.
        return verifier['verify_source'](job / 'src', browser=browser, platform='android')
    saved = None
    inheritable = False
    if descriptor != 8:
        try:
            inheritable = os.get_inheritable(8)
            saved = os.dup(8)
        except OSError as error:
            if error.errno != errno.EBADF:
                raise
        os.dup2(descriptor, 8, inheritable=False)
    try:
        return verifier['verify_source'](job / 'src', browser=browser, platform='android', private_context=context)
    finally:
        if descriptor != 8:
            if saved is None:
                os.close(8)
            else:
                os.dup2(saved, 8, inheritable=inheritable)
                os.close(saved)


def run_build(site, output, parent, command):
    if not command:
        raise ValueError('Missing private build command')
    require_exclusive_build_lease(site, 8)
    browser = Path(__file__).resolve().parents[2]
    trusted_build_directory(browser)
    executables = {name: trusted_executable(name) for name in ('git', 'bash')}
    if command[0] in executables:
        command = [executables[command[0]], *command[1:]]
    elif '/' in command[0] or os.sep in command[0]:
        validated_command = trusted_program(command[0])
        if isinstance(validated_command, str):
            command = [validated_command, *command[1:]]
    depot_tools = trusted_build_directory(Path(os.environ.get('DEPOT_TOOLS_DIR') or Path.home() / 'depot_tools'))
    relative = output.relative_to(site / 'src/out')
    if len(relative.parts) != 1 or output.resolve() != output:
        raise ValueError('Private builds require a physical output directly below src/out')
    profile = 'aab' if '--app-bundle' in command else 'internal' if '--internal-access-options' in command else 'apk'
    if profile == 'aab':
        run_id = os.environ.get('GITHUB_RUN_ID', '')
        product_sha = os.environ.get('GITHUB_SHA', '')
        marker = output / '.aegis-build-owner'
        if (len(command) < 2 or command[-2] != '--app-bundle' or command[-1] not in ('alpha', 'beta', 'release')
                or not re.fullmatch('[1-9][0-9]{0,15}', run_id) or os.environ.get('GITHUB_RUN_ATTEMPT') != '1'
                or not re.fullmatch('[0-9a-f]{40}', product_sha) or output.name != f'AegisAndroidDelivery-{run_id}-1'
                or os.environ.get('AEGIS_ANDROID_DELIVERY_MARKER') != '1'
                or not output.is_dir() or set(output.iterdir()) != {marker}
                or marker.is_symlink() or not marker.is_file() or marker.read_text() != f'{run_id}\n{product_sha}\n'):
            raise ValueError('Delivery requires an empty registered output with only its admitted lifecycle marker')
    elif (not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]{0,63}', output.name)
          or '..' in output.name or output.name.startswith('AegisAndroidDelivery-')):
        raise ValueError('APK OUT_DIR must be a safe physical direct child of src/out; choose e.g. AegisAndroid-2')
    with pinned_executables(executables) as pinned_path:
        driver = preflight_private_build()
        require_unused_output(site, output, parent)
        admission = admit_registered_sync(site, 8, driver)
        if profile == 'aab' and admission['productCommit'] != product_sha:
            raise ValueError('Delivery lifecycle marker differs from the admitted product commit')
        job = create_snapshot(site, parent, profile=profile,
                              minimum_free_gib=int(os.environ.get('AEGIS_ANDROID_MIN_FREE_GB', '80')),
                              admission=admission)
        if (isinstance(admission, dict) and isinstance(driver, dict)
                and admission.get('donorHead') == admission.get('chromiumBase')
                and 'committed_android_inputs' in driver and 'apply_if_base' in driver):
            supervisor_path = browser / 'scripts/build_processes.py'
            supervisor = supervisor_path.read_text(encoding='utf-8') if supervisor_path.is_file() else None
            with driver['committed_android_inputs'](browser, admission['productCommit']) as (pin, patches):
                driver['apply_if_base'](job / 'src', pin['commit'], patches,
                                        job / 'chromium-patches.log', site_fd=8, supervisor=supervisor)
                v8_base = snapshot_git(job / 'src', 'rev-parse', pin['commit'] + ':v8').decode().strip()
                driver['apply_if_base'](job / 'src/v8', v8_base, patches / 'v8',
                                        job / 'v8-patches.log', site_fd=8, supervisor=supervisor)
        private_out = job / 'src/out' / relative
        sys.path.insert(0, str(browser / 'scripts'))
        verifier = runpy.run_path(str(browser / 'scripts/verify-build-source.py'))
        context = read_private_context(job)
        source_verification = verifier['verify_source'](job / 'src', browser=browser, platform='android', private_context=context)
        verified = verify_private_inputs(job, site, source_verification, profile)
        context = seal_private_inputs(job, verified)
        # GN and Ninja can import Python modules from the sealed CIPD payload.
        environment = dict(os.environ, PATH=pinned_path, CHROMIUM_ROOT=str(job), OUT_DIR=str(private_out),
                           DEPOT_TOOLS_DIR=str(depot_tools),
                           AEGIS_ANDROID_PRIVATE_JOB=str(job),
                           PYTHONDONTWRITEBYTECODE='1',
                           CHROMIUM_BUILDTOOLS_PATH=str(job / 'src/buildtools'))
        subprocess.run(command, env=environment, check=True, pass_fds=(8,))
        require_exclusive_build_lease(site, 8)
        final = verifier['verify_source'](job / 'src', browser=browser, platform='android', private_context=context)
        if final != source_verification:
            raise ValueError('Private source identity changed during compilation')
        revalidate_private_inputs(job, verified)
        record_snapshot(site, output, job, verified)
        return private_out


def resolve_snapshot_paths(site, output, parent, selection, *, descriptor=8):
    check_site_lock(site, descriptor)
    record = retained_snapshot(site, output, parent, descriptor=descriptor, verify_gcs_payloads=selection != 'paths')
    source, private_output = str(Path(record['job']) / 'src'), record['privateOutput']
    if selection == 'paths':
        if any(character in path for path in (source, private_output) for character in '\r\n'):
            raise ValueError('Private snapshot paths cannot contain CR or LF')
        return f'{source}\n{private_output}'
    return source if selection == 'source' else private_output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--parent', type=Path, required=True)
    parser.add_argument('--resolve', choices=('source', 'output', 'identity', 'paths'))
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        command = args.command[1:] if args.command[:1] == ['--'] else args.command
        if args.resolve:
            site = args.site.resolve(strict=True)
            if args.resolve == 'identity':
                print(json.dumps(resolve_private_identity(site, args.output, args.parent)))
            else:
                print(resolve_snapshot_paths(site, args.output, args.parent, args.resolve))
        else:
            print(run_build(args.site.resolve(strict=True), args.output, args.parent, command))
    except Exception as error:
        print(f'Private Android build failed: {error}', file=sys.stderr)
        sys.exit(1)
